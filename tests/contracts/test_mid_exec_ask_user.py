"""Unit & contract tests for HITL-ASK-01 mid-execution ask_user via G3 gates."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from merlin.clients.cli.gates_prompt import prompt_gate_decision_sync
from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord
from merlin.core.distiller import TrajectoryStore
from merlin.core.dsl import (
    AskUserAction,
    ClickAction,
    ResultEnvelope,
    SelectAction,
    TypeAction,
)
from merlin.core.gates import GateDecision, GateQueue, build_g3_request
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep, RunPlan
from merlin.core.planning.planner import clarify_if_ambiguous
from merlin.core.planning.registry import load_tool_registry
from merlin.core.planning.validator import DagNode, DagPlan
from merlin.core.verify import ObservationContext
from merlin.pool import (
    CallLedger,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)
from merlin.runtime import MultiBodyRuntime, execute_live_dag


def _db_contains_text(db_path: Path, needle: str) -> bool:
    conn = sqlite3.connect(db_path)
    try:
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in tables:
            for row in conn.execute(f'SELECT * FROM "{table}"').fetchall():
                if any(needle in str(col) for col in row if col is not None):
                    return True
        return False
    finally:
        conn.close()


def _make_mock_router(tmp_path: Path, contents: list[str]) -> ModelRouter:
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
                id="mock-small",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-decide",
                tier="small",
                roles=("decide",),
                priority=1,
            ),
        ),
    )
    mock = DeterministicMockProvider(
        [MockStep(content=c) for c in contents],
        provider_id="mock-small",
        model="mock-decide",
    )
    return ModelRouter(cfg, CallLedger(tmp_path / "ledger.db"), adapters={"mock-small": mock})


def test_gates_prompt_g3_freetext_options_clarify_and_inv4() -> None:
    """Free-text empty-options G3 prompts, option index mapping, EOFError/empty INV-4."""
    free_req = build_g3_request(
        gate_id="g3-free",
        run_id="r1",
        step_index=0,
        intended_action='{"verb":"ask_user","question":"Telephone?"}',
        question="What value should be entered for Telephone?",
    )
    out = io.StringIO()
    answers = iter(["", "0300-1234567"])
    dec = prompt_gate_decision_sync(free_req, stream=out, input_fn=lambda _p: next(answers))
    assert dec is not None
    assert dec.outcome == "approve"
    assert dec.note == "0300-1234567"
    assert "[G3 CLARIFICATION REQUIRED]" in out.getvalue()

    opt_req = build_g3_request(
        gate_id="g3-opt",
        run_id="r1",
        step_index=1,
        intended_action='{"verb":"ask_user","question":"Country?"}',
        question="Select country",
        options=("Pakistan", "United Kingdom"),
    )
    dec_opt = prompt_gate_decision_sync(
        opt_req, stream=io.StringIO(), input_fn=lambda _p: "1"
    )
    assert dec_opt is not None
    assert dec_opt.note == "Pakistan"

    # Pre-exec clarify_if_ambiguous uses {"label": "Q1", "question": "..."} — never map "1"->"Q1".
    q_req = build_g3_request(
        gate_id="g3-q",
        run_id="r1",
        step_index=0,
        intended_action="ask_user('which?')",
        candidates=[{"label": "Q1", "question": "Which ranking?"}],
    )
    dec_q = prompt_gate_decision_sync(q_req, stream=io.StringIO(), input_fn=lambda _p: "1")
    assert dec_q is not None
    assert dec_q.note == "1"

    def _eof(_p: str) -> str:
        raise EOFError

    assert prompt_gate_decision_sync(free_req, stream=io.StringIO(), input_fn=_eof) is None

    # SEC-1: sensitive G3 rejects /ai, /edit, and /prev and re-prompts cleanly
    sens_req = build_g3_request(
        gate_id="g3-sens",
        run_id="r1",
        step_index=2,
        intended_action='{"verb":"ask_user","question":"Password?"}',
        question="Enter password",
        sensitive=True,
    )
    sens_out = io.StringIO()
    sens_inputs = iter(["/ai guess", "/edit", "/prev", "Secret!99"])
    sens_dec = prompt_gate_decision_sync(
        sens_req, stream=sens_out, input_fn=lambda _p: next(sens_inputs)
    )
    assert sens_dec is not None
    assert sens_dec.note == "Secret!99"
    assert "SEC-1" in sens_out.getvalue()


async def test_kernel_loop_executes_ask_user_natively_and_masks_secrets(
    tmp_path: Path,
) -> None:
    """KernelLoop.execute_step(AskUserAction) uses G3, obeys INV-4, and leaks 0 secret bytes."""
    assert "timeout" not in inspect.signature(GateQueue.wait_for_decision).parameters

    db_path = tmp_path / "ask_loop.db"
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
    traj = TrajectoryStore(db_path)
    kill = KillSwitch()
    secret = "UltraS3cr3t!Pass"

    async def _perceive() -> CompactPageState:
        return CompactPageState(
            title="Login",
            mode="dom",
            elements=(ElementRecord(role="input", label="Password", is_password=True),),
        )

    async def _decide(_s: PlanStep, _r: Any) -> AskUserAction:
        return AskUserAction(question="Enter password")

    async def _act(_a: Any, _i: int) -> ResultEnvelope:
        raise AssertionError("AskUserAction must not invoke act()")

    async def _probe() -> ObservationContext:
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
        on_trajectory=traj.record,
        require_postcondition=True,
    )
    audit.start_run(run_id="r-ask", task_text="ask password", plan_json="{}")
    loop.machine.transition("PLANNING")
    loop.machine.transition("VALIDATING")
    loop.machine.transition("EXECUTING")

    async def _answer() -> None:
        while not gates.list_pending():
            await asyncio.sleep(0.01)
        req = gates.list_pending()[0].request
        assert req.kind == "G3"
        assert req.evidence.sensitive is True
        gates.submit_decision(
            GateDecision(
                gate_id=req.gate_id,
                outcome="approve",
                decided_by="op",
                channel="cli",
                note=secret,
            )
        )

    t = asyncio.create_task(_answer())
    outcome = await loop.execute_step(
        run_id="r-ask",
        step_index=0,
        description="Ask password",
        compact_state="[PAGE]",
        action=AskUserAction(question="Enter password"),
        intended_action_json=AskUserAction(question="Enter password").model_dump_json(),
        act_fn=lambda _a: _act(_a, 0),
        gate_sensitive=True,
    )
    await t
    assert outcome.status == "VERIFIED"
    assert outcome.gate_id is not None
    assert outcome.result is not None
    assert outcome.result.output["answer"] == "***"
    assert gates.pop_ephemeral_secret(outcome.gate_id) == secret
    assert gates.pop_ephemeral_secret(outcome.gate_id) is None
    assert _db_contains_text(db_path, secret) is False

    # Abort path leaves execution ABORTED cleanly
    plan = RunPlan(
        plan_id="p-abort",
        task_text="ask and abort",
        steps=(PlanStep(step_index=0, description="ask", action=AskUserAction(question="Who?")),),
    )
    loop.machine.transition("REPORTING")
    loop.machine.transition("IDLE")

    async def _abort() -> None:
        while not gates.list_pending():
            await asyncio.sleep(0.01)
        req = gates.list_pending()[0].request
        gates.submit_decision(
            GateDecision(
                gate_id=req.gate_id,
                outcome="abort",
                decided_by="op",
                channel="cli",
            )
        )

    t_abort = asyncio.create_task(_abort())
    rep = await loop.execute_plan(run_id="r-abort", plan=plan)
    await t_abort
    assert rep.status == "ABORTED"


async def test_execute_live_dag_presubmit_guard_shifts_ids_and_masks_password(
    tmp_path: Path,
) -> None:
    """Pre-submit guard prompts missing required fields, masks pw, handles shifted DOM IDs."""
    db_path = tmp_path / "live_guard.db"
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
    traj = TrajectoryStore(db_path)
    kill = KillSwitch()
    reg = load_tool_registry()
    secret = "MyFormPw!99"
    fields: dict[str, str] = {"phone": "", "pw": "", "country": ""}
    submit_clicks = 0
    shifted = False

    # Note: runtime.decide stays unmodified; mock click + 2 extract nulls (pw skipped per SEC-1).
    router = _make_mock_router(
        tmp_path,
        [json.dumps({"verb": "click", "n": 4}), '{"value": null}', '{"value": null}'],
    )
    runtime = MultiBodyRuntime(router=router)

    async def _fake_perceive() -> CompactPageState:
        elems = [
            ElementRecord(
                role="input",
                label="Telephone",
                value=fields["phone"],
                required=True,
                selector_hint='[data-merlin-id="1"]',
            ),
            ElementRecord(
                role="input",
                label="Password",
                value=fields["pw"],
                required=True,
                is_password=True,
                selector_hint='[data-merlin-id="2"]',
            ),
            ElementRecord(
                role="select",
                label="Country",
                value=fields["country"],
                options=("PK", "UK"),
                required=True,
                selector_hint='[data-merlin-id="3"]',
            ),
        ]
        # After first fill, insert an extra decorative link shifting Submit ID from 4 -> 5.
        if shifted:
            elems.append(
                ElementRecord(
                    role="link",
                    label="Help",
                    value="#help",
                    selector_hint='[data-merlin-id="4"]',
                )
            )
            submit_id = 5
        else:
            submit_id = 4
        elems.append(
            ElementRecord(
                role="button",
                label="Register",
                attributes={"type": "submit"},
                automation_id="btn-register",
                selector_hint=f'[data-merlin-id="{submit_id}"]',
            )
        )
        return CompactPageState(
            title="Register",
            url="https://example.test/register",
            mode="dom",
            elements=tuple(elems),
        )

    async def _fake_act(action: Any, step_index: int) -> ResultEnvelope:
        nonlocal submit_clicks, shifted
        if isinstance(action, TypeAction):
            if action.n == 1:
                fields["phone"] = action.text
                shifted = True
                return ResultEnvelope(
                    action_id=f"a-{step_index}",
                    verb="type",
                    success=True,
                    output={"read_back_matched": True, "read_back_value": action.text},
                    latency_ms=1.0,
                )
            if action.n == 2:
                fields["pw"] = action.text
                return ResultEnvelope(
                    action_id=f"a-{step_index}",
                    verb="type",
                    success=True,
                    output={"read_back_matched": True, "read_back_value": "***"},
                    latency_ms=1.0,
                )
        if isinstance(action, SelectAction) and action.n == 3:
            fields["country"] = action.option
            return ResultEnvelope(
                action_id=f"a-{step_index}",
                verb="select",
                success=True,
                output={"selection_verified": True, "values": [action.option]},
                latency_ms=1.0,
            )
        if isinstance(action, ClickAction):
            assert action.n == 5, f"Expected refreshed submit id 5, got {action.n}"
            submit_clicks += 1
            return ResultEnvelope(
                action_id=f"a-{step_index}",
                verb="click",
                success=True,
                output={"navigated": True, "url": "https://example.test/done"},
                latency_ms=1.0,
            )
        raise AssertionError(f"Unexpected action: {action!r}")

    runtime.perceive = _fake_perceive  # type: ignore[method-assign]
    runtime.act = _fake_act  # type: ignore[method-assign]

    dag = DagPlan(
        task="submit registration",
        nodes=(DagNode(id="s1", tool="browser.submit", args={"n": 1}, description="Submit"),),
    )

    replies = iter(["0300-1234567", secret, "PK"])

    async def _operator() -> None:
        while True:
            pending = gates.list_pending()
            for rec in pending:
                if rec.request.kind == "G3":
                    ans = next(replies)
                    gates.submit_decision(
                        GateDecision(
                            gate_id=rec.request.gate_id,
                            outcome="approve",
                            decided_by="op",
                            channel="cli",
                            note=ans,
                        )
                    )
                else:
                    gates.submit_decision(
                        GateDecision(
                            gate_id=rec.request.gate_id,
                            outcome="approve",
                            decided_by="op",
                            channel="cli",
                        )
                    )
            if submit_clicks == 1 and not gates.list_pending():
                break
            await asyncio.sleep(0.01)

    op_task = asyncio.create_task(_operator())
    try:
        rep = await execute_live_dag(
            dag,
            reg,
            runtime,
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=ckpts,
            kill_switch=kill,
            run_id="r-guard",
            trajectory_store=traj,
        )
    finally:
        op_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await op_task

    assert rep.status == "COMPLETED"
    assert fields["phone"] == "0300-1234567"
    assert fields["pw"] == secret
    assert fields["country"] == "PK"
    assert submit_clicks == 1
    assert rep.inv1_violations == 0
    assert rep.inv6_valid is True
    assert _db_contains_text(db_path, secret) is False
    assert secret not in json.dumps(rep.outputs)


async def test_execute_live_dag_presubmit_abort_blocks_submit(tmp_path: Path) -> None:
    """Aborting a pre-submit G3 prompt prevents clicking submit (INV-1)."""
    db_path = tmp_path / "abort_guard.db"
    audit = AuditStore(db_path)
    gates = GateQueue(db_path)
    ckpts = CheckpointStore(db_path)
    kill = KillSwitch()
    reg = load_tool_registry()
    submit_clicks = 0

    router = _make_mock_router(
        tmp_path,
        [json.dumps({"verb": "click", "n": 2}), '{"value": null}'],
    )
    runtime = MultiBodyRuntime(router=router)

    async def _fake_perceive() -> CompactPageState:
        return CompactPageState(
            title="Form",
            mode="dom",
            elements=(
                ElementRecord(role="input", label="Email", value="", required=True),
                ElementRecord(
                    role="button",
                    label="Submit",
                    attributes={"type": "submit"},
                ),
            ),
        )

    async def _fake_act(action: Any, step_index: int) -> ResultEnvelope:
        nonlocal submit_clicks
        del action, step_index
        submit_clicks += 1
        return ResultEnvelope(action_id="x", verb="click", success=True, latency_ms=1.0)

    runtime.perceive = _fake_perceive  # type: ignore[method-assign]
    runtime.act = _fake_act  # type: ignore[method-assign]

    dag = DagPlan(
        task="submit form",
        nodes=(DagNode(id="s1", tool="browser.submit", args={"n": 1}),),
    )

    async def _abort_g3() -> None:
        while not gates.list_pending():
            await asyncio.sleep(0.01)
        req = gates.list_pending()[0].request
        assert req.kind == "G3"
        gates.submit_decision(
            GateDecision(gate_id=req.gate_id, outcome="abort", decided_by="op", channel="cli")
        )

    t = asyncio.create_task(_abort_g3())
    rep = await execute_live_dag(
        dag,
        reg,
        runtime,
        audit_store=audit,
        gate_queue=gates,
        checkpoint_store=ckpts,
        kill_switch=kill,
        run_id="r-guard-abort",
    )
    await t
    assert rep.status == "ABORTED"
    assert submit_clicks == 0


async def test_clarify_if_ambiguous_unaffected(tmp_path: Path) -> None:
    """Smoke check: pre-execution clarify_if_ambiguous continues working cleanly."""
    gates = GateQueue(tmp_path / "clar.db")

    async def _reply() -> None:
        while not gates.list_pending():
            await asyncio.sleep(0.01)
        req = gates.list_pending()[0].request
        gates.submit_decision(
            GateDecision(
                gate_id=req.gate_id,
                outcome="approve",
                decided_by="op",
                channel="cli",
                note="last 7 days",
            )
        )

    t = asyncio.create_task(_reply())
    ok, ans = await clarify_if_ambiguous("Get the latest reports", gate_queue=gates, run_id="r-c")
    await t
    assert ok is True
    assert ans == "last 7 days"


def test_draft_session_tracks_full_values_and_undo_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_DraftSession keeps full >120-char fields, bounds chat_turns, undoes, & opens editor."""
    import subprocess

    import merlin.runtime as rt

    session = rt._DraftSession(task_text="Apply remote", max_history_turns=2)
    long_exp = "Built distributed Python and Playwright automation tools " * 4
    assert len(long_exp) > 120
    session.record_accepted("Experience Summary:", long_exp)
    assert long_exp in session.format_accepted_fields()

    session.push_draft("Profile:", "draft 1", "Draft one text")
    session.push_draft("Profile:", "draft 2", "Draft two text")
    session.push_draft("Profile:", "draft 3", "Draft three text")
    assert session.can_undo("Profile:") is True
    assert session.pop_previous_draft("Profile:") == "Draft two text"
    assert session.pop_previous_draft("Profile:") == "Draft one text"
    assert session.pop_previous_draft("Profile:") is None
    assert "Turn 1" in session.format_chat_history()
    assert len(session.chat_turns) == 2

    launched: list[list[str]] = []

    def _fake_run(cmd: list[str], *, check: bool) -> None:
        assert check is True
        launched.append(cmd)
        Path(cmd[-1]).write_text("Edited in notepad", encoding="utf-8")

    monkeypatch.setenv("EDITOR", "notepad")
    monkeypatch.setattr(subprocess, "run", _fake_run)
    edited = rt._edit_text_in_external_editor_sync("Initial")
    assert edited == "Edited in notepad"
    assert launched and launched[0][0] == "notepad"


