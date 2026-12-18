"""The run worker: takes pending analysis runs from the database and executes them.

The analysis_runs table is the queue, so no broker is needed:
  * claim   - one conditional UPDATE (status pending -> running) per run, so two workers can never
              take the same run, on SQLite or Postgres.
  * lease   - while a run executes, its worker renews `lease_expires_at`; a run still `running` with
              an expired lease belonged to a worker that died, and is marked failed.
  * scale   - by default the API process runs one worker loop (RUN_WORKER_IN_API). To scale out, turn
              that off and start `python -m app.worker` processes; each takes one run at a time.

The run endpoint also starts the run it just queued straight away (`start_now`), so a run never
waits for the next poll; whichever of the two claims it first runs it.
"""

import asyncio
import contextlib
import logging
import os
import socket
import time
import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analyst import AnalystError
from app.core.config import get_settings
from app.core.time import utcnow
from app.models import AnalysisRun, JobStatus
from app.services.analysis import run_analysis
from app.services.app_settings import effective_analyst_settings
from app.services.schedule import queue_due

logger = logging.getLogger(__name__)

# How often the worker loop looks for scheduled briefs that are due.
SCHEDULE_CHECK_SECONDS = 60


def new_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


async def expire_stale(sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    """Fail runs whose worker stopped renewing its lease (crash, restart, closed laptop)."""
    async with sessionmaker() as db:
        result = await db.execute(
            update(AnalysisRun)
            .where(AnalysisRun.status == JobStatus.running, AnalysisRun.lease_expires_at < utcnow())
            .values(
                status=JobStatus.failed,
                phase="done",
                finished_at=utcnow(),
                error="The worker running this analysis stopped before it finished. Run it again.",
            )
        )
        await db.commit()
        return result.rowcount or 0


async def claim(sessionmaker: async_sessionmaker[AsyncSession], run_id: uuid.UUID, worker_id: str) -> bool:
    """Take one pending run. False if another worker got it first (or it is no longer pending)."""
    now = utcnow()
    async with sessionmaker() as db:
        result = await db.execute(
            update(AnalysisRun)
            .where(AnalysisRun.id == run_id, AnalysisRun.status == JobStatus.pending)
            .values(
                status=JobStatus.running,
                worker_id=worker_id,
                started_at=now,
                lease_expires_at=now + timedelta(seconds=get_settings().worker_lease_seconds),
            )
        )
        await db.commit()
        return result.rowcount == 1


async def claim_next(sessionmaker: async_sessionmaker[AsyncSession], worker_id: str) -> uuid.UUID | None:
    async with sessionmaker() as db:
        candidates = (
            await db.scalars(
                select(AnalysisRun.id)
                .where(AnalysisRun.status == JobStatus.pending)
                .order_by(AnalysisRun.created_at)
                .limit(5)
            )
        ).all()
    for run_id in candidates:
        if await claim(sessionmaker, run_id, worker_id):
            return run_id
    return None


async def _keep_lease(
    sessionmaker: async_sessionmaker[AsyncSession], run_id: uuid.UUID, worker_id: str, run: asyncio.Task[None]
) -> None:
    """Renew the lease while the run executes; stop it once it is no longer ours (cancelled by
    a user, or failed by expire_stale after missed renewals)."""
    seconds = get_settings().worker_lease_seconds
    while True:
        await asyncio.sleep(seconds / 3)
        try:
            async with sessionmaker() as db:
                renewed = await db.execute(
                    update(AnalysisRun)
                    .where(
                        AnalysisRun.id == run_id,
                        AnalysisRun.worker_id == worker_id,
                        AnalysisRun.status == JobStatus.running,
                    )
                    .values(lease_expires_at=utcnow() + timedelta(seconds=seconds))
                )
                await db.commit()
            if not renewed.rowcount:
                logger.info("Run %s is no longer this worker's; stopping it", run_id)
                run.cancel()
                return
        except Exception:  # noqa: BLE001 - a missed renewal is retried; the lease has slack
            logger.warning("Could not renew the lease of run %s", run_id, exc_info=True)


async def _fail(sessionmaker: async_sessionmaker[AsyncSession], run_id: uuid.UUID, error: str) -> None:
    async with sessionmaker() as db:
        await db.execute(
            update(AnalysisRun)
            .where(AnalysisRun.id == run_id, AnalysisRun.status == JobStatus.running)
            .values(status=JobStatus.failed, phase="done", error=error, finished_at=utcnow())
        )
        await db.commit()


async def cancel(db: AsyncSession, run_id: uuid.UUID) -> bool:
    """Stop a queued or running analysis. A running one stops at its next write or lease renewal;
    items it already analysed are kept. False when the run had already finished."""
    result = await db.execute(
        update(AnalysisRun)
        .where(AnalysisRun.id == run_id, AnalysisRun.status.in_(JobStatus.ACTIVE))
        .values(status=JobStatus.cancelled, phase="done", finished_at=utcnow(), error=None)
    )
    return bool(result.rowcount)


async def execute(sessionmaker: async_sessionmaker[AsyncSession], run_id: uuid.UUID, worker_id: str) -> None:
    """Run a claimed analysis while keeping its lease alive. The analyst is the one saved on the
    AI connection page (else .env)."""
    async with sessionmaker() as db:
        if await db.get(AnalysisRun, run_id) is None:  # deleted with its organization before it ran
            return
        try:
            settings = await effective_analyst_settings(db)
        except AnalystError as exc:
            await db.rollback()
            await _fail(sessionmaker, run_id, str(exc))
            return
    run = asyncio.create_task(run_analysis(run_id, sessionmaker, settings, worker_id))
    heartbeat = asyncio.create_task(_keep_lease(sessionmaker, run_id, worker_id, run))
    try:
        logger.info("Run %s started", run_id, extra={"run_id": str(run_id)})
        with contextlib.suppress(asyncio.CancelledError):
            await run
        logger.info("Run %s finished", run_id, extra={"run_id": str(run_id)})
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat


async def start_now(sessionmaker: async_sessionmaker[AsyncSession], run_id: uuid.UUID) -> None:
    """Run an analysis the API just queued, unless a worker has already claimed it."""
    worker_id = f"api:{new_worker_id()}"
    if await claim(sessionmaker, run_id, worker_id):
        await execute(sessionmaker, run_id, worker_id)


async def process_pending(sessionmaker: async_sessionmaker[AsyncSession], worker_id: str = "inline") -> int:
    """Run every pending run now, one after another. Used by tests and one-off scripts."""
    done = 0
    while (run_id := await claim_next(sessionmaker, worker_id)) is not None:
        await execute(sessionmaker, run_id, worker_id)
        done += 1
    return done


async def worker_loop(sessionmaker: async_sessionmaker[AsyncSession], stop: asyncio.Event | None = None) -> None:
    worker_id = new_worker_id()
    stop = stop or asyncio.Event()
    poll = get_settings().worker_poll_seconds
    logger.info("Run worker %s started", worker_id)
    next_schedule_check = 0.0
    while not stop.is_set():
        try:
            if expired := await expire_stale(sessionmaker):
                logger.warning("Marked %d orphaned run(s) failed", expired)
            if time.monotonic() >= next_schedule_check:
                next_schedule_check = time.monotonic() + SCHEDULE_CHECK_SECONDS
                if queued := await queue_due(sessionmaker):
                    logger.info("Queued %d scheduled brief(s)", queued)
            run_id = await claim_next(sessionmaker, worker_id)
            if run_id is not None:
                await execute(sessionmaker, run_id, worker_id)
                continue
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Run worker error")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=poll)
    logger.info("Run worker %s stopped", worker_id)
