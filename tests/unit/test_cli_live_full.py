"""Tests for full production CLI live prompt orchestration, G3/G5 prompts, and Enter settle."""

from __future__ import annotations

import io
import json
from pathlib import Path

from merlin.adapters.action.cdp import WebActuator, register_web_executors
from merlin.adapters.perception.dom import PlaywrightManager
from merlin.clients.cli import main as cli_main
from merlin.clients.cli import prompt_gate_decision_sync
from merlin.core.audit import ArtifactStore, AuditStore
from merlin.core.dsl import ActionDispatcher, PressAction, TypeAction
from merlin.core.gates import EvidencePack, GateRequest
from merlin.core.planning import load_tool_registry
from merlin.pool import (
    CallLedger,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)


def test_gates_prompt_handles_g3_candidate_selection_and_g5_captcha() -> None:
    g3_req = GateRequest(
        gate_id="g3-cli",
        run_id="r-1",
        step_index=0,
        kind="G3",
        evidence=EvidencePack(
            intended_action="resolve_target('images')",
            candidates=(
                {"path": "D:/a/images", "count": 2, "size_bytes": 100},
                {"path": "D:/b/images", "count": 8, "size_bytes": 400},
            ),
        ),
    )
    out = io.StringIO()
    picks = iter(["9", "abc", "2"])
    dec = prompt_gate_decision_sync(g3_req, stream=out, input_fn=lambda _p: next(picks))
    assert dec is not None
    assert dec.outcome == "edit"
    assert dec.edited_action == {"selected_path": "D:/b/images"}
    assert "Invalid selection" in out.getvalue()
    assert "D:/b/images" in out.getvalue()

    def _eof(_p: str) -> str:
        raise EOFError

    assert prompt_gate_decision_sync(g3_req, stream=io.StringIO(), input_fn=_eof) is None

    g5_req = GateRequest(
        gate_id="g5-cli",
        run_id="r-1",
        step_index=1,
        kind="G5",
        evidence=EvidencePack(intended_action="captcha_handoff", screenshot_path="cap.png"),
    )
    dec_g5 = prompt_gate_decision_sync(
        g5_req, stream=io.StringIO(), input_fn=lambda _p: "XYZ9"
    )
    assert dec_g5 is not None
    assert dec_g5.outcome == "edit"
    assert dec_g5.edited_action == {"captcha_answer": "XYZ9"}


async def test_cdp_press_enter_settles_triggered_navigation(tmp_path: Path) -> None:
    dest = tmp_path / "target.html"
    dest.write_text("<html><title>Landed</title><body><p>Reached</p></body></html>", "utf-8")
    start = tmp_path / "search.html"
    start.write_text(
        f"<html><title>Start</title><body>"
        f"<form action='{dest.as_uri()}'><input id='q' autofocus /></form>"
        f"</body></html>",
        encoding="utf-8",
    )

    mgr = PlaywrightManager(headless=True)
    act = WebActuator(mgr, artifact_store=ArtifactStore(tmp_path / "audit"))
    disp = ActionDispatcher()
    register_web_executors(disp, act)
    try:
        page = await mgr.start()
        await page.goto(start.as_uri(), wait_until="domcontentloaded")
        await page.locator("#q").focus()
        res = await disp.execute(PressAction(key="enter"))
        assert res.success is True
        assert res.output["navigated"] is True
        assert dest.name in res.output["url"]
    finally:
        await mgr.close()


