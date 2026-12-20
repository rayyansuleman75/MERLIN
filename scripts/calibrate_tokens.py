"""Calibrates offline count_tokens() against live provider prompt_tokens (CT-CMPT #4)."""

from __future__ import annotations

import asyncio

import httpx
from dotenv import load_dotenv

from merlin.core.compact import CompactPageState, ElementRecord, render_compact_state
from merlin.pool import (
    ChatMessage,
    ChatRequest,
    GeminiAdapter,
    LLMProvider,
    OpenAICompatAdapter,
    ProviderConfig,
    Role,
    Tier,
    load_pool_config,
)


def _make_adapter(entry: ProviderConfig, client: httpx.AsyncClient) -> LLMProvider:
    if entry.adapter == "gemini":
        return GeminiAdapter(entry, client=client)
    if entry.adapter == "openai_compat":
        return OpenAICompatAdapter(entry, client=client)
    raise ValueError(f"Cannot calibrate adapter kind: {entry.adapter!r}")


async def _measure_provider(
    adapter: LLMProvider,
    role: Role,
    compact_text: str,
    estimated: int,
) -> tuple[str, int, float]:
    base_req = ChatRequest(
        messages=(ChatMessage(role="user", content="ok"),),
        role=role,
        request_id=f"cal-base-{adapter.provider_id}",
        max_tokens=16,
    )
    full_req = ChatRequest(
        messages=(ChatMessage(role="user", content=compact_text),),
        role=role,
        request_id=f"cal-full-{adapter.provider_id}",
        max_tokens=16,
    )
    base_resp = await adapter.chat(base_req)
    full_resp = await adapter.chat(full_req)
    actual_delta = full_resp.usage.prompt_tokens - base_resp.usage.prompt_tokens
    err_pct = ((estimated - actual_delta) / max(1, actual_delta)) * 100.0
    print(
        f"[{adapter.provider_id} / {adapter.model}] "
        f"est={estimated} actual_delta={actual_delta} err={err_pct:+.1f}%"
    )
    return adapter.provider_id, actual_delta, err_pct


async def main() -> int:
    load_dotenv()
    cfg = load_pool_config()

    # Large ~40-element compact state so per-call chat framing overhead is small
    elements = tuple(
        ElementRecord(
            role="input" if i % 3 == 0 else "button",
            label=f"Customer Field Or Action Control {i:02d}",
            value=f"sample-{i}" if i % 3 == 0 else None,
            required=(i % 6 == 0),
        )
        for i in range(40)
    )
    rendered = render_compact_state(
        CompactPageState(
            title="Calibration Page",
            url="https://portal.example/calibration",
            mode="dom",
            elements=elements,
            window_metadata=(("footer", "Session expires in 12:41"),),
        )
    )

    tier_roles: tuple[tuple[Tier, Role], ...] = (("small", "decide"), ("large", "plan"))
    targets: list[tuple[ProviderConfig, Role]] = []
    for tier, role in tier_roles:
        candidates = [p for p in cfg.enabled_for_tier(tier) if p.adapter != "mock"]
        if candidates:
            targets.append((candidates[0], role))
    if not targets:
        raise RuntimeError("No enabled live providers found in providers.yaml")

    transport = httpx.AsyncHTTPTransport(retries=2)
    async with httpx.AsyncClient(transport=transport, timeout=45.0) as client:
        results = [
            await _measure_provider(
                _make_adapter(entry, client),
                role,
                rendered.text,
                rendered.token_count,
            )
            for entry, role in targets
        ]
    return 0 if all(abs(err) <= 10.0 for _, _, err in results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))