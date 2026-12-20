"""Unit tests for DSL-01..04 parser, dispatch, and parameter interpolation."""

from __future__ import annotations

import pytest

from merlin.core.dsl import (
    ActionDispatcher,
    AdversarialInputError,
    ClickAction,
    DslParseError,
    MissingParamError,
    TypeAction,
    UnknownVerbError,
    interpolate_action,
    interpolate_value,
    parse_action,
)


def test_parser_accepts_dict_json_and_call_syntax() -> None:
    a1 = parse_action({"verb": "click", "n": 3})
    assert isinstance(a1, ClickAction) and a1.n == 3

    a2 = parse_action('{"verb": "type", "n": 1, "text": "hello"}')
    assert isinstance(a2, TypeAction) and a2.text == "hello"

    a3 = parse_action("click(5)")
    assert isinstance(a3, ClickAction) and a3.n == 5

    a4 = parse_action('type(2, "sample text", clear=True)')
    assert isinstance(a4, TypeAction) and a4.n == 2 and a4.clear is True


def test_parser_handles_fs_sub_verbs_in_call_and_dict_syntax() -> None:
    f1 = parse_action('fs.move("src/a.txt", "dst/b.txt")')
    assert f1.verb == "fs" and f1.op == "move" and f1.src == "src/a.txt" and f1.dst == "dst/b.txt"

    f2 = parse_action('fs.delete("tmp/old.log")')
    assert f2.verb == "fs" and f2.op == "delete" and f2.path == "tmp/old.log"

    f3 = parse_action({"verb": "fs.scan", "path": "docs", "max_depth": 3})
    assert f3.verb == "fs" and f3.op == "scan" and f3.max_depth == 3


def test_interpolation_nested_paths_and_missing_param_error() -> None:
    ctx = {
        "row": {"account": "PK123456", "amount": 5000},
        "ref": {"step1": {"id": "elem-42"}},
    }
    assert interpolate_value("$row.account", ctx) == "PK123456"
    assert interpolate_value("Send $row.amount to $ref.step1.id", ctx) == "Send 5000 to elem-42"

    act = parse_action({"verb": "type", "n": 2, "text": "$row.account"})
    bound = interpolate_action(act, ctx)
    assert isinstance(bound, TypeAction)
    assert bound.text == "PK123456"

    with pytest.raises(MissingParamError, match="Missing parameter"):
        interpolate_action(parse_action({"verb": "type", "n": 1, "text": "$row.missing"}), ctx)


async def test_dispatcher_routes_to_mock_adapter_and_captures_envelope() -> None:
    disp = ActionDispatcher()
    recorded: list[int] = []

    async def mock_click(action: ClickAction) -> dict[str, object]:
        recorded.append(action.n)
        return {"clicked": action.n}

    disp.register("click", mock_click)  # type: ignore[arg-type]
    res = await disp.execute(ClickAction(n=7), action_id="test-1")
    assert res.success is True
    assert res.output == {"clicked": 7}
    assert res.latency_ms >= 0.0
    assert recorded == [7]

    unhandled = await disp.execute(parse_action("press('enter')"), action_id="test-2")
    assert unhandled.success is False
    assert "No executor registered" in str(unhandled.error)


def test_adversarial_code_injection_rejected_cleanly() -> None:
    bad_inputs = (
        "__import__('os').system('dir')",
        "eval('1+1')",
        "exec('pass')",
        "shutil.rmtree('C:/')",
    )
    for bad in bad_inputs:
        with pytest.raises((AdversarialInputError, UnknownVerbError, DslParseError)):
            parse_action(bad)