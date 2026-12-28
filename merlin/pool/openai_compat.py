"""Generic OpenAI-compatible HTTP chat adapter (Groq, OpenRouter, etc.)."""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx

from merlin.pool.models import (
    ChatRequest,
    ChatResponse,
    ChatUsage,
    MalformedOutputError,
    ModelUnavailableError,
    PoolError,
    ProviderAuthError,
    ProviderConfig,
    RateLimitError,
    TransientProviderError,
)


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        value = float(header_value.strip())
    except ValueError:
        return None
    return value if value >= 0.0 else None


def _raise_for_status(provider_id: str, model: str, response: httpx.Response) -> None:
    status = response.status_code
    if 200 <= status < 300:
        return
    snippet = response.text.strip().replace("\n", " ")[:200]
    if status in (401, 403):
        raise ProviderAuthError(f"{provider_id} auth failed ({status}): {snippet}")
    if status == 404:
        raise ModelUnavailableError(f"{provider_id} model {model!r} unavailable (404): {snippet}")
    if status == 429:
        retry_after = _parse_retry_after(response.headers.get("retry-after"))
        raise RateLimitError(
            f"{provider_id} rate-limited (429): {snippet}",
            retry_after_s=retry_after,
        )
    if 500 <= status <= 599:
        raise TransientProviderError(
            f"{provider_id} server error ({status}): {snippet}",
            status_code=status,
        )
    if status == 400 and "json_validate_failed" in snippet:
        raise MalformedOutputError(f"{provider_id} JSON validation failed (400): {snippet}")
    raise PoolError(f"{provider_id} request rejected ({status}): {snippet}")


def _to_int(value: Any) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


class OpenAICompatAdapter:
    """Calls any /chat/completions endpoint using httpx without heavy vendor SDKs."""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        api_key: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float | None = None,
    ) -> None:
        if config.adapter != "openai_compat" or not config.base_url:
            raise ValueError(f"Invalid openai_compat config for {config.id!r}")
        self._config = config
        self._api_key = api_key if api_key is not None else os.environ.get(config.api_key_env, "")
        self._client = client
        self._timeout_s = config.timeout_s if timeout_s is None else timeout_s
        self._endpoint = f"{config.base_url.rstrip('/')}/chat/completions"

    @property
    def provider_id(self) -> str:
        return self._config.id

    @property
    def model(self) -> str:
        return self._config.model

    async def chat(self, request: ChatRequest) -> ChatResponse:
        if not self._api_key:
            raise ProviderAuthError(
                f"Missing API key in env var {self._config.api_key_env!r} for {self.provider_id!r}"
            )
        payload: dict[str, Any] = {
            "model": self._config.model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "temperature": request.temperature,
        }
        effective_max_tokens = request.max_tokens
        if effective_max_tokens is not None and self._config.max_output_tokens is not None:
            effective_max_tokens = min(effective_max_tokens, self._config.max_output_tokens)
        if effective_max_tokens is not None:
            payload["max_tokens"] = effective_max_tokens
        if request.json_mode and self._config.supports_json_mode:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        http_timeout = httpx.Timeout(self._timeout_s, connect=min(10.0, self._timeout_s))
        t0 = time.perf_counter()
        try:
            if self._client is not None:
                response = await asyncio.wait_for(
                    self._client.post(
                        self._endpoint, json=payload, headers=headers, timeout=http_timeout
                    ),
                    timeout=self._timeout_s,
                )
            else:
                async with httpx.AsyncClient(
                    timeout=http_timeout,
                    transport=httpx.AsyncHTTPTransport(retries=self._config.http_retries),
                ) as client:
                    response = await asyncio.wait_for(
                        client.post(self._endpoint, json=payload, headers=headers),
                        timeout=self._timeout_s,
                    )
        except (TimeoutError, httpx.TimeoutException, httpx.TransportError) as exc:
            raise TransientProviderError(
                f"{self.provider_id} transport error: {type(exc).__name__}: {exc}"
            ) from exc
        latency_ms = (time.perf_counter() - t0) * 1000.0

        _raise_for_status(self.provider_id, self.model, response)

        try:
            body = response.json()
        except ValueError as exc:
            raise TransientProviderError(f"{self.provider_id} returned invalid JSON body") from exc

        if not isinstance(body, dict):
            raise TransientProviderError(f"{self.provider_id} returned non-object JSON body")

        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise TransientProviderError(f"{self.provider_id} missing choices in response")

        choice = choices[0]
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise TransientProviderError(f"{self.provider_id} missing string message.content")

        usage_raw = body.get("usage")
        usage_dict = usage_raw if isinstance(usage_raw, dict) else {}
        prompt_tokens = _to_int(usage_dict.get("prompt_tokens"))
        completion_tokens = _to_int(usage_dict.get("completion_tokens"))
        total_raw = _to_int(usage_dict.get("total_tokens"))
        usage = ChatUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_raw if total_raw > 0 else prompt_tokens + completion_tokens,
        )

        finish_reason = choice.get("finish_reason")
        model_used = body.get("model")
        return ChatResponse(
            provider=self.provider_id,
            model=model_used if isinstance(model_used, str) and model_used else self.model,
            content=content,
            usage=usage,
            latency_ms=round(latency_ms, 2),
            request_id=request.request_id,
            cost_usd=0.0,
            stop_reason=finish_reason if isinstance(finish_reason, str) else None,
        )