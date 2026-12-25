"""CT-PLN contract suite encoding Doc 1 FS-2/FS-3, Doc 3 PLN-01..03, and Doc 5 §4.4."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from merlin.core.planning import (
    BlockedPlan,
    DagNode,
    DagPlan,
    PlanValidationError,
    load_tool_registry,
    plan_task,
    validate_dag,
)
from merlin.pool import (
    CallLedger,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)


def _large_pool_config() -> PoolConfig:
    return PoolConfig(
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
                model="mock-planner-v1",
                tier="large",
                roles=("plan", "replan"),
                priority=1,
            ),
        ),
    )


async def test_ct_pln_ten_nl_tasks_produce_valid_dags_and_impossible_returns_blocked(
    tmp_path: Path,
) -> None:
    """CT-PLN #1: 10 NL tasks -> valid registry DAGs; impossible task -> BLOCKED."""
    reg = load_tool_registry()
    ledger = CallLedger(tmp_path / "pln.db")

    valid_dags: list[dict[str, object]] = [
        {
            "status": "OK",
            "task": "task 1: search",
            "nodes": [{"id": "s1", "tool": "web.search", "args": {"query": "topic"}}],
        },
        {
            "status": "OK",
            "task": "task 2: download",
            "nodes": [
                {
                    "id": "s1",
                    "tool": "http.download",
                    "args": {"url": "app://f.pdf", "dest_path": "d/f.pdf"},
                }
            ],
        },
        {
            "status": "OK",
            "task": "task 3: pdf summarize",
            "nodes": [
                {
                    "id": "s1",
                    "tool": "pdf.extract",
                    "args": {"file_path": "cv.pdf"},
                    "output": "txt",
                },
                {
                    "id": "s2",
                    "tool": "llm.summarize",
                    "args": {"text": "$txt"},
                    "after": ["s1"],
                },
            ],
        },
        {
            "status": "OK",
            "task": "task 4: read spreadsheet",
            "nodes": [{"id": "s1", "tool": "xls.read", "args": {"file_path": "data.xlsx"}}],
        },
        {
            "status": "OK",
            "task": "task 5: index search",
            "nodes": [{"id": "s1", "tool": "es.search", "args": {"query": "report"}}],
        },
        {
            "status": "OK",
            "task": "task 6: move file",
            "nodes": [{"id": "s1", "tool": "fs.move", "args": {"src": "a", "dst": "b"}}],
        },
        {
            "status": "OK",
            "task": "task 7: copy file",
            "nodes": [{"id": "s1", "tool": "fs.copy", "args": {"src": "a", "dst": "b"}}],
        },
        {
            "status": "OK",
            "task": "task 8: scan folder",
            "nodes": [{"id": "s1", "tool": "fs.scan", "args": {"path": "docs", "max_depth": 2}}],
        },
        {
            "status": "OK",
            "task": "task 9: navigate and click",
            "nodes": [
                {"id": "s1", "tool": "browser.navigate", "args": {"url": "app://home"}},
                {"id": "s2", "tool": "browser.click", "args": {"n": 1}, "after": ["s1"]},
            ],
        },
        {
            "status": "OK",
            "task": "task 10: focus desktop and type",
            "nodes": [
                {"id": "s1", "tool": "uia.focus", "args": {"window_title": "Editor"}},
                {
                    "id": "s2",
                    "tool": "uia.type",
                    "args": {"n": 1, "text": "hello"},
                    "after": ["s1"],
                },
            ],
        },
    ]
    blocked_payload = {
        "status": "BLOCKED",
        "reason": "No hardware printer driver or CNC tool exists in the registry.",
        "missing_capabilities": ["hardware.print_3d"],
    }

    steps = [
        MockStep(content=json.dumps(d), prompt_tokens=50, completion_tokens=40)
        for d in valid_dags
    ]
    steps.append(
        MockStep(content=json.dumps(blocked_payload), prompt_tokens=40, completion_tokens=20)
    )
    mock = DeterministicMockProvider(steps, provider_id="mock-large", model="mock-planner-v1")
    router = ModelRouter(_large_pool_config(), ledger, adapters={"mock-large": mock})

    for idx in range(10):
        res = await plan_task(router, reg, f"NL task {idx + 1}", request_id=f"pln-{idx}")
        assert isinstance(res, DagPlan)
        assert validate_dag(res, reg) == []

    impossible = await plan_task(
        router,
        reg,
        "3D print a chair using USB CNC controller",
        request_id="pln-blocked",
    )
    assert isinstance(impossible, BlockedPlan)
    assert "hardware.print_3d" in impossible.missing_capabilities
    # Confirm planner routed every call to the large tier
    assert all(e.provider == "mock-large" and e.role == "plan" for e in ledger.list_entries())


