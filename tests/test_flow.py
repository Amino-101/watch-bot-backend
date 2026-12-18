import json
from datetime import timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import respx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models import AnalysisRun, Competitor, IntelItem, Organization, Source
from app.services.periods import period_for, utcnow
from app.services.worker import process_pending

STARTER = Path(__file__).resolve().parents[1] / "examples" / "starter.json"

PROFILE = {
    "name": "Example Co",
    "company": "Example Co",
    "market": "Marketing mix modelling (MMM) software",
    "offering": "An MMM platform on Snowflake.",
    "strengths": ["White-box"],
    "themes": ["Snowflake integrations", "Agentic AI"],
}


def _rss(*entries: tuple[str, str, int]) -> bytes:
    """entries: (title, slug, days ago)."""
    items = "".join(
        f"<item><title>{t}</title><link>https://acme.com/blog/{s}/</link>"
        f"<pubDate>{format_datetime(utcnow() - timedelta(days=d))}</pubDate><description>Short.</description></item>"
        for t, s, d in entries
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>b</title>{items}</channel></rss>'.encode()


async def _org(client) -> dict:
    resp = await client.post("/api/v1/orgs", json=PROFILE)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _competitor(client, org_id: str, name: str = "Acme") -> dict:
    resp = await client.post(
        f"/api/v1/orgs/{org_id}/competitors",
        json={"name": name, "priority": 1, "sources": [{"label": "Blog", "url": f"https://{name.lower()}.com/feed/", "kind": "rss"}]},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _run(client, org_id: str, **body) -> dict:
    resp = await client.post(f"/api/v1/orgs/{org_id}/runs", json=body)
    assert resp.status_code == 202, resp.text
    assert resp.json()["status"] == "pending"  # queued; a worker runs it
    assert await process_pending(client.maker) == 1
    return (await client.get(f"/api/v1/runs/{resp.json()['id']}")).json()


def _this_week_or_last(days_ago: int) -> str:
    return period_for("weekly", utcnow() - timedelta(days=days_ago)).key


@respx.mock
async def test_run_reads_sources_writes_cards_and_the_brief(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    await _competitor(client, org["id"], "Quiet")
    respx.get("https://quiet.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Ancient", "ancient", 400))))
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/feed/").mock(
        return_value=httpx.Response(
            200,
            content=_rss(("Acme launches Snowflake app", "snowflake-app", 1), ("Careers at Acme", "careers", 1), ("A tips post", "tips", 1), ("Old news", "old", 160)),
        )
    )

    run = await _run(client, org["id"], preset="custom", start=(utcnow() - timedelta(days=6)).date().isoformat(), end=utcnow().date().isoformat(), min_threat=1)
    assert run["status"] == "completed", run
    assert (run["sources_done"], run["items_new"], run["analyzed"]) == (2, 5, 3)  # the old post is outside the period

    brief = run["content"]
    cards = brief["cards"]
    assert [c["headline"] for c in cards] == ["Headline: Acme launches Snowflake app", "Headline: A tips post"]  # careers page dropped
    top = cards[0]
    assert (top["threat"], top["level"], top["category"], top["competitor"]) == (5, "critical", "product", "Acme")  # clamped
    assert top["themes"] == ["Snowflake integrations"]  # matched to the org's wording, made-up theme dropped
    assert [d["verdict"] for d in top["deltas"]] == ["gap", "win"]
    assert cards[1]["category"] == "strategy"  # unknown category falls back
    assert brief["counts"] == {"critical": 1, "high": 0, "watch": 0, "low": 1}  # computed, not written
    assert [f["value"] for f in brief["key_figures"]] == ["24h"]  # a figure without a real card is dropped
    assert [t["team"] for t in brief["recommendations"]] == ["product", "leadership"]  # empty teams dropped, product first
    assert brief["quiet"] == ["Quiet"]
    assert brief["competitors"][0] == {"competitor": "Acme", "cards": 2, "top_threat": 5, "gaps": 1, "wins": 1}

    # The default filter leaves out routine items (threat 1), and the category filter works.
    run2 = await _run(client, org["id"], preset="week", period_key=_this_week_or_last(1), categories=["product"], refresh_sources=False)
    assert [c["category"] for c in run2["content"]["cards"]] == ["product"]
    assert run2["analyzed"] == 0  # already analysed in the first run

    history = (await client.get(f"/api/v1/orgs/{org['id']}/runs")).json()
    assert [h["cards"] for h in history] == [1, 2]
    html = (await client.get(f"/api/v1/runs/{run['id']}/html")).text
    assert "Competitive Intelligence Brief" in html and "EXAMPLE CO WINS" in html and "Headline: Acme launches Snowflake app" in html
    md = (await client.get(f"/api/v1/runs/{run['id']}/markdown")).text
    assert "## Competitor news matrix" in md and "**GAP** Faster setup." in md


