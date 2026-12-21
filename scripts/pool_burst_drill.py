"""POOL-10 / R14 burst drill harness: 20 parallel calls through ModelRouter buckets."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from merlin.pool import (
    AllProvidersFailedError,
    CallLedger,
    ChatMessage,
    ChatRequest,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
    RateLimits,
    load_pool_config,
)


def _build_mock_router(db_path: Path, calls: int) -> ModelRouter:
    steps = [MockStep(content='{"ok": true}', prompt_tokens=10, completion_tokens=5)] * calls
    cfg = PoolConfig(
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
                id="mock-burst-a",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-a",
                tier="small",
                roles=("decide",),
                priority=1,
                limits=RateLimits(rpm=10, rpd=100, tpm=8000),
            ),
            ProviderConfig(
                id="mock-burst-b",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-b",
                tier="small",
                roles=("decide",),
                priority=2,
                limits=RateLimits(rpm=10, rpd=100, tpm=8000),
            ),
        ),
    )
    adapters = {
        "mock-burst-a": DeterministicMockProvider(
            steps, provider_id="mock-burst-a", model="mock-a"
        ),
        "mock-burst-b": DeterministicMockProvider(
            steps, provider_id="mock-burst-b", model="mock-b"
        ),
    }
    return ModelRouter(cfg, CallLedger(db_path), adapters=adapters, max_bucket_wait_s=5.0)


async def run_burst_drill(
    *,
    mode: str,
    calls: int,
    role: str,
    db_path: Path,
    max_wait_s: float,
) -> dict[str, Any]:
    if mode == "mock":
        router = _build_mock_router(db_path, calls)
    else:
        load_dotenv()
        router = ModelRouter(load_pool_config(), CallLedger(db_path), max_bucket_wait_s=max_wait_s)

    t0 = time.perf_counter()
    succeeded = 0
    failed = 0
    unhandled_429 = 0
    cascade_hops = 0
    by_provider: Counter[str] = Counter()
    errors: list[str] = []

    async def _one(idx: int) -> None:
        nonlocal succeeded, failed, unhandled_429, cascade_hops
        req = ChatRequest(
            messages=(ChatMessage(role="user", content=f"Reply OK (burst #{idx})."),),
            role=role,  # type: ignore[arg-type]
            request_id=f"burst-{idx:02d}",
            max_tokens=32,
        )
        try:
            trace = await router.chat_with_trace(req)
            succeeded += 1
            cascade_hops += len(trace.hops)
            by_provider[trace.response.provider] += 1
        except AllProvidersFailedError as exc:
            failed += 1
            msg = str(exc)
            if "429" in msg or "RateLimitError" in msg:
                unhandled_429 += 1
            errors.append(msg)

    await asyncio.gather(*(_one(i) for i in range(calls)))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "mode": mode,
        "calls": calls,
        "role": role,
        "succeeded": succeeded,
        "failed": failed,
        "unhandled_429": unhandled_429,
        "cascade_hops": cascade_hops,
        "by_provider": dict(by_provider),
        "total_cost_usd": router.ledger.total_cost_usd(),
        "elapsed_ms": elapsed_ms,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="POOL-10 parallel burst drill harness.")
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--calls", type=int, default=20)
    parser.add_argument("--role", default="decide")
    parser.add_argument("--max-wait-s", type=float, default=120.0)
    parser.add_argument("--db", type=Path, default=Path("artifacts/burst_drill.db"))
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    result = asyncio.run(
        run_burst_drill(
            mode=args.mode,
            calls=args.calls,
            role=args.role,
            db_path=args.db,
            max_wait_s=args.max_wait_s,
        )
    )
    rendered = json.dumps(result, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    sys.stdout.write(rendered + "\n")
    return 0 if result["unhandled_429"] == 0 and result["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))