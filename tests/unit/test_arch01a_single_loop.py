"""Targeted tests proving ARCH-01a single-loop unification behaviors."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from merlin.core.audit import ArtifactStore, AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.distiller import TrajectoryStore
from merlin.core.dsl import Action, ClickAction, ResultEnvelope
from merlin.core.gates import GateDecision, GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, PlanStep
from merlin.core.planning import DagNode, DagPlan, load_tool_registry
from merlin.core.planning.scheduler import resolve_arg
from merlin.pool import (
    CallLedger,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)
from merlin.runtime import MultiBodyRuntime, execute_live_dag


def _mock_pool_cfg() -> PoolConfig:
    return PoolConfig(
        role_to_tier={
            "decide": "small",
            "extract": "small",
            "compact": "small",
            "long_context": "large",
            "plan": "large",
            "replan": "large",
            "vision": "vision",
        },
        providers=(
            ProviderConfig(
                id="mock-large",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-l",
                tier="large",
                roles=("plan", "replan", "long_context"),
                priority=1,
            ),
            ProviderConfig(
                id="mock-small",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-s",
                tier="small",
                roles=("decide", "compact", "extract"),
                priority=1,
            ),
        ),
    )


def test_resolve_arg_preserves_unknown_embedded_tokens_and_planstep_caps_retries() -> None:
    out = resolve_arg(
        "Price in $USD is $items.0.price",
        {"items": [{"price": "10"}]},
    )
    assert out == "Price in $USD is 10"
    assert resolve_arg("$row.account", {}) == "$row.account"
    with pytest.raises(KeyError):
        resolve_arg("$missing", {}, strict_full_ref=True)
    with pytest.raises(ValidationError):
        PlanStep(step_index=0, description="exceeds FR-VER-03", max_retries=3)


async def test_execute_live_dag_retries_twice_replans_branch_with_monotonic_indices(
    tmp_path: Path,
) -> None:
    extract_calls: list[int] = []

    async def _flaky_extract(args: dict[str, Any]) -> dict[str, Any]:
        cap = int(args["max_chars"])
        extract_calls.append(cap)
        if cap == 200:
            raise RuntimeError("transient failure")
        return {"text": f"ok-{cap}", "url": "https://example.test"}

    replan_json = json.dumps(
        {
            "status": "OK",
            "task": "extract twice",
            "nodes": [
                {
                    "id": "s2_alt",
                    "tool": "browser.extract",
                    "args": {"max_chars": 300},
                    "after": ["s1"],
                    "output": "final",
                }
            ],
        }
    )
    db_path = tmp_path / "replan.db"
    router = ModelRouter(
        _mock_pool_cfg(),
        CallLedger(db_path),
        adapters={
            "mock-large": DeterministicMockProvider(
                [MockStep(content=replan_json)],
                provider_id="mock-large",
                model="mock-l",
            ),
            "mock-small": DeterministicMockProvider(
                [],
                provider_id="mock-small",
                model="mock-s",
            ),
        },
    )
    runtime = MultiBodyRuntime(
        headless=True,
        router=router,
        artifact_store=ArtifactStore(tmp_path / "audit"),
        tool_executors={"browser.extract": _flaky_extract},
    )
    traj_store = TrajectoryStore(db_path)
    events: list[tuple[str, dict[str, Any]]] = []
    dag = DagPlan(
        task="extract twice",
        nodes=(
            DagNode(id="s1", tool="browser.extract", args={"max_chars": 100}, output="r1"),
            DagNode(id="s2", tool="browser.extract", args={"max_chars": 200}, after=("s1",)),
        ),
    )

    try:
        rep = await execute_live_dag(
            dag,
            load_tool_registry(),
            runtime,
            audit_store=AuditStore(db_path),
            gate_queue=GateQueue(db_path),
            checkpoint_store=CheckpointStore(db_path),
            kill_switch=KillSwitch(),
            run_id="run-replan",
            on_event=lambda ev, payload: events.append((ev, payload)),
            trajectory_store=traj_store,
            backoff_base_s=0.0,
        )
    finally:
        await runtime.close()

    assert rep.status == "COMPLETED"
    assert rep.steps_completed == 2
    assert rep.steps_total == 2
    assert rep.inv1_violations == 0
    assert rep.inv6_valid is True
    # s1 ran once; s2 ran 1 initial + 2 retries; s2_alt replaced s2
    assert extract_calls == [100, 200, 200, 200, 300]
    entries = traj_store.load_run("run-replan")
    assert [e.step_index for e in entries] == [0, 1, 2]
    assert [e.verify_passed for e in entries] == [True, False, True]
    ladder_stages = [p["stage"] for ev, p in events if ev == "ladder_hop"]
    assert ladder_stages.count("retry") == 2
    assert ladder_stages.count("replan") == 1
    assert any(ev == "branch_replanned" for ev, _ in events)


async def test_irreversible_step_never_auto_retries_after_single_gate_approval(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "irrev.db"
    gates = GateQueue(db_path)
    runtime = MultiBodyRuntime(headless=True, artifact_store=ArtifactStore(tmp_path / "audit"))
    act_calls = 0
    events: list[tuple[str, dict[str, Any]]] = []

    async def _no_shot(*_args: Any) -> str | None:
        return None

    async def _fail_act(action: Action, _step_index: int) -> ResultEnvelope:
        nonlocal act_calls
        act_calls += 1
        return ResultEnvelope(
            action_id="del-1",
            verb=action.verb,
            success=False,
            error="file locked",
            latency_ms=1.0,
        )

    runtime.capture_gate_screenshot = _no_shot  # type: ignore[assignment, method-assign]
    runtime.act = _fail_act  # type: ignore[assignment, method-assign]

    def _on_event(ev: str, payload: dict[str, Any]) -> None:
        events.append((ev, payload))
        if ev == "gate_wait":
            gates.submit_decision(
                GateDecision(
                    gate_id=str(payload["gate_id"]),
                    outcome="approve",
                    decided_by="op",
                    channel="cli",
                )
            )

    dag = DagPlan(
        task="delete locked file",
        nodes=(DagNode(id="s1", tool="fs.delete", args={"path": str(tmp_path / "x.txt")}),),
    )

    try:
        rep = await execute_live_dag(
            dag,
            load_tool_registry(),
            runtime,
            audit_store=AuditStore(db_path),
            gate_queue=gates,
            checkpoint_store=CheckpointStore(db_path),
            kill_switch=KillSwitch(),
            run_id="run-irrev",
            on_event=_on_event,
            backoff_base_s=0.0,
            allow_replan=False,
        )
    finally:
        await runtime.close()

    assert rep.status == "FAILED"
    assert act_calls == 1
    assert rep.inv1_violations == 0
    assert rep.inv6_valid is True
    assert not any(ev == "ladder_hop" and p["stage"] == "retry" for ev, p in events)


async def test_expand_substep_records_trajectory_with_monotonic_step_indices(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "substep.db"
    traj_store = TrajectoryStore(db_path)
    runtime = MultiBodyRuntime(headless=True, artifact_store=ArtifactStore(tmp_path / "audit"))
    perceive_calls = 0
    act_calls = 0

    async def _fake_perceive() -> CompactPageState:
        nonlocal perceive_calls
        perceive_calls += 1
        if perceive_calls == 1:
            return CompactPageState(
                title="Shop",
                url="https://shop.example/list",
                mode="dom",
                elements=(
                    ElementRecord(
                        role="button",
                        label="Gender",
                        expanded=False,
                        interactive=True,
                    ),
                ),
            )
        return CompactPageState(
            title="Shop",
            url="https://shop.example/list",
            mode="dom",
            elements=(ElementRecord(role="checkbox", label="Men", interactive=True),),
        )

    async def _fake_decide(
        _step: PlanStep,
        _rendered: RenderedCompactState,
        *,
        allow_done: bool = False,
    ) -> Action:
        _ = allow_done
        return ClickAction(n=1)

    async def _fake_act(action: Action, _step_index: int) -> ResultEnvelope:
        nonlocal act_calls
        act_calls += 1
        return ResultEnvelope(
            action_id=f"c-{act_calls}",
            verb=action.verb,
            success=True,
            output={"navigated": act_calls >= 2, "url": "https://shop.example/list?m=1"},
            latency_ms=1.0,
        )

    runtime.perceive = _fake_perceive  # type: ignore[method-assign]
    runtime.decide = _fake_decide  # type: ignore[assignment, method-assign]
    runtime.act = _fake_act  # type: ignore[assignment, method-assign]

    dag = DagPlan(
        task="filter men",
        nodes=(DagNode(id="s1", tool="browser.click", args={"n": 1}, description="Filter"),),
    )

    try:
        rep = await execute_live_dag(
            dag,
            load_tool_registry(),
            runtime,
            audit_store=AuditStore(db_path),
            gate_queue=GateQueue(db_path),
            checkpoint_store=CheckpointStore(db_path),
            kill_switch=KillSwitch(),
            run_id="run-sub",
            trajectory_store=traj_store,
            backoff_base_s=0.0,
        )
    finally:
        await runtime.close()

    assert rep.status == "COMPLETED"
    assert rep.steps_completed == 1
    assert rep.steps_total == 1
    assert rep.inv1_violations == 0
    assert rep.inv6_valid is True
    entries = traj_store.load_run("run-sub")
    assert [e.step_index for e in entries] == [0, 1]
    assert [e.verify_passed for e in entries] == [True, True]