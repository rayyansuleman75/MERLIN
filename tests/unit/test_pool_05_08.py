"""Unit tests for POOL-05 routing, POOL-06 cascade/cooldown, POOL-07 buckets, POOL-08 JSON."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic import BaseModel

from merlin.pool import (
    AllProvidersFailedError,
    AsyncProviderBucket,
    BucketRegistry,
    CallLedger,
    ChatMessage,
    ChatRequest,
    DeterministicMockProvider,
    MalformedOutputError,
    MockStep,
    ModelRouter,
    ModelUnavailableError,
    PoolConfig,
    ProviderConfig,
    RateLimitError,
    RateLimits,
    TransientProviderError,
    chat_json,
    chat_structured,
)


def _test_config() -> PoolConfig:
    return PoolConfig(
        role_to_tier={
            "decide": "small",
            "extract": "small",
            "compact": "small",
            "plan": "large",
            "replan": "large",
            "vision": "vision",
        },
        providers=(
            ProviderConfig(
                id="small-a",
                adapter="mock",
                api_key_env="KEY_A",
                model="m-small-a",
                tier="small",
                roles=("decide",),
                priority=1,
            ),
            ProviderConfig(
                id="small-b",
                adapter="mock",
                api_key_env="KEY_B",
                model="m-small-b",
                tier="small",
                roles=("decide",),
                priority=2,
            ),
            ProviderConfig(
                id="large-a",
                adapter="mock",
                api_key_env="KEY_L",
                model="m-large-a",
                tier="large",
                roles=("plan",),
                priority=1,
            ),
            ProviderConfig(
                id="vision-a",
                adapter="mock",
                api_key_env="KEY_V",
                model="m-vision-a",
                tier="vision",
                roles=("vision",),
                priority=1,
            ),
        ),
    )


def _req(role: str = "decide", req_id: str = "r1") -> ChatRequest:
    return ChatRequest(
        messages=(ChatMessage(role="user", content="hello"),),
        role=role,  # type: ignore[arg-type]
        request_id=req_id,
    )


async def test_bucket_enforces_sliding_rpm_window_and_rpd_limit() -> None:
    now = 0.0
    slept: list[float] = []

    def clock() -> float:
        return now

    async def sleeper(dt: float) -> None:
        nonlocal now
        slept.append(dt)
        now = max(now, now + dt)

    bucket = AsyncProviderBucket(
        "test",
        RateLimits(rpm=3, rpd=5),
        window_s=10.0,
        day_s=100.0,
        clock=clock,
        sleeper=sleeper,
    )

    waits = [await bucket.acquire() for _ in range(5)]
    assert waits[:3] == [0.0, 0.0, 0.0]
    assert waits[3] == pytest.approx(10.0)
    assert waits[4] == pytest.approx(0.0)
    assert slept == [10.0]

    with pytest.raises(RateLimitError, match="daily RPD limit"):
        await bucket.acquire()


async def test_bucket_tpm_refills_and_spaces_concurrent_calls() -> None:
    now = 0.0

    def clock() -> float:
        return now

    async def sleeper(dt: float) -> None:
        nonlocal now
        if now < now + dt:
            now += dt

    bucket = AsyncProviderBucket(
        "tpm-test",
        RateLimits(tpm=600),
        window_s=60.0,
        clock=clock,
        sleeper=sleeper,
    )
    w1 = await bucket.acquire(est_tokens=600)
    w2 = await bucket.acquire(est_tokens=300)
    assert w1 == 0.0
    assert w2 == pytest.approx(30.0)

    with pytest.raises(RateLimitError, match="exceeds TPM"):
        await bucket.acquire(est_tokens=601)


async def test_router_cascades_and_caches_cooldown_across_calls(tmp_path: Path) -> None:
    cfg = _test_config()
    ledger = CallLedger(tmp_path / "ledger.db")
    clock_t = [100.0]

    mock_a = DeterministicMockProvider(
        [MockStep(error=ModelUnavailableError("404 retired"))],
        provider_id="small-a",
        model="m-small-a",
    )
    mock_b = DeterministicMockProvider(
        [
            MockStep(content="ok-1", prompt_tokens=10, completion_tokens=5),
            MockStep(content="ok-2", prompt_tokens=10, completion_tokens=5),
        ],
        provider_id="small-b",
        model="m-small-b",
    )
    router = ModelRouter(
        cfg,
        ledger,
        adapters={"small-a": mock_a, "small-b": mock_b},
        clock=lambda: clock_t[0],
    )

    trace1 = await router.chat_with_trace(_req("decide", "r1"))
    assert trace1.response.provider == "small-b"
    assert len(trace1.hops) == 1
    assert trace1.hops[0].error_type == "ModelUnavailableError"

    # Second call skips dead small-a without calling its adapter again
    trace2 = await router.chat_with_trace(_req("decide", "r2"))
    assert trace2.response.provider == "small-b"
    assert trace2.hops[0].error_type == "CooldownActive"
    assert len(mock_a.recorded_requests) == 1


async def test_router_raises_all_providers_failed_when_tier_exhausted(tmp_path: Path) -> None:
    cfg = _test_config()
    ledger = CallLedger(tmp_path / "ledger.db")
    mock_a = DeterministicMockProvider(
        [MockStep(error=TransientProviderError("503", status_code=503))],
        provider_id="small-a",
        model="m-small-a",
    )
    mock_b = DeterministicMockProvider(
        [MockStep(error=RateLimitError("429", retry_after_s=5.0))],
        provider_id="small-b",
        model="m-small-b",
    )
    router = ModelRouter(cfg, ledger, adapters={"small-a": mock_a, "small-b": mock_b})

    with pytest.raises(AllProvidersFailedError) as exc_info:
        await router.chat(_req("decide", "r-fail"))
    assert len(exc_info.value.attempts) == 2
    assert len(ledger.list_entries()) == 2


async def test_structured_helper_validates_pydantic_and_repairs_fenced_or_bad_json(
    tmp_path: Path,
) -> None:
    class PlanStub(BaseModel):
        goal: str
        steps: int

    cfg = _test_config()
    ledger = CallLedger(tmp_path / "ledger.db")
    mock_large = DeterministicMockProvider(
        [
            MockStep(content="```json\n{\"goal\": \"test\"}\n```", prompt_tokens=10),
            MockStep(content='{"goal": "test", "steps": 3}', prompt_tokens=15, completion_tokens=8),
            MockStep(content="still not json"),
            MockStep(content="still broken"),
        ],
        provider_id="large-a",
        model="m-large-a",
    )
    router = ModelRouter(cfg, ledger, adapters={"large-a": mock_large})

    model_obj, resp = await chat_structured(router, _req("plan", "s1"), PlanStub)
    assert model_obj == PlanStub(goal="test", steps=3)
    assert resp.request_id == "s1:repair"

    with pytest.raises(MalformedOutputError, match="after 1 repair retry"):
        await chat_json(router, _req("plan", "s2"))


async def test_bucket_registry_max_wait_rejects_excessive_queue(tmp_path: Path) -> None:
    cfg = _test_config()
    reg = BucketRegistry.from_config(cfg)
    assert reg.get("small-a").provider_id == "small-a"

    tight = AsyncProviderBucket("tight", RateLimits(rpm=1), window_s=60.0)
    await tight.acquire()
    with pytest.raises(RateLimitError, match="exceeds max_wait_s"):
        await tight.acquire(max_wait_s=0.05)

    # Confirm empty content triggers quality-fail cascade across providers
    ledger = CallLedger(tmp_path / "empty.db")
    mock_a = DeterministicMockProvider([MockStep(content="   ")], provider_id="small-a")
    mock_b = DeterministicMockProvider([MockStep(content="valid")], provider_id="small-b")
    router = ModelRouter(cfg, ledger, adapters={"small-a": mock_a, "small-b": mock_b})
    resp = await router.chat(_req("decide", "r-empty"))
    assert resp.provider == "small-b"
    await asyncio.sleep(0)