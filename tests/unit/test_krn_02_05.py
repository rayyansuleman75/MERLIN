"""Unit tests for KRN-02 loop branches, KRN-04 kill switch, and KRN-05 changelog."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.dsl import Action, ClickAction, ResultEnvelope
from merlin.core.gates import GateDecision, GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import (
    CheckpointStore,
    IllegalStateTransitionError,
    KernelLoop,
    KernelStateMachine,
    PlanStep,
    RunPlan,
)
from merlin.core.verify import ObservationContext, UrlContainsSpec

KERNEL_CHANGELOG_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "kernel_changelog.py"
)


def test_state_machine_rejects_illegal_transitions() -> None:
    sm = KernelStateMachine()
    assert sm.state == "IDLE"
    with pytest.raises(IllegalStateTransitionError):
        sm.transition("EXECUTING")
    sm.transition("PLANNING")
    with pytest.raises(IllegalStateTransitionError):
        sm.transition("DISTILLING")
    sm.transition("HALTED")
    with pytest.raises(IllegalStateTransitionError):
        sm.transition("EXECUTING")
    sm.transition("IDLE")
    assert sm.state == "IDLE"


async def test_gate_abort_skips_actuation_and_edit_replaces_action(tmp_path: Path) -> None:
    db_path = tmp_path / "krn_gate.db"
    audit = AuditStore(db_path)
    gates = GateQueue(db_path)
    ckpts = CheckpointStore(db_path)
    kill = KillSwitch()
    executed: list[Action] = []

    async def perceive() -> CompactPageState:
        return CompactPageState(
            title="Form",
            mode="dom",
            elements=(ElementRecord(role="button", label="Submit"),),
        )

    async def decide(_step: PlanStep, _rendered: RenderedCompactState) -> Action:
        return ClickAction(n=1)

    async def act(action: Action, _idx: int) -> ResultEnvelope:
        executed.append(action)
        return ResultEnvelope(action_id="a", verb=action.verb, success=True, latency_ms=1.0)

    async def probe() -> ObservationContext:
        return ObservationContext(url="app://done")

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

    def auto_decide(event_type: str, payload: dict[str, object]) -> None:
        if event_type == "gate_wait":
            gid = str(payload["gate_id"])
            gates.submit_decision(
                GateDecision(gate_id=gid, outcome="abort", decided_by="op", channel="cli")
            )

    loop._on_event = auto_decide
    plan = RunPlan(
        plan_id="p-abort",
        task_text="irreversible action",
        steps=(PlanStep(step_index=0, description="submit", irreversible=True),),
    )
    report = await loop.execute_plan(run_id="run-abort", plan=plan)
    assert report.status == "ABORTED"
    assert executed == []
    assert audit.count_ungated_irreversible() == 0

    def auto_edit(event_type: str, payload: dict[str, object]) -> None:
        if event_type == "gate_wait":
            gid = str(payload["gate_id"])
            gates.submit_decision(
                GateDecision(
                    gate_id=gid,
                    outcome="edit",
                    decided_by="op",
                    channel="cli",
                    edited_action={"verb": "click", "n": 2},
                )
            )

    loop._on_event = auto_edit
    edit_plan = RunPlan(
        plan_id="p-edit",
        task_text="edited action",
        steps=(
            PlanStep(
                step_index=0,
                description="submit edited",
                action=ClickAction(n=1),
                irreversible=True,
                expect=UrlContainsSpec(substring="/done"),
            ),
        ),
    )
    report2 = await loop.execute_plan(run_id="run-edit", plan=edit_plan)
    assert report2.status == "COMPLETED"
    assert executed == [ClickAction(n=2)]


def test_kill_switch_preserves_first_reason_and_resets() -> None:
    seen: list[str] = []
    ks = KillSwitch(on_trigger=lambda info: seen.append(info.reason))
    ks.trigger(reason="first", source="hotkey")
    ks.trigger(reason="second", source="cli")
    assert ks.is_triggered() is True
    assert ks.info is not None and ks.info.reason == "first"
    assert seen == ["first"]
    ks.reset()
    assert ks.is_triggered() is False
    assert ks.info is None


def test_kernel_changelog_counts_core_commits_only(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")

    core_dir = tmp_path / "merlin" / "core"
    core_dir.mkdir(parents=True)
    (core_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "feat(core): initial")

    (tmp_path / "README.md").write_text("docs\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "docs: readme")

    (core_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "fix(core): update")

    proc = subprocess.run(
        [
            sys.executable,
            str(KERNEL_CHANGELOG_SCRIPT),
            "--repo",
            str(tmp_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["count"] == 2
    assert len(payload["commits"]) == 2