def test_compact_g3_rendering_batch_parser_and_search_submit_guard() -> None:
    """Compact G3 hides raw DOM wall, batch parser preserves commas, search skips G1."""
    from merlin.clients.cli.gates_prompt import render_gate_evidence
    from merlin.core.compact import render_compact_state
    from merlin.runtime import _is_submit_click, _parse_batched_field_answers

    input_req = build_g3_request(
        gate_id="g3-in",
        run_id="r1",
        step_index=0,
        intended_action='{"verb":"ask_user","question":"City?"}',
        question="Enter city",
        compact_state="[1] input 'City'",
        prompt_purpose="input",
    )
    buf = io.StringIO()
    render_gate_evidence(input_req, buf)
    out = buf.getvalue()
    assert "MERLIN [INPUT REQUIRED]" in out
    assert "Intended Action" not in out
    assert "[1] input" not in out

    disambig_req = build_g3_request(
        gate_id="g3-dis",
        run_id="r1",
        step_index=0,
        intended_action="resolve_target('images')",
        candidates=[{"path": "D:/a/images", "count": 2, "size_bytes": 100}],
        compact_state="[1] dir",
    )
    buf2 = io.StringIO()
    render_gate_evidence(disambig_req, buf2)
    assert "Intended Action" in buf2.getvalue()

    parsed = _parse_batched_field_answers(
        "1=Built Python, Playwright apps, 2=immediately, 9=ignored", 2
    )
    assert parsed == {1: "Built Python, Playwright apps", 2: "immediately"}
    assert _parse_batched_field_answers("one", 2) == {}

    rendered = render_compact_state(
        CompactPageState(
            title="Store",
            mode="dom",
            elements=(
                ElementRecord(
                    role="button",
                    label="Search",
                    attributes={"type": "submit", "region": "search"},
                    selector_hint='[data-merlin-id="1"]',
                ),
                ElementRecord(
                    role="button",
                    label="Place Order",
                    attributes={"type": "submit", "region": "main"},
                    selector_hint='[data-merlin-id="2"]',
                ),
            ),
        )
    )
    assert _is_submit_click(rendered, ClickAction(n=1)) is False
    assert _is_submit_click(rendered, ClickAction(n=2)) is True


