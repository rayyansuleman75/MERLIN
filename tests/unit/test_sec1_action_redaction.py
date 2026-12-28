"""Targeted tests proving SEC-1-ACT redacts password TypeAction & ReadAction values."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from merlin.adapters.action.uia_act import UiaActuator
from merlin.adapters.perception.uia import UiaDesktopManager
from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.distiller import TrajectoryStore
from merlin.core.dsl import Action, ReadAction, ResultEnvelope, TypeAction
from merlin.core.gates import GateDecision, GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep, RunPlan
from merlin.core.verify import ObservationContext


async def test_sec1_kernel_redacts_password_gate_audit_traj_and_edit_events(
    tmp_path: Path,
) -> None:
    secret_a = "pw-initial-987!"
    secret_b = "pw-edited-654!"
    db_path = tmp_path / "sec1.db"
    audit = AuditStore(db_path)
    gates = GateQueue(db_path)
    ckpts = CheckpointStore(db_path)
    traj = TrajectoryStore(db_path)
    kill = KillSwitch()
    seen_act_texts: list[str] = []
    events: list[tuple[str, dict[str, Any]]] = []

    async def perceive() -> CompactPageState:
        return CompactPageState(
            title="Login",
            mode="dom",
            elements=(
                ElementRecord(role="input", label="Email", is_password=False),
                ElementRecord(role="input", label="Password", is_password=True),
            ),
        )

    async def decide(_step: PlanStep, _rendered: RenderedCompactState) -> Action:
        return TypeAction(n=1, text="normal-email")

    async def act(action: Action, _idx: int) -> ResultEnvelope:
        assert isinstance(action, TypeAction)
        seen_act_texts.append(action.text)
        is_pw = action.n == 2
        return ResultEnvelope(
            action_id="a",
            verb="type",
            success=True,
            output={
                "typed_n": action.n,
                "length": len(action.text),
                "read_back_value": "***" if is_pw else action.text,
                "read_back_matched": True,
                "is_password": is_pw,
            },
            latency_ms=1.0,
        )

    async def probe() -> ObservationContext:
        return ObservationContext(url="https://login.example")

    def on_event(ev: str, payload: dict[str, Any]) -> None:
        events.append((ev, payload))
        if ev == "gate_wait":
            gid = str(payload["gate_id"])
            step_idx = gates.get_gate(gid).request.step_index
            if step_idx == 0:
                gates.submit_decision(
                    GateDecision(
                        gate_id=gid,
                        outcome="approve",
                        decided_by="op",
                        channel="cli",
                    )
                )
            else:
                gates.submit_decision(
                    GateDecision(
                        gate_id=gid,
                        outcome="edit",
                        decided_by="op",
                        channel="cli",
                        edited_action=TypeAction(n=2, text=secret_b).model_dump(),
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
        on_trajectory=traj.record,
        on_event=on_event,
    )
    plan = RunPlan(
        plan_id="p-sec1",
        task_text="login form",
        steps=(
            PlanStep(
                step_index=0,
                description="type password",
                action=TypeAction(n=2, text=secret_a),
                irreversible=True,
            ),
            PlanStep(
                step_index=1,
                description="edit into password",
                action=TypeAction(n=1, text="public-value"),
                irreversible=True,
            ),
            PlanStep(
                step_index=2,
                description="type normal text",
                action=TypeAction(n=1, text="hello-world"),
            ),
        ),
    )

    rep = await loop.execute_plan(run_id="run-sec1", plan=plan)
    assert rep.status == "COMPLETED"
    # Actuators still receive the real text
    assert seen_act_texts == [secret_a, secret_b, "hello-world"]

    rec = audit.get_run_record("run-sec1")
    traj_entries = traj.load_run("run-sec1")
    serialized = json.dumps(
        {
            "steps": [s.model_dump() for s in rec.steps],
            "gates": [g.model_dump() for g in rec.gates],
            "traj": [t.model_dump() for t in traj_entries],
            "events": events,
        }
    )
    assert secret_a not in serialized
    assert secret_b not in serialized
    # Non-password text remains untouched for replay
    assert json.loads(traj_entries[2].action_json)["text"] == "hello-world"
    assert json.loads(traj_entries[0].action_json)["text"] == "***"
    assert json.loads(traj_entries[1].action_json)["text"] == "***"


async def test_sec1_uia_read_masks_password_control() -> None:
    class _RawElem:
        CurrentIsPassword = True

    class _Info:
        element = _RawElem()

    class _FakeWrapper:
        element_info = _Info()

        def window_text(self) -> str:
            return "top-secret-pw"

    class _FakeManager(UiaDesktopManager):
        def get_element(self, element_id: int) -> Any:
            _ = element_id
            return _FakeWrapper()

    actuator = UiaActuator(_FakeManager())
    res = await actuator.read(ReadAction(n=1))
    assert res == {"read_n": 1, "value": "***", "is_password": True}
