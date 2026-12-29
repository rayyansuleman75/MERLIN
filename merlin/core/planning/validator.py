"""Deterministic DAG validator (tools, refs, acyclicity, params) (PLN-03, Doc 1 FS-3)."""

from __future__ import annotations

import graphlib
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from merlin.core.planning.registry import ToolParamType, ToolRegistry

_REF_RE = re.compile(r"\$([a-zA-Z_][a-zA-Z0-9_]*)(?:\.[a-zA-Z0-9_]+)*")
MAX_CLARIFY_QUESTIONS = 3


class DagNode(BaseModel):
    """Single step node in a planner-emitted JSON DAG."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    tool: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    after: tuple[str, ...] = ()
    output: str | None = Field(default=None, min_length=1)
    description: str = ""


class DagPlan(BaseModel):
    """Validated JSON DAG plan emitted when all required capabilities exist."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["OK"] = "OK"
    task: str = Field(min_length=1)
    nodes: tuple[DagNode, ...] = Field(min_length=1)


class BlockedPlan(BaseModel):
    """Explicit refusal emitted when a requested capability is absent from the registry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["BLOCKED"] = "BLOCKED"
    reason: str = Field(min_length=1)
    missing_capabilities: tuple[str, ...] = ()


class ClarifyPlan(BaseModel):
    """Upfront goal clarification emitted before execution when critical info is missing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["CLARIFY"] = "CLARIFY"
    questions: tuple[str, ...] = Field(min_length=1)


