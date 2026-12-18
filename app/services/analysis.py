"""Competitive analysis runs: a period and filters in, an intelligence brief out.

A run is planned in the request (validated, stored `pending`) and executed by a worker
(app.services.worker) with its own DB session. It goes through four phases:
  1. fetching   - read the organization's sources (new items are stored once, by URL).
  2. searching  - optional: the AI searches the web for each competitor and for the market.
  3. analyzing  - every item in the period without a card gets one (claim, our equivalent, verdicts).
  4. writing    - the cards are filtered and sorted in code, and the AI writes the parts around them
                  (snapshot, key figures, deep dives, recommendations). Counts are computed, not written.
"""

import asyncio
import logging
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import set_committed_value

from app.analyst import ANALYST_PROMPT_VERSION, AnalystError, BriefSynthesis, build_analyst, level, write_brief
from app.core.config import Settings, get_settings
from app.models import AnalysisRun, Competitor, IntelItem, JobStatus, Organization
from app.scraper import is_web_url
from app.services.app_settings import org_context
from app.services.item_analysis import analyze, enrich, needs_analysis
from app.services.periods import Period, as_utc, custom_period, period_title, preset_period, utcnow
from app.services.scanner import active_sources, fetch_sources, http_client, search_web

logger = logging.getLogger(__name__)

# Cards sent to the analyst for the brief; the strongest first.
MAX_CARDS_FOR_BRIEF = 120
# Standing items: important news from the year before the period, still worth carrying.
STANDING_LOOKBACK_DAYS = 365
STANDING_MIN_THREAT = 4
MAX_STANDING = 8
MAX_KEY_FIGURES = 4


class RunPlanError(ValueError):
    pass


class RunBusyError(RunPlanError):
    pass


@dataclass
class RunRequest:
    preset: str
    period_key: str | None = None
    start: date | None = None
    end: date | None = None
    competitor_ids: list[uuid.UUID] | None = None
    categories: list[str] | None = None
    # 1 keeps every relevant item in the brief; the reader hides routine ones (threat 1) by default.
    min_threat: int = 1
    include_standing: bool = True
    refresh_sources: bool = True
    web_search: bool = False
    # manual | schedule; a scheduled run carries the period it covers, so it is queued only once.
    trigger: str = "manual"
    schedule_key: str | None = None


def resolve_period(req: RunRequest) -> Period:
    try:
        if req.preset == "custom":
            if req.start is None or req.end is None:
                raise RunPlanError("A custom period needs a start and an end date")
            return custom_period(req.start, req.end)
        return preset_period(req.preset, req.period_key)
    except ValueError as exc:
        raise RunPlanError(str(exc)) from exc


async def active_run(db: AsyncSession, organization_id: uuid.UUID) -> AnalysisRun | None:
    stmt = select(AnalysisRun).where(AnalysisRun.organization_id == organization_id, AnalysisRun.status.in_(JobStatus.ACTIVE))
    return await db.scalar(stmt.limit(1))


async def plan_run(db: AsyncSession, org: Organization, req: RunRequest, requested_by: uuid.UUID | None = None) -> AnalysisRun:
    if await active_run(db, org.id):
        raise RunBusyError("An analysis is already running for this organization; wait for it to finish.")
    period = resolve_period(req)
    if period.start > utcnow():
        raise RunPlanError("That period hasn't started yet.")
    if req.competitor_ids is not None and not req.competitor_ids:
        raise RunPlanError("Pick at least one competitor, or leave the filter empty for all of them.")
    if req.competitor_ids:
        found = set((await db.scalars(select(Competitor.id).where(Competitor.organization_id == org.id, Competitor.id.in_(req.competitor_ids)))).all())
        if missing := set(req.competitor_ids) - found:
            raise RunPlanError(f"{len(missing)} competitor(s) are not in this organization")
    has_competitors = await db.scalar(select(Competitor.id).where(Competitor.organization_id == org.id).limit(1))
    if not has_competitors:
        raise RunPlanError("Add your competitors first (Organization → Competitors).")
    sources = await active_sources(db, org.id, req.competitor_ids) if req.refresh_sources else []
    run = AnalysisRun(
        organization_id=org.id,
        requested_by=requested_by,
        preset=req.preset,
        period_label=period_title(period),
        period_start=period.start,
        period_end=period.end,
        filters={
            "competitor_ids": [str(c) for c in req.competitor_ids] if req.competitor_ids else None,
            "categories": req.categories or None,
            "min_threat": req.min_threat,
            "include_standing": req.include_standing,
            "period_key": period.key,
        },
        refresh_sources=req.refresh_sources,
        web_search=req.web_search,
        trigger=req.trigger,
        schedule_key=req.schedule_key,
        status=JobStatus.pending,
        phase="queued",
        created_at=utcnow(),
        sources_total=len(sources),
        sources_done=0,
        sources_failed=0,
        items_found=0,
        items_new=0,
        items_baseline=0,
        sweep_new=0,
        to_analyze=0,
        analyzed=0,
        analyze_failed=0,
        log=[{"source_id": str(s.id), "status": "queued"} for s in sources],
        notes=[],
        stats={},
    )
    db.add(run)
    try:
        await db.commit()
    except IntegrityError:
        # Another request queued a run in between: the partial unique index keeps it to one.
        await db.rollback()
        raise RunBusyError("An analysis is already running for this organization; wait for it to finish.") from None
    return run


