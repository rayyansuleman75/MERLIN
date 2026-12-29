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
from merlin.core.dsl import ActionDispatcher, ClickAction, PressAction, TypeAction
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
    db_path = tmp_path / "cli_live.db"
    ledger = CallLedger(db_path)
    m_large = DeterministicMockProvider(
        [
            MockStep(content=dag_json),
            MockStep(content="Summary: MERLIN runs locally at $0.00."),
        ],
        provider_id="mock-large",
        model="mock-l",
    )
    m_small = DeterministicMockProvider(
        [MockStep(content=json.dumps({"verb": "click", "n": 1}))],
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
    clarify_json = json.dumps(
        {"status": "CLARIFY", "questions": ["Which genre or criteria should be used?"]}
    )
    router = _make_plan_router(db_path, [MockStep(content=clarify_json)])
    out = io.StringIO()
    code = cli_main(
        ["run", "--live", "--task", "Recommend a book", "--db", str(db_path)],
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


def test_compact_counts_unicode_tokens_and_truncates_linearly() -> None:
    from merlin.core.compact import (
        CompactPageState,
        ElementRecord,
        count_tokens,
        render_compact_state,
    )

    assert count_tokens("نام") > 0
    assert count_tokens("مرحبا بالعالم") > 0
    assert count_tokens("hello") == 1
    assert count_tokens("") == 0

    elems = tuple(
        ElementRecord(role="button", label=f"Btn {i} نام") for i in range(600)
    )
    rendered = render_compact_state(
        CompactPageState(
            title="Perf",
            mode="dom",
            elements=elems,
            window_metadata=(("footer", "Session expires in 10:00"),),
        ),
        max_tokens=1500,
    )
    assert rendered.truncated is True
    assert rendered.token_count <= 1500
    assert '[windows] footer: "Session expires in 10:00"' in rendered.text


async def test_dom_walker_shadow_cleanup_labels_display_contents_and_mask(tmp_path: Path) -> None:
    from merlin.adapters.perception.dom import extract_dom_elements

    html_file = tmp_path / "dom_edge.html"
    html_file.write_text(
        """<html><body>
        <div style="display: contents">
          <input type="submit" value="Send Form" />
        </div>
        <label><input id="wrap_cb" type="checkbox" /> Remember me</label>
        <span id="lbl:1.a">Account</span><span id="lbl:2.b">ID</span>
        <input id="acct:1" type="text" aria-labelledby="lbl:1.a lbl:2.b" />
        <label for="spec:id.0">Special Label</label>
        <input id="spec:id.0" type="text" />
        <input type="password" value="secret" />
        <input type="text" autocomplete="cc-number" value="4111" />
        <div id="host"></div>
        <script>
          const host = document.getElementById('host');
          const sr = host.attachShadow({mode: 'open'});
          sr.innerHTML = '<label for="s:in">Shadow Field</label>' +
            '<input id="s:in" type="text" />' +
            '<button id="stale" data-merlin-id="999">Shadow Btn</button>';
        </script>
        </body></html>""",
        encoding="utf-8",
    )
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(html_file.as_uri(), wait_until="domcontentloaded")
        first = await extract_dom_elements(page)
        second = await extract_dom_elements(page)
        labels = [e.label for e in second]
        assert "Send Form" in labels
        assert "Remember me" in labels
        assert "Account ID" in labels
        assert "Special Label" in labels
        assert "Shadow Field" in labels
        assert "Shadow Btn" in labels
        # Stale shadow stamp 999 must be gone after re-walk
        stale_count = int(
            await page.evaluate(
                "() => document.getElementById('host').shadowRoot"
                ".querySelectorAll('[data-merlin-id=\"999\"]').length"
            )
        )
        assert stale_count == 0
        assert len(first) == len(second)
        shot = await mgr.capture_screenshot(tmp_path / "masked.png", mask_sensitive=True)
        assert shot.is_file() and shot.stat().st_size > 0
    finally:
        await mgr.close()


async def test_lookup_dotted_list_index_and_xls_write_strict_json(tmp_path: Path) -> None:
    import pytest

    from merlin.adapters.tools.executors import build_default_tool_executors
    from merlin.core.planning.scheduler import lookup_dotted as _lookup_dotted

    data = {"search_results": [{"url": "https://example.org/doc.pdf"}]}
    assert _lookup_dotted(data, "search_results", ".0.url") == "https://example.org/doc.pdf"
    with pytest.raises(IndexError):
        _lookup_dotted(data, "search_results", ".5.url")

    execs = build_default_tool_executors()
    out_csv = tmp_path / "sectors.csv"
    fenced = '```json\n[{"sector": "Services", "gdp_percent": "50.9%"}]\n```'
    res = await execs["xls.write"]({"file_path": str(out_csv), "rows": fenced})
    assert Path(res).is_file() and Path(res).stat().st_size > 0
    with pytest.raises(ValueError, match="valid JSON list"):
        await execs["xls.write"]({"file_path": str(tmp_path / "bad.csv"), "rows": "plain prose"})
    with pytest.raises(ValueError, match="empty rows"):
        await execs["xls.write"]({"file_path": str(tmp_path / "empty.csv"), "rows": []})


async def test_dom_walker_hides_closed_details_children_strips_style_and_settles_click(
    tmp_path: Path,
) -> None:
    from merlin.adapters.perception.dom import observe_web_page

    dest = tmp_path / "next.html"
    dest.write_text("<html><title>Next</title><body><p>Loaded</p></body></html>", "utf-8")
    page_file = tmp_path / "details_test.html"
    page_file.write_text(
        f"""<html><body>
        <a href="{dest.as_uri()}"><style>.logo{{color:red}}</style>Home Link</a>
        <details id="acc">
          <summary>Gender</summary>
          <label><input type="checkbox" value="Men" /> Men (10)</label>
        </details>
        </body></html>""",
        encoding="utf-8",
    )
    mgr = PlaywrightManager(headless=True)
    act = WebActuator(mgr, artifact_store=ArtifactStore(tmp_path / "audit"))
    disp = ActionDispatcher()
    register_web_executors(disp, act)
    try:
        page = await mgr.start()
        await page.goto(page_file.as_uri(), wait_until="domcontentloaded")
        st_closed = await observe_web_page(page)
        assert st_closed.elements[0].label == "Home Link"
        roles_closed = [e.role for e in st_closed.elements]
        assert "checkbox" not in roles_closed
        summary_btn = next(e for e in st_closed.elements if e.label == "Gender")
        assert summary_btn.expanded is False

        # Open <details> via ClickAction -> checkbox becomes visible and expanded flips True
        summary_n = next(
            i for i, e in enumerate(st_closed.elements, 1) if e.label == "Gender"
        )
        await disp.execute(ClickAction(n=summary_n))
        st_open = await observe_web_page(page)
        assert any(e.role == "checkbox" and "Men" in e.label for e in st_open.elements)
        assert next(e for e in st_open.elements if e.label == "Gender").expanded is True

        # Clicking link settles navigation cleanly onto dest page
        nav_res = await disp.execute(ClickAction(n=1))
        assert nav_res.success is True
        assert nav_res.output["navigated"] is True
        assert dest.name in nav_res.output["url"]
    finally:
        await mgr.close()


def test_audit_count_ungated_irreversible_run_scoped(tmp_path: Path) -> None:
    audit = AuditStore(tmp_path / "aud.db")
    audit.start_run(run_id="run-a", task_text="t1", plan_json="{}")
    audit.start_run(run_id="run-b", task_text="t2", plan_json="{}")
    audit.append_step(
        run_id="run-a",
        step_index=0,
        compact_state="[TOOL]",
        action_json="{}",
        result_json="{}",
        verify_json="{}",
        irreversible=True,
        gate_id=None,
    )
    audit.append_step(
        run_id="run-b",
        step_index=0,
        compact_state="[TOOL]",
        action_json="{}",
        result_json="{}",
        verify_json="{}",
        irreversible=True,
        gate_id="run-b-s0-G1",
    )
    assert audit.count_ungated_irreversible() == 1
    assert audit.count_ungated_irreversible(run_id="run-a") == 1
    assert audit.count_ungated_irreversible(run_id="run-b") == 0


async def test_cdp_select_debounce_hydration_poll_and_no_silent_restamp(
    tmp_path: Path,
) -> None:
    import pytest

    from merlin.adapters.perception.dom import observe_web_page
    from merlin.core.dsl import SelectAction

    sorted_page = tmp_path / "sorted.html"
    sorted_page.write_text(
        "<html><body><main><p>Sorted Catalog Item</p></main></body></html>",
        encoding="utf-8",
    )
    main_page = tmp_path / "catalog.html"
    main_page.write_text(
        """<html><body>
        <div style="display:none">Hidden Filter Noise (500)</div>
        <main id="grid">Loading</main>
        <footer>Footer Noise Hidden</footer>
        <select id="sort" onchange="setTimeout(() => {
            window.location.href = 'sorted.html?sort_by=price-ascending';
        }, 350);">
          <option value="manual">Featured</option>
          <option value="price-ascending">Price, low to high</option>
        </select>
        <script>
        setTimeout(() => {
          document.getElementById('grid').textContent =
            'Men Shoe Alpha Rs.1,609.00 — hydrated product content exceeding threshold.';
        }, 150);
        </script>
        </body></html>""",
        encoding="utf-8",
    )

    mgr = PlaywrightManager(headless=True)
    act = WebActuator(
        mgr,
        artifact_store=ArtifactStore(tmp_path / "audit"),
        min_hydrated_chars=60,
        extract_ready_timeout_s=2.0,
        select_debounce_s=0.75,
    )
    try:
        page = await mgr.start()
        await page.goto(main_page.as_uri(), wait_until="domcontentloaded")
        ext = await act.extract_text()
        assert "Men Shoe Alpha" in ext["text"]
        assert "Hidden Filter Noise" not in ext["text"]
        assert "Footer Noise" not in ext["text"]

        with pytest.raises(LookupError):
            await act._locate_element(page, 9999)

        st = await observe_web_page(page)
        sel_n = next(i for i, e in enumerate(st.elements, 1) if e.role == "select")
        sel_res = await act.select(SelectAction(n=sel_n, option="Price, low to high"))
        assert sel_res["selection_verified"] is True
        assert sel_res["navigated"] is True
        assert "sort_by=price-ascending" in sel_res["url"]
    finally:
        await mgr.close()


async def test_live_dag_filter_guard_expand_substep_select_guard_and_redirect(
    tmp_path: Path,
) -> None:
    import sqlite3

    from merlin.core.dsl import ResultEnvelope, SelectAction
    from merlin.core.gates import GateQueue
    from merlin.core.kill_switch import KillSwitch
    from merlin.core.loop import CheckpointStore
    from merlin.core.planning import DagNode, DagPlan
    from merlin.pool import ChatMessage, ChatRequest, chat_json
    from merlin.runtime import (
        MultiBodyRuntime,
        _build_action_for_node,
        _verify_live_step,
        execute_live_dag,
    )

    nav_node = DagNode(
        id="n1",
        tool="browser.navigate",
        args={"url": "https://www.example.com/old/path?page=32"},
    )
    _, nav_spec = _build_action_for_node(
        nav_node, {"url": "https://www.example.com/old/path?page=32"}
    )
    assert nav_spec is not None and nav_spec.substring == "example.com"

    click_node = DagNode(id="c1", tool="browser.click", args={"n": 1})
    assert _verify_live_step(
        click_node,
        ClickAction(n=1),
        ResultEnvelope(
            action_id="a1",
            verb="click",
            success=True,
            output={"navigated": True, "url": "https://example.com/next"},
            latency_ms=1.0,
        ),
    ).kind == "url_changed"
    assert (
        _verify_live_step(
            click_node,
            ClickAction(n=1),
            ResultEnvelope(
                action_id="a2",
                verb="click",
                success=True,
                output={"navigated": False},
                latency_ms=1.0,
            ),
            require_postcondition=True,
        ).passed
        is False
    )
    assert (
        _verify_live_step(
            DagNode(id="s", tool="browser.select", args={"n": 1, "option": "Asc"}),
            SelectAction(n=1, option="Asc"),
            ResultEnvelope(
                action_id="a3",
                verb="select",
                success=True,
                output={"selection_verified": False},
                latency_ms=1.0,
            ),
        ).passed
        is False
    )
    assert (
        _verify_live_step(
            DagNode(id="w", tool="xls.write", args={"file_path": "a.csv", "rows": []}),
            None,
            ResultEnvelope(
                action_id="a4", verb="xls.write", success=True, output=None, latency_ms=1.0
            ),
        ).passed
        is False
    )

    home = tmp_path / "home.html"
    listing = tmp_path / "list.html"
    wrong = tmp_path / "wrong.html"
    filtered = tmp_path / "filtered.html"
    sorted_p = tmp_path / "sorted.html"
    home.write_text(
        '<html><title>Home</title><body><a href="list.html">New Arrivals</a></body></html>',
        encoding="utf-8",
    )
    wrong.write_text("<html><title>Wrong</title><body>Wrong page</body></html>", encoding="utf-8")
    listing.write_text(
        """<html><title>New Arrivals</title><body>
        <a href="wrong.html">MEN</a>
        <details>
          <summary>Gender</summary>
          <label><input type="checkbox" onclick="window.location.href='filtered.html'"> Men</label>
        </details>
        </body></html>""",
        encoding="utf-8",
    )
    filtered.write_text(
        """<html><title>Filtered</title><body>
        <select id="sort" onchange="window.location.href='sorted.html'">
          <option value="m">Featured</option>
          <option value="asc">Low to High</option>
        </select></body></html>""",
        encoding="utf-8",
    )
    sorted_p.write_text(
        "<html><title>Sorted</title><body><main>"
        "Sorted Product Alpha Rs.1,609.00 — verified hydrated men new arrivals catalog."
        "</main></body></html>",
        encoding="utf-8",
    )

    cfg = PoolConfig(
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
                id="mock-small",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-s",
                tier="small",
                roles=("compact", "decide", "extract"),
                priority=1,
            ),
            ProviderConfig(
                id="mock-large",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-l",
                tier="large",
                roles=("long_context", "plan", "replan"),
                priority=1,
            ),
        ),
    )
    m_small = DeterministicMockProvider(
        [
            MockStep(content=json.dumps({"verb": "click", "n": 1})),
            MockStep(content=json.dumps({"verb": "click", "n": 1})),
            MockStep(content=json.dumps({"verb": "click", "n": 2})),
            MockStep(content=json.dumps({"verb": "click", "n": 3})),
            MockStep(content=json.dumps({"verb": "click", "n": 1})),
            MockStep(content=json.dumps({"verb": "select", "n": 1, "option": "Low to High"})),
        ],
        provider_id="mock-small",
        model="mock-s",
    )
    m_large = DeterministicMockProvider(
        [
            MockStep(content='{"ok": true}'),
            MockStep(content='{"ok": true}'),
            MockStep(content='{"ok": true}'),
        ],
        provider_id="mock-large",
        model="mock-l",
    )
    db_path = tmp_path / "live_e2e.db"
    router = ModelRouter(
        cfg,
        CallLedger(db_path),
        adapters={"mock-small": m_small, "mock-large": m_large},
    )
    for rid in ("live-1", "live-1:dag-repair", "live-10"):
        await chat_json(
            router,
            ChatRequest(
                messages=(ChatMessage(role="user", content="plan"),),
                role="plan",
                request_id=rid,
                json_mode=True,
            ),
        )

    runtime = MultiBodyRuntime(
        headless=True,
        router=router,
        artifact_store=ArtifactStore(tmp_path / "audit"),
    )
    reg = load_tool_registry()
    dag = DagPlan(
        task="navigate, filter men inside collapsed accordion, sort, extract",
        nodes=(
            DagNode(id="s1", tool="browser.navigate", args={"url": home.as_uri()}),
            DagNode(
                id="s2",
                tool="browser.click",
                args={"n": 1},
                after=("s1",),
                description="Click New Arrivals",
            ),
            DagNode(
                id="s3",
                tool="browser.click",
                args={"n": 1},
                after=("s2",),
                description="Filter to Men",
            ),
            DagNode(
                id="s4",
                tool="browser.click",
                args={"n": 1},
                after=("s3",),
                description="Sort Low to High",
            ),
            DagNode(
                id="s5",
                tool="browser.extract",
                args={"max_chars": 2000},
                after=("s4",),
                output="page_data",
            ),
        ),
    )
    try:
        rep = await execute_live_dag(
            dag,
            reg,
            runtime,
            audit_store=AuditStore(db_path),
            gate_queue=GateQueue(db_path),
            checkpoint_store=CheckpointStore(db_path),
            kill_switch=KillSwitch(),
            run_id="run-e2e-live",
            pre_run_request_ids=("live-1",),
        )
    finally:
        await runtime.close()

    assert rep.status == "COMPLETED"
    assert rep.steps_completed == 5
    assert rep.outputs["page_data"]["url"].endswith("sorted.html")
    assert "Sorted Product Alpha" in rep.outputs["page_data"]["text"]
    assert rep.inv1_violations == 0
    assert rep.inv6_valid is True

    with sqlite3.connect(db_path) as conn:
        req_ids = [
            r[0]
            for r in conn.execute(
                "SELECT request_id FROM audit_llm_calls WHERE run_id = ?",
                ("run-e2e-live",),
            ).fetchall()
        ]
    assert "live-1" in req_ids
    assert "live-1:dag-repair" in req_ids
    assert "live-10" not in req_ids


