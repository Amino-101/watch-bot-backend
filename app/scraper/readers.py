"""Reading a source into a list of items. Four ways, tried in this order by `auto`:

  rss      an RSS/Atom feed (also GitHub releases.atom, PyPI release feeds)
  sitemap  a sitemap.xml or sitemap index; `include_pattern` keeps only matching URLs
  html     a listing page (blog index); keeps links under the page's own path, or matching the pattern
  auto     works it out: feed → advertised feed → listing page → the site's sitemap → the site's feed

Every reader returns what the page itself says; nothing is invented. Dates are only set when
the source states one, and `date_source` records where it came from.
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import defusedxml.ElementTree as SafeET
import feedparser
import httpx
from bs4 import BeautifulSoup

from app.scraper.urls import matches, same_site, title_from_slug

SOURCE_KINDS = ("auto", "rss", "sitemap", "html")
# Pages under a listing that are navigation, not content.
_NAV_PATH = re.compile(r"/(page|category|categories|tag|tags|author|authors|topic|topics|feed|search|wp-json|wp-content)(/|$)", re.I)
_MIN_LISTING_ITEMS = 3
_MAX_CHILD_SITEMAPS = 8
_ROOT_FEEDS = ("/feed/", "/rss.xml", "/feed.xml", "/index.xml")


class SourceError(RuntimeError):
    pass


@dataclass
class FoundItem:
    url: str
    title: str
    snippet: str | None = None
    content: str | None = None
    published_at: datetime | None = None
    # feed | page | sitemap | none
    date_source: str = "none"


@dataclass
class SourceResult:
    kind: str
    url: str
    items: list[FoundItem] = field(default_factory=list)

    @property
    def resolved(self) -> str:
        return f"{self.kind} {self.url}"


def clean_text(html_or_text: str | None, limit: int) -> str | None:
    if not html_or_text:
        return None
    text = BeautifulSoup(html_or_text, "html.parser").get_text(" ") if "<" in html_or_text else html_or_text
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] or None


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            m = re.match(r"(\d{4}-\d{2}-\d{2})", value)
            if not m:
                return None
            dt = datetime.fromisoformat(m.group(1))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _sniff(resp: httpx.Response) -> str:
    """feed | sitemap | html, from the body rather than the (often wrong) content type."""
    head = resp.text[:600].lstrip().lower()
    if "<rss" in head or "<feed" in head or "<rdf:rdf" in head:
        return "feed"
    if "<urlset" in head or "<sitemapindex" in head:
        return "sitemap"
    if head.startswith("<?xml") and "html" not in head:
        return "sitemap" if "sitemaps.org" in resp.text[:2000] else "feed"
    return "html"


# ---------------------------------------------------------------- rss


def parse_feed(body: bytes, base_url: str) -> list[FoundItem]:
    feed = feedparser.parse(body)
    items: list[FoundItem] = []
    for e in feed.entries:
        link = e.get("link") or ""
        if not link:
            continue
        stamp = e.get("published_parsed") or e.get("updated_parsed")
        published = datetime(*stamp[:6]).replace(tzinfo=UTC) if stamp else None
        body_html = (e.get("content") or [{}])[0].get("value") if e.get("content") else None
        items.append(
            FoundItem(
                url=urljoin(base_url, link),
                title=clean_text(e.get("title"), 500) or title_from_slug(link),
                snippet=clean_text(e.get("summary"), 800),
                content=clean_text(body_html, 6000),
                published_at=published,
                date_source="feed" if published else "none",
            )
        )
    return items


# ---------------------------------------------------------------- sitemap


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_sitemap_xml(text: str) -> tuple[list[str], list[tuple[str, str | None]]]:
    """(child sitemap URLs, [(page URL, lastmod)])."""
    try:
        # defusedxml: sitemaps are untrusted, and entity expansion ("billion laughs") must not run.
        root = SafeET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except (ET.ParseError, SafeET.DefusedXmlException) as exc:
        raise SourceError(f"Not a readable sitemap: {exc}") from exc
    children: list[str] = []
    pages: list[tuple[str, str | None]] = []
    for node in root:
        kind = _local(node.tag)
        loc = next((c.text.strip() for c in node if _local(c.tag) == "loc" and c.text), None)
        lastmod = next((c.text.strip() for c in node if _local(c.tag) == "lastmod" and c.text), None)
        if not loc:
            continue
        if kind == "sitemap":
            children.append(loc)
        elif kind == "url":
            pages.append((loc, lastmod))
    return children, pages


async def read_sitemap(client: httpx.AsyncClient, url: str, include: str | None, body: str | None = None) -> list[FoundItem]:
    text = body if body is not None else (await _get(client, url)).text
    children, pages = _parse_sitemap_xml(text)
    if not children:
        return _sitemap_items([(u, m) for u, m in pages if matches(u, include)], url)
    # Index: follow the child sitemaps named like the pattern (e.g. "blog" → blog-sitemap.xml), or all.
    named = [c for c in children if include and matches(c, include)]
    for child in (named or children)[:_MAX_CHILD_SITEMAPS]:
        try:
            _, more = _parse_sitemap_xml((await _get(client, child)).text)
        except SourceError:
            continue
        # A child picked by its own name keeps all its pages; otherwise filter page by page.
        pages += [(u, m) for u, m in more if child in named or matches(u, include)]
    return _sitemap_items(pages, url)


def _sitemap_items(pages: list[tuple[str, str | None]], sitemap_url: str) -> list[FoundItem]:
    root = f"{urlsplit(sitemap_url).scheme}://{urlsplit(sitemap_url).netloc}"
    paths = {urlsplit(loc).path.rstrip("/") for loc, _ in pages}
    # Section pages (/blog when /blog/post exists) are indexes, not content.
    sections = {p.rsplit("/", 1)[0] for p in paths}
    items = []
    for loc, lastmod in pages:
        path = urlsplit(loc).path.rstrip("/")
        if not path or loc.rstrip("/") == root or _NAV_PATH.search(path) or path in sections:
            continue
        published = parse_date(lastmod)
        items.append(FoundItem(url=loc, title=title_from_slug(loc), published_at=published, date_source="sitemap" if published else "none"))
    return items


# ---------------------------------------------------------------- html listing


def _anchor_title(a) -> str:
    heading = a.find(["h1", "h2", "h3", "h4"])
    text = clean_text((heading or a).get_text(" "), 300) or ""
    if len(text) >= 12:
        return text
    # "Read more" links: use the heading of the card the link sits in, as long as the container
    # is still one card (links to a single page), not a whole section of the site.
    card = a
    href = a.get("href", "").rstrip("/")
    for _ in range(3):
        card = card.parent
        if card is None:
            break
        if len({x.get("href", "").rstrip("/") for x in card.find_all("a", href=True)} - {href}) > 1:
            break
        h = card.find(["h2", "h3", "h4"])
        if h and (t := clean_text(h.get_text(" "), 300)):
            return t
    return text


def _card_date(a) -> datetime | None:
    node = a
    for _ in range(4):
        if node is None:
            return None
        t = node.find("time") if hasattr(node, "find") else None
        if t and (dt := parse_date(t.get("datetime") or t.get_text())):
            return dt
        node = node.parent
    return None


def parse_listing(html: str, page_url: str, include: str | None) -> list[FoundItem]:
    soup = BeautifulSoup(html, "html.parser")
    listing_path = urlsplit(page_url).path.rstrip("/")
    best: dict[str, FoundItem] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        url = urljoin(page_url, href).split("#", 1)[0]
        if not same_site(url, page_url):
            continue
        path = urlsplit(url).path.rstrip("/")
        if not path or path == listing_path or _NAV_PATH.search(path) or re.search(r"\.(css|js|png|jpe?g|svg|webp|pdf|xml)$", path, re.I):
            continue
        if include:
            if not matches(url, include):
                continue
        elif not (listing_path and path.startswith(listing_path + "/")):
            continue
        key = url.rstrip("/")
        title = _anchor_title(a) or title_from_slug(url)
        current = best.get(key)
        if current is None or (len(title) > len(current.title) and len(title) <= 200):
            published = _card_date(a) or (current.published_at if current else None)
            best[key] = FoundItem(url=url, title=title, published_at=published, date_source="page" if published else "none")
    return list(best.values())


# ---------------------------------------------------------------- dispatch


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    try:
        resp = await client.get(url, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise SourceError(f"Could not reach {url}: {type(exc).__name__} {exc}".strip()) from exc
    if resp.status_code >= 400:
        raise SourceError(f"{url} answered HTTP {resp.status_code}")
    return resp


def _github_feed(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.hostname not in ("github.com", "www.github.com"):
        return None
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) < 2 or url.endswith(".atom"):
        return None
    return f"https://github.com/{segs[0]}/{segs[1]}/releases.atom"


def _advertised_feeds(html: str, page_url: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    feeds = []
    for link in soup.find_all("link", rel=True, href=True):
        rel = " ".join(link["rel"]) if isinstance(link["rel"], list) else link["rel"]
        if "alternate" in rel and re.search(r"(rss|atom)\+xml", link.get("type", "")) and "comment" not in link["href"]:
            feeds.append(urljoin(page_url, link["href"]))
    return feeds


async def read_source(client: httpx.AsyncClient, kind: str, url: str, include: str | None = None) -> SourceResult:
    """Read one source. Raises SourceError with a readable reason when nothing usable comes back."""
    include = (include or "").strip() or None
    if kind == "rss":
        resp = await _get(client, url)
        return SourceResult("rss", str(resp.url), [i for i in parse_feed(resp.content, str(resp.url)) if matches(i.url, include)])
    if kind == "sitemap":
        resp = await _get(client, url)
        return SourceResult("sitemap", str(resp.url), await read_sitemap(client, str(resp.url), include, resp.text))
    if kind == "html":
        resp = await _get(client, url)
        return SourceResult("html", str(resp.url), parse_listing(resp.text, str(resp.url), include))
    if kind != "auto":
        raise SourceError(f"Unknown source type '{kind}'; use one of {', '.join(SOURCE_KINDS)}")
    return await _auto(client, url, include)


async def _auto(client: httpx.AsyncClient, url: str, include: str | None) -> SourceResult:
    tried: list[str] = []
    if gh := _github_feed(url):
        return await read_source(client, "rss", gh, include)

    page: httpx.Response | None = None
    try:
        page = await _get(client, url)
    except SourceError as exc:
        tried.append(str(exc))

    if page is not None:
        final = str(page.url)
        sniffed = _sniff(page)
        if sniffed == "feed":
            return SourceResult("rss", final, [i for i in parse_feed(page.content, final) if matches(i.url, include)])
        if sniffed == "sitemap":
            return SourceResult("sitemap", final, await read_sitemap(client, final, include, page.text))

        for feed_url in _advertised_feeds(page.text, final):
            try:
                resp = await _get(client, feed_url)
                items = [i for i in parse_feed(resp.content, feed_url) if matches(i.url, include)]
            except SourceError as exc:
                tried.append(str(exc))
                continue
            if items:
                return SourceResult("rss", feed_url, items)
            tried.append(f"feed {feed_url} is empty")

        items = parse_listing(page.text, final, include)
        if len(items) >= _MIN_LISTING_ITEMS:
            return SourceResult("html", final, items)
        tried.append(f"the page lists {len(items)} matching link(s)")

    # Last resort: the site's sitemap, filtered to this section (or the pattern).
    parts = urlsplit(url)
    sitemap_url = f"{parts.scheme}://{parts.netloc}/sitemap.xml"
    section = include or (re.escape(parts.path.rstrip("/")) + "/" if parts.path.strip("/") else None)
    try:
        items = await read_sitemap(client, sitemap_url, section)
    except SourceError as exc:
        tried.append(str(exc))
        items = []
    if items:
        return SourceResult("sitemap", sitemap_url, items)
    if not tried or "sitemap" not in tried[-1]:
        tried.append(f"{sitemap_url} lists no pages{' matching ' + section if section else ''}")

    # Really last: the site-wide feed most CMSs publish (WordPress /feed/ and friends).
    for path in _ROOT_FEEDS:
        feed_url = f"{parts.scheme}://{parts.netloc}{path}"
        try:
            resp = await _get(client, feed_url)
        except SourceError:
            continue
        if _sniff(resp) == "feed" and (items := [i for i in parse_feed(resp.content, feed_url) if matches(i.url, include)]):
            return SourceResult("rss", feed_url, items)
    tried.append("no site feed at " + ", ".join(_ROOT_FEEDS))
    raise SourceError("Nothing readable found (" + "; ".join(tried) + ")")