def test_ct_pln_five_malformed_dags_caught_with_precise_errors() -> None:
    """CT-PLN #2: 5 malformed DAG classes each caught with a precise error message."""
    reg = load_tool_registry()
    cases: list[tuple[DagPlan, str]] = [
        (
            DagPlan(task="unknown tool", nodes=(DagNode(id="s1", tool="fake.magic"),)),
            "unknown tool 'fake.magic'",
        ),
        (
            DagPlan(
                task="missing dep",
                nodes=(
                    DagNode(id="s1", tool="es.search", args={"query": "x"}, after=("ghost",)),
                ),
            ),
            "missing dependency 'ghost'",
        ),
        (
            DagPlan(
                task="cycle",
                nodes=(
                    DagNode(id="a", tool="es.search", args={"query": "1"}, after=("b",)),
                    DagNode(id="b", tool="es.search", args={"query": "2"}, after=("a",)),
                ),
            ),
            "dependency cycle",
        ),
        (
            DagPlan(task="missing param", nodes=(DagNode(id="s1", tool="pdf.extract", args={}),)),
            "missing required param 'file_path'",
        ),
        (
            DagPlan(
                task="bad output ref",
                nodes=(
                    DagNode(id="s1", tool="llm.summarize", args={"text": "$missing_out"}),
                ),
            ),
            "unresolved output '$missing_out'",
        ),
    ]
    for bad_plan, expected_substr in cases:
        errs = validate_dag(bad_plan, reg)
        assert any(expected_substr in err for err in errs), f"Got {errs}"


async def test_ct_pln_one_repair_retry_recovers_and_second_failure_raises(tmp_path: Path) -> None:
    """CT-PLN #2b: Invalid DAG triggers 1 repair retry; 2nd failure raises PlanValidationError."""
    reg = load_tool_registry()
    ledger = CallLedger(tmp_path / "repair.db")

    bad_dag = json.dumps(
        {"status": "OK", "task": "t", "nodes": [{"id": "s1", "tool": "nope.tool"}]}
    )
    good_dag = json.dumps(
        {
            "status": "OK",
            "task": "t",
            "nodes": [{"id": "s1", "tool": "es.search", "args": {"query": "cv"}}],
        }
    )
    mock = DeterministicMockProvider(
        [
            MockStep(content=bad_dag),
            MockStep(content=good_dag),
            MockStep(content=bad_dag),
            MockStep(content=bad_dag),
        ],
        provider_id="mock-large",
        model="mock-planner-v1",
    )
    router = ModelRouter(_large_pool_config(), ledger, adapters={"mock-large": mock})

    recovered = await plan_task(router, reg, "find cv", request_id="rep-1")
    assert isinstance(recovered, DagPlan)
    assert recovered.nodes[0].tool == "es.search"

    with pytest.raises(PlanValidationError, match="unknown tool 'nope.tool'"):
        await plan_task(router, reg, "find cv again", request_id="rep-2")


async def test_ct_pln_blocked_with_empty_missing_capabilities_retries_once(
    tmp_path: Path,
) -> None:
    """CT-PLN #3: BLOCKED with empty missing_capabilities triggers FR-PLN-05 repair retry."""
    reg = load_tool_registry()
    ledger = CallLedger(tmp_path / "blocked_retry.db")
    bad_block = json.dumps(
        {"status": "BLOCKED", "reason": "Wait, web.search exists.", "missing_capabilities": []}
    )
    good_dag = json.dumps(
        {
            "status": "OK",
            "task": "summarize topic",
            "nodes": [
                {"id": "s1", "tool": "web.search", "args": {"query": "topic"}, "output": "res"},
                {
                    "id": "s2",
                    "tool": "llm.summarize",
                    "args": {"text": "$res"},
                    "after": ["s1"],
                },
            ],
        }
    )
    mock = DeterministicMockProvider(
        [
            MockStep(content=bad_block),
            MockStep(content=good_dag),
            MockStep(content=bad_block),
            MockStep(content=bad_block),
        ],
        provider_id="mock-large",
        model="mock-planner-v1",
    )
    router = ModelRouter(_large_pool_config(), ledger, adapters={"mock-large": mock})

    recovered = await plan_task(router, reg, "summarize topic", request_id="blk-1")
    assert isinstance(recovered, DagPlan)
    assert [n.tool for n in recovered.nodes] == ["web.search", "llm.summarize"]

    with pytest.raises(PlanValidationError, match="missing_capabilities"):
        await plan_task(router, reg, "summarize topic again", request_id="blk-2")


def test_ct_pln_catches_bare_ancestor_output_missing_dollar() -> None:
    """CT-PLN #4: Passing bare 'page_text' instead of '$page_text' is rejected cleanly."""
    reg = load_tool_registry()
    plan = DagPlan(
        task="extract and summarize",
        nodes=(
            DagNode(id="s1", tool="browser.extract", args={}, output="page_text"),
            DagNode(
                id="s2",
                tool="llm.summarize",
                args={"text": "page_text"},
                after=("s1",),
            ),
        ),
    )
    errs = validate_dag(plan, reg)
    assert any("use '$page_text'" in err for err in errs), f"Got {errs}"