@respx.mock
async def test_same_news_is_merged_and_scraped_text_is_escaped(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/feed/").mock(
        return_value=httpx.Response(200, content=_rss(("Snowflake app", "a", 1), ("Snowflake app release notes", "b", 2)))
    )
    fake_analyst.merge = ["c1", "c2"]
    fake_analyst.claim = "<script>alert(1)</script>"
    run = await _run(client, org["id"], preset="custom", start=(utcnow() - timedelta(days=6)).date().isoformat(), end=utcnow().date().isoformat())
    cards = run["content"]["cards"]
    assert len(cards) == 1 and cards[0]["headline"] == "Merged headline"
    assert len(cards[0]["sources"]) == 2
    html = (await client.get(f"/api/v1/runs/{run['id']}/html")).text
    assert "<script>alert(1)" not in html and "&lt;script&gt;alert(1)" in html


@respx.mock
async def test_web_search_adds_competitor_and_market_news(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get(url__regex=r"https://(acme|press)\.com/.*").mock(return_value=httpx.Response(404))
    day = (utcnow() - timedelta(days=1)).date().isoformat()
    fake_analyst.search_answer = json.dumps([{"title": "Acme Snowflake partnership", "url": "https://press.com/acme", "published": day, "snippet": "x"}, {"title": "No URL", "url": "nope"}])
    run = await _run(client, org["id"], preset="custom", start=day, end=day, refresh_sources=False, web_search=True)
    assert run["status"] == "completed", run
    assert len(fake_analyst.searches) == 2 and "Marketing mix modelling" in fake_analyst.searches[1]
    # The same URL found for the competitor and the market is stored once.
    assert run["sweep_new"] == 1
    assert [c["competitor"] for c in run["content"]["cards"]] == ["Acme"]


@respx.mock
async def test_standing_items_carry_into_the_next_period(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Acme Snowflake launch", "launch", 20))))
    old = (utcnow() - timedelta(days=20)).date().isoformat()
    await _run(client, org["id"], preset="custom", start=old, end=old)
    today = utcnow().date().isoformat()
    run = await _run(client, org["id"], preset="custom", start=today, end=today, refresh_sources=False)
    assert [c["standing"] for c in run["content"]["cards"]] == [True]
    briefs = fake_analyst.calls.count("intel_brief")
    run = await _run(client, org["id"], preset="custom", start=today, end=today, refresh_sources=False, include_standing=False)
    assert run["content"]["cards"] == [] and fake_analyst.calls.count("intel_brief") == briefs  # nothing to write about


@respx.mock
async def test_failing_source_is_reported_not_hidden(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(503))
    run = await _run(client, org["id"], preset="month")
    assert run["status"] == "completed"
    assert "HTTP 503" in run["log"][0]["error"]
    comp = (await client.get(f"/api/v1/orgs/{org['id']}/competitors")).json()[0]
    assert comp["sources"][0]["last_status"] == "error"


async def test_runs_are_refused_when_they_cannot_work(client, monkeypatch):
    maker = client.maker
    org = await _org(client)
    resp = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "month"})
    assert resp.status_code == 422 and "competitors" in resp.json()["detail"]
    await _competitor(client, org["id"])
    resp = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "custom", "start": "2026-11-10", "end": "2026-11-01"})
    assert resp.status_code == 422
    resp = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "year", "period_key": "2099"})
    assert resp.status_code == 422

    # A second run while one is queued is refused, by the check and by the database index.
    assert (await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "month"})).status_code == 202
    assert (await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "month"})).status_code == 409
    async with maker() as db:
        start = utcnow()
        db.add(AnalysisRun(organization_id=__import__("uuid").UUID(org["id"]), preset="month", period_label="x", period_start=start, period_end=start, filters={}, refresh_sources=False, status="pending", phase="queued", log=[], notes=[], stats={}))
        try:
            await db.commit()
            raise AssertionError("the partial unique index should refuse a second active run")
        except IntegrityError:
            await db.rollback()

    from app.core.config import get_settings

    no_key = get_settings().model_copy(update={"analyst_api_key": ""})

    async def unconfigured(_db):
        return no_key

    monkeypatch.setattr("app.api.deps.effective_analyst_settings", unconfigured)
    resp = await client.post(f"/api/v1/orgs/{org['id']}/runs", json={"preset": "month"})
    assert resp.status_code == 400 and "AI connection" in resp.json()["detail"]


async def test_organizations_are_separate(client):
    a = await _org(client)
    b = (await client.post("/api/v1/orgs", json={**PROFILE, "name": "Other"})).json()
    await _competitor(client, a["id"])
    await _competitor(client, b["id"])  # the same name is fine in another organization
    assert len((await client.get(f"/api/v1/orgs/{a['id']}/competitors")).json()) == 1
    assert (await client.post("/api/v1/orgs", json=PROFILE)).status_code == 409
    orgs = {o["name"]: o for o in (await client.get("/api/v1/orgs")).json()}
    assert (orgs["Example Co"]["competitors_count"], orgs["Example Co"]["sources_count"]) == (1, 1)

    resp = await client.patch(f"/api/v1/orgs/{a['id']}", json={"themes": ["Pricing"], "company": None})
    assert resp.json()["themes"] == ["Pricing"] and resp.json()["company"] == "Example Co"
    assert (await client.delete(f"/api/v1/orgs/{a['id']}")).status_code == 204
    assert len((await client.get("/api/v1/orgs")).json()) == 1


