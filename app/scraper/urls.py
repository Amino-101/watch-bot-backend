"""URL clean-up, so the same article reached via different links is stored once."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING = re.compile(r"^(utm_\w+|fbclid|gclid|mc_cid|mc_eid|_hsenc|_hsmi|hsctatracking|ref|source)$", re.I)


def normalize_url(url: str) -> str:
    """The canonical form used as an item's identity: lower-case scheme and host without "www.",
    no fragment, no tracking parameters, no trailing slash."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)])
    path = parts.path.rstrip("/") or ""
    return urlunsplit(("https" if parts.scheme in ("http", "https", "") else parts.scheme.lower(), host, path, query, ""))


def is_web_url(url: str | None) -> bool:
    """Only http(s) links are stored and linked: a feed can list javascript: or data: URLs."""
    return bool(url) and urlsplit(url.strip()).scheme.lower() in ("http", "https") and bool(urlsplit(url.strip()).netloc)


def same_site(a: str, b: str) -> bool:
    ha = (urlsplit(a).hostname or "").lower().removeprefix("www.")
    hb = (urlsplit(b).hostname or "").lower().removeprefix("www.")
    return bool(ha) and ha == hb


def matches(url: str, pattern: str | None) -> bool:
    """A pattern is a regex when it compiles, else plain text; an empty pattern matches everything."""
    if not pattern:
        return True
    try:
        return re.search(pattern, url, re.I) is not None
    except re.error:
        return pattern.lower() in url.lower()


def title_from_slug(url: str) -> str:
    slug = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    slug = re.sub(r"\.(html?|php|aspx?)$", "", slug)
    words = re.sub(r"[-_]+", " ", slug).strip()
    return words[:1].upper() + words[1:] if words else url
