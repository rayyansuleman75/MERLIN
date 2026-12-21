"""Google Gemini REST v1beta text adapter (vision arrives in OCRV-02)."""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

from merlin.pool.models import (
    ChatRequest,
    ChatResponse,
    ChatUsage,
    ProviderAuthError,
    ProviderConfig,
    TransientProviderError,
)
from merlin.pool.openai_compat import _raise_for_status, _to_int

_DEFAULT_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


class GeminiAdapter:
    """Calls Gemini :generateContent sending credentials strictly via x-goog-api-key header."""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        api_key: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 45.0,
    ) -> None:
        if config.adapter != "gemini":
            raise ValueError(f"Invalid gemini config for {config.id!r}")
        self._config = config
        self._api_key = api_key if api_key is not None else os.environ.get(config.api_key_env, "")
        self._client = client
        self._timeout_s = timeout_s
        base = (config.base_url or _DEFAULT_GEMINI_BASE).rstrip("/")
        model_path = config.model.removeprefix("models/")
        self._endpoint = f"{base}/models/{model_path}:generateContent"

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

        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        for msg in request.messages:
            if msg.role == "system":
                if msg.images:
                    raise ValueError("Gemini systemInstruction does not accept image attachments")
                system_parts.append({"text": msg.content})
            else:
                gemini_role = "model" if msg.role == "assistant" else "user"
                msg_parts: list[dict[str, Any]] = [{"text": msg.content}]
                for img in msg.images:
                    msg_parts.append(
                        {"inlineData": {"mimeType": img.mime_type, "data": img.data_base64}}
                    )
                contents.append({"role": gemini_role, "parts": msg_parts})

        gen_config: dict[str, Any] = {"temperature": request.temperature}
        if request.max_tokens is not None:
            gen_config["maxOutputTokens"] = request.max_tokens
        if request.json_mode and self._config.supports_json_mode:
            gen_config["responseMimeType"] = "application/json"

        payload: dict[str, Any] = {"contents": contents, "generationConfig": gen_config}
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}

        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }

        t0 = time.perf_counter()
        try:
            if self._client is not None:
                response = await self._client.post(
                    self._endpoint, json=payload, headers=headers, timeout=self._timeout_s
                )
            else:
                async with httpx.AsyncClient(
                    timeout=self._timeout_s,
                    transport=httpx.AsyncHTTPTransport(retries=2),
                ) as client:
                    response = await client.post(self._endpoint, json=payload, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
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

        candidates = body.get("candidates")
        if (
            not isinstance(candidates, list)
            or not candidates
            or not isinstance(candidates[0], dict)
        ):
            raise TransientProviderError(f"{self.provider_id} missing candidates in response")

        cand = candidates[0]
        content_obj = cand.get("content")
        parts = content_obj.get("parts") if isinstance(content_obj, dict) else None
        if not isinstance(parts, list):
            raise TransientProviderError(f"{self.provider_id} missing content.parts in response")

        text_chunks = [
            p["text"]
            for p in parts
            if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
        ]
        if not text_chunks:
            raise TransientProviderError(f"{self.provider_id} returned empty text content")

        meta_raw = body.get("usageMetadata")
        meta = meta_raw if isinstance(meta_raw, dict) else {}
        prompt_tokens = _to_int(meta.get("promptTokenCount"))
        completion_tokens = _to_int(meta.get("candidatesTokenCount"))
        total_raw = _to_int(meta.get("totalTokenCount"))
        usage = ChatUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_raw if total_raw > 0 else prompt_tokens + completion_tokens,
        )

        finish_reason = cand.get("finishReason")
        model_version = body.get("modelVersion")
        return ChatResponse(
            provider=self.provider_id,
            model=model_version if isinstance(model_version, str) and model_version else self.model,
            content="".join(text_chunks),
            usage=usage,
            latency_ms=round(latency_ms, 2),
            request_id=request.request_id,
            cost_usd=0.0,
            stop_reason=finish_reason if isinstance(finish_reason, str) else None,
        )