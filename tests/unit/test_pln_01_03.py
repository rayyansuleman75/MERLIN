"""Unit tests for PLN-01 registry loading, PLN-02 prompts, and PLN-03 validation edge cases."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from merlin.core.planning import (
    DagNode,
    DagPlan,
    PlanValidationError,
    ToolRegistryError,
    UnknownToolError,
    build_planner_messages,
    load_tool_registry,
    topological_order,
    validate_dag,
    validate_tool_exists,
)


def test_default_registry_loads_all_core_tools_and_rejects_unknown() -> None:
    reg = load_tool_registry()
    assert reg.schema_version == 1
    assert reg.has_tool("web.search")
    assert reg.has_tool("pdf.extract")
    assert reg.has_tool("llm.summarize")
    assert reg.has_tool("browser.submit")
    assert reg.get("browser.submit").irreversible is True
    assert reg.get("fs.delete").default_gate == "G1"

    with pytest.raises(UnknownToolError, match="magic.hack"):
        validate_tool_exists(reg, "magic.hack")


def test_registry_rejects_duplicate_tool_names_and_bad_json(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ToolRegistryError, match="Invalid JSON"):
        load_tool_registry(bad_json)

    dup_file = tmp_path / "dup.json"
    dup_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tools": [
                    {"name": "es.search", "description": "one"},
                    {"name": "es.search", "description": "two"},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ToolRegistryError, match="Duplicate tool name"):
        load_tool_registry(dup_file)


def test_planner_prompt_injects_registry_and_validation_feedback() -> None:
    reg = load_tool_registry()
    msgs = build_planner_messages("Extract PDF and summarize", reg)
    assert msgs[0].role == "system"
    assert "pdf.extract" in msgs[0].content
    assert "BLOCKED" in msgs[0].content

    bad_plan = DagPlan(
        task="x",
        nodes=(DagNode(id="s1", tool="bogus.tool"),),
    )
    repair_msgs = build_planner_messages(
        "Extract PDF",
        reg,
        validation_errors=["Node 's1' uses unknown tool 'bogus.tool'"],
        previous_plan=bad_plan,
    )
    assert len(repair_msgs) == 4
    assert "bogus.tool" in repair_msgs[-1].content


def test_topological_order_and_known_row_param_and_type_checks() -> None:
    reg = load_tool_registry()
    valid = DagPlan(
        task="find and summarize",
        nodes=(
            DagNode(
                id="s2",
                tool="llm.summarize",
                args={"text": "$cv_text"},
                after=("s1",),
                output="summary",
            ),
            DagNode(
                id="s1",
                tool="pdf.extract",
                args={"file_path": "$row.cv_path"},
                output="cv_text",
            ),
        ),
    )
    ordered = topological_order(valid, reg)
    assert [n.id for n in ordered] == ["s1", "s2"]

    wrong_type = DagPlan(
        task="bad bool for int",
        nodes=(DagNode(id="s1", tool="browser.click", args={"n": True}),),
    )
    errs = validate_dag(wrong_type, reg)
    assert any("expected int, got bool" in e for e in errs)

    extra_arg = DagPlan(
        task="unexpected param",
        nodes=(DagNode(id="s1", tool="pdf.extract", args={"file_path": "a.pdf", "foo": 1}),),
    )
    assert any("unexpected param 'foo'" in e for e in validate_dag(extra_arg, reg))

    with pytest.raises(PlanValidationError):
        topological_order(extra_arg, reg)


async def test_planner_clarify_plan_and_allow_clarify_repair(tmp_path: Path) -> None:
    """ClarifyPlan caps at MAX_CLARIFY_QUESTIONS and is rejected when allow_clarify=False."""
    import json

    from merlin.core.planning.planner import plan_task
    from merlin.core.planning.validator import ClarifyPlan
    from merlin.pool import (
        CallLedger,
        DeterministicMockProvider,
        MockStep,
        ModelRouter,
        PoolConfig,
        ProviderConfig,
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
        ),
    )
    clarify_json = json.dumps(
        {"status": "CLARIFY", "questions": ["Size?", "Color?", "Budget?", "Ignored 4th?"]}
    )
    ok_dag = json.dumps(
        {"status": "OK", "task": "t", "nodes": [{"id": "s1", "tool": "browser.back", "args": {}}]}
    )
    mock = DeterministicMockProvider(
        [MockStep(content=clarify_json), MockStep(content=clarify_json), MockStep(content=ok_dag)],
        provider_id="mock-large",
        model="mock-l",
    )
    router = ModelRouter(cfg, CallLedger(tmp_path / "clar.db"), adapters={"mock-large": mock})
    reg = load_tool_registry()

    first = await plan_task(router, reg, "Buy a shirt", allow_clarify=True)
    assert isinstance(first, ClarifyPlan)
    assert first.questions == ("Size?", "Color?", "Budget?")

    # allow_clarify=False rejects CLARIFY and auto-repairs to OK DAG.
    second = await plan_task(router, reg, "Buy a shirt (Size M, Black)", allow_clarify=False)
    assert isinstance(second, DagPlan)
    assert second.nodes[0].tool == "browser.back"