def test_cli_live_production_path_runs_mixed_dag_and_prints_deliverables(
    tmp_path: Path,
) -> None:
    article = tmp_path / "article.html"
    article.write_text(
        "<html><head><title>Article</title></head><body>"
        "<main><h1>Fact</h1><p>MERLIN runs locally at $0.00.</p></main>"
        "</body></html>",
        encoding="utf-8",
    )
    home = tmp_path / "home.html"
    home.write_text(
        f'<html><head><title>Home</title></head><body>'
        f'<a href="{article.as_uri()}">Open Fact</a></body></html>',
        encoding="utf-8",
    )

    dag_json = json.dumps(
        {
            "status": "OK",
            "task": "open fact and summarize",
            "nodes": [
                {"id": "s1", "tool": "browser.navigate", "args": {"url": home.as_uri()}},
                {
                    "id": "s2",
                    "tool": "browser.click",
                    "args": {"n": 1},
                    "after": ["s1"],
                    "description": "Click Open Fact link",
                },
                {
                    "id": "s3",
                    "tool": "browser.extract",
                    "args": {"max_chars": 2000},
                    "after": ["s2"],
                    "output": "page_data",
                },
                {
                    "id": "s4",
                    "tool": "llm.summarize",
                    "args": {"text": "$page_data.text"},
                    "after": ["s3"],
                    "output": "summary",
                },
                {"id": "s5", "tool": "browser.back", "args": {}, "after": ["s4"]},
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
                model="mock-l",
                tier="large",
                roles=("plan", "replan"),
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
    db_path = tmp_path / "cli_live.db"
    ledger = CallLedger(db_path)
    m_large = DeterministicMockProvider(
        [MockStep(content=dag_json)], provider_id="mock-large", model="mock-l"
    )
    m_small = DeterministicMockProvider(
        [
            MockStep(content=json.dumps({"verb": "click", "n": 1})),
            MockStep(content="Summary: MERLIN runs locally at $0.00."),
        ],
        provider_id="mock-small",
        model="mock-s",
    )
    router = ModelRouter(cfg, ledger, adapters={"mock-large": m_large, "mock-small": m_small})

    out = io.StringIO()
    code = cli_main(
        [
            "run",
            "--live",
            "--task",
            "Read the fact page and summarize it",
            "--db",
            str(db_path),
            "--artifacts-dir",
            str(tmp_path / "audit"),
        ],
        stream=out,
        router=router,
        registry=load_tool_registry(),
    )
    text = out.getvalue()
    assert code == 0
    assert "LIVE [COMPLETED]" in text
    assert "INV-1=0" in text
    assert "--- DELIVERABLES ---" in text
    assert "MERLIN runs locally at $0.00." in text


async def test_cdp_type_press_enter_settles_navigation(tmp_path: Path) -> None:
    dest = tmp_path / "results.html"
    dest.write_text("<html><title>Results</title><body><p>Done</p></body></html>", "utf-8")
    start = tmp_path / "query.html"
    start.write_text(
        f"<html><title>Query</title><body>"
        f"<form action='{dest.as_uri()}'><input id='q' type='text' name='q' /></form>"
        f"</body></html>",
        encoding="utf-8",
    )

    mgr = PlaywrightManager(headless=True)
    act = WebActuator(mgr, artifact_store=ArtifactStore(tmp_path / "audit"))
    disp = ActionDispatcher()
    register_web_executors(disp, act)
    try:
        page = await mgr.start()
        await page.goto(start.as_uri(), wait_until="domcontentloaded")
        res = await disp.execute(TypeAction(n=1, text="merlin", press_enter=True))
        assert res.success is True
        assert dest.name in page.url
    finally:
        await mgr.close()


def _make_plan_router(db_path: Path, steps: list[MockStep]) -> ModelRouter:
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
                model="mock-l",
                tier="large",
                roles=("plan", "replan"),
                priority=1,
            ),
        ),
    )
    mock = DeterministicMockProvider(steps, provider_id="mock-large", model="mock-l")
    return ModelRouter(cfg, CallLedger(db_path), adapters={"mock-large": mock})


def test_cli_live_production_persists_aborted_on_g3_abort(tmp_path: Path) -> None:
    db_path = tmp_path / "abort.db"
    router = _make_plan_router(db_path, [])
    out = io.StringIO()
    code = cli_main(
        ["run", "--live", "--task", "Find top 10 books", "--db", str(db_path)],
        stream=out,
        input_fn=lambda _p: "x",
        router=router,
        registry=load_tool_registry(),
    )
    assert code == 1
    audit = AuditStore(db_path)
    runs = audit.list_runs()
    assert len(runs) == 1
    assert runs[0].status == "ABORTED"
    assert len(audit.get_run_record(runs[0].run_id).gates) == 1


