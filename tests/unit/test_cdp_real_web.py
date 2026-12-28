"""Deterministic unit/integration tests for PR #26 web browse, extract, back, and mixed DAG."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from merlin.adapters.action.cdp import WebActuator, normalize_playwright_key, register_web_executors
from merlin.adapters.perception.dom import PlaywrightManager
from merlin.core.audit import ArtifactStore, AuditStore
from merlin.core.dsl import ActionDispatcher, PressAction, ScrollAction
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore
from merlin.core.planning import DagNode, DagPlan, load_tool_registry
from merlin.pool import (
    CallLedger,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)
from merlin.runtime import MultiBodyRuntime, dag_to_run_plan, execute_live_dag


def test_normalize_playwright_key_and_registry_tools() -> None:
    assert normalize_playwright_key("ctrl+s") == "Control+s"
    assert normalize_playwright_key("alt+left") == "Alt+ArrowLeft"
    assert normalize_playwright_key("enter") == "Enter"
    with pytest.raises(ValueError, match="Empty key"):
        normalize_playwright_key("   ")

    reg = load_tool_registry()
    for name in ("browser.back", "browser.extract", "browser.scroll", "browser.press"):
        assert reg.has_tool(name)

    dag = DagPlan(
        task="scroll and press",
        nodes=(
            DagNode(id="s1", tool="browser.scroll", args={"direction": "down", "amount": 2}),
            DagNode(id="s2", tool="browser.press", args={"key": "enter"}, after=("s1",)),
        ),
    )
    run_plan = dag_to_run_plan(dag, reg)
    assert isinstance(run_plan.steps[0].action, ScrollAction)
    assert run_plan.steps[0].action.amount == 2
    assert isinstance(run_plan.steps[1].action, PressAction)


async def test_cdp_extract_scroll_press_and_go_back_on_local_pages(tmp_path: Path) -> None:
    page_b = tmp_path / "article.html"
    page_b.write_text(
        "<!doctype html><html><head><title>Article Page</title>"
        "<style>.hidden{display:none}</style></head><body>"
        "<nav>Site Nav Noise</nav>"
        "<article><h1>MERLIN Architecture</h1>"
        "<p>Structure-first automation with blocking human gates.</p>"
        "<script>const secret='ignore_me';</script>"
        "</article></body></html>",
        encoding="utf-8",
    )
    page_a = tmp_path / "index.html"
    page_a.write_text(
        f"<!doctype html><html><head><title>Home Page</title></head>"
        f'<body style="height:2500px;">'
        f'<a id="go-art" href="{page_b.as_uri()}">Read Article</a>'
        f'<input id="q" /><div id="entered"></div>'
        f"<script>document.getElementById('q').addEventListener('keydown', e => {{"
        f"if(e.key==='Enter') document.getElementById('entered').textContent='SUBMITTED';"
        f"}});</script></body></html>",
        encoding="utf-8",
    )

    mgr = PlaywrightManager(headless=True)
    act = WebActuator(mgr, artifact_store=ArtifactStore(tmp_path / "audit"), default_scroll_px=300)
    disp = ActionDispatcher()
    register_web_executors(disp, act)
    try:
        page = await mgr.start()
        await page.goto(page_a.as_uri(), wait_until="domcontentloaded")

        # Cannot go back with empty history
        with pytest.raises(RuntimeError, match="no prior history"):
            await act.go_back()

        # Scroll down
        r_scroll = await disp.execute(ScrollAction(direction="down", amount=2))
        assert r_scroll.success is True
        assert r_scroll.output["scroll_y"] >= 500

        # Keyboard press Enter inside focused input
        await page.locator("#q").focus()
        r_press = await disp.execute(PressAction(key="enter"))
        assert r_press.success is True
        assert await page.locator("#entered").inner_text() == "SUBMITTED"

        # Navigate to article page, extract main landmark text, go back
        await page.locator("#go-art").click()
        await page.wait_for_load_state("domcontentloaded")

        ext_full = await act.extract_text(max_chars=500)
        assert "MERLIN Architecture" in ext_full["text"]
        assert "ignore_me" not in ext_full["text"]
        assert "Site Nav Noise" not in ext_full["text"]
        assert ext_full["source_selector"] == "article"

        ext_cap = await act.extract_text(max_chars=18)
        assert ext_cap["truncated"] is True
        assert len(ext_cap["text"]) <= 18

        back = await act.go_back()
        assert "Home Page" in back["title"]
        assert page_a.name in back["url"]
    finally:
        await mgr.close()


async def test_execute_live_dag_chains_extract_to_summarize_and_back(tmp_path: Path) -> None:
    page_b = tmp_path / "detail.html"
    page_b.write_text(
        "<html><head><title>Detail</title></head><body>"
        "<main><h2>Item Price</h2><p>£51.77 In stock</p></main></body></html>",
        encoding="utf-8",
    )
    page_a = tmp_path / "catalog.html"
    page_a.write_text(
        f'<html><head><title>Catalog</title></head><body>'
        f'<a href="{page_b.as_uri()}">Open Book</a></body></html>',
        encoding="utf-8",
    )

    db_path = tmp_path / "dag_live.db"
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
                roles=("decide", "compact", "extract"),
                priority=1,
            ),
            ProviderConfig(
                id="mock-large",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-l",
                tier="large",
                roles=("plan", "replan", "long_context"),
                priority=1,
            ),
        ),
    )
    m_small = DeterministicMockProvider(
        [MockStep(content=json.dumps({"verb": "click", "n": 1}))],
        provider_id="mock-small",
        model="mock-s",
    )
    m_large = DeterministicMockProvider(
        [MockStep(content="Summary: Book costs £51.77 and is in stock.")],
        provider_id="mock-large",
        model="mock-l",
    )
    router = ModelRouter(
        cfg,
        CallLedger(db_path),
        adapters={"mock-small": m_small, "mock-large": m_large},
    )
    runtime = MultiBodyRuntime(
        headless=True,
        router=router,
        artifact_store=ArtifactStore(tmp_path / "audit"),
    )
    reg = load_tool_registry()
    dag = DagPlan(
        task="open book, extract text, summarize, go back",
        nodes=(
            DagNode(id="s1", tool="browser.navigate", args={"url": page_a.as_uri()}),
            DagNode(
                id="s2",
                tool="browser.click",
                args={"n": 1},
                after=("s1",),
                description="Click Open Book link",
            ),
            DagNode(
                id="s3",
                tool="browser.extract",
                args={"max_chars": 2000},
                after=("s2",),
                output="page_data",
            ),
            DagNode(
                id="s4",
                tool="llm.summarize",
                args={"text": "$page_data.text", "instruction": "Summarize price and stock."},
                after=("s3",),
                output="summary",
            ),
            DagNode(id="s5", tool="browser.back", args={}, after=("s4",), output="back_res"),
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
            run_id="run-dag-web",
        )
    finally:
        await runtime.close()

    assert rep.status == "COMPLETED"
    assert rep.steps_completed == 5
    assert "£51.77" in str(rep.outputs["summary"])
    assert "Catalog" in str(rep.outputs["back_res"]["title"])
    assert rep.inv1_violations == 0
    assert rep.inv6_valid is True
    assert rep.cost_usd == 0.0