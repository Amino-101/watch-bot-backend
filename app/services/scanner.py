"""Collecting intel for a run: read the competitors' sources, and optionally search the web.

Both write progress onto the AnalysisRun as they go, so the UI can show it while the run is live.
"""

import asyncio
import logging
import uuid
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.analyst import AnalystAccountError, AnalystClient, AnalystError, OrgContext, sweep_competitor, sweep_market
from app.analyst.contract import SweepFinding
from app.core.config import Settings, get_settings
from app.models import AnalysisRun, Competitor, IntelItem, Source
from app.scraper import FoundItem, SourceError, is_web_url, normalize_url, parse_date, read_source
from app.scraper.safety import guard_request
from app.services.periods import utcnow

logger = logging.getLogger(__name__)


def http_client(settings: Settings | None = None) -> httpx.AsyncClient:
    """The client for reading the web. Every request and redirect is checked against private addresses."""
    settings = settings or get_settings()
    headers = {"User-Agent": settings.user_agent, "Accept-Language": "en-GB,en;q=0.8"}
    hooks = {} if settings.allow_private_urls else {"request": [guard_request]}
    return httpx.AsyncClient(
        headers=headers, timeout=settings.fetch_timeout_seconds, follow_redirects=True, max_redirects=5, event_hooks=hooks
    )


def _new_item(found: FoundItem, source: Source, organization_id: uuid.UUID, *, baseline: bool) -> IntelItem:
    now = utcnow()
    return IntelItem(
        organization_id=organization_id,
        competitor_id=source.competitor_id,
        source_id=source.id,
        origin="source",
        url=found.url,
        url_key=normalize_url(found.url),
        title=found.title[:500],
        snippet=found.snippet,
        content=found.content,
        published_at=found.published_at,
        date_source=found.date_source,
        first_seen_at=now,
        event_at=found.published_at or now,
        is_baseline=baseline,
        flags=[],
    )


async def _existing_keys(db: AsyncSession, organization_id: uuid.UUID, keys: list[str]) -> set[str]:
    if not keys:
        return set()
    stmt = select(IntelItem.url_key).where(IntelItem.organization_id == organization_id, IntelItem.url_key.in_(keys))
    return set((await db.scalars(stmt)).all())


async def store_found(db: AsyncSession, source: Source, organization_id: uuid.UUID, found: list[FoundItem], cap: int) -> tuple[int, int]:
    """Insert unseen items (newest first, at most `cap`). Returns (new, baseline). Items from a
    source's first read are its archive: kept, but only counted in a period when their date is real."""
    found = sorted((f for f in found if is_web_url(f.url)), key=lambda f: (f.published_at is not None, f.published_at), reverse=True)[:cap]
    keys = {normalize_url(f.url): f for f in found}
    existing = await _existing_keys(db, organization_id, list(keys))
    first_scan = not source.seeded
    new = 0
    for key, f in keys.items():
        if key in existing:
            continue
        db.add(_new_item(f, source, organization_id, baseline=first_scan))
        new += 1
    return new, (new if first_scan else 0)


async def active_sources(db: AsyncSession, organization_id: uuid.UUID, competitor_ids: list[uuid.UUID] | None) -> list[Source]:
    stmt = (
        select(Source)
        .join(Competitor)
        .where(Competitor.organization_id == organization_id, Source.is_active.is_(True), Competitor.is_active.is_(True))
    )
    if competitor_ids:
        stmt = stmt.where(Source.competitor_id.in_(competitor_ids))
    return list((await db.scalars(stmt)).all())


async def fetch_sources(db: AsyncSession, run: AnalysisRun, client: httpx.AsyncClient) -> None:
    settings = get_settings()
    ids = [uuid.UUID(e["source_id"]) for e in run.log]
    sources = {s.id: s for s in (await db.scalars(select(Source).options(selectinload(Source.competitor)).where(Source.id.in_(ids)))).all()}
    sem = asyncio.Semaphore(settings.fetch_concurrency)

    async def read(source: Source):
        async with sem:
            try:
                return source, await read_source(client, source.kind, source.url, source.include_pattern), None
            except SourceError as exc:
                return source, None, str(exc)
            except Exception as exc:
                logger.exception("Reading %s failed", source.url)
                return source, None, f"{type(exc).__name__}: {exc}"

    log = {e["source_id"]: e for e in run.log}
    for done in asyncio.as_completed([read(s) for s in sources.values()]):
        source, result, error = await done
        entry: dict[str, Any] = {"source_id": str(source.id), "competitor": source.competitor.name, "label": source.label}
        source.last_checked_at = utcnow()
        if result is None or not result.items:
            error = error or "The source was read but listed no items (check the URL or the pattern)"
            source.last_status, source.last_error = "error", error
            entry.update(status="error", error=error, found=0, new=0)
            run.sources_failed += 1
        else:
            new, baseline = await store_found(db, source, run.organization_id, result.items, settings.max_items_per_source)
            source.last_status, source.last_error = "ok", None
            source.resolved, source.last_item_count, source.seeded = result.resolved[:1100], len(result.items), True
            entry.update(status="ok", found=len(result.items), new=new, baseline=baseline, resolved=result.resolved)
            run.items_found += len(result.items)
            run.items_new += new
            run.items_baseline += baseline
        run.sources_done += 1
        log[str(source.id)] = entry
        run.log = list(log.values())
        await db.commit()


async def _store_findings(db: AsyncSession, run: AnalysisRun, competitor_id: uuid.UUID | None, findings: list[SweepFinding], origin: str) -> None:
    keys = {normalize_url(f.url): f for f in findings}
    existing = await _existing_keys(db, run.organization_id, list(keys))
    for key, f in keys.items():
        if key in existing:
            continue
        published = parse_date(f.published) if f.published else None
        now = utcnow()
        db.add(
            IntelItem(
                organization_id=run.organization_id,
                competitor_id=competitor_id,
                origin=origin,
                url=f.url,
                url_key=key,
                title=f.title[:500],
                snippet=f.snippet or None,
                published_at=published,
                date_source="page" if published else "none",
                first_seen_at=now,
                event_at=published or now,
                flags=[],
            )
        )
        run.sweep_new += 1
    await db.commit()


async def search_web(
    db: AsyncSession,
    run: AnalysisRun,
    analyst: AnalystClient,
    org: OrgContext,
    competitors: list[Competitor],
    start: datetime,
    end: datetime,
) -> None:
    """Ask the analyst to search the web for each competitor, then for the market as a whole.
    Only results with a real URL are kept, and an answer given without searching is ignored."""
    s, e = start.date().isoformat(), end.date().isoformat()
    jobs: list[tuple[Competitor | None, str]] = [(c, c.name) for c in competitors]
    if org.market:
        jobs.append((None, "the market"))
    for comp, name in jobs:
        try:
            if comp is None:
                findings, searched = await sweep_market(analyst, org, s, e)
            else:
                findings, searched = await sweep_competitor(analyst, comp.name, comp.website, s, e, comp.watch_notes)
        except AnalystAccountError as exc:
            run.notes = [*run.notes, f"Web search stopped: the AI account refused ({str(exc)[:200]})"]
            await db.commit()
            return
        except AnalystError as exc:
            run.notes = [*run.notes, f"Web search for {name} failed: {str(exc)[:200]}"]
            await db.commit()
            continue
        if not searched:
            run.notes = [*run.notes, f"Web search for {name}: the model answered without searching, so its answer was ignored"]
            await db.commit()
            continue
        await _store_findings(db, run, comp.id if comp else None, findings, "market" if comp is None else "ai_sweep")
