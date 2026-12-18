import httpx
import pytest
import respx

from app.scraper import SourceError, normalize_url, parse_article, read_source
from app.scraper.readers import parse_listing

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Blog</title>
<item><title>New Snowflake app</title><link>https://acme.com/blog/snowflake-app/?utm_source=rss</link>
<pubDate>Tue, 10 Nov 2026 09:00:00 +0000</pubDate><description><![CDATA[<p>We launched <b>it</b>.</p>]]></description></item>
<item><title>Older post</title><link>https://acme.com/blog/older</link><pubDate>Mon, 01 Jun 2026 09:00:00 +0000</pubDate></item>
</channel></rss>"""

SITEMAP_INDEX = """<?xml version="1.0" encoding="UTF-8"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>https://acme.com/page-sitemap.xml</loc></sitemap>
<sitemap><loc>https://acme.com/blog-sitemap.xml</loc></sitemap></sitemapindex>"""
BLOG_SITEMAP = """<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://acme.com/blog/</loc><lastmod>2026-11-11</lastmod></url>
<url><loc>https://acme.com/blog/agentic-mmm-is-here/</loc><lastmod>2026-11-09T10:00:00+00:00</lastmod></url>
<url><loc>https://acme.com/blog/page/2/</loc></url></urlset>"""

LISTING = """<html><head><link rel="alternate" type="application/rss+xml" href="/comments/feed/"></head><body>
<nav><a href="/about">About</a><a href="/insights/page/2/">Next</a></nav>
<div class="card"><h3>Introducing Experiments</h3><time datetime="2026-10-26">26 Oct</time><a href="/insights/introducing-experiments">Read more</a></div>
<div class="card"><a href="/insights/growthos-on-demand"><h2>GrowthOS On-Demand is here</h2></a></div>
<div class="card"><a href="/insights/first-90-days">Implementing MMM: the first 90 days</a></div>
<a href="https://other.com/insights/x">External</a>
</body></html>"""


def test_normalize_url_strips_tracking_fragment_and_trailing_slash():
    assert normalize_url("http://www.Acme.com/blog/post/?utm_source=x&id=3#top") == "https://acme.com/blog/post?id=3"
    assert normalize_url("https://acme.com/blog/post") == normalize_url("https://acme.com/blog/post/")


@respx.mock
async def test_rss_source_reads_titles_dates_and_text():
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=RSS))
    async with httpx.AsyncClient() as c:
        result = await read_source(c, "rss", "https://acme.com/feed/")
    assert result.kind == "rss"
    first = result.items[0]
    assert first.title == "New Snowflake app"
    assert first.snippet == "We launched it ."
    assert first.published_at.isoformat().startswith("2026-11-10")
    assert first.date_source == "feed"


@respx.mock
async def test_sitemap_index_follows_child_named_like_the_pattern():
    respx.get("https://acme.com/sitemap.xml").mock(return_value=httpx.Response(200, text=SITEMAP_INDEX))
    respx.get("https://acme.com/blog-sitemap.xml").mock(return_value=httpx.Response(200, text=BLOG_SITEMAP))
    page = respx.get("https://acme.com/page-sitemap.xml").mock(return_value=httpx.Response(200, text="<urlset/>"))
    async with httpx.AsyncClient() as c:
        result = await read_source(c, "sitemap", "https://acme.com/sitemap.xml", "blog")
    assert [i.url for i in result.items] == ["https://acme.com/blog/agentic-mmm-is-here/"]
    assert result.items[0].title == "Agentic mmm is here"
    assert result.items[0].date_source == "sitemap"
    assert not page.called


def test_listing_keeps_section_links_with_card_titles_and_dates():
    items = {i.url: i for i in parse_listing(LISTING, "https://mutinex.co/insights/", None)}
    assert set(items) == {
        "https://mutinex.co/insights/introducing-experiments",
        "https://mutinex.co/insights/growthos-on-demand",
        "https://mutinex.co/insights/first-90-days",
    }
    exp = items["https://mutinex.co/insights/introducing-experiments"]
    assert exp.title == "Introducing Experiments"
    assert exp.published_at.date().isoformat() == "2026-10-26"
    assert items["https://mutinex.co/insights/growthos-on-demand"].title == "GrowthOS On-Demand is here"


@respx.mock
async def test_auto_ignores_comment_feeds_and_falls_back_to_listing():
    respx.get("https://mutinex.co/insights").mock(return_value=httpx.Response(200, text=LISTING))
    async with httpx.AsyncClient() as c:
        result = await read_source(c, "auto", "https://mutinex.co/insights")
    assert result.kind == "html"
    assert len(result.items) == 3


@respx.mock
async def test_auto_uses_sitemap_when_the_page_is_down():
    respx.get("https://acme.com/blog").mock(return_value=httpx.Response(504))
    respx.get("https://acme.com/sitemap.xml").mock(return_value=httpx.Response(200, text=BLOG_SITEMAP))
    async with httpx.AsyncClient() as c:
        result = await read_source(c, "auto", "https://acme.com/blog")
    assert result.kind == "sitemap"
    assert [i.url for i in result.items] == ["https://acme.com/blog/agentic-mmm-is-here/"]


@respx.mock
async def test_auto_reports_why_nothing_was_found():
    respx.get("https://dead.com/blog").mock(return_value=httpx.Response(404))
    respx.get("https://dead.com/sitemap.xml").mock(return_value=httpx.Response(404))
    respx.get(url__regex=r"https://dead\.com/(feed/|rss\.xml|feed\.xml|index\.xml)").mock(return_value=httpx.Response(404))
    async with httpx.AsyncClient() as c:
        with pytest.raises(SourceError, match="HTTP 404.*no site feed"):
            await read_source(c, "auto", "https://dead.com/blog")


@respx.mock
async def test_auto_falls_back_to_the_site_feed_when_the_section_is_gone():
    respx.get("https://acme.com/insights").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/sitemap.xml").mock(return_value=httpx.Response(404))
    respx.get("https://acme.com/feed/").mock(return_value=httpx.Response(200, content=RSS))
    async with httpx.AsyncClient() as c:
        result = await read_source(c, "auto", "https://acme.com/insights")
    assert (result.kind, result.url, len(result.items)) == ("rss", "https://acme.com/feed/", 2)


@respx.mock
async def test_github_repo_url_reads_releases_feed():
    feed = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Release v2.2.0</title>
    <link href="https://github.com/google/meridian/releases/tag/v2.2.0"/><updated>2026-11-05T21:55:43Z</updated></entry></feed>"""
    respx.get("https://github.com/google/meridian/releases.atom").mock(return_value=httpx.Response(200, content=feed))
    async with httpx.AsyncClient() as c:
        result = await read_source(c, "auto", "https://github.com/google/meridian")
    assert result.kind == "rss"
    assert result.items[0].title == "Release v2.2.0"


def test_article_reads_meta_date_and_body_without_navigation():
    html = """<html><head><meta property="og:title" content="GrowthOS On-Demand | Mutinex">
    <meta property="article:published_time" content="2026-05-19T00:00:00Z"><meta name="description" content="Decisions in 24 hours."></head>
    <body><nav><p>Menu</p></nav><article><p>Build a mix model in a few clicks.</p></article><footer><p>Footer</p></footer></body></html>"""
    info = parse_article(html)
    assert info.published_at.date().isoformat() == "2026-05-19"
    assert info.description == "Decisions in 24 hours."
    assert info.text == "Build a mix model in a few clicks."
