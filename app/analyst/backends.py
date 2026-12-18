"""Which model is the analyst, and how to call it for JSON-schema-constrained answers.

To add a backend: write a class with a `model` attribute and an async
`json(system, user, schema, name) -> dict`, then add it to ANALYST_BACKENDS.
"""

import json
from typing import Any, Protocol

import httpx

from app.analyst.contract import AnalystAccountError, AnalystError
from app.core.config import Settings, get_settings
from app.providers import (
    ANTHROPIC_URL,
    ANTHROPIC_VERSION,
    GOOGLE_URL,
    OPENAI_URL,
    PROVIDERS,
    AccountError,
    LLMAnswer,
    LLMCallError,
    LLMTarget,
    post_json,
    query_llm,
)


class AnalystClient(Protocol):
    model: str
    provider: str

    async def json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]: ...

    async def search(self, prompt: str) -> LLMAnswer: ...


def _loads(text: str) -> dict[str, Any]:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise AnalystError(f"Analyst returned invalid JSON: {text[:200]}") from exc


class _Base:
    provider: str

    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        self._client = client
        self._settings = settings
        self.model = settings.analyst_model

    async def json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        raise NotImplementedError

    async def _post(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await post_json(self._client, url, headers=headers, payload=payload)
        except AccountError as exc:
            raise AnalystAccountError(str(exc)) from exc
        except LLMCallError as exc:
            raise AnalystError(str(exc)) from exc

    async def search(self, prompt: str) -> LLMAnswer:
        """Ask the same model to search the web (used by the AI web sweep)."""
        adapter = PROVIDERS[self.provider]
        if not adapter.supports_web_search:
            raise AnalystError(f"{adapter.label} models can't search the web")
        target = LLMTarget(self.provider, self.model, self._settings.analyst_api_key, web_search=True)
        try:
            return await query_llm(self._client, target, prompt, 8000)
        except AccountError as exc:
            raise AnalystAccountError(str(exc)) from exc
        except LLMCallError as exc:
            raise AnalystError(str(exc)) from exc


class AnthropicAnalyst(_Base):
    provider = "anthropic"

    async def json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        data = await self._post(
            ANTHROPIC_URL,
            {"x-api-key": self._settings.analyst_api_key, "anthropic-version": ANTHROPIC_VERSION},
            {
                "model": self.model,
                "max_tokens": 32000,
                "system": system,
                "output_config": {
                    "effort": self._settings.analyst_effort,
                    "format": {"type": "json_schema", "schema": schema},
                },
                "messages": [{"role": "user", "content": user}],
            },
        )
        if data.get("stop_reason") == "refusal":
            raise AnalystError(f"Analyst declined: {data.get('stop_details')}")
        if data.get("stop_reason") == "max_tokens":
            raise AnalystError("Analyst answer was cut off at the token limit")
        return _loads("".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"))


class OpenAIAnalyst(_Base):
    provider = "openai"

    async def json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        data = await self._post(
            OPENAI_URL,
            {"Authorization": f"Bearer {self._settings.analyst_api_key}"},
            {
                "model": self.model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "response_format": {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}},
            },
        )
        message = data["choices"][0]["message"]
        if message.get("refusal"):
            raise AnalystError(f"Analyst declined: {message['refusal']}")
        return _loads(message["content"])


class GoogleAnalyst(_Base):
    provider = "google"

    async def json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        data = await self._post(
            GOOGLE_URL.format(model=self.model),
            {"x-goog-api-key": self._settings.analyst_api_key},
            {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {
                    # Thinking tokens count against this limit on Gemini, so leave plenty of room.
                    "maxOutputTokens": 16000,
                    "responseMimeType": "application/json",
                    "responseJsonSchema": schema,
                },
            },
        )
        candidates = data.get("candidates") or []
        if not candidates:
            raise AnalystError(f"Analyst returned no answer: {data.get('promptFeedback')}")
        candidate = candidates[0]
        if candidate.get("finishReason") not in (None, "STOP"):
            raise AnalystError(f"Analyst stopped early: {candidate.get('finishReason')}")
        parts = candidate.get("content", {}).get("parts", [])
        return _loads("".join(p.get("text", "") for p in parts if not p.get("thought")))


ANALYST_BACKENDS: dict[str, type[_Base]] = {
    "anthropic": AnthropicAnalyst,
    "openai": OpenAIAnalyst,
    "google": GoogleAnalyst,
}


def ensure_analyst_configured(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    if settings.analyst_provider not in ANALYST_BACKENDS:
        raise AnalystError(
            f"ANALYST_PROVIDER '{settings.analyst_provider}' is not supported; use one of {sorted(ANALYST_BACKENDS)}"
        )
    if not settings.analyst_api_key:
        raise AnalystError("No AI is connected yet: choose one and add its API key on the AI connection page.")


def build_analyst(client: httpx.AsyncClient, settings: Settings | None = None) -> AnalystClient:
    settings = settings or get_settings()
    ensure_analyst_configured(settings)
    return ANALYST_BACKENDS[settings.analyst_provider](client, settings)
