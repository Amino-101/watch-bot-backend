"""Reading one article page: better title, description, publish date and body text for the analyst."""

import json
import re
from dataclasses import dataclass
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from app.scraper.readers import clean_text, parse_date

_BOILERPLATE = ["script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "form", "iframe"]


@dataclass
class ArticleInfo:
    title: str | None
    description: str | None
    published_at: datetime | None
    text: str | None


def _meta(soup: BeautifulSoup, *names: str) -> str | None:
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return None


def _jsonld_date(soup: BeautifulSoup) -> str | None:
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (TypeError, ValueError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if isinstance(node.get("datePublished"), str):
                    return node["datePublished"]
                stack += list(node.values())
            elif isinstance(node, list):
                stack += node
    return None


def parse_article(html: str, text_limit: int = 5000) -> ArticleInfo:
    soup = BeautifulSoup(html, "html.parser")
    title = _meta(soup, "og:title", "twitter:title") or (soup.title.get_text(" ").strip() if soup.title else None)
    description = _meta(soup, "og:description", "description", "twitter:description")
    date = parse_date(_meta(soup, "article:published_time", "datePublished", "date", "publish-date") or _jsonld_date(soup))
    if date is None and (t := soup.find("time")):
        date = parse_date(t.get("datetime") or t.get_text())

    for tag in soup(_BOILERPLATE):
        tag.decompose()
    body = soup.find("article") or soup.find("main") or soup.body or soup
    paragraphs = [p.get_text(" ") for p in body.find_all(["p", "li", "h2", "h3"])]
    text = clean_text(" ".join(paragraphs) or body.get_text(" "), text_limit)
    return ArticleInfo(
        title=clean_text(title, 500) if title else None,
        description=clean_text(description, 800) if description else None,
        published_at=date,
        text=text,
    )


async def fetch_article(client: httpx.AsyncClient, url: str) -> ArticleInfo | None:
    """None when the page can't be read; the item is still analysed from what the source gave."""
    try:
        resp = await client.get(url, follow_redirects=True)
    except httpx.HTTPError:
        return None
    if resp.status_code >= 400 or "html" not in resp.headers.get("content-type", "html"):
        return None
    return parse_article(resp.text)


def strip_site_suffix(title: str) -> str:
    """'How we model brand | Recast' → 'How we model brand'."""
    return re.split(r"\s+[|–—-]\s+[^|–—-]{2,40}$", title)[0].strip() or title
