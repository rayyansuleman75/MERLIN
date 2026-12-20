"""Zero-quota model catalog discovery via read-only GET /models endpoints."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

from merlin.pool.models import ProviderAuthError, ProviderConfig, TransientProviderError
from merlin.pool.openai_compat import _raise_for_status

_NON_CHAT_TOKENS: tuple[str, ...] = (
    "prompt-guard",
    "safeguard",
    "whisper",
    "tts",
    "orpheus",
    "playai",
    "embed",
    "rerank",
    "moderation",
    "guard-",
    "compound",
    "lyria",
    "-image",
)
_DEFAULT_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


@dataclass(frozen=True)
class DiscoveredModel:
    """Usable free chat/text model returned by metadata discovery."""

    adapter: str
    base_url: str
    model_id: str
    context_length: int | None = None


def _is_zero_price(pricing: Any) -> bool:
    if not isinstance(pricing, dict):
        return False
    try:
        prompt_p = float(pricing.get("prompt", "1"))
        completion_p = float(pricing.get("completion", "1"))
    except (TypeError, ValueError):
        return False
    return prompt_p == 0.0 and completion_p == 0.0


def _is_chat_candidate(model_id: str) -> bool:
    lowered = model_id.lower()
    return not any(tok in lowered for tok in _NON_CHAT_TOKENS)


def filter_openai_models(base_url: str, payload: Any) -> list[DiscoveredModel]:
    """Filter GET /models payload for usable free chat models (zero network I/O)."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []

    is_openrouter = "openrouter.ai" in base_url.lower()
    found: list[DiscoveredModel] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        mid = entry.get("id")
        if not isinstance(mid, str) or not mid or not _is_chat_candidate(mid):
            continue
        if is_openrouter and not (_is_zero_price(entry.get("pricing")) or mid.endswith(":free")):
            continue
        ctx_raw = entry.get("context_length")
        ctx = int(ctx_raw) if isinstance(ctx_raw, int) and not isinstance(ctx_raw, bool) else None
        found.append(DiscoveredModel("openai_compat", base_url, mid, ctx))
    return sorted(found, key=lambda m: m.model_id)


def filter_gemini_models(base_url: str, payload: Any) -> list[DiscoveredModel]:
    """Filter Gemini GET /v1beta/models payload for generateContent-capable models."""
    if not isinstance(payload, dict):
        return []
    items = payload.get("models")
    if not isinstance(items, list):
        return []

    found: list[DiscoveredModel] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("name")
        methods = entry.get("supportedGenerationMethods")
        if not isinstance(raw_name, str) or not isinstance(methods, list):
            continue
        if "generateContent" not in methods:
            continue
        mid = raw_name.removeprefix("models/")
        if not _is_chat_candidate(mid):
            continue
        limit_raw = entry.get("inputTokenLimit")
        ctx = (
            int(limit_raw)
            if isinstance(limit_raw, int) and not isinstance(limit_raw, bool)
            else None
        )
        found.append(DiscoveredModel("gemini", base_url, mid, ctx))
    return sorted(found, key=lambda m: m.model_id)


async def discover_models(
    config: ProviderConfig,
    *,
    api_key: str | None = None,
    client: httpx.AsyncClient | None = None,
    timeout_s: float = 20.0,
) -> list[DiscoveredModel]:
    """Query a provider's free read-only /models endpoint (0 tokens, 0 RPD)."""
    if config.adapter == "mock":
        return [DiscoveredModel("mock", "", config.model, None)]

    key = api_key if api_key is not None else os.environ.get(config.api_key_env, "")
    if not key:
        raise ProviderAuthError(
            f"Missing API key in env var {config.api_key_env!r} for {config.id!r}"
        )

    if config.adapter == "gemini":
        base = (config.base_url or _DEFAULT_GEMINI_BASE).rstrip("/")
        url = f"{base}/models"
        headers = {"x-goog-api-key": key}
    else:
        assert config.base_url is not None
        base = config.base_url.rstrip("/")
        url = f"{base}/models"
        headers = {"Authorization": f"Bearer {key}"}

    try:
        if client is not None:
            response = await client.get(url, headers=headers, timeout=timeout_s)
        else:
            async with httpx.AsyncClient(timeout=timeout_s) as own_client:
                response = await own_client.get(url, headers=headers)
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise TransientProviderError(
            f"{config.id} discovery transport error: {type(exc).__name__}: {exc}"
        ) from exc

    _raise_for_status(config.id, config.model, response)
    try:
        body = response.json()
    except ValueError as exc:
        raise TransientProviderError(f"{config.id} discovery returned invalid JSON") from exc

    if config.adapter == "gemini":
        return filter_gemini_models(base, body)
    return filter_openai_models(base, body)