def _competitor_filter(run: AnalysisRun) -> set[uuid.UUID] | None:
    ids = (run.filters or {}).get("competitor_ids")
    return {uuid.UUID(i) for i in ids} if ids else None


def _in_scope(item: IntelItem, competitor_ids: set[uuid.UUID] | None) -> bool:
    # Market news has no competitor and belongs in every brief.
    return competitor_ids is None or item.competitor_id is None or item.competitor_id in competitor_ids


async def items_in_period(db: AsyncSession, organization_id: uuid.UUID, start: datetime, end: datetime) -> list[IntelItem]:
    """Archive items (a source's first read) only count when their date is real, not the day we first saw them."""
    stmt = select(IntelItem).where(
        IntelItem.organization_id == organization_id,
        IntelItem.event_at >= start,
        IntelItem.event_at < end,
        or_(IntelItem.is_baseline.is_(False), IntelItem.date_source.in_(["feed", "page"])),
    )
    return list((await db.scalars(stmt)).all())


async def run_analysis(run_id: uuid.UUID, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, worker_id: str = "inline") -> None:
    """Execute a claimed run. The final state is written only while the run is still ours (status
    running, our worker id): a run cancelled by a user, or failed by expire_stale meanwhile, keeps
    that state and its partial work is not turned into a brief."""
    async with sessionmaker() as db:
        run = await db.get(AnalysisRun, run_id)
        if run is None:  # deleted with its organization before it ran
            return
        owned = (AnalysisRun.id == run_id, AnalysisRun.status == JobStatus.running, AnalysisRun.worker_id == worker_id)
        try:
            await _run(db, run, settings)
            final: dict[str, Any] = {"status": JobStatus.completed}
        except asyncio.CancelledError:
            await db.rollback()
            raise
        except RunNotOwned:
            await db.rollback()
            logger.info("Run %s was cancelled or taken over; stopping", run_id)
            return
        except Exception as exc:
            if not isinstance(exc, AnalystError):
                logger.exception("Analysis %s crashed", run_id)
            await db.rollback()
            final = {"status": JobStatus.failed, "error": str(exc) if isinstance(exc, AnalystError) else f"{type(exc).__name__}: {exc}"}
        # The ORM flush (brief, stats) and this conditional update commit together, or not at all.
        still_ours = await db.execute(update(AnalysisRun).where(*owned).values(phase="done", finished_at=utcnow(), **final))
        if not still_ours.rowcount:
            await db.rollback()
            logger.info("Run %s was cancelled or taken over; its result is discarded", run_id)
            return
        await db.commit()


def request_from_run(run: AnalysisRun) -> RunRequest:
    """The request a run was planned from, to run it again (competitor ids still to be checked)."""
    f = run.filters or {}
    key = f.get("period_key")
    start = end = None
    if run.preset == "custom" and key and ".." in key:
        a, b = key.split("..", 1)
        start, end = date.fromisoformat(a), date.fromisoformat(b)
    return RunRequest(
        preset=run.preset,
        period_key=None if run.preset == "custom" else key,
        start=start,
        end=end,
        competitor_ids=[uuid.UUID(c) for c in f["competitor_ids"]] if f.get("competitor_ids") else None,
        categories=f.get("categories") or None,
        min_threat=int(f.get("min_threat") or 1),
        include_standing=bool(f.get("include_standing", True)),
        refresh_sources=run.refresh_sources,
        web_search=run.web_search,
    )


class RunNotOwned(Exception):
    """The run was cancelled or taken over while it executed."""


