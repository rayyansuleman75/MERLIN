"""CT-POOL contract suite encoding Doc 1 FS-15/§6.9 and Doc 5 §4.1."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from merlin.pool import (
    BucketRegistry,
    CallLedger,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    DeterministicMockProvider,
    MalformedOutputError,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
    RateLimitError,
    RateLimits,
    build_default_adapter,
    chat_json,
    load_pool_config,
)


def _contract_config() -> PoolConfig:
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
                id="p-small-1",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="small-m1",
                tier="small",
                roles=("decide", "extract", "compact"),
                priority=1,
                limits=RateLimits(rpm=5),
            ),
            ProviderConfig(
                id="p-small-2",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="small-m2",
                tier="small",
                roles=("decide", "extract"),
                priority=2,
                limits=RateLimits(rpm=5),
            ),
            ProviderConfig(
                id="p-large-1",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="large-m1",
                tier="large",
                roles=("plan", "replan"),
                priority=1,
                limits=RateLimits(rpm=5),
            ),
            ProviderConfig(
                id="p-vision-1",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="vision-m1",
                tier="vision",
                roles=("vision",),
                priority=1,
            ),
        ),
    )


def test_ct_pool_adding_provider_via_yaml_needs_no_code_or_kernel_edits(tmp_path: Path) -> None:
    """CT-POOL #1: Adding provider #4 via config-only change works with zero core/ edits."""
    yaml_text = Path(__file__).resolve().parents[2].joinpath(
        "merlin/pool/providers.yaml"
    ).read_text(encoding="utf-8")
    extended_yaml = yaml_text + (
        "\n  - id: provider-four-yaml\n"
        "    adapter: openai_compat\n"
        "    base_url: https://api.example.invalid/v1\n"
        "    api_key_env: EXAMPLE_FOUR_KEY\n"
        "    model: example/small-v4\n"
        "    tier: small\n"
        "    roles: [decide]\n"
        "    priority: 99\n"
        "    enabled: true\n"
        "    limits:\n"
        "      rpm: 12\n"
    )
    cfg_path = tmp_path / "providers_extended.yaml"
    cfg_path.write_text(extended_yaml, encoding="utf-8")
    cfg = load_pool_config(cfg_path)
    added = next(p for p in cfg.providers if p.id == "provider-four-yaml")
    adapter = build_default_adapter(added)
    assert adapter.provider_id == "provider-four-yaml"
    assert adapter.model == "example/small-v4"
    assert cfg.enabled_for_tier("small")[-1].id == "provider-four-yaml"


async def test_ct_pool_role_routing_and_ledger_fields(tmp_path: Path) -> None:
    """CT-POOL #2 & #5: decide/extract -> small, plan/replan -> large, ledger $0.00 complete."""
    cfg = _contract_config()
    ledger = CallLedger(tmp_path / "ct_routing.db")
    small_1 = DeterministicMockProvider(
        [
            MockStep(content="s1", prompt_tokens=11, completion_tokens=4, latency_ms=12.0),
            MockStep(content="s2", prompt_tokens=12, completion_tokens=5, latency_ms=14.0),
        ],
        provider_id="p-small-1",
        model="small-m1",
    )
    large_1 = DeterministicMockProvider(
        [
            MockStep(content="l1", prompt_tokens=50, completion_tokens=20, latency_ms=45.0),
            MockStep(content="l2", prompt_tokens=55, completion_tokens=25, latency_ms=48.0),
        ],
        provider_id="p-large-1",
        model="large-m1",
    )
    router = ModelRouter(cfg, ledger, adapters={"p-small-1": small_1, "p-large-1": large_1})

    for role in ("decide", "extract", "plan", "replan"):
        await router.chat(
            ChatRequest(
                messages=(ChatMessage(role="user", content=f"run {role}"),),
                role=role,
                request_id=f"ct-{role}",
            )
        )

    entries = ledger.list_entries()
    assert [(e.role, e.provider, e.model) for e in entries] == [
        ("decide", "p-small-1", "small-m1"),
        ("extract", "p-small-1", "small-m1"),
        ("plan", "p-large-1", "large-m1"),
        ("replan", "p-large-1", "large-m1"),
    ]
    assert all(e.total_tokens > 0 and e.latency_ms > 0.0 and e.cost_usd == 0.0 for e in entries)
    assert ledger.total_cost_usd() == 0.0


async def test_ct_pool_cascade_logs_hop_on_429(tmp_path: Path) -> None:
    """CT-POOL #3: Mock 429 cascades to next provider in tier with hop logged."""
    cfg = _contract_config()
    ledger = CallLedger(tmp_path / "ct_cascade.db")
    p1 = DeterministicMockProvider(
        [MockStep(error=RateLimitError("mock 429", retry_after_s=10.0))],
        provider_id="p-small-1",
        model="small-m1",
    )
    p2 = DeterministicMockProvider(
        [MockStep(content="fallback-ok", prompt_tokens=8, completion_tokens=3)],
        provider_id="p-small-2",
        model="small-m2",
    )
    router = ModelRouter(cfg, ledger, adapters={"p-small-1": p1, "p-small-2": p2})

    trace = await router.chat_with_trace(
        ChatRequest(
            messages=(ChatMessage(role="user", content="cascade me"),),
            role="decide",
            request_id="ct-429",
        )
    )
    assert trace.response.provider == "p-small-2"
    assert trace.response.content == "fallback-ok"
    assert len(trace.hops) == 1
    assert trace.hops[0].provider == "p-small-1"
    assert trace.hops[0].error_type == "RateLimitError"

    entries = ledger.list_entries()
    assert [(e.provider, e.status, e.error_type) for e in entries] == [
        ("p-small-1", "error", "RateLimitError"),
        ("p-small-2", "ok", None),
    ]