async def test_gate_edit_rejects_incompatible_verb_on_fs_delete(tmp_path: Path) -> None:
    from merlin.core.dsl import NavigateAction
    from merlin.core.gates import GateDecision, GateQueue
    from merlin.core.kill_switch import KillSwitch
    from merlin.core.loop import CheckpointStore
    from merlin.core.planning import DagNode, DagPlan
    from merlin.runtime import MultiBodyRuntime, execute_live_dag

    keep = tmp_path / "keep.txt"
    keep.write_text("protected", encoding="utf-8")
    db_path = tmp_path / "gate_edit.db"
    gates = GateQueue(db_path)
    runtime = MultiBodyRuntime(headless=True, artifact_store=ArtifactStore(tmp_path / "audit"))
    dag = DagPlan(
        task="refuse incompatible gate edit on fs.delete",
        nodes=(DagNode(id="s1", tool="fs.delete", args={"path": str(keep)}),),
    )

    def _on_ev(ev_type: str, payload: dict[str, object]) -> None:
        if ev_type == "gate_wait":
            gates.submit_decision(
                GateDecision(
                    gate_id=str(payload["gate_id"]),
                    outcome="edit",
                    decided_by="op",
                    channel="cli",
                    edited_action=NavigateAction(url="https://example.com").model_dump(),
                )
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
            run_id="run-gate-edit",
            on_event=_on_ev,
        )
    finally:
        await runtime.close()

    assert rep.status == "FAILED"
    assert keep.is_file()


