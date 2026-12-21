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
from merlin.core.distiller import DistillationError, TrajectoryStore, distill_trajectory
from merlin.core.playbook import (
    ElementFingerprint,
    PlaybookContext,
    PlaybookError,
    PlaybookGate,
    PlaybookProvenance,
    PlaybookStats,
    PlaybookStep,
    PlaybookStore,
    PlaybookV1,
)
from merlin.core.replay import ReplayExecutor, ReplayReport

__all__ = [
    "DEFAULT_MAX_TOKENS",
    "CompactPageState",
    "DistillationError",
    "ElementFingerprint",
    "ElementRecord",
    "PerceptionMode",
    "PlaybookContext",
    "PlaybookError",
    "PlaybookGate",
    "PlaybookProvenance",
    "PlaybookStats",
    "PlaybookStep",
    "PlaybookStore",
    "PlaybookV1",
    "RenderedCompactState",
    "ReplayExecutor",
    "ReplayReport",
    "TrajectoryStore",
    "count_tokens",
    "distill_trajectory",
    "render_compact_state",
    "render_element_line",
    "render_header",
]