"""Run lifecycle: start now, cancel (queued, running, finished) and run again."""

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx

from app.core.config import get_settings
from app.models import AnalysisRun
from app.services.periods import utcnow
from app.services.worker import claim, claim_next, execute, process_pending, start_now
from tests.conftest import FakeAnalyst
from tests.test_flow import _competitor, _org, _rss


class BlockingAnalyst(FakeAnalyst):
    """Holds every card request until released, so a test can act while a run is mid-way."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        if name == "item_analyses":
            self.entered.set()
            await self.release.wait()
        return await super().json(system, user, schema, name)


@pytest.fixture
def blocking_analyst(monkeypatch) -> BlockingAnalyst:
    fake = BlockingAnalyst()
    monkeypatch.setattr("app.services.analysis.build_analyst", lambda client, settings=None: fake)
    return fake


def _days(n: int) -> str:
    return (utcnow() - timedelta(days=n)).date().isoformat()


async def _queued(client, **body) -> tuple[dict, dict]:
    org = await _org(client)
    await _competitor(client, org["id"])
    resp = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "custom", "start": _days(5), "end": _days(0), **body})
    assert resp.status_code == 202, resp.text
    return org, resp.json()


def _feed() -> None:
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Seed", "seed", 300))))


@respx.mock
async def test_a_queued_run_can_be_cancelled_and_is_never_started(client, fake_analyst):
    _feed()
    _, run = await _queued(client)
    resp = await client.post(f"/api/v1/runs/{run['id']}/cancel")
    assert resp.status_code == 200 and resp.json()["status"] == "cancelled"
    assert await process_pending(client.maker) == 0
    assert fake_analyst.calls == []
    # Finished runs can't be cancelled again, and the organization is free for a new run.
    assert (await client.post(f"/api/v1/runs/{run['id']}/cancel")).status_code == 409
    activity = (await client.get("/api/v1/activity")).json()
    assert "run.cancelled" in {e["action"] for e in activity["items"]}


@respx.mock
async def test_cancelling_a_running_analysis_stops_it_and_writes_no_brief(client, blocking_analyst, monkeypatch):
    monkeypatch.setattr(get_settings(), "worker_lease_seconds", 0.3)  # renew (and notice) every 0.1 s
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Seed", "seed", 300))))
    first = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "month", "include_standing": False})
    blocking_analyst.release.set()
    await process_pending(client.maker)
    assert (await client.get(f"/api/v1/runs/{first.json()['id']}")).json()["status"] == "completed"

    # Second run: one new item, and the analyst is held mid-request.
    blocking_analyst.release.clear()
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Acme Snowflake app", "a", 1))))
    resp = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "custom", "start": _days(5), "end": _days(0)})
    run_id = resp.json()["id"]
    assert await claim_next(client.maker, "w1") is not None
    task = asyncio.create_task(execute(client.maker, __import__("uuid").UUID(run_id), "w1"))
    await asyncio.wait_for(blocking_analyst.entered.wait(), 5)

    cancelled = await client.post(f"/api/v1/runs/{run_id}/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    await asyncio.wait_for(task, 5)  # the lease renewal sees the run is no longer ours and stops it
    final = (await client.get(f"/api/v1/runs/{run_id}")).json()
    assert final["status"] == "cancelled" and final["content"] is None and final["phase"] == "done"


@respx.mock
async def test_finished_runs_cannot_be_cancelled(client, fake_analyst):
    _feed()
    _, run = await _queued(client)
    await process_pending(client.maker)
    assert (await client.post(f"/api/v1/runs/{run['id']}/cancel")).status_code == 409


@respx.mock
async def test_rerun_copies_the_period_filters_and_options(client, fake_analyst):
    _feed()
    org, run = await _queued(client, categories=["product"], min_threat=3, include_standing=False, refresh_sources=False)
    other = await _competitor(client, org["id"], "Beta")
    await process_pending(client.maker)
    again = await client.post(f"/api/v1/runs/{run['id']}/rerun")
    assert again.status_code == 202, again.text
    new = again.json()
    assert new["id"] != run["id"] and new["status"] == "pending"
    for key in ("preset", "period_start", "period_end", "period_label", "refresh_sources", "web_search"):
        assert new[key] == run[key], key
    assert {k: new["filters"][k] for k in ("categories", "min_threat", "include_standing")} == {"categories": ["product"], "min_threat": 3, "include_standing": False}
    # A run limited to one competitor keeps that limit, minus competitors deleted since.
    await process_pending(client.maker)
    limited = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "month", "competitor_ids": [other["id"]], "refresh_sources": False})
    await process_pending(client.maker)
    again = await client.post(f"/api/v1/runs/{limited.json()['id']}/rerun")
    assert again.json()["filters"]["competitor_ids"] == [other["id"]]
    await process_pending(client.maker)
    await client.delete(f"/api/v1/competitors/{other['id']}")
    gone = await client.post(f"/api/v1/runs/{limited.json()['id']}/rerun")
    assert gone.status_code == 422 and "deleted" in gone.json()["detail"]
    assert "run.rerun" in {e["action"] for e in (await client.get("/api/v1/activity")).json()["items"]}


@respx.mock
async def test_start_now_leaves_a_run_another_worker_already_claimed(client, fake_analyst):
    _feed()
    _, run = await _queued(client)
    run_id = __import__("uuid").UUID(run["id"])
    assert await claim(client.maker, run_id, "loop-worker")
    await start_now(client.maker, run_id)  # loses the race: does nothing
    async with client.maker() as db:
        row = await db.get(AnalysisRun, run_id)
        assert (row.status, row.worker_id) == ("running", "loop-worker")
    assert fake_analyst.calls == []
