"""POOL-01 unit and determinism tests (Doc 5 CT-POOL mock requirement)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from merlin.pool import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatUsage,
    DeterministicMockProvider,
    LLMProvider,
    MockStep,
    ProviderConfigError,
    RateLimitError,
    TransientProviderError,
    load_pool_config,
)


def test_default_providers_yaml_loads_and_respects_tier_ordering() -> None:
    cfg = load_pool_config()
    assert cfg.schema_version == 1
    assert cfg.role_to_tier["decide"] == "small"
    assert cfg.role_to_tier["plan"] == "large"
    assert cfg.role_to_tier["vision"] == "vision"

    small_providers = cfg.enabled_for_tier("small")
    assert small_providers
    priorities = [p.priority for p in small_providers]
    assert priorities == sorted(priorities)
    assert all(p.tier == "small" and p.enabled for p in small_providers)

    large_ids = [p.id for p in cfg.enabled_for_tier("large")]
    assert large_ids == ["gemini-flash", "groq-large"]

    assert [p.id for p in cfg.enabled_for_tier("vision")] == ["gemini-vision"]


def test_rejects_secret_like_api_key_env(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "providers.yaml"
    bad_yaml.write_text(
        """
schema_version: 1
role_to_tier:
  decide: small
  extract: small
  compact: small
  plan: large
  replan: large
  vision: vision
providers:
  - id: leak-test
    adapter: openai_compat
    base_url: https://example.com/v1
    api_key_env: gsk_not_an_env_var
    model: demo
    tier: small
    roles: [decide]
    priority: 1
""",
        encoding="utf-8",
    )
    with pytest.raises(ProviderConfigError, match="UPPER_SNAKE_CASE"):
        load_pool_config(bad_yaml)


def test_rejects_duplicate_provider_id_and_missing_role(tmp_path: Path) -> None:
    dup_yaml = tmp_path / "dup.yaml"
    dup_yaml.write_text(
        """
schema_version: 1
role_to_tier:
  decide: small
  extract: small
  compact: small
  plan: large
  replan: large
  vision: vision
providers:
  - id: same
    adapter: mock
    api_key_env: MOCK_KEY
    model: m1
    tier: small
    roles: [decide]
    priority: 1
  - id: same
    adapter: mock
    api_key_env: MOCK_KEY
    model: m2
    tier: small
    roles: [extract]
    priority: 2
""",
        encoding="utf-8",
    )
    with pytest.raises(ProviderConfigError, match="Duplicate provider id"):
        load_pool_config(dup_yaml)

    missing_yaml = tmp_path / "missing.yaml"
    missing_yaml.write_text(
        """
schema_version: 1
role_to_tier:
  decide: small
providers:
  - id: one
    adapter: mock
    api_key_env: MOCK_KEY
    model: m1
    tier: small
    roles: [decide]
    priority: 1
""",
        encoding="utf-8",
    )
    with pytest.raises(ProviderConfigError, match="missing required roles"):
        load_pool_config(missing_yaml)


def test_zero_cost_invariant_enforced_by_schema() -> None:
    with pytest.raises(ValidationError):
        ChatResponse(
            provider="groq-small",
            model="openai/gpt-oss-20b",
            content="hi",
            usage=ChatUsage(),
            latency_ms=10.0,
            request_id="req-1",
            cost_usd=0.01,
        )


async def test_mock_provider_satisfies_protocol_and_replays_20_scenarios_identically() -> None:
    steps = [
        MockStep(
            content=f'{{"step": {i}}}',
            prompt_tokens=100 + i,
            completion_tokens=20 + i,
            latency_ms=5.0 + i,
        )
        for i in range(20)
    ]
    requests = [
        ChatRequest(
            messages=(ChatMessage(role="user", content=f"task {i}"),),
            role="decide",
            request_id=f"req-{i:02d}",
            json_mode=True,
        )
        for i in range(20)
    ]

    run_a_provider = DeterministicMockProvider(steps)
    run_b_provider = DeterministicMockProvider(steps)
    assert isinstance(run_a_provider, LLMProvider)

    outputs_a = [(await run_a_provider.chat(req)).model_dump_json() for req in requests]
    outputs_b = [(await run_b_provider.chat(req)).model_dump_json() for req in requests]
    assert outputs_a == outputs_b
    assert len(run_a_provider.recorded_requests) == 20


async def test_mock_provider_raises_scripted_typed_errors() -> None:
    provider = DeterministicMockProvider(
        [
            MockStep(error=RateLimitError("429 burst", retry_after_s=2.5)),
            MockStep(error=TransientProviderError("503 upstream", status_code=503)),
        ]
    )
    req = ChatRequest(
        messages=(ChatMessage(role="user", content="ping"),),
        role="decide",
        request_id="err-1",
    )
    with pytest.raises(RateLimitError) as rl_exc:
        await provider.chat(req)
    assert rl_exc.value.retry_after_s == 2.5

    with pytest.raises(TransientProviderError) as tr_exc:
        await provider.chat(req)
    assert tr_exc.value.status_code == 503