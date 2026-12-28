"""Level-parallel, bucket-aware DAG branch scheduler (PLN-06, FR-PLN-07/08, R14)."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from merlin.core.planning.registry import ToolRegistry
from merlin.core.planning.validator import DagNode, DagPlan, PlanValidationError, validate_dag
from merlin.pool.bucket import BucketRegistry

DEFAULT_SERIAL_PREFIXES: tuple[str, ...] = ("browser.", "uia.")
_REF_TOKEN_RE = re.compile(r"\$([a-zA-Z_][a-zA-Z0-9_]*)((?:\.[a-zA-Z0-9_]+)*)")

NodeExecutor = Callable[[DagNode, dict[str, Any]], Awaitable[Any]]


class ScheduledNodeOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str
    tool: str
    level: int
    parallel: bool
    output: Any = None
    latency_ms: float


class ScheduleReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    levels: tuple[tuple[str, ...], ...]
    outcomes: tuple[ScheduledNodeOutcome, ...]
    outputs: dict[str, Any]
    total_duration_ms: float


def lookup_dotted(outputs: Mapping[str, Any], root: str, dotted: str) -> Any:
    """Resolve a dotted $root.path (with numeric list indices) against outputs."""
    if root not in outputs:
        raise KeyError(f"Unresolved output root: ${root}")
    cur: Any = outputs[root]
    if dotted:
        for part in dotted.lstrip(".").split("."):
            if isinstance(cur, Mapping) and part in cur:
                cur = cur[part]
            elif isinstance(cur, (list, tuple)) and part.isdigit():
                list_idx = int(part)
                if 0 <= list_idx < len(cur):
                    cur = cur[list_idx]
                else:
                    raise IndexError(
                        f"Output list index out of range: ${root}{dotted} (len={len(cur)})"
                    )
            else:
                raise KeyError(f"Unresolved output path: ${root}{dotted}")
    return cur


def resolve_arg(
    value: Any,
    outputs: Mapping[str, Any],
    *,
    strict_full_ref: bool = False,
) -> Any:
    """Resolve $output references; leaves unknown embedded $tokens untouched."""
    if isinstance(value, str):
        trimmed = value.strip()
        full = _REF_TOKEN_RE.fullmatch(trimmed)
        if full:
            if full.group(1) in outputs or strict_full_ref:
                return lookup_dotted(outputs, full.group(1), full.group(2))
            return value

        def _repl(match: re.Match[str]) -> str:
            if match.group(1) not in outputs:
                return match.group(0)
            val = lookup_dotted(outputs, match.group(1), match.group(2))
            if isinstance(val, dict) and isinstance(val.get("text"), str):
                return str(val["text"])
            if isinstance(val, (dict, list)):
                return json.dumps(val, ensure_ascii=False)
            return str(val)

        return _REF_TOKEN_RE.sub(_repl, value)
    if isinstance(value, list):
        return [resolve_arg(v, outputs, strict_full_ref=strict_full_ref) for v in value]
    if isinstance(value, dict):
        return {
            k: resolve_arg(v, outputs, strict_full_ref=strict_full_ref)
            for k, v in value.items()
        }
    return value


_lookup_dotted = lookup_dotted
_resolve_arg = resolve_arg


def build_execution_levels(
    plan: DagPlan,
    registry: ToolRegistry,
    *,
    known_params: frozenset[str] = frozenset({"row"}),
) -> tuple[tuple[DagNode, ...], ...]:
    """Validate DAG and group independent nodes into concurrent topological waves."""
    errors = validate_dag(plan, registry, known_params=known_params)
    if errors:
        raise PlanValidationError(tuple(errors))

    nodes_by_id = {n.id: n for n in plan.nodes}
    depth_by_id: dict[str, int] = {}

    def _depth(node_id: str) -> int:
        if node_id in depth_by_id:
            return depth_by_id[node_id]
        deps = nodes_by_id[node_id].after
        val = 0 if not deps else 1 + max(_depth(d) for d in deps)
        depth_by_id[node_id] = val
        return val

    grouped: dict[int, list[DagNode]] = {}
    for node in plan.nodes:
        lvl = _depth(node.id)
        grouped.setdefault(lvl, []).append(node)

    return tuple(tuple(grouped[k]) for k in sorted(grouped))


async def execute_dag_parallel(
    plan: DagPlan,
    registry: ToolRegistry,
    executor: NodeExecutor,
    *,
    max_concurrency: int = 4,
    serial_prefixes: tuple[str, ...] = DEFAULT_SERIAL_PREFIXES,
    buckets: BucketRegistry | None = None,
    provider_for_tool: Mapping[str, str] | None = None,
    est_tokens_per_node: int = 128,
    max_bucket_wait_s: float | None = 5.0,
    known_params: frozenset[str] = frozenset({"row"}),
) -> ScheduleReport:
    """Execute independent pure branches concurrently while serializing GUI tools (R14)."""
    if max_concurrency < 1:
        raise ValueError("max_concurrency must be >= 1")

    levels = build_execution_levels(plan, registry, known_params=known_params)
    sem = asyncio.Semaphore(max_concurrency)
    outputs: dict[str, Any] = {}
    outcomes: list[ScheduledNodeOutcome] = []
    t_start = time.perf_counter()

    async def _run_one(node: DagNode, level_idx: int, *, is_parallel: bool) -> ScheduledNodeOutcome:
        resolved_args = {k: _resolve_arg(v, outputs) for k, v in node.args.items()}
        if buckets is not None and provider_for_tool and node.tool in provider_for_tool:
            provider_id = provider_for_tool[node.tool]
            await buckets.get(provider_id).acquire(
                est_tokens=est_tokens_per_node,
                max_wait_s=max_bucket_wait_s,
            )
        t0 = time.perf_counter()
        result = await executor(node, resolved_args)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if node.output is not None:
            outputs[node.output] = result
        return ScheduledNodeOutcome(
            node_id=node.id,
            tool=node.tool,
            level=level_idx,
            parallel=is_parallel,
            output=result,
            latency_ms=elapsed_ms,
        )

    async def _run_bounded(node: DagNode, level_idx: int) -> ScheduledNodeOutcome:
        async with sem:
            return await _run_one(node, level_idx, is_parallel=True)

    for level_idx, wave in enumerate(levels):
        gui_nodes = [n for n in wave if n.tool.startswith(serial_prefixes)]
        stateless_nodes = [n for n in wave if not n.tool.startswith(serial_prefixes)]

        if stateless_nodes:
            wave_results = await asyncio.gather(
                *(_run_bounded(node, level_idx) for node in stateless_nodes)
            )
            outcomes.extend(wave_results)

        # R14: GUI actions serialize on the single desktop/browser session.
        for gui_node in gui_nodes:
            outcomes.append(await _run_one(gui_node, level_idx, is_parallel=False))

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    return ScheduleReport(
        levels=tuple(tuple(n.id for n in wave) for wave in levels),
        outcomes=tuple(outcomes),
        outputs=outputs,
        total_duration_ms=total_ms,
    )