async def _set_phase(db: AsyncSession, run: AnalysisRun, phase: str) -> None:
    """Move to the next phase, but only while the run is still ours: a cancelled run stops here."""
    moved = await db.execute(
        update(AnalysisRun)
        .where(AnalysisRun.id == run.id, AnalysisRun.status == JobStatus.running, AnalysisRun.worker_id == run.worker_id)
        .values(phase=phase)
    )
    await db.commit()
    if not moved.rowcount:
        raise RunNotOwned
    set_committed_value(run, "phase", phase)


async def _run(db: AsyncSession, run: AnalysisRun, settings: Settings) -> None:
    org = await db.get(Organization, run.organization_id)
    if org is None:
        raise LookupError("The organization was deleted")
    ctx = org_context(org)
    scope = _competitor_filter(run)
    competitors = {
        c.id: c for c in (await db.scalars(select(Competitor).where(Competitor.organization_id == org.id))).all()
    }
    start, end = as_utc(run.period_start), as_utc(run.period_end)

    if run.log:
        await _set_phase(db, run, "fetching")
        async with http_client() as web:
            await fetch_sources(db, run, web)

    async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as llm:
        analyst = build_analyst(llm, settings)

        if run.web_search:
            await _set_phase(db, run, "searching")
            chosen = sorted(
                (c for c in competitors.values() if c.is_active and (scope is None or c.id in scope)), key=lambda c: (c.priority, c.name)
            )
            await search_web(db, run, analyst, ctx, chosen, start, min(end, utcnow()))

        await _set_phase(db, run, "analyzing")
        items = [i for i in await items_in_period(db, org.id, start, end) if _in_scope(i, scope)]
        cap = get_settings().analyze_max_items_per_run
        pending = sorted((i for i in items if needs_analysis(i)), key=lambda i: i.event_at, reverse=True)
        if len(pending) > cap:
            run.notes = [*run.notes, f"{len(pending) - cap} older item(s) in the period were not analysed (limit {cap} per run). Run again to include them."]
            pending = pending[:cap]
        if pending:
            async with http_client() as web:
                await enrich(web, pending)
            # The page's own date can move an item out of the period (a sitemap edit date made an old post look new).
            items = [i for i in items if start <= as_utc(i.event_at) < end]
            pending = [i for i in pending if start <= as_utc(i.event_at) < end]
        run.to_analyze = len(pending)
        await db.commit()
        if pending:
            names = {cid: (c.name, c.watch_notes) for cid, c in competitors.items()}

            async def progress(outcome) -> None:
                run.analyzed, run.analyze_failed = outcome.analyzed, outcome.failed

            outcome = await analyze(db, analyst, ctx, pending, names, progress)
            run.analyzed, run.analyze_failed = outcome.analyzed, outcome.failed
            if outcome.blocked and not outcome.analyzed:
                # Refused from the first request: a bad key or no credit, not a quota running out mid-run.
                raise AnalystError(f"The AI account refused every request; check the key on the AI connection page. ({outcome.blocked[:300]})")
            if outcome.blocked:
                # Usually a used-up quota: write the brief from what was analysed rather than nothing.
                run.notes = [*run.notes, f"Analysis stopped early, the AI account refused ({outcome.blocked[:200]}). The brief covers the items analysed before that."]
            await db.commit()

        await _set_phase(db, run, "writing")
        standing = await _standing_items(db, run, scope) if (run.filters or {}).get("include_standing") else []
        cards = build_cards(items, standing, competitors, run.filters or {})
        active = [c for c in sorted(competitors.values(), key=lambda c: (c.priority, c.name)) if c.is_active and (scope is None or c.id in scope)]
        seen = {c["competitor"] for c in cards}
        quiet = [c.name for c in active if c.name not in seen]
        if cards:
            # The AI writes around what matters; routine items (threat 1) stay in the brief for the
            # reader but aren't sent, unless nothing else happened.
            notable = [c for c in cards if c["threat"] >= 2] or cards
            sent = notable[:MAX_CARDS_FOR_BRIEF]
            synthesis = await write_brief(
                analyst, ctx, run.preset, run.period_label, [_card_for_model(c) for c in sent], quiet, sum(c["standing"] for c in sent)
            )
            run.model = analyst.model
        else:
            synthesis = BriefSynthesis(
                snapshot=f"No competitor activity was captured for {run.period_label}. Check the sources on the Competitors page if this looks wrong.",
                key_figures=[],
                merges=[],
                deep_dives=[],
                recommendations=[],
                watch_next=[],
            )

    content = assemble(synthesis, cards, quiet, org.company)
    # Built in full before it is assigned: the JSON column doesn't notice changes made in place.
    content["changes"] = await compare_with_previous(db, run, content["cards"])
    run.content = content
    run.prompt_version = ANALYST_PROMPT_VERSION
    run.stats = {
        "items_in_period": len(items),
        "analysed": sum(1 for i in items if i.analysis),
        "cards": len(run.content["cards"]),
        "standing": sum(1 for c in run.content["cards"] if c["standing"]),
        "by_origin": dict(Counter(i.origin for i in items)),
        # Copied here so the briefs list can show them without loading every brief.
        "counts": run.content["counts"],
    }


