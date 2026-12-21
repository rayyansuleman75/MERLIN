"""Unit tests for CLI-03 gate prompts, CLI-05/POOL-09 stats/reports, and --live DAG execution."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from merlin.clients.cli import main, prompt_gate_decision_sync
from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.dsl import Action, ClickAction, NavigateAction, ResultEnvelope, TypeAction
from merlin.core.gates import EvidencePack, GateQueue, GateRequest
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep
from merlin.core.planning import DagNode, DagPlan, load_tool_registry
from merlin.core.verify import UrlContainsSpec
from merlin.pool import (
    CallLedger,
    ChatResponse,
    ChatUsage,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)
from merlin.runtime import UnsupportedLiveToolError, dag_to_run_plan


def test_cli03_gate_prompt_approve_edit_abort_and_eof_preserves_gate_wait() -> None:
    req = GateRequest(
        gate_id="g-cli-1",
        run_id="r-1",
        step_index=2,
        kind="G1",
        evidence=EvidencePack(
            compact_state='[PAGE] title="Pay"\n[1] button "Submit" enabled',
            intended_action='{"verb":"click","n":1}',
            diff_summary="Submit form",
            screenshot_path="shot.png",
        ),
    )

    # Invalid input re-prompts; 'a' approves
    out = io.StringIO()
    answers = iter(["invalid", "a"])
    dec = prompt_gate_decision_sync(req, stream=out, input_fn=lambda _p: next(answers))
    assert dec is not None and dec.outcome == "approve"
    assert "shot.png" in out.getvalue()

    # Invalid DSL edit re-prompts; valid DSL edits
    answers_edit = iter(["e", "bad_syntax(", "click(9)"])
    dec_edit = prompt_gate_decision_sync(
        req, stream=io.StringIO(), input_fn=lambda _p: next(answers_edit)
    )
    assert dec_edit is not None and dec_edit.outcome == "edit"
    assert dec_edit.edited_action == {"verb": "click", "n": 9}

    # EOF never auto-approves (INV-4)
    def raise_eof(_p: str) -> str:
        raise EOFError

    eof_out = io.StringIO()
    assert prompt_gate_decision_sync(req, stream=eof_out, input_fn=raise_eof) is None
    assert "GATE_WAIT" in eof_out.getvalue()

    # Full compact state is rendered without silently dropping lines past line 15 (EI-UI-3)
    long_state = "\n".join(f"[{i}] button \"Item {i}\" enabled" for i in range(1, 21))
    long_req = req.model_copy(
        update={"evidence": req.evidence.model_copy(update={"compact_state": long_state})}
    )
    long_out = io.StringIO()
    prompt_gate_decision_sync(long_req, stream=long_out, input_fn=lambda _p: "a")
    assert '[20] button "Item 20" enabled' in long_out.getvalue()


def test_pool09_and_cli05_stats_and_run_report_commands(tmp_path: Path) -> None:
    db_path = tmp_path / "stats.db"
    ledger = CallLedger(db_path)
    resp = ChatResponse(
        provider="groq-small",
        model="openai/gpt-oss-20b",
        content="ok",
        usage=ChatUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        latency_ms=120.0,
        request_id="req-1",
    )
    ledger.record_success(resp, role="decide")

    out_stats = io.StringIO()
    code_s = main(["pool-stats", "--db", str(db_path)], stream=out_stats)
    assert code_s == 0
    stats_text = out_stats.getvalue()
    assert "Total Cost: $0.00" in stats_text
    assert "groq-small" in stats_text

    audit = AuditStore(db_path)
    audit.start_run(run_id="run-rep-1", task_text="sample report", plan_json="{}")
    audit.append_step(
        run_id="run-rep-1",
        step_index=0,
        compact_state="[PAGE]",
        action_json='{"verb":"click","n":1}',
        result_json='{"success":true}',
        verify_json='{"passed":true}',
    )
    audit.finish_run(run_id="run-rep-1", status="COMPLETED", report_json="{}")

    out_rep = io.StringIO()
    code_r = main(["run-report", "--db", str(db_path)], stream=out_rep)
    assert code_r == 0
    rep_text = out_rep.getvalue()
    assert "MERLIN Run Report: run-rep-1" in rep_text
    assert "INV-1 Audit  : ungated_irreversible=0 (all runs)" in rep_text
    assert "INV-6 Chain  : valid=True" in rep_text

    missing_db = tmp_path / "does_not_exist.db"
    err_stats = io.StringIO()
    assert main(["pool-stats", "--db", str(missing_db)], stream=err_stats) == 1
    assert not missing_db.exists()
    err_rep = io.StringIO()
    assert main(["run-report", "--db", str(missing_db)], stream=err_rep) == 1
    assert not missing_db.exists()


def test_dag_to_run_plan_maps_live_tools_and_rejects_unimplemented() -> None:
    reg = load_tool_registry()
    dag = DagPlan(
        task="login",
        nodes=(
            DagNode(
                id="s1",
                tool="browser.navigate",
                args={"url": "app://portal/login"},
            ),
            DagNode(
                id="s2",
                tool="browser.submit",
                args={"n": 3},
                after=("s1",),
            ),
        ),
    )
    run_plan = dag_to_run_plan(dag, reg)
    assert len(run_plan.steps) == 2
    assert isinstance(run_plan.steps[0].action, NavigateAction)
    assert isinstance(run_plan.steps[0].expect, UrlContainsSpec)
    assert run_plan.steps[0].expect.substring == "portal/login"
    assert run_plan.steps[1].action is None  # Deferred to live decide()
    assert run_plan.steps[1].irreversible is True
    assert run_plan.steps[1].gate_kind == "G1"

    future_dag = DagPlan(
        task="read cv",
        nodes=(DagNode(id="s1", tool="pdf.extract", args={"file_path": "cv.pdf"}),),
    )
    with pytest.raises(UnsupportedLiveToolError, match="pdf.extract"):
        dag_to_run_plan(future_dag, reg)


def test_cli_live_mode_plans_executes_gates_and_distills(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    db_path = tmp_path / "live.db"

    dag_json = json.dumps(
        {
            "status": "OK",
            "task": "open and submit",
            "nodes": [
                {"id": "s1", "tool": "browser.navigate", "args": {"url": "app://site/form"}},
                {"id": "s2", "tool": "browser.submit", "args": {"n": 1}, "after": ["s1"]},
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
                model="mock-plan",
                tier="large",
                roles=("plan",),
                priority=1,
            ),
        ),
    )
    ledger = CallLedger(db_path)
    mock = DeterministicMockProvider(
        [MockStep(content=dag_json, prompt_tokens=20, completion_tokens=15)],
        provider_id="mock-large",
        model="mock-plan",
    )
    router = ModelRouter(cfg, ledger, adapters={"mock-large": mock})

    def live_factory(
        audit: AuditStore,
        gates: GateQueue,
        ckpts: CheckpointStore,
        kill: KillSwitch,
        renderer: object,
    ) -> KernelLoop:
        from merlin.clients.cli.renderer import CliProgressRenderer
        from merlin.core import TrajectoryStore
        from merlin.core.verify import ObservationContext

        assert isinstance(renderer, CliProgressRenderer)
        traj = TrajectoryStore(db_path)

        async def perceive() -> CompactPageState:
            return CompactPageState(
                title="Form",
                url="app://site/form",
                mode="dom",
                elements=(ElementRecord(role="button", label="Submit"),),
            )

        async def decide(_s: PlanStep, _r: RenderedCompactState) -> Action:
            return ClickAction(n=1)

        async def act(action: Action, idx: int) -> ResultEnvelope:
            return ResultEnvelope(
                action_id=f"live-{idx}", verb=action.verb, success=True, latency_ms=1.0
            )

        async def probe() -> ObservationContext:
            return ObservationContext(url="app://site/form")

        return KernelLoop(
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=ckpts,
            kill_switch=kill,
            perceive=perceive,
            decide=decide,
            act=act,
            probe=probe,
            on_trajectory=traj.record,
            on_event=renderer.handle_event,
        )

    out = io.StringIO()
    code = main(
        ["run", "--task", "Open form and submit", "--live", "--db", str(db_path)],
        stream=out,
        router=router,
        registry=load_tool_registry(),
        input_fn=lambda _p: "a",
        kernel_factory=live_factory,
    )
    text = out.getvalue()
    assert code == 0
    assert "HITL GATE [G1] REQUIRED" in text
    assert "REPORT [COMPLETED]" in text
    assert "DISTILLED PLAYBOOK:" in text
    assert list((tmp_path / "playbooks").glob("*.json"))


def test_cli_live_mode_skips_saving_unparameterized_type_literal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    db_path = tmp_path / "live_secret.db"

    dag_json = json.dumps(
        {
            "status": "OK",
            "task": "type secret",
            "nodes": [{"id": "s1", "tool": "browser.type", "args": {"n": 1, "text": "s3cr3t"}}],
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
                model="mock-plan",
                tier="large",
                roles=("plan",),
                priority=1,
            ),
        ),
    )
    mock = DeterministicMockProvider(
        [MockStep(content=dag_json, prompt_tokens=15, completion_tokens=12)],
        provider_id="mock-large",
        model="mock-plan",
    )
    router = ModelRouter(cfg, CallLedger(db_path), adapters={"mock-large": mock})

    def secret_factory(
        audit: AuditStore,
        gates: GateQueue,
        ckpts: CheckpointStore,
        kill: KillSwitch,
        renderer: object,
    ) -> KernelLoop:
        from merlin.clients.cli.renderer import CliProgressRenderer
        from merlin.core import TrajectoryStore
        from merlin.core.verify import ObservationContext

        assert isinstance(renderer, CliProgressRenderer)
        traj = TrajectoryStore(db_path)

        async def perceive() -> CompactPageState:
            return CompactPageState(
                title="Login",
                url="app://site/login",
                mode="dom",
                elements=(ElementRecord(role="input", label="Password", is_password=True),),
            )

        async def decide(_s: PlanStep, _r: RenderedCompactState) -> Action:
            return TypeAction(n=1, text="super-secret-value")

        async def act(action: Action, idx: int) -> ResultEnvelope:
            return ResultEnvelope(
                action_id=f"sec-{idx}", verb=action.verb, success=True, latency_ms=1.0
            )

        async def probe() -> ObservationContext:
            return ObservationContext(url="app://site/login")

        return KernelLoop(
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=ckpts,
            kill_switch=kill,
            perceive=perceive,
            decide=decide,
            act=act,
            probe=probe,
            on_trajectory=traj.record,
            on_event=renderer.handle_event,
        )

    out = io.StringIO()
    code = main(
        ["run", "--task", "type secret", "--live", "--db", str(db_path)],
        stream=out,
        router=router,
        registry=load_tool_registry(),
        input_fn=lambda _p: "a",
        kernel_factory=secret_factory,
    )
    assert code == 0
    assert "SKIPPED PLAYBOOK SAVE (INV-2)" in out.getvalue()
    assert not list((tmp_path / "playbooks").glob("*.json"))