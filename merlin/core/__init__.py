"""MERLIN target-blind kernel package (narrow waist, loop, gates, verify, distiller)."""

from merlin.core.compact import (
    DEFAULT_MAX_TOKENS,
    CompactPageState,
    ElementRecord,
    PerceptionMode,
    RenderedCompactState,
    count_tokens,
    render_compact_state,
    render_element_line,
    render_header,
)

__all__ = [
    "DEFAULT_MAX_TOKENS",
    "CompactPageState",
    "ElementRecord",
    "PerceptionMode",
    "RenderedCompactState",
    "count_tokens",
    "render_compact_state",
    "render_element_line",
    "render_header",
]