"""Shared plumbing for calling the AI providers (Claude, GPT, Gemini, Perplexity).

To add a provider: subclass `ProviderAdapter` in its own module, fill in the metadata,
implement `complete`, and add an instance to `registry.PROVIDERS`. Nothing else in the
app (database, API, UI) needs to change; the UI reads the registry via GET /providers.
"""

import asyncio
from dataclasses import dataclass
from typing import Any, ClassVar

import httpx

RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}


class LLMCallError(RuntimeError):
    pass


class AccountError(LLMCallError):
    """The provider refused because of the account (bad key, no credit, spend limit reached).
    Every further call with the same key will fail the same way, so the run should stop using it."""


ACCOUNT_STATUS = {401, 402, 403}
# No bare "billing": OpenAI rate-limit 429s link to the billing page and must stay retryable.
_ACCOUNT_MARKERS = ("usage limit", "insufficient_quota", "credit balance", "exceeded your current quota", "api key not valid", "invalid x-api-key", "invalid_api_key")


def _is_account_problem(resp: httpx.Response) -> bool:
    return resp.status_code in ACCOUNT_STATUS or any(m in resp.text.lower() for m in _ACCOUNT_MARKERS)


# Waiting out a per-minute limit is fine; anything longer means the quota is really gone.
_MAX_RATE_LIMIT_WAIT = 65.0
# Free tiers allow only a few requests a minute, so a busy run may need several waits per call.
_MAX_RATE_LIMIT_WAITS = 5


def _rate_limit_wait(resp: httpx.Response) -> float | None:
    """Seconds to wait when a 429 is a short-window rate limit rather than an exhausted quota.

    Google words both the same way ("You exceeded your current quota"), so tell them apart by
    the structured details: a per-minute QuotaFailure comes with a RetryInfo delay, a per-day
    one (or a feature the key has no quota for, which has no details at all) does not recover
    within the run.
    """
    if resp.status_code != 429:
        return None
    try:
        details = resp.json()["error"].get("details") or []
    except (ValueError, KeyError, AttributeError, TypeError):
        return None
    quota_ids = [
        v.get("quotaId", "")
        for d in details
        if d.get("@type", "").endswith("QuotaFailure")
        for v in d.get("violations") or []
    ]
    if any("PerDay" in q for q in quota_ids):
        return None
    for d in details:
        if d.get("@type", "").endswith("RetryInfo"):
            try:
                delay = float(str(d.get("retryDelay", "")).rstrip("s"))
            except ValueError:
                return None
            return delay + 1 if delay <= _MAX_RATE_LIMIT_WAIT else None
    return None


@dataclass(frozen=True)
class LLMAnswer:
    text: str
    # True when the provider stopped at the token limit, so the answer may be incomplete.
    truncated: bool = False
    # Evidence from the response itself that a web search ran (not just that one was requested).
    searched: bool = False
    sources: int = 0


@dataclass(frozen=True)
class LLMTarget:
    provider: str
    model_name: str
    api_key: str
    # Ask the provider to search the web before answering, like its consumer app does.
    web_search: bool = False


class ProviderAdapter:
    """One AI provider: its UI metadata plus how to ask it a single question.

    Every call is a fresh, stateless request: no conversation history, no account
    personalisation and nothing stored for later turns.
    """

    id: ClassVar[str]
    label: ClassVar[str]
    description: ClassVar[str]
    suggested_models: ClassVar[tuple[str, ...]]
    # Suggested models a free API key can call (the rest need billing). Empty when the provider has no free tier.
    free_tier_models: ClassVar[tuple[str, ...]] = ()
    key_url: ClassVar[str]
    # Whether `target.web_search` is honoured, and whether the provider searches regardless.
    supports_web_search: ClassVar[bool] = False
    always_searches: ClassVar[bool] = False

    async def complete(
        self, client: httpx.AsyncClient, target: LLMTarget, prompt: str, max_tokens: int
    ) -> LLMAnswer:
        """Return the plain-text answer an end user would see (append provider-side sources)."""
        raise NotImplementedError


def with_sources(text: str, urls: list[str]) -> str:
    """Append the sources a search-backed answer cited, so callers can read the URLs back."""
    unique = list(dict.fromkeys(u for u in urls if u))
    if not unique:
        return text
    return text + "\n\nSources:\n" + "\n".join(f"[{i}]({url})" for i, url in enumerate(unique, 1))


async def post_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    max_retries: int = 2,
) -> dict[str, Any]:
    """POST with exponential backoff on transient failures; raise LLMCallError otherwise."""
    rate_limit_waits = 0
    attempt = 0
    while attempt <= max_retries:
        try:
            resp = await client.post(url, headers=headers, json=payload)
        except httpx.TransportError as exc:
            if attempt == max_retries:
                raise LLMCallError(f"Network error calling {url}: {exc}") from exc
        else:
            if resp.status_code < 400:
                try:
                    return resp.json()
                except ValueError as exc:
                    raise LLMCallError(f"{url} returned a non-JSON body") from exc
            if (wait := _rate_limit_wait(resp)) is not None:
                if rate_limit_waits == _MAX_RATE_LIMIT_WAITS:
                    raise LLMCallError(f"{url} kept hitting a per-minute rate limit (HTTP 429); lower ANALYST_CONCURRENCY")
                rate_limit_waits += 1
                await asyncio.sleep(wait)
                continue
            if _is_account_problem(resp):
                raise AccountError(f"{url} returned HTTP {resp.status_code}: {resp.text[:500]}")
            if resp.status_code not in RETRYABLE_STATUS or attempt == max_retries:
                raise LLMCallError(f"{url} returned HTTP {resp.status_code}: {resp.text[:500]}")
            if retry_after := _retry_after_seconds(resp):
                await asyncio.sleep(retry_after)
                attempt += 1
                continue
        await asyncio.sleep(2**attempt)
        attempt += 1
    raise LLMCallError("unreachable")  # pragma: no cover


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    """Honour a numeric Retry-After header, capped so one cell can't stall the run."""
    try:
        return min(float(resp.headers["retry-after"]), 30.0)
    except (KeyError, ValueError):
        return None
