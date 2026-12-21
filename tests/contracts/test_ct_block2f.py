"""Contract tests for PR #21: VER-03/04, KRN-03, GATE-02..04/07, PLN-04..06."""

from __future__ import annotations

import asyncio
import inspect
import json
import random
import time
from pathlib import Path
from typing import Any

import pytest

from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.dsl import Action, ClickAction, ResultEnvelope
from merlin.core.gates import (
    BatchItem,
    BatchManifest,
    GateDecision,
    GateQueue,
    build_g1_request,
    build_g2_request,
    build_g3_request,
    build_g5_captcha_request,
    extract_g5_human_answer,
    resolve_g2_release,
)
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep, RunPlan
from merlin.core.planning.planner import (
    clarify_if_ambiguous,
    detect_task_ambiguities,
    replan_failed_branch,
)
from merlin.core.planning.registry import load_tool_registry
from merlin.core.planning.scheduler import execute_dag_parallel
from merlin.core.planning.validator import DagNode, DagPlan
from merlin.core.verify import VerificationResult, run_failure_ladder
from merlin.pool import (
    CallLedger,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)


async def test_ct_ver03_failure_ladder_walks_and_logs_every_hop() -> None:
    """CT-VER #3: retry <=2 w/ backoff -> escalate -> replan, every hop logged."""
    sleeps: list[float] = []

    async def _sleep(s: float) -> None:
        sleeps.append(s)

    async def _fail_attempt(i: int) -> VerificationResult:
        return VerificationResult(passed=False, kind="url_contains", reason=f"miss-{i}")

    async def _esc(_r: VerificationResult) -> VerificationResult:
        return VerificationResult(passed=False, kind="ocr", reason="still-missing")

    async def _replan(_r: VerificationResult, hops: tuple[Any, ...]) -> bool:
        assert any(h.stage == "retry" for h in hops)
        assert any(h.stage == "escalate" for h in hops)
        return True

    outcome = await run_failure_ladder(
        _fail_attempt,
        max_retries=2,
        backoff_base_s=0.1,
        escalate_fn=_esc,
        replan_fn=_replan,
        sleeper=_sleep,
    )
    assert outcome.passed is False
    assert outcome.final_stage == "replan"
    assert [h.stage for h in outcome.hops] == ["retry", "retry", "escalate", "replan"]
    assert sleeps == pytest.approx([0.1, 0.2])


async def test_ct_ver04_unverifiable_action_gates_when_enabled(tmp_path: Path) -> None:
    """VER-04: Non-irreversible step without postcondition triggers ask_user gate."""
    db_path = tmp_path / "ver04.db"
    audit = AuditStore(db_path)
    gates = GateQueue(db_path)
    ckpts = CheckpointStore(db_path)
    kill = KillSwitch()

    async def _perceive() -> CompactPageState:
        return CompactPageState(
            title="Test", mode="dom", elements=(ElementRecord(role="button", label="Go"),)
        )

    async def _decide(_s: PlanStep, _r: RenderedCompactState) -> Action:
        return ClickAction(n=1)

    async def _act(action: Action, idx: int) -> ResultEnvelope:
        return ResultEnvelope(action_id=f"a-{idx}", verb=action.verb, success=True, latency_ms=1.0)

    async def _probe() -> Any:
        from merlin.core.verify import ObservationContext

        return ObservationContext()

    loop = KernelLoop(
        audit_store=audit,
        gate_queue=gates,
        checkpoint_store=ckpts,
        kill_switch=kill,
        perceive=_perceive,
        decide=_decide,
        act=_act,
        probe=_probe,
        require_postcondition=True,
    )
    plan = RunPlan(
        plan_id="p-ver04",
        task_text="unverifiable step",
        steps=(PlanStep(step_index=0, description="no expect", action=ClickAction(n=1)),),
    )

    async def _approve() -> None:
        while not gates.list_pending():
            await asyncio.sleep(0.01)
        req = gates.list_pending()[0].request
        assert "FR-VER-04" in req.evidence.reason
        gates.submit_decision(
            GateDecision(
                gate_id=req.gate_id, outcome="approve", decided_by="op", channel="cli"
            )
        )

    t = asyncio.create_task(_approve())
    report = await loop.execute_plan(run_id="r-ver04", plan=plan)
    await t
    assert report.status == "COMPLETED"
    assert audit.get_run_record("r-ver04").steps[0].gate_id is not None