async def _standing_items(db: AsyncSession, run: AnalysisRun, scope: set[uuid.UUID] | None) -> list[IntelItem]:
    start = as_utc(run.period_start)
    stmt = (
        select(IntelItem)
        .where(
            IntelItem.organization_id == run.organization_id,
            IntelItem.event_at >= start - timedelta(days=STANDING_LOOKBACK_DAYS),
            IntelItem.event_at < start,
            IntelItem.threat >= STANDING_MIN_THREAT,
            IntelItem.analysis_version == ANALYST_PROMPT_VERSION,
        )
        .order_by(IntelItem.threat.desc(), IntelItem.event_at.desc())
    )
    rows = [i for i in (await db.scalars(stmt)).all() if _in_scope(i, scope) and (i.analysis or {}).get("relevant", True)]
    return rows[:MAX_STANDING]


def _date_label(item: IntelItem) -> str:
    a = item.analysis or {}
    if a.get("date_label"):
        return a["date_label"]
    d = as_utc(item.event_at)
    return f"{d:%b} {d.day}, {d.year}" if item.date_source != "none" else f"Seen {d:%b} {d.day}, {d.year}"


def build_cards(items: list[IntelItem], standing: list[IntelItem], competitors: dict, filters: dict[str, Any]) -> list[dict[str, Any]]:
    """The news matrix, built in code from the item cards so every brief has the same shape."""
    min_threat = int(filters.get("min_threat") or 1)
    categories = set(filters.get("categories") or [])
    out: list[dict[str, Any]] = []
    seen: set[uuid.UUID] = set()
    for item, is_standing in [*((i, False) for i in items), *((i, True) for i in standing)]:
        a = item.analysis
        if not a or not a.get("relevant", True) or item.id in seen:
            continue
        threat = item.threat or 1
        if threat < min_threat or (categories and item.kind not in categories):
            continue
        seen.add(item.id)
        comp = competitors.get(item.competitor_id)
        out.append(
            {
                "item_id": str(item.id),
                "competitor": comp.name if comp else "Market",
                "competitor_id": str(comp.id) if comp else None,
                "headline": a.get("headline") or item.title,
                "date": _date_label(item),
                "event_at": as_utc(item.event_at).isoformat(),
                "category": item.kind or "strategy",
                "threat": threat,
                "level": level(threat),
                "claim": a.get("claim") or "",
                "our_equivalent": a.get("our_equivalent") or "",
                "deltas": a.get("deltas") or [],
                "themes": a.get("themes") or [],
                "customers_named": a.get("customers_named") or [],
                "sales_line": a.get("sales_line") or "",
                "standing": is_standing,
                "origin": item.origin,
                "sources": [{"title": item.title, "url": item.url}] if is_web_url(item.url) else [],
            }
        )
    out.sort(key=lambda c: (c["standing"], -c["threat"], -datetime.fromisoformat(c["event_at"]).timestamp()))
    for n, card in enumerate(out, 1):
        card["ref"] = f"c{n}"
    return out