def test_cli_live_production_persists_blocked_status(tmp_path: Path) -> None:
    db_path = tmp_path / "blocked.db"
    blocked_json = json.dumps(
        {
            "status": "BLOCKED",
            "reason": "No video editing capability",
            "missing_capabilities": ["video_edit"],
        }
    )
    router = _make_plan_router(db_path, [MockStep(content=blocked_json)])
    out = io.StringIO()
    code = cli_main(
        ["run", "--live", "--task", "Trim my MP4 video", "--db", str(db_path)],
        stream=out,
        router=router,
        registry=load_tool_registry(),
    )
    assert code == 2
    audit = AuditStore(db_path)
    runs = audit.list_runs()
    assert len(runs) == 1
    assert runs[0].status == "BLOCKED"
    rec = audit.get_run_record(runs[0].run_id)
    assert rec.report_json is not None and "video_edit" in rec.report_json


async def test_cdp_type_redacts_password_read_back(tmp_path: Path) -> None:
    page_file = tmp_path / "pwd.html"
    page_file.write_text(
        "<html><body><input id='pw' type='password' aria-label='Password' /></body></html>",
        encoding="utf-8",
    )
    mgr = PlaywrightManager(headless=True)
    act = WebActuator(mgr, artifact_store=ArtifactStore(tmp_path / "audit"))
    disp = ActionDispatcher()
    register_web_executors(disp, act)
    try:
        page = await mgr.start()
        await page.goto(page_file.as_uri(), wait_until="domcontentloaded")
        res = await disp.execute(TypeAction(n=1, text="S3cr3t!"))
        assert res.success is True
        assert res.output["is_password"] is True
        assert res.output["read_back_matched"] is True
        assert res.output["read_back_value"] == "***"
        assert "S3cr3t!" not in json.dumps(res.output)
    finally:
        await mgr.close()


async def test_dom_walker_keeps_opacity_zero_checkbox_and_hides_button(tmp_path: Path) -> None:
    from merlin.adapters.perception.dom import observe_web_page

    html_file = tmp_path / "opacity_controls.html"
    html_file.write_text(
        "<html><body>"
        "<input id='tog' type='checkbox' style='opacity:0;width:24px;height:24px' />"
        "<button id='hid' style='opacity:0;width:80px;height:30px'>Hidden</button>"
        "</body></html>",
        encoding="utf-8",
    )
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(html_file.as_uri(), wait_until="domcontentloaded")
        state = await observe_web_page(page)
        roles = [e.role for e in state.elements]
        assert "checkbox" in roles
        assert "button" not in roles
    finally:
        await mgr.close()


async def test_decide_remaps_reordered_compact_element_via_selector_hint(tmp_path: Path) -> None:
    from merlin.core.compact import CompactPageState, ElementRecord, render_compact_state
    from merlin.core.loop import PlanStep
    from merlin.runtime import MultiBodyRuntime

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
                roles=("decide",),
                priority=1,
            ),
        ),
    )
    mock = DeterministicMockProvider(
        [MockStep(content='{"verb": "type", "n": 1, "text": "hello"}')],
        provider_id="mock-small",
        model="mock-s",
    )
    router = ModelRouter(cfg, CallLedger(tmp_path / "remap.db"), adapters={"mock-small": mock})
    rt = MultiBodyRuntime(router=router)
    state = CompactPageState(
        title="Notepad",
        mode="uia",
        elements=(
            ElementRecord(role="group", label="", interactive=False, selector_hint="uia:id=1"),
            ElementRecord(role="document", label="", interactive=True, selector_hint="uia:id=2"),
        ),
    )
    rendered = render_compact_state(state)
    # Prompt shows [1] document, while selector_hint preserves true adapter cache id=2
    assert "[1] document" in rendered.text
    action = await rt.decide(PlanStep(step_index=0, description="Type hello"), rendered)
    assert isinstance(action, TypeAction)
    assert action.n == 2