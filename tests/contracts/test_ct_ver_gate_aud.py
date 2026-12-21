"""Contract tests for CT-VER, CT-GATE (INV-4), and CT-AUD (INV-1, INV-6)."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from merlin.core.audit import AuditStore
from merlin.core.gates import EvidencePack, GateDecision, GateQueue, GateRequest
from merlin.core.verify import ObservationContext, UrlContainsSpec, poll_postcondition


async def test_ct_ver_async_poll_verifies_spa_within_10s_at_250ms() -> None:
    """CT-VER #2: Polls @250ms using deterministic clock and succeeds within <=10s."""
    now = 0.0
    calls = 0

    def vclock() -> float:
        return now

    async def vsleeper(dt: float) -> None:
        nonlocal now
        now += dt

    async def probe() -> ObservationContext:
        nonlocal calls
        calls += 1
        # Simulate SPA updating URL on the 5th poll (~1.0s elapsed)
        return ObservationContext(url="portal://app/done" if calls >= 5 else "portal://app/wait")

    res = await poll_postcondition(
        UrlContainsSpec(substring="/done"),
        probe,
        poll_interval_s=0.25,
        timeout_s=10.0,
        clock=vclock,
        sleeper=vsleeper,
    )
    assert res.passed is True
    assert res.attempts == 5
    assert res.elapsed_ms == pytest.approx(1000.0)

    # Confirm timeout failure path reports cleanly at 10.0s
    calls = -1000
    fail_res = await poll_postcondition(
        UrlContainsSpec(substring="/never"),
        probe,
        poll_interval_s=0.25,
        timeout_s=10.0,
        clock=vclock,
        sleeper=vsleeper,
    )
    assert fail_res.passed is False
    assert "timeout after 10.00s" in fail_res.reason


async def test_ct_gate_inv4_blocks_indefinitely_and_never_times_out_into_execution(
    tmp_path: Path,
) -> None:
    """CT-GATE INV-4: Unanswered gate stays GATE_WAIT even after external timeout expires."""
    queue = GateQueue(tmp_path / "gates.db")
    queue.open_gate(
        GateRequest(
            gate_id="inv4-gate",
            run_id="run-inv4",
            step_index=1,
            kind="G1",
            evidence=EvidencePack(intended_action="click(9)", reason="Irreversible submit"),
        )
    )

    waiter = asyncio.create_task(queue.wait_for_decision("inv4-gate"))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(waiter), timeout=0.05)

    assert not waiter.done()
    assert queue.get_gate("inv4-gate").status == "GATE_WAIT"

    # Only an explicit decision releases execution
    queue.submit_decision(
        GateDecision(gate_id="inv4-gate", outcome="abort", decided_by="op", channel="cli")
    )
    decision = await waiter
    assert decision.outcome == "abort"
    assert queue.get_gate("inv4-gate").status == "DECIDED"


def test_ct_aud_complete_record_and_inv6_detects_tampered_step(tmp_path: Path) -> None:
    """CT-AUD / INV-6: Complete run record + out-of-band DB mutation detected by hash chain."""
    db_path = tmp_path / "audit.db"
    store = AuditStore(db_path)
    store.start_run(run_id="pilot-1", task_text="sample task", plan_json='{"nodes":[]}')
    s0 = store.append_step(
        run_id="pilot-1",
        step_index=0,
        compact_state="[PAGE] title=\"t\" mode=dom",
        action_json='{"verb":"navigate","url":"app://home"}',
        result_json='{"success":true}',
        verify_json='{"passed":true}',
    )
    store.append_step(
        run_id="pilot-1",
        step_index=1,
        compact_state="[PAGE] title=\"t\" mode=dom",
        action_json='{"verb":"click","n":1}',
        result_json='{"success":true}',
        verify_json='{"passed":true}',
        irreversible=True,
        gate_id="g-p1",
    )
    store.record_gate_decision(
        gate_id="g-p1",
        run_id="pilot-1",
        step_index=1,
        kind="G1",
        outcome="approve",
        decided_by="op",
        channel="cli",
        decided_ts_utc="2026-12-21T00:00:00+00:00",
        evidence_json="{}",
    )
    store.record_llm_call(
        run_id="pilot-1",
        step_index=0,
        request_id="req-1",
        provider="mock",
        model="mock-v1",
        role="plan",
        total_tokens=120,
        latency_ms=42.0,
    )
    store.finish_run(run_id="pilot-1", status="COMPLETED", report_json='{"ok":true}')

    record = store.get_run_record("pilot-1")
    assert len(record.steps) == 2
    assert len(record.gates) == 1
    assert len(record.llm_calls) == 1
    assert record.cost_usd == 0.0
    assert store.count_ungated_irreversible() == 0
    assert store.verify_run_integrity("pilot-1").valid is True

    # Simulate an attacker dropping append-only trigger and mutating historical step 0
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("DROP TRIGGER trg_audit_steps_no_update")
            conn.execute(
                "UPDATE audit_steps SET action_json = '{\"verb\":\"fail\"}' WHERE seq = ?",
                (s0.seq,),
            )
    finally:
        conn.close()

    report = store.verify_run_integrity("pilot-1")
    assert report.valid is False
    assert report.broken_seq == s0.seq
    assert "entry_hash mismatch" in report.reason