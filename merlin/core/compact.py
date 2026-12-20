"""Compact state schema, renderer, token counter, and truncation policy (Doc 1 §6.2)."""

from __future__ import annotations

import math
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

PerceptionMode = Literal["dom", "uia", "ocr", "vision"]

DEFAULT_MAX_TOKENS = 6000
MAX_RENDERED_VALUE_CHARS = 120
MAX_RENDERED_LABEL_CHARS = 120

_TOKEN_CHUNK_RE = re.compile(r"[A-Za-z0-9_]+|[^\s\w]+")
_ACTION_STATE_ROLES: frozenset[str] = frozenset({"button", "link", "hyperlink", "menuitem"})


def count_tokens(text: str) -> int:
    """Offline BPE-style token estimator with zero network or external cache dependencies."""
    if not text:
        return 0
    total = 0
    for tok in _TOKEN_CHUNK_RE.findall(text):
        if tok[0].isalnum() or tok[0] == "_":
            total += max(1, math.ceil(len(tok) / 6))
        else:
            total += max(1, math.ceil(len(tok) / 2))
    return total


def _clean_single_line(text: str, *, max_chars: int) -> str:
    collapsed = " ".join(text.split())
    escaped = collapsed.replace('"', '\\"')
    if len(escaped) <= max_chars:
        return escaped
    return escaped[: max_chars - 3].rstrip() + "..."


class ElementRecord(BaseModel):
    """Normalized UI element produced by DOM/UIA/OCR/vision perception adapters."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: str = Field(min_length=1)
    label: str = ""
    value: str | None = None
    options: tuple[str, ...] = ()
    required: bool = False
    enabled: bool = True
    checked: bool | None = None
    expanded: bool | None = None
    is_password: bool = False
    interactive: bool = True
    patterns: tuple[str, ...] = ()
    bounds: tuple[int, int, int, int] | None = None
    automation_id: str | None = None
    selector_hint: str | None = None
    attributes: dict[str, str] = Field(default_factory=dict)


class CompactPageState(BaseModel):
    """Inbound narrow-waist perception payload from any adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str = ""
    url: str | None = None
    mode: PerceptionMode
    elements: tuple[ElementRecord, ...] = ()
    window_metadata: tuple[tuple[str, str], ...] = ()


class RenderedCompactState(BaseModel):
    """Rendered §6.2 text together with deterministic 1-based element index map."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    token_count: int = Field(ge=0)
    element_map: dict[int, ElementRecord] = Field(default_factory=dict)
    total_candidates: int = Field(ge=0)
    retained_count: int = Field(ge=0)
    truncated: bool = False


def render_header(state: CompactPageState) -> str:
    """Render the [PAGE] header line per Doc 1 §6.2."""
    title = _clean_single_line(state.title, max_chars=MAX_RENDERED_LABEL_CHARS)
    parts = [f'[PAGE] title="{title}"']
    if state.url is not None:
        url = _clean_single_line(state.url, max_chars=MAX_RENDERED_VALUE_CHARS)
        parts.append(f'url="{url}"')
    parts.append(f"mode={state.mode}")
    return " ".join(parts)


def render_element_line(index: int, elem: ElementRecord) -> str:
    """Render a single numbered element line matching Doc 1 §6.2 format."""
    label = _clean_single_line(elem.label, max_chars=MAX_RENDERED_LABEL_CHARS)
    parts = [f"[{index}]", elem.role, f'"{label}"']

    if elem.value is not None:
        if elem.is_password:
            rendered_val = "***" if elem.value else ""
        else:
            rendered_val = _clean_single_line(elem.value, max_chars=MAX_RENDERED_VALUE_CHARS)
        parts.append(f'value="{rendered_val}"')

    if elem.options:
        opts = ", ".join(
            _clean_single_line(opt, max_chars=40) for opt in elem.options[:20]
        )
        if len(elem.options) > 20:
            opts += ", ..."
        parts.append(f"options=[{opts}]")

    if elem.checked is not None:
        parts.append("checked" if elem.checked else "unchecked")

    if elem.expanded is not None:
        parts.append("expanded" if elem.expanded else "collapsed")

    if elem.required:
        parts.append("required")

    if not elem.enabled:
        parts.append("disabled")
    elif (
        elem.role.lower() in _ACTION_STATE_ROLES
        and elem.value is None
        and not elem.options
        and not elem.required
        and elem.checked is None
        and elem.expanded is None
    ):
        parts.append("enabled")

    return " ".join(parts)


def render_window_metadata_lines(state: CompactPageState) -> list[str]:
    """Render [windows] metadata lines (e.g., session timers)."""
    lines: list[str] = []
    for key, raw_val in state.window_metadata:
        clean_key = _clean_single_line(key, max_chars=40)
        clean_val = _clean_single_line(raw_val, max_chars=MAX_RENDERED_VALUE_CHARS)
        lines.append(f'[windows] {clean_key}: "{clean_val}"')
    return lines


def _sort_key(item: tuple[int, ElementRecord]) -> tuple[int, int, int, int, str, str]:
    orig_idx, elem = item
    prio = 0 if elem.interactive else 1
    if elem.bounds is not None:
        top, left = elem.bounds[1], elem.bounds[0]
        has_bounds = 0
    else:
        top, left = 0, 0
        has_bounds = 1
    return (prio, has_bounds, top, left, elem.role.lower(), f"{elem.label}:{orig_idx:06d}")


def render_compact_state(
    state: CompactPageState,
    *,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    stable_sort: bool = False,
) -> RenderedCompactState:
    """Render compact state with interactive-first truncation and preserved window metadata."""
    if max_tokens <= 0:
        raise ValueError("max_tokens must be > 0")

    header_line = render_header(state)
    meta_lines = render_window_metadata_lines(state)

    indexed = list(enumerate(state.elements))
    if stable_sort:
        ordered = [elem for _, elem in sorted(indexed, key=_sort_key)]
    else:
        interactive_elems = [e for e in state.elements if e.interactive]
        passive_elems = [e for e in state.elements if not e.interactive]
        ordered = [*interactive_elems, *passive_elems]

    element_lines: list[str] = []
    element_map: dict[int, ElementRecord] = {}
    truncated = False

    # Always reserve budget for header + [windows] metadata first (CMPT-02).
    base_lines = [header_line, *meta_lines]
    if count_tokens("\n".join(base_lines)) > max_tokens:
        trimmed_meta: list[str] = []
        for mline in meta_lines:
            if count_tokens("\n".join([header_line, *trimmed_meta, mline])) <= max_tokens:
                trimmed_meta.append(mline)
        meta_lines = trimmed_meta

    for elem_idx, elem in enumerate(ordered, start=1):
        line = render_element_line(elem_idx, elem)
        marker = f"[truncated {len(ordered) - len(element_lines)} elements]"
        candidate = "\n".join([header_line, *element_lines, line, marker, *meta_lines])
        if count_tokens(candidate) <= max_tokens:
            element_lines.append(line)
            element_map[elem_idx] = elem
        else:
            truncated = True
            break

    final_lines = [header_line, *element_lines]
    if truncated:
        dropped = len(ordered) - len(element_lines)
        final_lines.append(f"[truncated {dropped} elements]")
    final_lines.extend(meta_lines)

    final_text = "\n".join(final_lines)
    return RenderedCompactState(
        text=final_text,
        token_count=count_tokens(final_text),
        element_map=element_map,
        total_candidates=len(ordered),
        retained_count=len(element_lines),
        truncated=truncated,
    )