async def test_ct_krn03_resume_fuzz_20_random_kills_idempotent(tmp_path: Path) -> None:
    """CT-KRN #3 (R13): Kill at 20 random steps -> resume never re-executes 1..N-1."""
    rng = random.Random(42)
    kill_positions = [rng.randint(0, 18) for _ in range(20)]
    steps = tuple(
        PlanStep(step_index=i, description=f"step {i}", action=ClickAction(n=1))
        for i in range(20)
    )
    plan = RunPlan(plan_id="fuzz-20", task_text="20-step batch", steps=steps)

    for round_idx, kill_at in enumerate(kill_positions):
        db_path = tmp_path / f"fuzz_{round_idx}.db"
        audit = AuditStore(db_path)
        gates = GateQueue(db_path)
        ckpts = CheckpointStore(db_path)
        kill = KillSwitch()
        executed: list[int] = []

        async def _perceive() -> CompactPageState:
            return CompactPageState(
                title="Batch", mode="dom", elements=(ElementRecord(role="button", label="Next"),)
            )

        async def _decide(_s: PlanStep, _r: RenderedCompactState) -> Action:
            return ClickAction(n=1)

        async def _act(
            action: Action,
            idx: int,
            *,
            _exec: list[int] = executed,
            _kill: KillSwitch = kill,
            _stop: int = kill_at,
        ) -> ResultEnvelope:
            _exec.append(idx)
            if idx == _stop and not _kill.is_triggered():
                _kill.trigger(reason="fuzz kill")
            return ResultEnvelope(
                action_id=f"s-{idx}", verb=action.verb, success=True, latency_ms=0.5
            )

        async def _probe() -> Any:
            from merlin.core.verify import ObservationContext

            return ObservationContext()

        loop = KernelLoop(
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=ckpts,
            kill_switch=kill,
            perceive=_perceive,
            decide=_decide,
            act=_act,
            probe=_probe,
        )
        run_id = f"r-fuzz-{round_idx}"
        halted = await loop.execute_plan(run_id=run_id, plan=plan)
        assert halted.status == "HALTED"
        assert executed == list(range(kill_at + 1))

        # Reset kill switch and resume idempotently from checkpoint
        kill.reset()
        resumed = await loop.resume_plan(run_id=run_id, plan=plan)
        assert resumed.status == "COMPLETED"
        assert executed == list(range(20)), f"Round {round_idx} kill_at={kill_at}: {executed}"
        assert audit.verify_run_integrity(run_id).valid is True


async def test_ct_gate_g1_g2_g3_g5_and_inv4_audit(tmp_path: Path) -> None:
    """CT-GATE: G1/G2 (20-row manifest), G3, G5 CAPTCHA handoff, and INV-4 audit."""
    sig = inspect.signature(GateQueue.wait_for_decision)
    assert "timeout" not in sig.parameters

    db_path = tmp_path / "gates.db"
    audit = AuditStore(db_path)
    audit.start_run(run_id="r-gate", task_text="gate suite", plan_json="{}")
    gates = GateQueue(
        db_path,
        on_decision=lambda req, dec: audit.record_gate_decision(
            gate_id=req.gate_id,
            run_id=req.run_id,
            step_index=req.step_index,
            kind=req.kind,
            outcome=dec.outcome,
            decided_by=dec.decided_by,
            channel=dec.channel,
            decided_ts_utc=dec.decided_ts_utc,
            evidence_json=req.evidence.model_dump_json(),
            note=dec.note,
        ),
    )

    g1 = build_g1_request(
        gate_id="g1-1",
        run_id="r-gate",
        step_index=0,
        intended_action='{"verb":"click","n":4}',
        diff_summary="Submit payment",
    )
    gates.open_gate(g1)
    gates.submit_decision(
        GateDecision(gate_id="g1-1", outcome="approve", decided_by="op", channel="cli")
    )

    # G2: 20-row manifest with 2 anomalies (collision + anomaly)
    items = tuple(
        BatchItem(
            index=i,
            summary=f"row {i}",
            size_bytes=100,
            collision=(i == 5),
            anomaly=("bad_amount" if i == 14 else None),
        )
        for i in range(20)
    )
    manifest = BatchManifest(diff_summary="Move 20 records", items=items)
    g2 = build_g2_request(
        gate_id="g2-1",
        run_id="r-gate",
        step_index=1,
        intended_action="batch_move(20)",
        manifest=manifest,
    )
    gates.open_gate(g2)
    d2 = gates.submit_decision(
        GateDecision(gate_id="g2-1", outcome="approve", decided_by="op", channel="cli")
    ).decision
    assert d2 is not None
    approved, per_item = resolve_g2_release(d2, manifest)
    assert len(approved) == 18
    assert per_item == [5, 14]

    # G3 ambiguity evidence
    g3 = build_g3_request(
        gate_id="g3-1",
        run_id="r-gate",
        step_index=2,
        intended_action="pick_folder",
        candidates=[
            {"path": "a", "count": 2, "size_bytes": 10},
            {"path": "b", "count": 9, "size_bytes": 50},
        ],
    )
    gates.open_gate(g3)
    gates.submit_decision(
        GateDecision(gate_id="g3-1", outcome="approve", decided_by="op", channel="cli", note="b")
    )

    # G5 CAPTCHA handoff requires screenshot & returns human answer (no auto-solve)
    with pytest.raises(ValueError, match="screenshot_path"):
        build_g5_captcha_request(
            gate_id="g5-bad", run_id="r-gate", step_index=3, screenshot_path=""
        )
    g5 = build_g5_captcha_request(
        gate_id="g5-1", run_id="r-gate", step_index=3, screenshot_path="cap.png"
    )
    gates.open_gate(g5)
    d5 = gates.submit_decision(
        GateDecision(
            gate_id="g5-1",
            outcome="edit",
            decided_by="op",
            channel="cli",
            edited_action={"captcha_answer": "X7K9"},
        )
    ).decision
    assert d5 is not None
    assert extract_g5_human_answer(d5) == "X7K9"

    rec = audit.get_run_record("r-gate")
    assert len(rec.gates) == 4
    assert {g.kind for g in rec.gates} == {"G1", "G2", "G3", "G5"}


