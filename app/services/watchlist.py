"""Importing a watch list (organization profile, competitors, sources), and the demo starter on a fresh install."""

import json
import logging
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.models import Competitor, Organization, Source
from app.schemas.competitor import ImportPayload, ImportPlanRow, ImportResult
from app.scraper import normalize_url

logger = logging.getLogger(__name__)

STARTER_PATH = Path(__file__).resolve().parents[2] / "examples" / "starter.json"


def load_starter() -> dict | None:
    return json.loads(STARTER_PATH.read_text(encoding="utf-8")) if STARTER_PATH.exists() else None


async def apply_import(db: AsyncSession, org: Organization, payload: ImportPayload) -> ImportResult:
    """Add or update competitors (matched by name, case-insensitive) and add their sources
    (skipped when the same URL is already there). Optionally replace the profile. All or nothing."""
    stmt = select(Competitor).options(selectinload(Competitor.sources)).where(Competitor.organization_id == org.id)
    existing = {c.name.lower(): c for c in (await db.scalars(stmt)).all()}
    created = updated = s_created = s_skipped = 0
    plan: list[ImportPlanRow] = []
    for entry in payload.competitors:
        c = existing.get(entry.name.strip().lower())
        row = ImportPlanRow(name=entry.name.strip(), action="create" if c is None else "update")
        plan.append(row)
        if c is None:
            c = Competitor(organization_id=org.id, name=entry.name.strip(), segment=entry.segment or "Other", priority=entry.priority or 2, sources=[])
            db.add(c)
            existing[c.name.lower()] = c
            created += 1
        else:
            updated += 1
        for field in ("segment", "website", "description", "watch_notes", "priority"):
            if (value := getattr(entry, field)) is not None:
                setattr(c, field, value)
        known = {normalize_url(s.url) for s in c.sources}
        for s in entry.sources:
            if normalize_url(s.url) in known:
                s_skipped += 1
                row.sources_skipped += 1
                continue
            c.sources.append(Source(label=s.label or entry.name, url=s.url, kind=s.kind, include_pattern=s.include_pattern))
            known.add(normalize_url(s.url))
            row.sources_new.append(s.url)
            s_created += 1
    if payload.organization is not None:
        # The workspace keeps its own name; everything else comes from the file.
        for field, value in payload.organization.model_dump(exclude={"name"}, exclude_none=True).items():
            setattr(org, field, value)
    if payload.dry_run:
        await db.rollback()
    else:
        await db.commit()
    return ImportResult(
        dry_run=payload.dry_run,
        competitors_created=created,
        competitors_updated=updated,
        sources_created=s_created,
        sources_skipped=s_skipped,
        profile_updated=payload.organization is not None,
        plan=plan,
    )


async def seed_if_empty(sessionmaker: async_sessionmaker[AsyncSession]) -> bool:
    """A fresh install starts with the demo organization (examples/starter.json), so nobody has to type in
    competitors or sources before WatchBot is useful. Only while there is no organization at all."""
    async with sessionmaker() as db:
        if await db.scalar(select(func.count()).select_from(Organization)):
            return False
        starter = load_starter()
        if starter is None:
            return False
        payload = ImportPayload.model_validate(starter)
        if payload.organization is None:
            return False
        org = Organization(**payload.organization.model_dump(exclude_none=True))
        db.add(org)
        await db.flush()
        result = await apply_import(db, org, payload)
        logger.info("Seeded the demo organization: %d competitors, %d sources", result.competitors_created, result.sources_created)
        return True


# ---------------------------------------------------------------- filling the watch list with an AI assistant

_EXAMPLE = {
    "competitors": [
        {
            "name": "Acme Analytics",
            "segment": "Enterprise software & SaaS",
            "website": "https://www.acme-analytics.com",
            "description": "Acme MMM Cloud: self-serve marketing mix modelling with an AI assistant.",
            "watch_notes": "Speed claims, Snowflake integrations, analyst recognition.",
            "priority": 1,
            "sources": [
                {"label": "Blog feed", "url": "https://www.acme-analytics.com/blog/feed/", "kind": "rss", "include_pattern": None},
                {"label": "Newsroom (sitemap)", "url": "https://www.acme-analytics.com/sitemap.xml", "kind": "sitemap", "include_pattern": "/news/|/blog/"},
            ],
        }
    ]
}

_PARTS = {
    "competitors": (
        "List the competitors worth watching (keep the ones already listed below and add any that are missing), "
        "with the places they publish news."
    ),
    "profile": "Write our company profile (the \"organization\" object) as precisely as you can from what you know about us.",
    "all": "Write our company profile (the \"organization\" object) and list the competitors worth watching with the places they publish news.",
}


def import_schema() -> dict:
    """The JSON schema an AI assistant should follow, generated from the import model so it can't drift."""
    schema = ImportPayload.model_json_schema()
    schema.get("properties", {}).pop("dry_run", None)
    return schema


def ai_prompt(org: Organization, competitor_names: list[str], part: str = "competitors") -> str:
    """A prompt to paste into Claude, ChatGPT or Gemini; its JSON answer is pasted back into WatchBot."""
    known = ", ".join(competitor_names) if competitor_names else "none yet"
    profile = json.dumps(
        {k: getattr(org, k) for k in ("company", "website", "market", "offering", "strengths", "segments", "themes")}, ensure_ascii=False, indent=2
    )
    return f"""You are helping set up WatchBot, a competitive intelligence tool, for {org.company}.

What we know about us:
{profile}

Competitors already listed: {known}

Task: {_PARTS.get(part, _PARTS["competitors"])}

Rules for sources (where WatchBot reads each competitor's news):
- Prefer an RSS or Atom feed (kind "rss"): blog feeds such as /feed/ or /rss.xml, and GitHub releases (https://github.com/<org>/<repo>/releases.atom).
- Otherwise the site's sitemap (kind "sitemap") with include_pattern keeping only news URLs, e.g. "/blog/|/news/".
- Otherwise the blog or newsroom listing page (kind "html").
- Only give URLs you are confident exist. Do not invent paths. One to three sources per competitor.
- priority: 1 = core rival, 2 = regular competitor, 3 = occasional overlap.
- watch_notes: what to look out for at this competitor, in one line.

Answer with ONLY one JSON object that follows this JSON Schema. No prose, no code fences.

JSON Schema:
{json.dumps(import_schema(), ensure_ascii=False)}

Example of the expected shape:
{json.dumps(_EXAMPLE, ensure_ascii=False, indent=2)}
"""
