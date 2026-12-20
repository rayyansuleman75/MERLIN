"""Parameter and reference interpolation engine ($param, $row.*, $ref) (DSL-04)."""

from __future__ import annotations

import re
from typing import Any

from merlin.core.dsl.models import Action
from merlin.core.dsl.parser import parse_action

_PARAM_EXPR_RE = re.compile(r"^\$([a-zA-Z0-9_.]+)$")
_SUB_EXPR_RE = re.compile(r"\$([a-zA-Z0-9_.]+)")


class InterpolationError(Exception):
    """Base error for parameter interpolation failures."""


class MissingParamError(InterpolationError):
    """Raised when an action references a parameter key absent from context."""


def _lookup_path(context: dict[str, Any], path: str) -> Any:
    # 1. Direct key match (e.g. context['row.account'] or context['$row.account'])
    if path in context:
        return context[path]
    stripped = path.removeprefix("$")
    if stripped in context:
        return context[stripped]

    # 2. Nested dot-path lookup (e.g. context['row']['account'])
    parts = stripped.split(".")
    curr: Any = context
    for p in parts:
        if isinstance(curr, dict) and p in curr:
            curr = curr[p]
        else:
            raise MissingParamError(f"Missing parameter: {path!r} (failed at {p!r})")
    return curr


def interpolate_value(val: Any, context: dict[str, Any]) -> Any:
    """Recursively resolve $param and $row.* references inside values."""
    if isinstance(val, str):
        exact = _PARAM_EXPR_RE.match(val)
        if exact:
            return _lookup_path(context, exact.group(1))

        def _repl(match: re.Match[str]) -> str:
            resolved = _lookup_path(context, match.group(1))
            return str(resolved)

        return _SUB_EXPR_RE.sub(_repl, val)

    if isinstance(val, list):
        return [interpolate_value(item, context) for item in val]
    if isinstance(val, tuple):
        return tuple(interpolate_value(item, context) for item in val)
    if isinstance(val, dict):
        return {k: interpolate_value(v, context) for k, v in val.items()}
    return val


def interpolate_action(action: Action, context: dict[str, Any]) -> Action:
    """Return a new Action with all $param expressions bound to context values."""
    raw = action.model_dump()
    interpolated = interpolate_value(raw, context)
    return parse_action(interpolated)