def test_compact_overflow_only_sort_and_product_link_dedup() -> None:
    """Small pages keep natural DOM order; large pages boost dialog/query_hint & dedup links."""
    from merlin.core.compact import CompactPageState, ElementRecord, render_compact_state

    small = CompactPageState(
        title="Small Form",
        mode="dom",
        elements=(
            ElementRecord(role="input", label="Email"),
            ElementRecord(role="button", label="Submit"),
        ),
    )
    r_small = render_compact_state(small, max_tokens=3000, query_hint="submit form")
    assert [e.label for e in r_small.element_map.values()] == ["Email", "Submit"]

    chrome_links = tuple(
        ElementRecord(
            role="link",
            label=f"Nav Link {i}",
            value=f"/nav/{i}",
            attributes={"region": "chrome"},
        )
        for i in range(40)
    )
    dup_cards = (
        ElementRecord(
            role="link",
            label="Running Shoe X",
            value="/p/shoe-x",
            attributes={"region": "main", "ctx": "Rs. 3,000"},
        ),
        ElementRecord(
            role="link",
            label="Running Shoe X",
            value="/p/shoe-x",
            attributes={"region": "main", "ctx": "Rs. 3,000"},
        ),
    )
    big = CompactPageState(
        title="Big Store",
        mode="dom",
        elements=(
            *chrome_links,
            ElementRecord(
                role="link",
                label="New Arrivals",
                value="/new-arrivals",
                attributes={"region": "chrome"},
            ),
            *dup_cards,
            ElementRecord(
                role="button",
                label="Confirm Cart",
                attributes={"region": "dialog"},
            ),
        ),
    )
    r_big = render_compact_state(big, max_tokens=350, query_hint="new arrivals")
    assert r_big.truncated is True
    labels = [e.label for e in r_big.element_map.values()]
    assert labels[0] == "Confirm Cart"
    assert "New Arrivals" in labels
    assert labels.count("Running Shoe X") == 1


