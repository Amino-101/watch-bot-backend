"""Getting items analysed: read the article page when the source gave too little, then write their
cards in batches. Used by analysis runs and by "Add intel"."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.analyst import ANALYST_PROMPT_VERSION, AnalystAccountError, AnalystClient, AnalystError, ItemAnalysis, OrgContext, analyze_items, level
from app.core.config import get_settings
from app.models import IntelItem
from app.scraper import fetch_article, strip_site_suffix, title_from_slug
from app.services.periods import as_utc, utcnow

logger = logging.getLogger(__name__)

# Below this much text the analyst would be guessing: read the page itself first.
_THIN_CONTENT = 400


@dataclass
class AnalysisOutcome:
    analyzed: int = 0
    failed: int = 0
    # Set when the analyst's account refused: the caller should stop and say why.
    blocked: str | None = None
    notes: list[str] = field(default_factory=list)


def needs_analysis(item: IntelItem) -> bool:
    return item.analysis_version != ANALYST_PROMPT_VERSION


async def enrich(client: httpx.AsyncClient, items: list[IntelItem]) -> None:
    """Fill in body text, a real title and a real publish date from the article page."""
    sem = asyncio.Semaphore(get_settings().fetch_concurrency)

    async def one(item: IntelItem) -> None:
        if not item.url or len(item.content or item.snippet or "") >= _THIN_CONTENT:
            return
        async with sem:
            info = await fetch_article(client, item.url)
        if info is None:
            return
        if info.text:
            item.content = info.text
        if info.description and not item.snippet:
            item.snippet = info.description
        if info.title and (item.title == title_from_slug(item.url) or len(item.title) < 12):
            item.title = strip_site_suffix(info.title)[:500]
        # A sitemap lastmod is often an edit date; the page's own publish date is better.
        if info.published_at and item.date_source in ("none", "sitemap"):
            item.published_at = info.published_at
            item.date_source = "page"
            item.event_at = info.published_at

    await asyncio.gather(*(one(i) for i in items))


def item_payload(item: IntelItem, ref: str, competitor: str, watch_notes: str | None) -> dict:
    return {
        "ref": ref,
        "competitor": competitor,
        "watch_notes": watch_notes,
        "url": item.url,
        "date": as_utc(item.published_at).date().isoformat() if item.published_at else None,
        "title": item.title,
        "snippet": item.snippet,
        "content": (item.content or "")[:4000],
    }


def apply_analysis(item: IntelItem, a: ItemAnalysis) -> None:
    item.analysis = a.model_dump()
    item.analysis_version = ANALYST_PROMPT_VERSION
    item.analyzed_at = utcnow()
    item.analysis_error = None
    item.kind = a.category
    item.flags = a.themes
    # Not competitor activity (careers page, legal page...): kept, but never shown as news.
    item.threat = a.threat if a.relevant else 1
    item.signal = level(item.threat)


async def analyze(
    db: AsyncSession,
    analyst: AnalystClient,
    org: OrgContext,
    items: list[IntelItem],
    competitors: dict,
    on_progress: Callable[[AnalysisOutcome], Awaitable[None]] | None = None,
) -> AnalysisOutcome:
    """Write cards in batches; commits after each batch so progress is visible and kept.

    `competitors` maps competitor_id to (name, watch_notes); market items (no competitor) show as
    "Market". Never raises for a bad batch: the items get `analysis_error` and the next run retries.
    """
    settings = get_settings()
    outcome = AnalysisOutcome()
    size = max(1, settings.analyst_batch_size)
    batches = [items[i : i + size] for i in range(0, len(items), size)]
    sem = asyncio.Semaphore(max(1, settings.analyst_concurrency))
    lock = asyncio.Lock()

    async def run(batch: list[IntelItem]) -> None:
        refs = {f"i{n}": item for n, item in enumerate(batch, 1)}
        payload = [item_payload(it, ref, *competitors.get(it.competitor_id, ("Market", None))) for ref, it in refs.items()]
        async with sem:
            if outcome.blocked:
                return
            try:
                results = await analyze_items(analyst, org, payload)
                error = None
            except AnalystAccountError as exc:
                outcome.blocked = outcome.blocked or str(exc)[:300]
                return
            except AnalystError as exc:
                results, error = {}, str(exc)[:500]
                logger.warning("Analysis batch failed: %s", exc)
        async with lock:
            for ref, item in refs.items():
                if ref in results:
                    apply_analysis(item, results[ref])
                    outcome.analyzed += 1
                else:
                    item.analysis_error = error or "The analyst skipped this item"
                    outcome.failed += 1
            await db.commit()
            if on_progress:
                await on_progress(outcome)

    await asyncio.gather(*(run(b) for b in batches))
    return outcome