async def test_fresh_install_starts_with_the_demo_organization(anon):
    maker = anon.maker
    from app.services.watchlist import seed_if_empty

    assert await seed_if_empty(maker) is True
    async with maker() as db:
        org = await db.scalar(select(Organization))
        assert org.company == "Northwind Tasks" and "Project management" in org.market
        assert await db.scalar(select(func.count()).select_from(Competitor)) == 4
        assert await db.scalar(select(func.count()).select_from(Source)) >= 4
        assert await db.scalar(select(func.count()).select_from(IntelItem)) == 0
    assert await seed_if_empty(maker) is False  # never twice


async def test_import_starter_is_idempotent(client):
    org = await _org(client)
    payload = json.loads(STARTER.read_text(encoding="utf-8"))
    url = f"/api/v1/orgs/{org['id']}/import"
    dry = (await client.post(url, json={**payload, "dry_run": True})).json()
    assert dry["competitors_created"] == len(payload["competitors"])
    assert (await client.get(f"/api/v1/orgs/{org['id']}/competitors")).json() == []

    first = (await client.post(url, json=payload)).json()
    assert first["sources_created"] == sum(len(c["sources"]) for c in payload["competitors"])
    again = (await client.post(url, json=payload)).json()
    assert (again["competitors_created"], again["sources_created"]) == (0, 0)

    profile = (await client.get(f"/api/v1/orgs/{org['id']}")).json()
    assert profile["name"] == "Example Co" and profile["company"] == "Northwind Tasks"  # the workspace keeps its name
    exported = (await client.get(f"/api/v1/orgs/{org['id']}/export")).json()
    assert "Northwind" in exported["organization"]["our_terms"]
    assert len(exported["competitors"]) == len(payload["competitors"])


@respx.mock
async def test_page_date_moves_an_item_out_of_the_period(client, fake_analyst):
    """A sitemap lastmod is often an edit date; the article's own date decides the period."""
    org = await _org(client)
    resp = await client.post(
        f"/api/v1/orgs/{org['id']}/competitors",
        json={"name": "Acme", "sources": [{"label": "Sitemap", "url": "https://acme.com/sitemap.xml", "kind": "sitemap", "include_pattern": "/blog/"}]},
    )
    assert resp.status_code == 201
    today = utcnow().date().isoformat()

    def sitemap(*slugs: str) -> httpx.Response:
        urls = "".join(f"<url><loc>https://acme.com/blog/{s}</loc><lastmod>{today}</lastmod></url>" for s in slugs)
        return httpx.Response(200, text=f'<?xml version="1.0"?><urlset>{urls}</urlset>')

    # The first read is the source's archive; the two posts appear on the second.
    respx.get("https://acme.com/sitemap.xml").mock(side_effect=[sitemap("archive"), sitemap("archive", "old-post", "new-post")])

    def page(date: str) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, text=f'<html><head><title>Snowflake post</title><meta property="article:published_time" content="{date}"></head><body><article><p>Body.</p></article></body></html>')

    respx.get("https://acme.com/blog/old-post").mock(return_value=page("2025-04-17T09:00:00Z"))
    respx.get("https://acme.com/blog/new-post").mock(return_value=page(f"{today}T09:00:00Z"))
    await _run(client, org["id"], preset="custom", start=today, end=today, include_standing=False)
    run = await _run(client, org["id"], preset="custom", start=today, end=today, include_standing=False)
    assert run["status"] == "completed", run
    assert [c["sources"][0]["url"] for c in run["content"]["cards"]] == ["https://acme.com/blog/new-post"]


@respx.mock
async def test_a_refused_ai_account_fails_the_run_clearly(client, fake_analyst):
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Seed", "seed", 300))))
    await _run(client, org["id"], preset="month")
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Acme Snowflake app", "a", 1))))
    fake_analyst.refuse_items = True
    day = utcnow().date().isoformat()
    run = await _run(client, org["id"], preset="custom", start=(utcnow() - timedelta(days=3)).date().isoformat(), end=day)
    assert run["status"] == "failed", run
    assert run["analyzed"] == 0 and "AI connection page" in run["error"]


@respx.mock
async def test_a_quota_running_out_mid_run_still_gives_a_brief(client, fake_analyst, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "analyst_batch_size", 1)
    monkeypatch.setattr(get_settings(), "analyst_concurrency", 1)
    org = await _org(client)
    await _competitor(client, org["id"])
    respx.get(url__regex=r"https://acme\.com/blog/.*").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=_rss(("Acme Snowflake app", "a", 1), ("Acme Snowflake API", "b", 2))))
    fake_analyst.refuse_after = 1
    run = await _run(client, org["id"], preset="custom", start=(utcnow() - timedelta(days=5)).date().isoformat(), end=utcnow().date().isoformat())
    assert run["status"] == "completed", run
    assert (run["analyzed"], len(run["content"]["cards"])) == (1, 1)
    assert any("stopped early" in n for n in run["notes"])