async def test_live_dag_batches_fields_strips_ai_steering_and_replans_mismatch(
    tmp_path: Path,
) -> None:
    """Tests FailAction grounded replan, /ai open-steering strip, and 2-field form batching."""
    db_path = tmp_path / "slice4_e2e.db"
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
    reg = load_tool_registry()
    secret = "BatchPw!88"
    fields = {"name": "", "city": "", "pw": ""}
    submit_clicks = 0

    replan_json = json.dumps(
        {
            "status": "OK",
            "task": "sort and submit",
            "nodes": [
                {"id": "s1_fix", "tool": "browser.click", "args": {"n": 1}, "description": "Sort"},
                {
                    "id": "s2",
                    "tool": "browser.submit",
                    "args": {"n": 1},
                    "after": ["s1_fix"],
                    "description": "Submit",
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
                id="mock-small",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-s",
                tier="small",
                roles=("decide", "extract"),
                priority=1,
            ),
            ProviderConfig(
                id="mock-large",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-l",
                tier="large",
                roles=("plan", "replan"),
                priority=1,
            ),
        ),
    )
    m_small = DeterministicMockProvider(
        [
            MockStep(content=json.dumps({"verb": "fail", "reason": "MISMATCH: combobox present"})),
            MockStep(
                content=json.dumps({"verb": "ask_user", "question": "Proceed?", "options": []})
            ),
            MockStep(content=json.dumps({"verb": "done", "summary": "skipped per operator"})),
            MockStep(content=json.dumps({"verb": "click", "n": 5})),
        ],
        provider_id="mock-small",
        model="mock-s",
    )
    m_large = DeterministicMockProvider(
        [MockStep(content=replan_json)],
        provider_id="mock-large",
        model="mock-l",
    )
    router = ModelRouter(
        cfg, CallLedger(tmp_path / "l.db"), adapters={"mock-small": m_small, "mock-large": m_large}
    )
    runtime = MultiBodyRuntime(router=router)

    async def _fake_perceive() -> CompactPageState:
        return CompactPageState(
            title="Catalog Form",
            url="https://shop.test/items",
            mode="dom",
            elements=(
                ElementRecord(
                    role="button",
                    label="Sort By: Best Match",
                    expanded=False,
                    selector_hint='[data-merlin-id="1"]',
                ),
                ElementRecord(
                    role="input",
                    label="Full Name",
                    value=fields["name"],
                    required=True,
                    selector_hint='[data-merlin-id="2"]',
                ),
                ElementRecord(
                    role="input",
                    label="City",
                    value=fields["city"],
                    required=True,
                    selector_hint='[data-merlin-id="3"]',
                ),
                ElementRecord(
                    role="input",
                    label="Password",
                    value=fields["pw"],
                    required=True,
                    is_password=True,
                    selector_hint='[data-merlin-id="4"]',
                ),
                ElementRecord(
                    role="button",
                    label="Submit",
                    attributes={"type": "submit"},
                    selector_hint='[data-merlin-id="5"]',
                ),
            ),
        )

    async def _fake_act(action: Any, step_index: int) -> ResultEnvelope:
        nonlocal submit_clicks
        if isinstance(action, TypeAction):
            if action.n == 2:
                fields["name"] = action.text
                return ResultEnvelope(
                    action_id=f"a-{step_index}",
                    verb="type",
                    success=True,
                    output={"read_back_matched": True, "read_back_value": action.text},
                    latency_ms=1.0,
                )
            if action.n == 3:
                fields["city"] = action.text
                return ResultEnvelope(
                    action_id=f"a-{step_index}",
                    verb="type",
                    success=True,
                    output={"read_back_matched": True, "read_back_value": action.text},
                    latency_ms=1.0,
                )
            if action.n == 4:
                fields["pw"] = action.text
                return ResultEnvelope(
                    action_id=f"a-{step_index}",
                    verb="type",
                    success=True,
                    output={"read_back_matched": True, "read_back_value": "***"},
                    latency_ms=1.0,
                )
        if isinstance(action, ClickAction) and action.n == 5:
            submit_clicks += 1
            return ResultEnvelope(
                action_id=f"a-{step_index}",
                verb="click",
                success=True,
                output={"navigated": True, "url": "https://shop.test/done"},
                latency_ms=1.0,
            )
        raise AssertionError(f"Unexpected action: {action!r}")

    runtime.perceive = _fake_perceive  # type: ignore[method-assign]
    runtime.act = _fake_act  # type: ignore[method-assign]
    dag = DagPlan(
        task="sort and submit",
        nodes=(DagNode(id="s1", tool="browser.click", args={"n": 1}, description="Sort"),),
    )

    replies = iter(["/ai skip sorting", "1=Ali Khan, 2=Lahore", secret])
    g3_count = 0

    async def _op() -> None:
        nonlocal g3_count
        while True:
            for rec in gates.list_pending():
                if rec.request.kind == "G3":
                    g3_count += 1
                    gates.submit_decision(
                        GateDecision(
                            gate_id=rec.request.gate_id,
                            outcome="approve",
                            decided_by="op",
                            channel="cli",
                            note=next(replies),
                        )
                    )
                else:
                    gates.submit_decision(
                        GateDecision(
                            gate_id=rec.request.gate_id,
                            outcome="approve",
                            decided_by="op",
                            channel="cli",
                        )
                    )
            if submit_clicks == 1 and not gates.list_pending():
                break
            await asyncio.sleep(0.01)

    op_t = asyncio.create_task(_op())
    try:
        rep = await execute_live_dag(
            dag,
            reg,
            runtime,
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=ckpts,
            kill_switch=kill,
            run_id="r-slice4",
        )
    finally:
        op_t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await op_t

    assert rep.status == "COMPLETED"
    assert g3_count == 3  # 1 open steer + 1 batched (Name+City) + 1 masked password
    assert fields == {"name": "Ali Khan", "city": "Lahore", "pw": secret}
    assert submit_clicks == 1
    assert _db_contains_text(db_path, secret) is False
    # Replanner received live DOM state & URL; /ai prefix was stripped for open steering.
    replan_req_text = m_large.recorded_requests[0].messages[-1].content
    assert "Sort By: Best Match" in replan_req_text
    assert "https://shop.test/items" in replan_req_text
    assert any(v == "skip sorting" for v in rep.outputs.values())