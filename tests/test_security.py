"""The outbound URL guard: scraping can't reach private, loopback or link-local addresses."""

import httpx
import pytest

from app.scraper.safety import BlockedUrlError, guard_request


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost:8010/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "ftp://example.com/file",
    ],
)
async def test_private_and_non_web_urls_are_refused(url):
    with pytest.raises(BlockedUrlError):
        await guard_request(httpx.Request("GET", url))


async def test_public_addresses_pass(monkeypatch):
    async def resolve(host, port):
        return {"93.184.215.14"}

    monkeypatch.setattr("app.scraper.safety._resolve", resolve)
    await guard_request(httpx.Request("GET", "https://example.com/blog"))


async def test_a_redirect_to_an_internal_address_is_refused():
    """The hook runs for every hop, so a public page can't bounce the scraper inward."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "93.184.215.14":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, text="secret")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True, event_hooks={"request": [guard_request]}) as c:
        with pytest.raises(BlockedUrlError):
            await c.get("http://93.184.215.14/post")


def test_only_web_links_are_stored_and_linked():
    from app.scraper import is_web_url
    from app.services.brief_export import _card

    assert is_web_url("https://acme.com/a") and is_web_url("HTTP://acme.com")
    for bad in ("javascript:alert(1)", "data:text/html,<b>x</b>", "file:///etc/passwd", "//acme.com/x", "", None):
        assert not is_web_url(bad), bad
    card = {
        "competitor": "Acme", "level": "high", "category": "product", "threat": 4, "headline": "h", "date": "", "claim": "",
        "sources": [{"title": "evil", "url": "javascript:alert(1)"}, {"title": "ok", "url": "https://acme.com/a"}],
    }
    html = _card(card, "Example Co")
    assert "javascript:" not in html and 'href="https://acme.com/a"' in html and "evil" in html
