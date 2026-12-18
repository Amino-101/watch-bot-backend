"""Anthropic Messages API (Claude), optionally with the server-side web search tool."""

from typing import Any

import httpx

from app.providers.base import LLMAnswer, LLMCallError, LLMTarget, ProviderAdapter, post_json, with_sources

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"

# web_search_20260209 (dynamic filtering) is available on these model families; others use the basic tool.
_DYNAMIC_SEARCH_MODELS = ("claude-opus-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-5", "claude-sonnet-4-6", "claude-fable-5")
# A server-side search loop can pause; resume it a bounded number of times.
_MAX_RESUMES = 3


def _search_tool(model: str) -> dict[str, str]:
    version = "web_search_20260209" if model.startswith(_DYNAMIC_SEARCH_MODELS) else "web_search_20250305"
    return {"type": version, "name": "web_search"}


class AnthropicAdapter(ProviderAdapter):
    id = "anthropic"
    label = "Anthropic"
    description = "Claude models"
    suggested_models = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
    key_url = "https://console.anthropic.com/settings/keys"
    supports_web_search = True

    async def complete(
        self, client: httpx.AsyncClient, target: LLMTarget, prompt: str, max_tokens: int
    ) -> LLMAnswer:
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
        payload: dict[str, Any] = {"model": target.model_name, "max_tokens": max_tokens, "messages": messages}
        if target.web_search:
            payload["tools"] = [_search_tool(target.model_name)]

        content: list[dict[str, Any]] = []
        for _ in range(_MAX_RESUMES + 1):
            data = await post_json(
                client,
                ANTHROPIC_URL,
                headers={"x-api-key": target.api_key, "anthropic-version": ANTHROPIC_VERSION},
                payload=payload,
            )
            if data.get("stop_reason") == "refusal":
                raise LLMCallError(f"Model declined the prompt: {data.get('stop_details')}")
            content += data.get("content") or []
            if data.get("stop_reason") != "pause_turn":
                break
            # Resume the paused server-side loop: resend the turn so far, with no extra user message.
            payload["messages"] = [*messages, {"role": "assistant", "content": content}]
        else:
            raise LLMCallError("Web search did not finish after several resumes")

        texts = [b for b in content if b.get("type") == "text"]
        cited = [c.get("url", "") for b in texts for c in b.get("citations") or [] if c.get("url")]
        # Without inline citations, fall back to the pages the search returned (what the app lists as sources).
        consulted = [
            r.get("url", "")
            for b in content
            if b.get("type") == "web_search_tool_result" and isinstance(b.get("content"), list)
            for r in b["content"]
            if r.get("url")
        ]
        urls = cited or consulted
        return LLMAnswer(
            with_sources("".join(b.get("text", "") for b in texts), urls),
            truncated=data.get("stop_reason") == "max_tokens",
            searched=any(b.get("type") == "server_tool_use" for b in content),
            sources=len(set(urls)),
        )