async def test_ct_pool_20_concurrent_calls_pass_without_bucket_violation(tmp_path: Path) -> None:
    """CT-POOL #4: 20 concurrent mock calls pass through buckets with zero violations."""
    cfg = _contract_config()
    ledger = CallLedger(tmp_path / "ct_burst.db")
    window_s = 60.0  # Real 60s window driven deterministically across 20 concurrent tasks

    now = 0.0
    waiters: list[tuple[float, asyncio.Event]] = []

    def vclock() -> float:
        return now

    async def vsleeper(dt: float) -> None:
        ev = asyncio.Event()
        waiters.append((now + dt, ev))
        await ev.wait()

    buckets = BucketRegistry.from_config(cfg, window_s=window_s, clock=vclock, sleeper=vsleeper)
    call_times: list[float] = []

    class RecordingMock(DeterministicMockProvider):
        async def chat(self, request: ChatRequest) -> ChatResponse:
            call_times.append(vclock())
            return await super().chat(request)

    p1 = RecordingMock(
        [MockStep(content=f"ok-{i}", prompt_tokens=5, completion_tokens=2) for i in range(20)],
        provider_id="p-small-1",
        model="small-m1",
    )
    router = ModelRouter(
        cfg,
        ledger,
        adapters={"p-small-1": p1},
        buckets=buckets,
        clock=vclock,
        max_bucket_wait_s=None,  # Queue all 20 calls instead of rejecting/cascading
    )

    tasks = [
        asyncio.create_task(
            router.chat(
                ChatRequest(
                    messages=(ChatMessage(role="user", content=f"burst {i}"),),
                    role="decide",
                    request_id=f"burst-{i:02d}",
                )
            )
        )
        for i in range(20)
    ]

    steps = 0
    while not all(t.done() for t in tasks):
        await asyncio.sleep(0)
        if all(t.done() for t in tasks):
            break
        steps += 1
        assert steps < 50, "Virtual clock exceeded expected wakeup rounds"
        assert waiters, "Incomplete tasks without scheduled bucket wakeups"
        waiters.sort(key=lambda item: item[0])
        now = max(now, waiters[0][0])
        while waiters and waiters[0][0] <= now:
            _, ev = waiters.pop(0)
            ev.set()

    responses = [await t for t in tasks]
    assert len(responses) == 20
    assert all(r.provider == "p-small-1" for r in responses)

    # Verify strict 60s sliding-window invariant across all 20 recorded executions (rpm=5)
    sorted_t = sorted(call_times)
    assert sorted_t == [0.0] * 5 + [60.0] * 5 + [120.0] * 5 + [180.0] * 5
    for idx, t_start in enumerate(sorted_t):
        in_window = [t for t in sorted_t[idx:] if t < t_start + window_s]
        assert len(in_window) <= 5


async def test_ct_pool_structured_output_repair_and_typed_failure(tmp_path: Path) -> None:
    """CT-POOL #6: Malformed JSON repaired once; second failure surfaces typed error."""
    cfg = _contract_config()
    ledger = CallLedger(tmp_path / "ct_json.db")
    p_large = DeterministicMockProvider(
        [
            MockStep(content="{not valid json", prompt_tokens=10, completion_tokens=5),
            MockStep(content='{"repaired": true}', prompt_tokens=15, completion_tokens=6),
            MockStep(content="{still bad 1", prompt_tokens=10, completion_tokens=4),
            MockStep(content="{still bad 2", prompt_tokens=12, completion_tokens=4),
        ],
        provider_id="p-large-1",
        model="large-m1",
    )
    router = ModelRouter(cfg, ledger, adapters={"p-large-1": p_large})

    parsed, resp = await chat_json(
        router,
        ChatRequest(
            messages=(ChatMessage(role="user", content="emit json"),),
            role="plan",
            request_id="ct-json-1",
        ),
    )
    assert parsed == {"repaired": True}
    assert resp.request_id == "ct-json-1:repair"

    with pytest.raises(MalformedOutputError):
        await chat_json(
            router,
            ChatRequest(
                messages=(ChatMessage(role="user", content="emit json 2"),),
                role="plan",
                request_id="ct-json-2",
            ),
        )


async def test_ct_pool_20_scripted_scenarios_deterministic() -> None:
    """CT-POOL #7: 20 scripted scenarios replay byte-identically."""
    steps = [
        MockStep(content=f'{{"n": {i}}}', prompt_tokens=10 + i, latency_ms=1.0)
        for i in range(20)
    ]
    reqs = [
        ChatRequest(
            messages=(ChatMessage(role="user", content=f"s-{i}"),),
            role="decide",
            request_id=f"det-{i:02d}",
        )
        for i in range(20)
    ]
    a = DeterministicMockProvider(steps)
    b = DeterministicMockProvider(steps)
    assert [(await a.chat(r)).model_dump_json() for r in reqs] == [
        (await b.chat(r)).model_dump_json() for r in reqs
    ]