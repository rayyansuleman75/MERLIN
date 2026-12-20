"""POOL-02, POOL-03, POOL-04, and zero-quota discovery unit tests."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import httpx
import pytest

from merlin.pool import (
    CallLedger,
    ChatMessage,
    ChatRequest,
    GeminiAdapter,
    MalformedOutputError,
    ModelUnavailableError,
    OpenAICompatAdapter,
    ProviderAuthError,
    ProviderConfig,
    RateLimitError,
    TransientProviderError,
    discover_models,
)


def _groq_cfg() -> ProviderConfig:
    return ProviderConfig(
        id="groq-small",
        adapter="openai_compat",
        base_url="https://api.groq.com/openai/v1",
        api_key_env="GROQ_API_KEY",
        model="openai/gpt-oss-20b",
        tier="small",
        roles=("decide",),
        priority=1,
    )


def _gemini_cfg() -> ProviderConfig:
    return ProviderConfig(
        id="gemini-flash",
        adapter="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key_env="GEMINI_API_KEY",
        model="gemini-3.6-flash",
        tier="large",
        roles=("plan",),
        priority=1,
    )


def _req(*, role: str = "decide", json_mode: bool = True) -> ChatRequest:
    return ChatRequest(
        messages=(
            ChatMessage(role="system", content="Respond in JSON."),
            ChatMessage(role="user", content="Say ok."),
        ),
        role=role,  # type: ignore[arg-type]
        request_id="req-test-1",
        json_mode=json_mode,
    )


async def test_openai_compat_success_and_usage_capture() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-20b",
                "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OpenAICompatAdapter(_groq_cfg(), api_key="test-key", client=client)
        resp = await adapter.chat(_req())

    assert captured["auth"] == "Bearer test-key"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["response_format"] == {"type": "json_object"}
    assert resp.content == '{"ok": true}'
    assert resp.usage.total_tokens == 17
    assert resp.cost_usd == 0.0
    assert resp.stop_reason == "stop"


@pytest.mark.parametrize(
    ("status", "body_text", "headers", "expected_exc"),
    [
        (400, '{"error":{"code":"json_validate_failed"}}', {}, MalformedOutputError),
        (401, "upstream failure", {}, ProviderAuthError),
        (404, "upstream failure", {}, ModelUnavailableError),
        (429, "upstream failure", {"retry-after": "7"}, RateLimitError),
        (503, "upstream failure", {}, TransientProviderError),
    ],
)
async def test_openai_compat_error_mapping(
    status: int,
    body_text: str,
    headers: dict[str, str],
    expected_exc: type[Exception],
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body_text, headers=headers)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OpenAICompatAdapter(_groq_cfg(), api_key="test-key", client=client)
        with pytest.raises(expected_exc) as exc_info:
            await adapter.chat(_req())

    if expected_exc is RateLimitError:
        assert isinstance(exc_info.value, RateLimitError)
        assert exc_info.value.retry_after_s == 7.0


async def test_gemini_uses_header_not_url_key_and_parses_usage() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["key_header"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-3.6-flash",
                "candidates": [
                    {
                        "content": {"parts": [{"text": '{"plan": []}', "thought": False}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 20,
                    "candidatesTokenCount": 8,
                    "totalTokenCount": 28,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GeminiAdapter(_gemini_cfg(), api_key="secret-gem", client=client)
        resp = await adapter.chat(_req(role="plan"))

    assert "secret-gem" not in str(captured["url"])
    assert "key=" not in str(captured["url"])
    assert captured["key_header"] == "secret-gem"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["systemInstruction"] == {"parts": [{"text": "Respond in JSON."}]}
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert resp.content == '{"plan": []}'
    assert resp.usage.total_tokens == 28
    assert resp.cost_usd == 0.0


async def test_discovery_filters_non_chat_and_paid_models() -> None:
    def groq_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "openai/gpt-oss-20b", "context_length": 131072},
                    {"id": "meta-llama/llama-prompt-guard-2-22m"},
                    {"id": "openai/gpt-oss-safeguard-20b"},
                ]
            },
        )

    def or_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "paid/model",
                        "pricing": {"prompt": "0.001", "completion": "0.002"},
                    },
                    {
                        "id": "vendor/free-chat:free",
                        "pricing": {"prompt": "0", "completion": "0"},
                        "context_length": 64000,
                    },
                    {
                        "id": "google/lyria-4",
                        "pricing": {"prompt": "0", "completion": "0"},
                    },
                ]
            },
        )

    def gem_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-3.6-flash",
                        "supportedGenerationMethods": ["generateContent"],
                        "inputTokenLimit": 1000000,
                    },
                    {
                        "name": "models/gemini-3.1-flash-image",
                        "supportedGenerationMethods": ["generateContent"],
                    },
                    {
                        "name": "models/text-embedding-004",
                        "supportedGenerationMethods": ["embedContent"],
                    },
                ]
            },
        )

    or_cfg = ProviderConfig(
        id="openrouter-free",
        adapter="openai_compat",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        model="openrouter/free",
        tier="small",
        roles=("decide",),
        priority=10,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(groq_handler)) as c:
        groq_models = await discover_models(_groq_cfg(), api_key="k", client=c)
    assert [m.model_id for m in groq_models] == ["openai/gpt-oss-20b"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(or_handler)) as c:
        or_models = await discover_models(or_cfg, api_key="k", client=c)
    assert [m.model_id for m in or_models] == ["vendor/free-chat:free"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(gem_handler)) as c:
        gem_models = await discover_models(_gemini_cfg(), api_key="k", client=c)
    assert [m.model_id for m in gem_models] == ["gemini-3.6-flash"]


async def test_ledger_records_calls_errors_and_enforces_zero_cost(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    ledger = CallLedger(db_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OpenAICompatAdapter(_groq_cfg(), api_key="test-key", client=client)
        resp = await adapter.chat(_req(json_mode=False))

    ledger.record_success(resp, role="decide")
    ledger.record_error(
        request_id="req-err",
        provider="groq-small",
        model="openai/gpt-oss-20b",
        role="decide",
        latency_ms=42.0,
        error_type="RateLimitError",
    )

    entries = ledger.list_entries()
    assert len(entries) == 2
    assert entries[0].status == "ok"
    assert entries[0].total_tokens == 8
    assert entries[1].status == "error"
    assert entries[1].error_type == "RateLimitError"
    assert ledger.total_cost_usd() == 0.0

    stats = ledger.summary_by_provider()
    assert len(stats) == 1
    assert stats[0].calls == 2
    assert stats[0].ok_calls == 1
    assert stats[0].error_calls == 1
    assert stats[0].total_tokens == 8

    conn = sqlite3.connect(db_path)
    try:
        with conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO llm_call_ledger (
                    ts_utc, request_id, provider, model, role,
                    prompt_tokens, completion_tokens, total_tokens,
                    latency_ms, status, error_type, cost_usd
                ) VALUES ('2026-12-20T00:00:00+00:00', 'bad', 'p', 'm', 'decide',
                          1, 1, 2, 1.0, 'ok', NULL, 0.05)
                """
            )
    finally:
        conn.close()

    # Verify Windows releases all SQLite/WAL file handles cleanly on delete
    deletable_dir = tmp_path / "removable"
    deletable_ledger = CallLedger(deletable_dir / "temp.db")
    deletable_ledger.record_error(
        request_id="req-close",
        provider="mock",
        model="mock-v1",
        role="decide",
        latency_ms=1.0,
        error_type="Test",
    )
    shutil.rmtree(deletable_dir)
    assert not deletable_dir.exists()