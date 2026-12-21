"""Strict parser mapping LLM/playbook outputs into validated Action objects (DSL-02)."""

from __future__ import annotations

import ast
import json
import re
from typing import Any

from pydantic import TypeAdapter, ValidationError

from merlin.core.dsl.models import ALL_VERB_NAMES, Action, ActionBase

_ACTION_ADAPTER: TypeAdapter[Action] = TypeAdapter(Action)
_CALL_SYNTAX_RE = re.compile(r"^([a-z0-9_.]+)\((.*)\)$", re.DOTALL | re.IGNORECASE)
_SUSPICIOUS_TOKEN_RE = re.compile(
    r"\b(import|eval|exec|os\.system|subprocess|shutil\.rmtree|__import__|open|builtins|globals|locals)\b",
    re.IGNORECASE,
)


class DslParseError(Exception):
    """Base error for DSL parsing failures."""


class UnknownVerbError(DslParseError):
    """Raised when an action verb is outside the frozen v1 vocabulary."""


class InvalidArgumentsError(DslParseError):
    """Raised when verb arguments fail schema validation."""


class AdversarialInputError(DslParseError):
    """Raised on code-injection or unsafe syntax attempts."""


def _parse_fs_verb(raw_verb: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    sub_op = raw_verb.split(".", 1)[1]
    if sub_op not in ("move", "copy", "delete", "scan"):
        raise UnknownVerbError(f"Unknown filesystem verb: {raw_verb!r}")
    mapped = dict(kwargs)
    mapped["verb"] = "fs"
    mapped["op"] = sub_op
    return mapped


def _ast_value(node: ast.AST) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List):
        return [_ast_value(el) for el in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_ast_value(el) for el in node.elts)
    if isinstance(node, ast.Dict):
        return {
            _ast_value(k): _ast_value(v)
            for k, v in zip(node.keys, node.values, strict=False)
            if k is not None
        }
    raise AdversarialInputError(f"Disallowed AST expression in action call: {ast.dump(node)}")


def _parse_call_syntax(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    match = _CALL_SYNTAX_RE.match(cleaned)
    if not match:
        raise DslParseError(f"Text output is neither valid JSON nor action call: {text[:80]!r}")

    verb_name, args_str = match.group(1).lower(), match.group(2).strip()

    if _SUSPICIOUS_TOKEN_RE.search(cleaned):
        raise AdversarialInputError(f"Adversarial tokens detected in action call: {cleaned[:80]!r}")

    pseudo_call = f"func({args_str})"
    try:
        parsed_ast = ast.parse(pseudo_call, mode="eval")
    except SyntaxError as exc:
        raise InvalidArgumentsError(f"Syntax error in action arguments: {exc}") from exc

    call_node = parsed_ast.body
    if not isinstance(call_node, ast.Call):
        raise DslParseError("Failed to parse expression as function call")

    pos_vals = [_ast_value(arg) for arg in call_node.args]
    kw_vals = {kw.arg: _ast_value(kw.value) for kw in call_node.keywords if kw.arg is not None}

    if verb_name.startswith("fs."):
        payload = _map_fs_positional(verb_name, pos_vals, kw_vals)
        return _parse_fs_verb(verb_name, payload)

    if verb_name not in ALL_VERB_NAMES:
        raise UnknownVerbError(f"Unknown action verb: {verb_name!r}")

    return _map_positional_args(verb_name, pos_vals, kw_vals)


def _map_fs_positional(
    sub_verb: str,
    pos: list[Any],
    kws: dict[str, Any],
) -> dict[str, Any]:
    out = dict(kws)
    op = sub_verb.split(".", 1)[1]
    if op in ("move", "copy"):
        if len(pos) >= 1:
            out.setdefault("src", pos[0])
        if len(pos) >= 2:
            out.setdefault("dst", pos[1])
    elif op == "delete":
        if len(pos) >= 1:
            out.setdefault("path", pos[0])
    elif op == "scan":
        if len(pos) >= 1:
            out.setdefault("path", pos[0])
        if len(pos) >= 2:
            out.setdefault("max_depth", pos[1])
    return out


def _map_positional_args(verb: str, pos: list[Any], kws: dict[str, Any]) -> dict[str, Any]:
    out = dict(kws)
    out["verb"] = verb
    pos_mappings: dict[str, list[str]] = {
        "click": ["n"],
        "type": ["n", "text"],
        "select": ["n", "option"],
        "press": ["key"],
        "scroll": ["direction", "amount"],
        "scroll_into_view": ["n"],
        "navigate": ["url"],
        "launch": ["app"],
        "read": ["n"],
        "wait_until": ["condition", "timeout_s"],
        "screenshot": ["note"],
        "ask_user": ["question", "options"],
        "hitl_gate": ["kind", "manifest"],
        "done": ["summary"],
        "fail": ["reason"],
    }
    expected_order = pos_mappings.get(verb, [])
    for idx, name in enumerate(expected_order):
        if idx < len(pos):
            out.setdefault(name, pos[idx])
    return out


def parse_action(raw: Any) -> Action:
    """Parse a dictionary or call string into a validated Action instance."""
    data: dict[str, Any]

    if isinstance(raw, ActionBase):
        return raw  # type: ignore[return-value]

    if isinstance(raw, str):
        trimmed = raw.strip()
        if trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                parsed_json = json.loads(trimmed)
                if not isinstance(parsed_json, dict):
                    raise DslParseError("JSON must be a key-value object")
                data = parsed_json
            except json.JSONDecodeError as exc:
                raise DslParseError(f"Invalid JSON syntax: {exc}") from exc
        else:
            data = _parse_call_syntax(trimmed)
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        raise DslParseError(f"Expected dict or string for action, got {type(raw).__name__}")

    verb = data.get("verb") or data.get("action")
    if not isinstance(verb, str):
        raise DslParseError("Action payload must specify 'verb' or 'action' as a string")

    verb = verb.strip()
    if verb.startswith("fs."):
        data = _parse_fs_verb(verb, data)
        verb = "fs"
    else:
        data["verb"] = verb

    if verb not in ALL_VERB_NAMES:
        raise UnknownVerbError(f"Unknown action verb: {verb!r}")

    # Flatten nested 'args' if supplied in wrapper shape
    if "args" in data and isinstance(data["args"], dict):
        nested = data.pop("args")
        for k, v in nested.items():
            data.setdefault(k, v)

    try:
        return _ACTION_ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise InvalidArgumentsError(f"Invalid arguments for verb {verb!r}: {exc}") from exc