async def test_dom_opacity_combobox_price_context_and_cdp_click_state_flip(
    tmp_path: Path,
) -> None:
    """opacity:0 readonly combobox surfaces cleanly, prices stay separated, click reports flip."""
    from merlin.adapters.perception.dom import observe_web_page

    html_file = tmp_path / "ecom_dom.html"
    html_file.write_text(
        """<html><body><main>
        <div class="toolbar">
          <span>Sort By:</span>
          <div>
            <input type="search" role="combobox" aria-expanded="false" aria-haspopup="listbox"
              readonly style="opacity:0;width:100px;height:28px"
              onclick="this.setAttribute('aria-expanded','true');
                       document.getElementById('toast').textContent='Options opened';" />
            <span>Best Match</span>
          </div>
        </div>
        <article>
          <a href="#p1"><img alt="Running Shoe X" /></a>
          <h3>Running Shoe X</h3>
          <span>Rs. 32,343</span><span>8</span>
        </article>
        <div id="toast" role="alert"></div>
        </main></body></html>""",
        encoding="utf-8",
    )
    mgr = PlaywrightManager(headless=True)
    act = WebActuator(mgr, artifact_store=ArtifactStore(tmp_path / "audit"))
    try:
        page = await mgr.start()
        await page.goto(html_file.as_uri(), wait_until="domcontentloaded")
        st = await observe_web_page(page)
        combo_idx = next(
            i for i, e in enumerate(st.elements, 1)
            if e.role == "button" and "Best Match" in e.label
        )
        combo = st.elements[combo_idx - 1]
        assert combo.expanded is False
        assert "Sort By:" in combo.label

        shoe_link = next(e for e in st.elements if e.label == "Running Shoe X")
        assert shoe_link.attributes.get("ctx") == "Rs. 32,343"

        click_res = await act.click(ClickAction(n=combo_idx))
        assert click_res["state_changed"] is True
        assert click_res["expanded"] == "true"
        assert click_res["new_alerts"] == ["Options opened"]

        st2 = await observe_web_page(page)
        assert ("alert", "Options opened") in st2.window_metadata
    finally:
        await mgr.close()