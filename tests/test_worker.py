"""The run queue: exclusive claims, leases, and orphaned runs."""

import uuid
from datetime import timedelta

from app.models import AnalysisRun, Organization
from app.services.periods import utcnow
from app.services.worker import claim_next, expire_stale


async def _org_with_runs(maker, statuses: list[str]) -> list[uuid.UUID]:
    """One organization per run (the partial index allows one active run per organization)."""
    ids = []
    async with maker() as db:
        for n, status in enumerate(statuses):
            org = Organization(name=f"Org {n}", company=f"Org {n}")
            db.add(org)
            await db.flush()
            now = utcnow()
            run = AnalysisRun(organization_id=org.id, preset="month", period_label="x", period_start=now, period_end=now, filters={}, refresh_sources=False, status=status, log=[], notes=[], stats={})
            db.add(run)
            await db.flush()
            ids.append(run.id)
        await db.commit()
    return ids


async def test_a_run_is_claimed_by_one_worker_only(anon):
    [run_id] = await _org_with_runs(anon.maker, ["pending"])
    assert await claim_next(anon.maker, "worker-a") == run_id
    assert await claim_next(anon.maker, "worker-b") is None
    async with anon.maker() as db:
        run = await db.get(AnalysisRun, run_id)
        assert (run.status, run.worker_id) == ("running", "worker-a") and run.lease_expires_at is not None


async def test_only_runs_with_an_expired_lease_are_failed(anon):
    stale, alive = await _org_with_runs(anon.maker, ["pending", "pending"])
    await claim_next(anon.maker, "dead-worker")
    await claim_next(anon.maker, "live-worker")
    async with anon.maker() as db:
        (await db.get(AnalysisRun, stale)).lease_expires_at = utcnow() - timedelta(seconds=1)
        await db.commit()
    assert await expire_stale(anon.maker) == 1
    async with anon.maker() as db:
        assert (await db.get(AnalysisRun, stale)).status == "failed"
        assert (await db.get(AnalysisRun, alive)).status == "running"


async def test_queued_runs_wait_for_a_worker(anon):
    """A restart doesn't lose queued runs: they stay pending until a worker claims them."""
    [run_id] = await _org_with_runs(anon.maker, ["pending"])
    assert await expire_stale(anon.maker) == 0
    async with anon.maker() as db:
        assert (await db.get(AnalysisRun, run_id)).status == "pending"