async def compare_with_previous(db: AsyncSession, run: AnalysisRun, cards: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What changed since the organization's previous finished brief of the same kind (week, month...).

    Each card gets `change`: "new" (not in the previous brief), "escalated" (higher threat than then)
    or None. Important items that were in the previous brief but not in this one are listed as dropped.
    Matched by item, so the same news in two briefs is recognised whatever the AI wrote about it.
    """
    stmt = (
        select(AnalysisRun)
        .where(
            AnalysisRun.organization_id == run.organization_id,
            AnalysisRun.preset == run.preset,
            AnalysisRun.status == JobStatus.completed,
            AnalysisRun.id != run.id,
            AnalysisRun.period_start <= run.period_start,
        )
        .order_by(AnalysisRun.period_start.desc(), AnalysisRun.created_at.desc())
        .limit(1)
    )
    previous = await db.scalar(stmt)
    previous_cards: list[dict[str, Any]] = ((previous.content or {}).get("cards") or []) if previous else []
    if previous is None or not previous_cards:
        for c in cards:
            c["change"] = None
        return None
    before = {c["item_id"]: c for c in previous_cards}
    now_ids: set[str] = set()
    new = escalated = 0
    for c in cards:
        now_ids.add(c["item_id"])
        old = before.get(c["item_id"])
        if old is None:
            c["change"] = "new"
            new += 1
        elif c["threat"] > old["threat"]:
            c["change"] = "escalated"
            escalated += 1
        else:
            c["change"] = None
    dropped = [
        {"competitor": c["competitor"], "headline": c["headline"], "threat": c["threat"]}
        for c in previous_cards
        if c["item_id"] not in now_ids and c["threat"] >= 4
    ]
    return {
        "previous_id": str(previous.id),
        "previous_label": previous.period_label,
        "previous_at": as_utc(previous.finished_at or previous.created_at).isoformat(),
        "new": new,
        "escalated": escalated,
        "dropped": dropped[:10],
    }


def _card_for_model(c: dict[str, Any]) -> dict[str, Any]:
    keep = ("ref", "competitor", "headline", "date", "category", "threat", "claim", "our_equivalent", "deltas", "themes", "customers_named", "standing")
    return {k: c[k] for k in keep}


def _merge(cards: list[dict[str, Any]], synthesis: BriefSynthesis) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Fold cards that report the same news into the strongest one. Returns (cards, old ref -> kept ref)."""
    by_ref = {c["ref"]: c for c in cards}
    alias: dict[str, str] = {}
    for group in synthesis.merges:
        refs = [r for r in dict.fromkeys(group.refs) if r in by_ref and r not in alias]
        if len(refs) < 2:
            continue
        keep = max(refs, key=lambda r: (by_ref[r]["threat"], not by_ref[r]["standing"]))
        main = by_ref[keep]
        if group.headline.strip():
            main["headline"] = group.headline.strip()
        texts = {d["text"] for d in main["deltas"]}
        for r in refs:
            if r == keep:
                continue
            other = by_ref[r]
            main["deltas"] += [d for d in other["deltas"] if d["text"] not in texts]
            texts |= {d["text"] for d in other["deltas"]}
            main["sources"] += [s for s in other["sources"] if s not in main["sources"]]
            main["themes"] = list(dict.fromkeys(main["themes"] + other["themes"]))
            main["customers_named"] = list(dict.fromkeys(main["customers_named"] + other["customers_named"]))
            alias[r] = keep
    return [c for c in cards if c["ref"] not in alias], alias


def assemble(synthesis: BriefSynthesis, cards: list[dict[str, Any]], quiet: list[str], company: str) -> dict[str, Any]:
    cards, alias = _merge(cards, synthesis)
    refs = {c["ref"] for c in cards}

    def ref(r: str) -> str | None:
        r = alias.get(r, r)
        return r if r in refs else None

    # A figure must point at a card: numbers without a source are dropped, not shown.
    figures = [f.model_dump() | {"ref": ref(f.ref)} for f in synthesis.key_figures if ref(f.ref)][:MAX_KEY_FIGURES]
    dives = [d.model_dump() | {"refs": [r for r in dict.fromkeys(ref(x) for x in d.refs) if r]} for d in synthesis.deep_dives]
    order = {"leadership": 2, "product": 0, "sales": 1, "marketing": 1.5}
    recs = sorted((t.model_dump() for t in synthesis.recommendations if t.items), key=lambda t: order.get(t["team"], 9))
    levels = Counter(c["level"] for c in cards)
    by_comp: dict[str, dict[str, Any]] = {}
    for c in cards:
        row = by_comp.setdefault(c["competitor"], {"competitor": c["competitor"], "cards": 0, "top_threat": 0, "gaps": 0, "wins": 0})
        row["cards"] += 1
        row["top_threat"] = max(row["top_threat"], c["threat"])
        row["gaps"] += sum(1 for d in c["deltas"] if d.get("verdict") == "gap")
        row["wins"] += sum(1 for d in c["deltas"] if d.get("verdict") == "win")
    return {
        "company": company,
        "snapshot": synthesis.snapshot,
        "key_figures": figures,
        "counts": {k: levels.get(k, 0) for k in ("critical", "high", "watch", "low")},
        "cards": cards,
        "deep_dives": dives,
        "recommendations": recs,
        "watch_next": synthesis.watch_next,
        "competitors": sorted(by_comp.values(), key=lambda r: (-r["top_threat"], -r["cards"])),
        "quiet": quiet,
    }
