"""Automatic briefs: each organization can ask for last week's brief every Monday, or last month's on the 1st.

The worker loop calls `queue_due` about once a minute. Only the latest finished period is queued (no
catching up on missed weeks: that would spend AI budget on briefs nobody asked for), and its key
("weekly:2026-W47") is unique per organization, so several workers ticking at once queue it once.
Nothing is queued while no AI is connected; the settings page says why.
"""

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analyst import AnalystError, ensure_analyst_configured
from app.auth import activity
from app.core.config import Settings
from app.core.time import utcnow
from app.models import AnalysisRun, Organization
from app.providers import PROVIDERS
from app.services.analysis import RunPlanError, RunRequest, plan_run
from app.services.app_settings import effective_analyst_settings
from app.services.periods import PRESET_CADENCE, last_closed

logger = logging.getLogger(__name__)

SCHEDULE_PRESET = {"weekly": "week", "monthly": "month"}


def can_search(settings: Settings) -> bool:
    """Web search is used whenever the connected provider offers it (a key without search quota
    just skips it, with a note on the run)."""
    provider = PROVIDERS.get(settings.analyst_provider)
    return bool(provider and provider.supports_web_search)


def schedule_key(schedule: str, now: datetime | None = None) -> tuple[str, str] | None:
    """(period key, schedule key) of the brief a schedule should have produced by now."""
    preset = SCHEDULE_PRESET.get(schedule)
    if preset is None:
        return None
    period = last_closed(PRESET_CADENCE[preset], now)
    return period.key, f"{schedule}:{period.key}"


async def queue_due(sessionmaker: async_sessionmaker[AsyncSession], now: datetime | None = None) -> int:
    now = now or utcnow()
    async with sessionmaker() as db:
        try:
            settings = await effective_analyst_settings(db)
            ensure_analyst_configured(settings)
        except AnalystError:
            return 0
        orgs = (await db.scalars(select(Organization).where(Organization.schedule != "off"))).all()
        queued = 0
        for org in orgs:
            due = schedule_key(org.schedule, now)
            if due is None:
                continue
            period_key, key = due
            if await db.scalar(select(AnalysisRun.id).where(AnalysisRun.organization_id == org.id, AnalysisRun.schedule_key == key)):
                continue
            req = RunRequest(
                preset=SCHEDULE_PRESET[org.schedule], period_key=period_key, web_search=can_search(settings), trigger="schedule", schedule_key=key
            )
            try:
                run = await plan_run(db, org, req)
            except RunPlanError as exc:  # a run is already going, or no competitors yet: try again next tick
                logger.info("Scheduled brief for %s not queued: %s", org.name, exc)
                await db.rollback()
                continue
            activity.record(
                db, "run.scheduled", f"Scheduled {org.schedule} brief for {org.name}: {run.period_label}", target_type="run", target_id=run.id,
                details={"schedule_key": key},
            )
            await db.commit()
            queued += 1
        return queued