class PlannerEnvelope(BaseModel):
    """Single Pydantic schema for structured LLM planner output (compatible with POOL-08)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["OK", "BLOCKED", "CLARIFY"]
    task: str = ""
    nodes: tuple[DagNode, ...] = ()
    reason: str = ""
    missing_capabilities: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_status_fields(self) -> PlannerEnvelope:
        if self.status == "OK" and not self.nodes:
            raise ValueError("status='OK' requires at least one node")
        if self.status == "BLOCKED" and not self.reason.strip():
            raise ValueError("status='BLOCKED' requires a non-empty reason")
        if self.status == "CLARIFY" and not any(q.strip() for q in self.questions):
            raise ValueError("status='CLARIFY' requires at least one non-empty question")
        return self

    def to_plan(self, *, fallback_task: str) -> DagPlan | BlockedPlan | ClarifyPlan:
        if self.status == "BLOCKED":
            return BlockedPlan(
                reason=self.reason.strip(),
                missing_capabilities=self.missing_capabilities,
            )
        if self.status == "CLARIFY":
            clean_qs = tuple(q.strip() for q in self.questions if q.strip())[
                :MAX_CLARIFY_QUESTIONS
            ]
            return ClarifyPlan(questions=clean_qs)
        task_val = self.task.strip() or fallback_task
        return DagPlan(task=task_val, nodes=self.nodes)


class PlanValidationError(Exception):
    """Raised when a DAG fails validation (contains all precise error messages)."""

    def __init__(self, errors: tuple[str, ...]) -> None:
        self.errors = errors
        super().__init__("DAG validation failed: " + "; ".join(errors))


def _matches_type(value: Any, expected: ToolParamType) -> bool:
    if expected == "any":
        return True
    if expected == "str":
        return isinstance(value, str)
    if expected == "bool":
        return isinstance(value, bool)
    if expected == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "list":
        return isinstance(value, list)
    if expected == "dict":
        return isinstance(value, dict)
    return False


def _extract_ref_roots(value: Any) -> list[str]:
    roots: list[str] = []
    if isinstance(value, str):
        for match in _REF_RE.finditer(value):
            roots.append(match.group(1))
    elif isinstance(value, list | tuple):
        for item in value:
            roots.extend(_extract_ref_roots(item))
    elif isinstance(value, dict):
        for item in value.values():
            roots.extend(_extract_ref_roots(item))
    return roots


def _is_pure_ref(value: Any) -> bool:
    return isinstance(value, str) and _REF_RE.fullmatch(value.strip()) is not None


def _ancestors(node_id: str, deps_map: dict[str, tuple[str, ...]]) -> set[str]:
    visited: set[str] = set()
    stack = list(deps_map.get(node_id, ()))
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        stack.extend(deps_map.get(current, ()))
    return visited


def validate_dag(
    plan: DagPlan,
    registry: ToolRegistry,
    *,
    known_params: frozenset[str] = frozenset({"row"}),
) -> list[str]:
    """Return list of all validation error messages (empty list means valid DAG)."""
    errors: list[str] = []
    nodes_by_id: dict[str, DagNode] = {}
    output_producers: dict[str, str] = {}

    for node in plan.nodes:
        if node.id in nodes_by_id:
            errors.append(f"Duplicate node id: {node.id!r}")
        else:
            nodes_by_id[node.id] = node

        if node.output is not None:
            if node.output in output_producers:
                errors.append(
                    f"Duplicate output name {node.output!r} "
                    f"in nodes {output_producers[node.output]!r} and {node.id!r}"
                )
            else:
                output_producers[node.output] = node.id

    deps_map: dict[str, tuple[str, ...]] = {}
    for node in plan.nodes:
        if node.id in node.after:
            errors.append(f"Node {node.id!r} cannot depend on itself")
        missing_deps = [dep for dep in node.after if dep not in nodes_by_id]
        for dep in missing_deps:
            errors.append(f"Node {node.id!r} references missing dependency {dep!r}")
        deps_map[node.id] = tuple(d for d in node.after if d in nodes_by_id)

    # Acyclicity check using Python stdlib graphlib
    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for nid, deps in deps_map.items():
        sorter.add(nid, *deps)
    has_cycle = False
    try:
        sorter.prepare()
    except graphlib.CycleError as exc:
        has_cycle = True
        errors.append(f"DAG contains a dependency cycle: {exc.args[1]}")

    tool_map = registry.by_name()
    for node in plan.nodes:
        spec = tool_map.get(node.tool)
        if spec is None:
            errors.append(f"Node {node.id!r} uses unknown tool {node.tool!r}")
            continue

        # Require dynamic $ref URL after web.search (no hardcoded URLs).
        if node.tool == "browser.navigate" and not has_cycle:
            valid_ancestors = _ancestors(node.id, deps_map)
            has_search_ancestor = any(
                nodes_by_id[anc].tool == "web.search" for anc in valid_ancestors
            )
            url_val = node.args.get("url", "")
            if (
                has_search_ancestor
                and isinstance(url_val, str)
                and not url_val.strip().startswith("$")
            ):
                errors.append(
                    f"Node {node.id!r} (browser.navigate) depends on web.search but uses "
                    f"hardcoded url {url_val!r}; use a dynamic reference like "
                    "'$search_results.0.url'"
                )

        # Required params & unexpected params
        for param_name, p_spec in spec.params.items():
            if p_spec.required and param_name not in node.args:
                errors.append(
                    f"Node {node.id!r} ({node.tool}) missing required param {param_name!r}"
                )
        for arg_name, arg_val in node.args.items():
            if arg_name not in spec.params:
                errors.append(
                    f"Node {node.id!r} ({node.tool}) received unexpected param {arg_name!r}"
                )
                continue
            if not _is_pure_ref(arg_val) and not _matches_type(arg_val, spec.params[arg_name].type):
                errors.append(
                    f"Node {node.id!r} ({node.tool}) param {arg_name!r} "
                    f"expected {spec.params[arg_name].type}, got {type(arg_val).__name__}"
                )

        # Output $ref resolution (must be produced by a strict ancestor unless in known_params)
        if not has_cycle:
            valid_ancestors = _ancestors(node.id, deps_map)
            ancestor_outputs = {
                out_name for out_name, prod_id in output_producers.items()
                if prod_id in valid_ancestors
            }
            for arg_name, arg_val in node.args.items():
                if isinstance(arg_val, str) and arg_val.strip() in ancestor_outputs:
                    bare = arg_val.strip()
                    errors.append(
                        f"Node {node.id!r} ({node.tool}) param {arg_name!r} passed literal "
                        f"{bare!r} matching ancestor output {bare!r}; use '${bare}' instead"
                    )
                    continue
                for root in _extract_ref_roots(arg_val):
                    if root in known_params:
                        continue
                    producer = output_producers.get(root)
                    if producer is None:
                        errors.append(
                            f"Node {node.id!r} param {arg_name!r} "
                            f"references unresolved output '${root}'"
                        )
                    elif producer not in valid_ancestors:
                        errors.append(
                            f"Node {node.id!r} param {arg_name!r} references '${root}' "
                            f"from non-ancestor node {producer!r}"
                        )

    return errors


def topological_order(plan: DagPlan, registry: ToolRegistry) -> tuple[DagNode, ...]:
    """Validate plan and return nodes ordered respecting all 'after' dependencies."""
    errors = validate_dag(plan, registry)
    if errors:
        raise PlanValidationError(tuple(errors))

    nodes_by_id = {n.id: n for n in plan.nodes}
    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for node in plan.nodes:
        sorter.add(node.id, *node.after)
    return tuple(nodes_by_id[nid] for nid in sorter.static_order())