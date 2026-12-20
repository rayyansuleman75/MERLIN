"""Zero-quota provider catalog check and optional single-call live smoke (POOL-02..04)."""

from __future__ import annotations

import argparse
import asyncio
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from merlin.pool import (
    CallLedger,
    ChatMessage,
    ChatRequest,
    GeminiAdapter,
    OpenAICompatAdapter,
    PoolError,
    discover_models,
    load_pool_config,
)


async def run(live_smoke: bool, only_provider: str | None, override_model: str | None) -> int:
    load_dotenv()
    cfg = load_pool_config()

    seen_endpoints: set[tuple[str, str]] = set()
    print("=== Zero-Quota Discovery (GET /models — 0 tokens, 0 RPD) ===")
    for entry in cfg.providers:
        key = (entry.adapter, entry.base_url or "")
        if key in seen_endpoints:
            continue
        seen_endpoints.add(key)
        try:
            models = await discover_models(entry)
        except PoolError as exc:
            print(f"[FAIL] {entry.id} ({entry.adapter}): {exc}")
            continue
        ids = {m.model_id for m in models}
        configured = [p.model for p in cfg.providers if (p.adapter, p.base_url or "") == key]
        print(f"[OK] {entry.adapter} ({entry.base_url}): {len(models)} usable free models")
        for cid in sorted(set(configured)):
            status = "FOUND" if cid in ids else "MISSING — update providers.yaml!"
            print(f"     configured: {cid} -> {status}")
        if entry.adapter == "gemini":
            flash = [m.model_id for m in models if "flash" in m.model_id.lower()]
            print(f"     available flash candidates: {flash[:12]}")
        elif "openrouter.ai" in (entry.base_url or ""):
            print(f"     sample free models: {[m.model_id for m in models[:10]]}")
        else:
            print(f"     available chat models: {[m.model_id for m in models[:12]]}")

    if not live_smoke:
        return 0

    print("\n=== Live Smoke (1 call Groq + 1 call Gemini -> SQLite ledger) ===")
    with tempfile.TemporaryDirectory() as tmp:
        ledger = CallLedger(Path(tmp) / "smoke_ledger.db")
        target_ids = (only_provider,) if only_provider else ("groq-small", "gemini-flash")
        targets = [p for p in cfg.providers if p.id in target_ids]
        exit_code = 0
        for raw_entry in targets:
            entry = (
                raw_entry.model_copy(update={"model": override_model})
                if override_model
                else raw_entry
            )
            req = ChatRequest(
                messages=(
                    ChatMessage(role="system", content="Reply with a short JSON object."),
                    ChatMessage(role="user", content='Return {"status": "ok"}.'),
                ),
                role="decide" if entry.tier == "small" else "plan",
                request_id=f"smoke-{entry.id}",
                json_mode=True,
                max_tokens=512,
            )
            adapter = (
                GeminiAdapter(entry)
                if entry.adapter == "gemini"
                else OpenAICompatAdapter(entry)
            )
            try:
                resp = await adapter.chat(req)
                ledger.record_success(resp, role=req.role)
                print(
                    f"[PASS] {entry.id} ({resp.model}) | {resp.latency_ms:.0f} ms | "
                    f"tokens={resp.usage.total_tokens} | content={resp.content!r}"
                )
            except PoolError as exc:
                ledger.record_error(
                    request_id=req.request_id,
                    provider=entry.id,
                    model=entry.model,
                    role=req.role,
                    latency_ms=0.0,
                    error_type=type(exc).__name__,
                )
                print(f"[FAIL] {entry.id}: {type(exc).__name__}: {exc}")
                exit_code = 1

        print("Ledger summary:", ledger.summary_by_provider())
        print("Total cost USD:", ledger.total_cost_usd())
        return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description="MERLIN model pool discovery & smoke runner")
    parser.add_argument(
        "--live-smoke",
        action="store_true",
        help="Spend 1 call on groq-small and 1 call on gemini-flash, logged to temp SQLite ledger.",
    )
    parser.add_argument(
        "--provider",
        default=None,
        help="Optional provider id filter for --live-smoke (e.g. gemini-flash).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model id override for --live-smoke testing.",
    )
    args = parser.parse_args()
    return asyncio.run(
        run(live_smoke=args.live_smoke, only_provider=args.provider, override_model=args.model)
    )


if __name__ == "__main__":
    raise SystemExit(main())