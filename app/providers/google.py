"""Google Gemini generateContent API, optionally grounded with Google Search."""

import asyncio
import hashlib
import time

import httpx

from app.providers.base import AccountError, LLMAnswer, LLMCallError, LLMTarget, ProviderAdapter, post_json, with_sources

GOOGLE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_MAX_RESOLVED_SOURCES = 8
# Free AI Studio keys have no quota for Google Search grounding: such requests fail with a bare 429.
_SEARCH_QUOTA_HINT = (
    "Google refused the search-grounded request. Free Gemini API keys usually have no quota for "
    "Google Search grounding: turn web search off for this connection, or enable billing on the "
    "key's Google Cloud project. "
)
# Keys whose search requests Google refused recently (fingerprint -> when). Their calls go out
# without search for a while instead of being refused again, so a free key still gets answers.
_SEARCH_REFUSED: dict[str, float] = {}
_SEARCH_REFUSED_FOR = 3600.0


def _fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def _search_refused(api_key: str) -> bool:
    since = _SEARCH_REFUSED.get(_fingerprint(api_key))
    return since is not None and time.monotonic() - since < _SEARCH_REFUSED_FOR


async def _resolve(client: httpx.AsyncClient, url: str) -> str:
    """Grounding links are Google redirect URLs; follow one hop so citation scoring sees the real site."""
    try:
        resp = await client.head(url, follow_redirects=False, timeout=5.0)
        return resp.headers.get("location") or url
    except httpx.HTTPError:
        return url


class GoogleAdapter(ProviderAdapter):
    id = "google"
    label = "Google"
    description = "Gemini models"
    suggested_models = ("gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-3.8-flash", "gemini-3.1-pro-preview", "gemini-pro-latest")
    # Checked against a free AI Studio key on 2026-11-11: Flash models answer, Pro models return 429 (billing needed).
    free_tier_models = ("gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-3.8-flash")
    key_url = "https://aistudio.google.com/apikey"
    supports_web_search = True

    async def complete(
        self, client: httpx.AsyncClient, target: LLMTarget, prompt: str, max_tokens: int
    ) -> LLMAnswer:
        payload: dict = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        url = GOOGLE_URL.format(model=target.model_name)
        headers = {"x-goog-api-key": target.api_key}
        search = target.web_search and not _search_refused(target.api_key)
        try:
            data = await post_json(client, url, headers=headers, payload={**payload, "tools": [{"google_search": {}}]} if search else payload)
        except AccountError as exc:
            if not (search and "HTTP 429" in str(exc) and "PerDay" not in str(exc)):
                raise
            # Free keys have no search quota. Answer without search rather than not at all; the
            # answer reports searched=False, so it is flagged as unsearched, never passed off as searched.
            _SEARCH_REFUSED[_fingerprint(target.api_key)] = time.monotonic()
            try:
                data = await post_json(client, url, headers=headers, payload=payload)
            except AccountError as plain_exc:
                raise AccountError(_SEARCH_QUOTA_HINT + str(plain_exc)) from plain_exc
        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMCallError(f"Gemini returned no candidates: {data.get('promptFeedback')}")
        candidate = candidates[0]
        # Thinking models return their reasoning as `thought` parts; users only see the rest.
        text = "".join(p.get("text", "") for p in candidate.get("content", {}).get("parts", []) if not p.get("thought"))

        grounding = candidate.get("groundingMetadata") or {}
        links = [c["web"]["uri"] for c in grounding.get("groundingChunks") or [] if c.get("web", {}).get("uri")]
        urls = await asyncio.gather(*(_resolve(client, u) for u in links[:_MAX_RESOLVED_SOURCES])) if links else []
        return LLMAnswer(
            with_sources(text, list(urls)),
            truncated=candidate.get("finishReason") == "MAX_TOKENS",
            searched=bool(grounding.get("webSearchQueries") or links),
            sources=len(links),
        )
