"""The AI providers WatchBot can call. Register new adapters here."""

import httpx

from app.providers.anthropic import AnthropicAdapter
from app.providers.base import LLMAnswer, LLMCallError, LLMTarget, ProviderAdapter
from app.providers.google import GoogleAdapter
from app.providers.openai_compatible import OpenAIAdapter, PerplexityAdapter

PROVIDERS: dict[str, ProviderAdapter] = {
    adapter.id: adapter for adapter in (OpenAIAdapter(), AnthropicAdapter(), GoogleAdapter(), PerplexityAdapter())
}


def is_supported(provider_id: str) -> bool:
    return provider_id in PROVIDERS


def get_provider(provider_id: str) -> ProviderAdapter:
    try:
        return PROVIDERS[provider_id]
    except KeyError:
        raise LLMCallError(f"Unsupported provider '{provider_id}'") from None


async def query_llm(client: httpx.AsyncClient, target: LLMTarget, prompt: str, max_tokens: int) -> LLMAnswer:
    answer = await get_provider(target.provider).complete(client, target, prompt, max_tokens)
    # Reasoning models can spend the whole token budget thinking and return no text.
    # That is a failed call, not an empty result.
    if not answer.text.strip():
        raise LLMCallError("Model returned an empty answer (token budget exhausted or content filtered)")
    return answer
