"""Unit tests for CLI-01 intake/params/row loading and CLI-02 live streaming renderer."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from merlin.clients.cli import (
    CliInputError,
    CliProgressRenderer,
    load_rows_file,
    main,
    merge_row_context,
    parse_param_pairs,
    prompt_for_task,
)
from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.dsl import Action, ClickAction, ResultEnvelope
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep, RunPlan
from merlin.core.planning import load_tool_registry
from merlin.core.verify import ObservationContext, UrlContainsSpec
from merlin.pool import (
    CallLedger,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)


def _mock_router(tmp_path: Path, payload: str) -> ModelRouter:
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
                model="mock-planner",
                tier="large",
                roles=("plan",),
                priority=1,
            ),
        ),
    )
    ledger = CallLedger(tmp_path / "cli_ledger.db")
    mock = DeterministicMockProvider(
        [MockStep(content=payload, prompt_tokens=30, completion_tokens=20, latency_ms=15.0)],
        provider_id="mock-large",
        model="mock-planner",
    )
    return ModelRouter(cfg, ledger, adapters={"mock-large": mock})


def test_parse_params_and_row_files_csv_and_json(tmp_path: Path) -> None:
    params = parse_param_pairs(["account=00123", "mode=test"])
    assert params == {"account": "00123", "mode": "test"}  # Preserves leading zeros

    with pytest.raises(CliInputError, match="key=value"):
        parse_param_pairs(["bad_pair"])
    with pytest.raises(CliInputError, match="empty"):
        parse_param_pairs(["=value"])

    csv_path = tmp_path / "rows.csv"
    csv_path.write_text("name,code\nAlice,007\nBob,008\n", encoding="utf-8-sig")
    csv_rows = load_rows_file(csv_path)
    assert csv_rows == [{"name": "Alice", "code": "007"}, {"name": "Bob", "code": "008"}]

    json_path = tmp_path / "rows.json"
    json_path.write_text(json.dumps([{"name": "Sara"}]), encoding="utf-8")
    assert load_rows_file(json_path) == [{"name": "Sara"}]

    merged = merge_row_context(params, csv_rows[0])
    assert merged["row"]["code"] == "007"
    assert merged["account"] == "00123"

    txt_path = tmp_path / "rows.txt"
    txt_path.write_text("nope", encoding="utf-8")
    with pytest.raises(CliInputError, match="Unsupported"):
        load_rows_file(txt_path)


def test_prompt_for_task_skips_blank_lines() -> None:
    inputs = iter(["", "   ", "Check inbox status"])
    assert prompt_for_task(input_fn=lambda _p: next(inputs)) == "Check inbox status"


def test_cli_dry_plan_streams_llm_and_dag_and_blocked(tmp_path: Path) -> None:
    valid_dag = json.dumps(
        {
            "status": "OK",
            "task": "search files",
            "nodes": [{"id": "s1", "tool": "es.search", "args": {"query": "notes"}}],
        }
    )
    out = io.StringIO()
    code = main(
        ["run", "--dry-plan", "--db", str(tmp_path / "dry.db")],
        stream=out,
        input_fn=lambda _p: "Find my notes",
        router=_mock_router(tmp_path, valid_dag),
        registry=load_tool_registry(),
    )
    text = out.getvalue()
    assert code == 0
    assert "[+" in text
    assert "LLM [plan] mock-large/mock-planner | 50 tok | 15 ms" in text
    assert "PLAN OK: 1 DAG node(s)" in text
    assert "es.search" in text

    blocked_dag = json.dumps(
        {
            "status": "BLOCKED",
            "reason": "Missing quantum hardware tool",
            "missing_capabilities": ["quantum.exec"],
        }
    )
    out_blk = io.StringIO()
    code_blk = main(
        ["run", "--task", "Run quantum circuit", "--dry-plan", "--db", str(tmp_path / "blk.db")],
        stream=out_blk,
        router=_mock_router(tmp_path / "blk", blocked_dag),
        registry=load_tool_registry(),
    )
    assert code_blk == 2
    assert "PLAN BLOCKED:" in out_blk.getvalue()


def test_cli_submits_plan_file_and_streams_live_events(tmp_path: Path) -> None:
    plan = RunPlan(
        plan_id="cli-pilot",
        task_text="click submit button",
        steps=(
            PlanStep(
                step_index=0,
                description="click next",
                action=ClickAction(n=1),
                expect=UrlContainsSpec(substring="/ok"),
            ),
        ),
    )
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(plan.model_dump_json(), encoding="utf-8")

    def fake_factory(
        audit: AuditStore,
        gates: GateQueue,
        ckpts: CheckpointStore,
        kill: KillSwitch,
        renderer: CliProgressRenderer,
    ) -> KernelLoop:
        async def perceive() -> CompactPageState:
            return CompactPageState(
                title="T",
                url="app://start",
                mode="dom",
                elements=(ElementRecord(role="button", label="Next"),),
            )

        async def decide(_s: PlanStep, _r: RenderedCompactState) -> Action:
            return ClickAction(n=1)

        async def act(action: Action, idx: int) -> ResultEnvelope:
            renderer.render_step(idx, "click next", action.model_dump_json())
            return ResultEnvelope(
                action_id=f"a-{idx}",
                verb=action.verb,
                success=True,
                latency_ms=3.0,
            )

        async def probe() -> ObservationContext:
            return ObservationContext(url="app://ok")

        return KernelLoop(
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=ckpts,
            kill_switch=kill,
            perceive=perceive,
            decide=decide,
            act=act,
            probe=probe,
            on_event=renderer.handle_event,
            poll_interval_s=0.01,
            poll_timeout_s=0.5,
        )

    out = io.StringIO()
    code = main(
        ["run", "--plan-file", str(plan_file), "--db", str(tmp_path / "run.db")],
        stream=out,
        kernel_factory=fake_factory,
    )
    text = out.getvalue()
    assert code == 0
    assert "TASK: click submit button" in text
    assert "STEP 0: click next" in text
    assert "STEP 0: VERIFIED" in text
    assert "REPORT [COMPLETED]" in text