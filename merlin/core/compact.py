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
MAX_RENDERED_CTX_CHARS = 80

_TOKEN_CHUNK_RE = re.compile(r"[A-Za-z0-9_]+|\w+|[^\s\w]+")
_HINT_TOKEN_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_ACTION_STATE_ROLES: frozenset[str] = frozenset({"button", "link", "hyperlink", "menuitem"})
_REGION_PRIORITY: dict[str, int] = {
    "dialog": 0,
    "search": 1,
    "main": 1,
    "other": 2,
    "chrome": 3,
}


def count_tokens(text: str) -> int:
    """Offline BPE-style token estimator covering ASCII, non-Latin Unicode, and punctuation."""
    if not text:
        return 0
    total = 0
    for tok in _TOKEN_CHUNK_RE.findall(text):
        first = tok[0]
        if first.isascii() and (first.isalnum() or first == "_"):
            total += max(1, math.ceil(len(tok) / 6))
        else:
            # Non-Latin scripts (Urdu/Arabic/CJK) and punctuation tokenize densely.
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

    if elem.attributes.get("selected") == "true":
        parts.append("selected")

    if elem.attributes.get("pressed") == "true":
        parts.append("pressed")

    if elem.attributes.get("invalid") == "true":
        parts.append("invalid")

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

    ctx = elem.attributes.get("ctx", "")
    if ctx:
        clean_ctx = _clean_single_line(ctx, max_chars=MAX_RENDERED_CTX_CHARS)
        parts.append(f'in="{clean_ctx}"')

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
    query_hint: str = "",
) -> RenderedCompactState:
    """Render compact state with interactive-first truncation and preserved window metadata."""
    if max_tokens <= 0:
        raise ValueError("max_tokens must be > 0")

    header_line = render_header(state)
    meta_lines = render_window_metadata_lines(state)

    indexed = list(enumerate(state.elements))
    hint_tokens: set[str] = set()
    has_regions = False
    if stable_sort:
        ordered = [elem for _, elem in sorted(indexed, key=_sort_key)]
    else:
        interactive_elems = [e for e in state.elements if e.interactive]
        passive_elems = [e for e in state.elements if not e.interactive]
        hint_tokens = {
            t.lower()
            for t in _HINT_TOKEN_RE.findall(query_hint)
            if len(t) >= 3 or t.isdigit()
        }
        has_regions = any("region" in e.attributes for e in interactive_elems)
        ordered = [*interactive_elems, *passive_elems]

    element_lines: list[str] = []
    element_map: dict[int, ElementRecord] = {}
    truncated = False

    # Always reserve budget for header + [windows] metadata first (CMPT-02), in O(N) time.
    header_tokens = count_tokens(header_line)
    meta_pairs = [(m, count_tokens(m)) for m in meta_lines]
    meta_tokens = sum(tok for _, tok in meta_pairs)
    if header_tokens + meta_tokens > max_tokens:
        trimmed_meta: list[str] = []
        used_meta = 0
        for mline, mtok in meta_pairs:
            if header_tokens + used_meta + mtok <= max_tokens:
                trimmed_meta.append(mline)
                used_meta += mtok
        meta_lines = trimmed_meta
        meta_tokens = used_meta

    seen_links: set[tuple[str, str]] = set()
    deduped_count = 0
    # Reorder by dialog / query_hint / region ONLY when the page actually overflows max_tokens,
    # keeping small forms and dialogs in natural top-to-bottom DOM order.
    if not stable_sort and (hint_tokens or has_regions):
        est_total = header_tokens + meta_tokens
        for est_idx, est_elem in enumerate(ordered, start=1):
            est_total += count_tokens(render_element_line(est_idx, est_elem))
            if est_total > max_tokens:
                break
        if est_total > max_tokens:
            def _priority_key(e: ElementRecord) -> tuple[int, int, int]:
                reg = e.attributes.get("region", "other")
                reg_prio = _REGION_PRIORITY.get(reg, 2)
                if not hint_tokens:
                    return (0 if reg == "dialog" else 1, 0, reg_prio)
                hay = f"{e.label} {e.attributes.get('ctx', '')}".lower()
                hits = len(hint_tokens & set(_HINT_TOKEN_RE.findall(hay)))
                return (0 if reg == "dialog" else 1, -hits, reg_prio)

            interactive_elems.sort(key=_priority_key)
            ordered = [*interactive_elems, *passive_elems]

    running_tokens = header_tokens + meta_tokens
    for elem in ordered:
        # Collapse duplicate image+title product links sharing exact (label, href).
        if (
            elem.role == "link"
            and elem.value
            and elem.label.strip()
            and elem.attributes.get("region") != "chrome"
        ):
            link_key = (elem.label.strip().lower(), elem.value.strip())
            if link_key in seen_links:
                deduped_count += 1
                continue
            seen_links.add(link_key)
        elem_idx = len(element_lines) + 1
        line = render_element_line(elem_idx, elem)
        line_tokens = count_tokens(line)
        remaining = len(ordered) - len(element_lines) - deduped_count
        marker = f"[truncated {remaining} elements]"
        marker_tokens = count_tokens(marker)
        if running_tokens + line_tokens + marker_tokens <= max_tokens:
            element_lines.append(line)
            element_map[elem_idx] = elem
            running_tokens += line_tokens
        else:
            truncated = True
            break

    final_lines = [header_line, *element_lines]
    if truncated:
        dropped = len(ordered) - len(element_lines) - deduped_count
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