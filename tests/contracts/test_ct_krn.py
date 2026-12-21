"""CT-KRN contract suite encoding Doc 1 §6.1, Doc 3 KRN-01..05, and Doc 5 §4.3."""

from __future__ import annotations

from pathlib import Path

from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.dsl import Action, ClickAction, ResultEnvelope
from merlin.core.gates import GateDecision, GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import (
    CheckpointStore,
    KernelLoop,
    PlanStep,
    RunPlan,
    TrajectoryEntry,
)
from merlin.core.verify import ObservationContext, UrlContainsSpec


def test_ct_krn_adr_exists_for_krn01_decision() -> None:
    """CT-KRN #6: KRN-01 architecture decision is recorded in docs/DECISIONS.md."""
    decisions = (Path(__file__).resolve().parents[2] / "docs" / "DECISIONS.md").read_text(
        encoding="utf-8"
    )
    assert "ADR-017" in decisions
    assert "KRN-01" in decisions


async def test_ct_krn_pilot_task_end_to_end_with_audit_and_trajectory(tmp_path: Path) -> None:
    """CT-KRN #2: plan -> step -> gate -> verify -> record -> report with INV-1 & INV-6 clean."""
    db_path = tmp_path / "pilot_krn.db"
    audit = AuditStore(db_path)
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
    ckpts = CheckpointStore(db_path)
    kill = KillSwitch()
    trajectory: list[TrajectoryEntry] = []
    step_urls = ["app://home", "app://submitted"]
    current_idx = [0]

    async def perceive() -> CompactPageState:
        return CompactPageState(
            title="Pilot",
            url=step_urls[min(current_idx[0], len(step_urls) - 1)],
            mode="dom",
            elements=(ElementRecord(role="button", label="Next"),),
        )

    async def decide(_step: PlanStep, _rendered: RenderedCompactState) -> Action:
        return ClickAction(n=1)

    async def act(action: Action, step_index: int) -> ResultEnvelope:
        current_idx[0] = step_index + 1
        return ResultEnvelope(
            action_id=f"a-{step_index}",
            verb=action.verb,
            success=True,
            latency_ms=2.0,
        )

    async def probe() -> ObservationContext:
        return ObservationContext(url=step_urls[min(current_idx[0], len(step_urls) - 1)])

    def auto_approve(event_type: str, payload: dict[str, object]) -> None:
        if event_type == "gate_wait":
            gates.submit_decision(
                GateDecision(
                    gate_id=str(payload["gate_id"]),
                    outcome="approve",
                    decided_by="op",
                    channel="cli",
                )
            )

    loop = KernelLoop(
        audit_store=audit,
        gate_queue=gates,
        checkpoint_store=ckpts,
        kill_switch=kill,
        perceive=perceive,
        decide=decide,
        act=act,
        probe=probe,
        on_trajectory=trajectory.append,
        on_event=auto_approve,
        poll_interval_s=0.01,
        poll_timeout_s=0.5,
    )
    plan = RunPlan(
        plan_id="pilot-plan",
        task_text="open and submit",
        steps=(
            PlanStep(
                step_index=0,
                description="submit form",
                irreversible=True,
                expect=UrlContainsSpec(substring="/submitted"),
            ),
        ),
    )
    report = await loop.execute_plan(run_id="pilot-run-1", plan=plan)

    assert report.status == "COMPLETED"
    assert report.steps_completed == 1
    assert report.last_verified_step_index == 0
    assert len(trajectory) == 1
    assert loop.machine.state == "IDLE"
    assert audit.count_ungated_irreversible() == 0
    assert audit.verify_run_integrity("pilot-run-1").valid is True


async def test_ct_krn_kill_switch_halts_mid_run_leaving_checkpoint(tmp_path: Path) -> None:
    """CT-KRN #4: Mid-run kill halts before next actuation and writes verified checkpoint."""
    db_path = tmp_path / "kill_krn.db"
    audit = AuditStore(db_path)
    gates = GateQueue(db_path)
    ckpts = CheckpointStore(db_path)
    kill = KillSwitch()
    executed_steps: list[int] = []

    async def perceive() -> CompactPageState:
        return CompactPageState(
            title="Batch",
            mode="dom",
            elements=(ElementRecord(role="button", label="Run"),),
        )

    async def decide(_step: PlanStep, _rendered: RenderedCompactState) -> Action:
        return ClickAction(n=1)

    async def act(action: Action, step_index: int) -> ResultEnvelope:
        executed_steps.append(step_index)
        if step_index == 0:
            kill.trigger(reason="emergency stop", source="hotkey")
        return ResultEnvelope(
            action_id=f"a-{step_index}",
            verb=action.verb,
            success=True,
            latency_ms=1.0,
        )

    async def probe() -> ObservationContext:
        return ObservationContext(url="app://ok")

    loop = KernelLoop(
        audit_store=audit,
        gate_queue=gates,
        checkpoint_store=ckpts,
        kill_switch=kill,
        perceive=perceive,
        decide=decide,
        act=act,
        probe=probe,
    )
    plan = RunPlan(
        plan_id="batch-plan",
        task_text="three steps",
        steps=(
            PlanStep(step_index=0, description="step 0", action=ClickAction(n=1)),
            PlanStep(step_index=1, description="step 1", action=ClickAction(n=1)),
            PlanStep(step_index=2, description="step 2", action=ClickAction(n=1)),
        ),
    )
    report = await loop.execute_plan(run_id="kill-run-1", plan=plan)

    assert report.status == "HALTED"
    assert executed_steps == [0]  # Step 1 and Step 2 were NEVER executed
    assert report.last_verified_step_index == 0
    ckpt = ckpts.load("kill-run-1")
    assert ckpt is not None
    assert ckpt.state == "HALTED"
    assert ckpt.last_verified_step_index == 0
    assert loop.machine.state == "IDLE"