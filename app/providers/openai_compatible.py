"""OpenAI (Chat Completions, or the Responses API when searching) and Perplexity."""

from typing import Any, ClassVar

import httpx

from app.providers.base import LLMAnswer, LLMCallError, LLMTarget, ProviderAdapter, post_json, with_sources

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
PERPLEXITY_URL = "https://api.perplexity.ai/chat/completions"


class OpenAICompatibleAdapter(ProviderAdapter):
    url: ClassVar[str]
    token_field: ClassVar[str] = "max_tokens"  # noqa: S105 - a field name, not a secret

    async def complete(
        self, client: httpx.AsyncClient, target: LLMTarget, prompt: str, max_tokens: int
    ) -> LLMAnswer:
        data = await post_json(
            client,
            self.url,
            headers={"Authorization": f"Bearer {target.api_key}"},
            payload={
                "model": target.model_name,
                "messages": [{"role": "user", "content": prompt}],
                self.token_field: max_tokens,
            },
        )
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"] or ""
        except (KeyError, IndexError) as exc:
            raise LLMCallError(f"Unexpected response shape from {self.url}") from exc

        # Search-backed engines return their sources out-of-band; surface them like their UI does.
        citations: list[str] = data.get("citations") or [
            r["url"] for r in data.get("search_results") or [] if r.get("url")
        ]
        return LLMAnswer(
            with_sources(text, citations),
            truncated=choice.get("finish_reason") == "length",
            searched=self.always_searches and bool(citations),
            sources=len(citations),
        )


class OpenAIAdapter(OpenAICompatibleAdapter):
    id = "openai"
    label = "OpenAI"
    description = "ChatGPT models"
    suggested_models = ("gpt-4o", "gpt-4o-mini", "gpt-4.1")
    key_url = "https://platform.openai.com/api-keys"
    url = OPENAI_URL
    token_field = "max_completion_tokens"  # noqa: S105
    supports_web_search = True

    async def complete(
        self, client: httpx.AsyncClient, target: LLMTarget, prompt: str, max_tokens: int
    ) -> LLMAnswer:
        if not target.web_search:
            return await super().complete(client, target, prompt, max_tokens)
        # Responses API with the hosted web search tool. store=false and no previous_response_id:
        # nothing is kept server-side and no earlier turn can influence the answer.
        data = await post_json(
            client,
            OPENAI_RESPONSES_URL,
            headers={"Authorization": f"Bearer {target.api_key}"},
            payload={
                "model": target.model_name,
                "input": prompt,
                "tools": [{"type": "web_search"}],
                "max_output_tokens": max_tokens,
                "store": False,
            },
        )
        output: list[dict[str, Any]] = data.get("output") or []
        texts: list[str] = []
        urls: list[str] = []
        for item in output:
            if item.get("type") != "message":
                continue
            for part in item.get("content") or []:
                if part.get("type") == "output_text":
                    texts.append(part.get("text") or "")
                    urls += [a.get("url", "") for a in part.get("annotations") or [] if a.get("type") == "url_citation"]
        incomplete = (data.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
        return LLMAnswer(
            with_sources("".join(texts), urls),
            truncated=data.get("status") == "incomplete" and incomplete,
            searched=any(item.get("type") == "web_search_call" for item in output),
            sources=len(set(urls)),
        )


class PerplexityAdapter(OpenAICompatibleAdapter):
    id = "perplexity"
    label = "Perplexity"
    description = "Searches the web and cites sources"
    suggested_models = ("sonar", "sonar-pro")
    key_url = "https://www.perplexity.ai/settings/api"
    url = PERPLEXITY_URL
    always_searches = True
