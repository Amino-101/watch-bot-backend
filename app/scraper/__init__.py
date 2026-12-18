"""Scraping: reading sources (readers.py), single article pages (article.py) and URL identity (urls.py)."""

from app.scraper.article import ArticleInfo, fetch_article, parse_article, strip_site_suffix
from app.scraper.readers import SOURCE_KINDS, FoundItem, SourceError, SourceResult, parse_date, read_source
from app.scraper.urls import is_web_url, matches, normalize_url, title_from_slug

__all__ = [
    "SOURCE_KINDS",
    "ArticleInfo",
    "FoundItem",
    "SourceError",
    "SourceResult",
    "fetch_article",
    "is_web_url",
    "matches",
    "normalize_url",
    "parse_article",
    "parse_date",
    "read_source",
    "strip_site_suffix",
    "title_from_slug",
]
