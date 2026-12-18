"""Automatic briefs, "what changed since the last brief", and filling the watch list from an AI's JSON."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import respx
from sqlalchemy import func, select

from app.models import AnalysisRun
from app.services.periods import last_closed, utcnow
from app.services.schedule import queue_due
from app.services.worker import process_pending
from tests.test_flow import _competitor, _org, _rss, _run


async def _scheduled_runs(maker, org_id: str) -> list[AnalysisRun]:
    async with maker() as db:
        stmt = select(AnalysisRun).where(AnalysisRun.organization_id == uuid.UUID(org_id), AnalysisRun.trigger == "schedule")
        return list((await db.scalars(stmt)).all())


@respx.mock
async def test_a_weekly_schedule_queues_last_weeks_brief_once(client, fake_analyst):
    respx.get(url__regex=r"https://acme\.com/.*").mock(return_value=httpx.Response(200, content=_rss(("Acme Snowflake app", "a", 3))))
    org = await _org(client)
    await _competitor(client, org["id"])
    assert await queue_due(client.maker) == 0  # schedule off

    resp = await client.patch(f"/api/v1/orgs/{org['id']}", json={"schedule": "weekly"})
    assert resp.status_code == 200 and resp.json()["schedule"] == "weekly"
    assert await queue_due(client.maker) == 1
    assert await queue_due(client.maker) == 0  # never twice for the same week, even while it is queued
    [run] = await _scheduled_runs(client.maker, org["id"])
    assert run.preset == "week" and run.schedule_key == f"weekly:{last_closed('weekly').key}"
    assert run.web_search is True  # the fake analyst's provider (Google) can search

    await process_pending(client.maker)
    assert await queue_due(client.maker) == 0  # still once after it finished


async def test_schedules_wait_for_an_ai_and_for_a_free_slot(client, monkeypatch):
    org = await _org(client)
    await _competitor(client, org["id"])
    await client.patch(f"/api/v1/orgs/{org['id']}", json={"schedule": "monthly"})

    from app.core.config import get_settings

    no_key = get_settings().model_copy(update={"analyst_api_key": ""})

    async def unconfigured(_db):
        return no_key

    monkeypatch.setattr("app.services.schedule.effective_analyst_settings", unconfigured)
    assert await queue_due(client.maker) == 0  # paused: nothing to write it with
    monkeypatch.undo()

    # A manual run in progress: the scheduled one waits for the next tick instead of failing.
    assert (await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "month"})).status_code == 202
    assert await queue_due(client.maker) == 0
    await process_pending(client.maker)
    assert await queue_due(client.maker) == 1
    [run] = await _scheduled_runs(client.maker, org["id"])
    assert run.preset == "month" and run.filters["period_key"] == last_closed("monthly").key


def test_the_schedule_covers_the_latest_finished_period():
    from app.services.schedule import schedule_key

    monday = datetime(2026, 11, 23, 8, 0, tzinfo=UTC)
    assert schedule_key("weekly", monday) == ("2026-W47", "weekly:2026-W47")
    assert schedule_key("monthly", monday) == ("2026-10", "monthly:2026-10")
    assert schedule_key("off", monday) is None


@respx.mock
async def test_a_brief_says_what_changed_since_the_previous_one(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    feed = respx.get("https://acme.com/feed/")
    feed.mock(return_value=httpx.Response(200, content=_rss(("Acme Snowflake app", "a", 2), ("A tips post", "tips", 2))))
    start, end = (utcnow() - timedelta(days=6)).date().isoformat(), utcnow().date().isoformat()

    first = await _run(client, org["id"], preset="custom", start=start, end=end)
    assert first["content"]["changes"] is None  # nothing to compare with yet
    assert {c["threat"] for c in first["content"]["cards"]} == {5, 2}

    feed.mock(return_value=httpx.Response(200, content=_rss(("Acme Snowflake app", "a", 2), ("Acme Snowflake partnership", "p", 1))))
    second = await _run(client, org["id"], preset="custom", start=start, end=end)
    changes = second["content"]["changes"]
    assert changes["previous_id"] == first["id"] and (changes["new"], changes["escalated"]) == (1, 0)
    by_headline = {c["headline"]: c["change"] for c in second["content"]["cards"]}
    assert by_headline["Headline: Acme Snowflake partnership"] == "new"
    assert by_headline["Headline: Acme Snowflake app"] is None


@respx.mock
async def test_routine_items_stay_in_the_brief_but_not_in_the_ai_summary(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Acme Snowflake app", "a", 2), ("Tips", "t", 2))))
    fake_analyst.threat_by_title = {"Tips": 1}
    run = await _run(client, org["id"], preset="custom", start=(utcnow() - timedelta(days=6)).date().isoformat(), end=utcnow().date().isoformat())
    assert sorted(c["threat"] for c in run["content"]["cards"]) == [1, 5]
    assert "Headline: Tips" not in fake_analyst.brief_inputs[-1]


async def test_update_now_needs_only_a_period(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    resp = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "month"})
    assert resp.status_code == 202
    body = resp.json()
    assert body["web_search"] is True and body["trigger"] == "manual"
    assert body["filters"]["min_threat"] == 1 and body["filters"]["include_standing"] is True


async def test_an_ai_answer_pastes_straight_into_the_import(client):
    org = await _org(client)
    await _competitor(client, org["id"])
    schema = (await client.get("/api/v1/import/schema")).json()
    assert set(schema["properties"]) == {"organization", "competitors"}

    prompt = (await client.get(f"/api/v1/orgs/{org['id']}/import/prompt", params={"part": "competitors"})).json()["prompt"]
    assert "Acme" in prompt and "JSON Schema" in prompt and "releases.atom" in prompt

    answer = {
        "competitors": [
            {"name": "acme", "sources": [{"label": "Blog", "url": "https://acme.com/feed/", "kind": "rss"}, {"url": "https://acme.com/news/", "kind": "html"}]},
            {"name": "Globex", "priority": 1, "sources": [{"url": "https://globex.com/feed/", "kind": "rss"}]},
        ]
    }
    preview = (await client.post(f"/api/v1/orgs/{org['id']}/import", json={**answer, "dry_run": True})).json()
    assert [(r["name"], r["action"], r["sources_new"], r["sources_skipped"]) for r in preview["plan"]] == [
        ("acme", "update", ["https://acme.com/news/"], 1),
        ("Globex", "create", ["https://globex.com/feed/"], 0),
    ]
    assert len((await client.get(f"/api/v1/orgs/{org['id']}/competitors")).json()) == 1  # a preview saves nothing

    bad = await client.post(f"/api/v1/orgs/{org['id']}/import", json={"competitors": [{"name": "X", "sources": [{"url": "ftp://x"}]}], "dry_run": True})
    assert bad.status_code == 422 and bad.json()["detail"][0]["loc"][:3] == ["body", "competitors", 0]

    applied = await client.post(f"/api/v1/orgs/{org['id']}/import", json=answer)
    assert applied.json()["competitors_created"] == 1
    assert len((await client.get(f"/api/v1/orgs/{org['id']}/competitors")).json()) == 2


async def test_the_schedule_is_part_of_the_profile(client):
    org = await _org(client)
    assert org["schedule"] == "off"
    assert (await client.patch(f"/api/v1/orgs/{org['id']}", json={"schedule": "hourly"})).status_code == 422
    async with client.maker() as db:
        assert await db.scalar(select(func.count()).select_from(AnalysisRun)) == 0
    assert json.dumps(org)  # serialisable as sent to the UI


async def test_a_partial_profile_from_an_ai_only_changes_what_it_gives(client):
    org = await _org(client)
    resp = await client.post(f"/api/v1/orgs/{org['id']}/import", json={"organization": {"strengths": ["Fast", "White-box"]}})
    assert resp.status_code == 200, resp.text
    after = (await client.get(f"/api/v1/orgs/{org['id']}")).json()
    assert after["strengths"] == ["Fast", "White-box"]
    assert (after["company"], after["market"]) == (org["company"], org["market"])  # left alone