async def test_ct_pln04_05_06_clarify_replan_and_parallel_scheduler(tmp_path: Path) -> None:
    """CT-PLN #4..#6: Ambiguity check, branch-only replan, and >=1.5x parallel speedup."""
    amb = detect_task_ambiguities("Find the most previewed file and summarize it")
    assert amb.clear is False
    assert len(amb.questions) >= 1

    gates = GateQueue(tmp_path / "clarify.db")

    async def _answer() -> None:
        while not gates.list_pending():
            await asyncio.sleep(0.01)
        req = gates.list_pending()[0].request
        gates.submit_decision(
            GateDecision(
                gate_id=req.gate_id,
                outcome="approve",
                decided_by="op",
                channel="cli",
                note="top by views this week",
            )
        )

    ans_task = asyncio.create_task(_answer())
    ok, answer = await clarify_if_ambiguous(
        "Find the most previewed file", gate_queue=gates, run_id="r-clar"
    )
    await ans_task
    assert ok is True
    assert answer == "top by views this week"

    # PLN-05: Branch-only replan preserves sibling branch untouched
    reg = load_tool_registry()
    orig = DagPlan(
        task="download and search",
        nodes=(
            DagNode(id="dl", tool="http.download", args={"url": "app://bad", "dest_path": "a"}),
            DagNode(id="sum", tool="llm.summarize", args={"text": "$dl_out"}, after=("dl",)),
            DagNode(id="sib", tool="web.search", args={"query": "unrelated"}),
        ),
    )
    repl_json = json.dumps(
        {
            "status": "OK",
            "task": "download and search",
            "nodes": [
                {
                    "id": "dl_alt",
                    "tool": "web.search",
                    "args": {"query": "alternate"},
                    "output": "dl_alt_out",
                },
                {
                    "id": "sum_alt",
                    "tool": "llm.summarize",
                    "args": {"text": "$dl_alt_out"},
                    "after": ["dl_alt"],
                },
            ],
        }
    )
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
                id="mock-large",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-replan",
                tier="large",
                roles=("replan",),
                priority=1,
            ),
        ),
    )
    mock = DeterministicMockProvider(
        [MockStep(content=repl_json)], provider_id="mock-large", model="mock-replan"
    )
    router = ModelRouter(cfg, CallLedger(tmp_path / "replan.db"), adapters={"mock-large": mock})
    merged = await replan_failed_branch(
        router,
        reg,
        orig,
        failed_node_id="dl",
        failure_reason="404 dead URL",
    )
    ids = {n.id for n in merged.nodes}
    assert "sib" in ids
    assert "dl" not in ids and "sum" not in ids
    assert "dl_alt" in ids and "sum_alt" in ids

    # PLN-06: 4 parallel web.search nodes beat serial run by >= 1.5x
    search_dag = DagPlan(
        task="4 parallel searches",
        nodes=tuple(
            DagNode(id=f"q{i}", tool="web.search", args={"query": f"topic {i}"}, output=f"r{i}")
            for i in range(4)
        ),
    )
    delay_s = 0.12

    async def _slow_exec(node: DagNode, _args: dict[str, Any]) -> str:
        await asyncio.sleep(delay_s)
        return f"done:{node.id}"

    t0 = time.perf_counter()
    serial_rep = await execute_dag_parallel(search_dag, reg, _slow_exec, max_concurrency=1)
    serial_s = time.perf_counter() - t0

    t1 = time.perf_counter()
    par_rep = await execute_dag_parallel(search_dag, reg, _slow_exec, max_concurrency=4)
    par_s = time.perf_counter() - t1

    assert len(par_rep.outputs) == 4
    assert len(serial_rep.outputs) == 4
    assert serial_s / max(par_s, 1e-6) >= 1.5