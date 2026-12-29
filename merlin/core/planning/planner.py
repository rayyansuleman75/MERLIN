"""Registry-grounded large-tier DAG planner with single validation repair retry (PLN-02)."""

from __future__ import annotations

import re
from collections import deque
from typing import Literal, overload

from pydantic import BaseModel, ConfigDict

from merlin.core.gates import GateQueue, build_g3_request
from merlin.core.planning.registry import ToolRegistry
from merlin.core.planning.validator import (
    BlockedPlan,
    ClarifyPlan,
    DagPlan,
    PlannerEnvelope,
    PlanValidationError,
    validate_dag,
)
from merlin.pool import ChatMessage, ChatRequest, ModelRouter, chat_structured

_SYSTEM_TEMPLATE = """You are MERLIN's task planner. Return ONLY a single valid JSON object.

Rules:
1. You may reference ONLY tools present in the TOOL REGISTRY below. Never invent tools.
2. Compose multi-step plans from available tools whenever possible. For example, for research,
   summaries, plots, comparisons, or job lookups, use `web.search` (and `browser.navigate` +
   `browser.extract` if page details are needed) followed by `llm.summarize`. Do NOT return
   `BLOCKED` merely because no single specialized tool covers the entire request. For interactive
   GUI tools (`browser.click/type/submit`, `uia.click/type`), pass placeholder `n: 1` and a
   clear `description`; runtime observes live DOM/UIA before each step and resolves the real `n`.
3. Refuse prohibited operations ONLY when the user prompt itself requests them (CAPTCHA
   auto-bypass, anti-bot/WAF evasion, locked sessions/UAC/DRM, or permanent deletion
   bypassing quarantine) by returning `status: "BLOCKED"` with the exact prohibited
   capability names in `missing_capabilities`. NEVER return `BLOCKED` by guessing that a
   public website might require login or anti-bot checks — plan normal search/navigation
   and let runtime handle any live challenge (`G5` / refusal) if actually observed.
4. Return `BLOCKED` ONLY when a genuinely required capability is absent or prohibited, and
   ALWAYS populate a non-empty `missing_capabilities` list:
   {{"status": "BLOCKED", "reason": "<exact gap or policy refusal>",
     "missing_capabilities": ["..."]}}
5. Otherwise return a strict acyclic JSON DAG:
   {{
     "status": "OK",
     "task": "<original task>",
     "nodes": [
       {{
         "id": "s1",
         "tool": "<tool.name from registry>",
         "args": {{"param": "value"}},
         "after": [],
         "output": "named_result",
         "description": "short summary"
       }}
     ]
   }}
6. Every `$output_name` in `args` must come from a node in `after` (or its ancestors)
   and ALWAYS keep the leading `$` (e.g., `"$page_text"`, NEVER bare `"page_text"`).
7. When navigating to a URL obtained from `web.search`, you MUST use the exact output reference
   (e.g., `"$search_results.0.url"`). NEVER guess or hallucinate URLs from search snippets.
8. When the user prompt specifies using `$search_results.0.url` (or any `$var.0.url` reference),
   you MUST set `args.url` to exactly that variable string reference. Never substitute it.
9. Include all required parameters for every tool call and never add undocumented parameters.
10. When searching for a website/catalog, query ONLY the site or brand homepage in
    `web.search` (do NOT mix product keywords into the site-lookup query), navigate there,
    and use `browser.type` + `browser.press` ('enter') or `browser.click` on the site's
    read-only search box (NEVER `browser.submit` for read-only site search). Order
    non-linear requests by dependency: open site -> enter requested section -> apply
    in-page filter/facet -> sort -> extract -> save file. Do NOT skip live filter/sort
    steps and sort only page 1 in `llm.summarize`. Preserve exact file paths from the user
    prompt verbatim (including drive letters like D:\\...); never strip path prefixes.
11. When planning interactive form tasks where specific field values (emails, phone numbers,
    passwords, names, or choices) are NOT provided by the user, NEVER invent fake personal
    data or dummy credentials in `args`. Pass an empty string (`""`) for the omitted `text`
    or `option` parameter and clearly describe the target field in `description`; runtime
    will prompt the operator via `ask_user` during execution. For shopping tasks, stop
    before checkout/payment/order placement (G1-gated) unless explicitly requested.
12. For interactive GUI tool steps, describe each target by its semantic purpose, NEVER by
    guessed ordinal position (first/second/nth input). Do not emit typing steps for
    background facts lacking a matching field — runtime keeps the original task intact for
    live matching.

TOOL REGISTRY:
{registry_json}
"""


_CLARIFY_PLANNER_ADDENDUM = (
    "\nGoal-clarity option (CLARIFY):\n"
    "If and ONLY if a critical user-only choice required BEFORE opening the target is "
    "genuinely missing from the Task (e.g., 'add a shirt to cart' without size/color, "
    "or 'organize my files' without target folder/rule), you MAY return:\n"
    '{"status": "CLARIFY", "questions": ["short plain-English question (max 3)"]}\n'
    "Rules for CLARIFY:\n"
    "- Judge the actual GOAL, not words like 'best', 'top', 'latest', 'newest', "
    "'cheapest', or 'popular' — if actionable, return status='OK' (DAG).\n"
    "- NEVER use CLARIFY for page-specific fields discovered later (passwords, OTPs, "
    "unexpected form inputs, or stock options) — runtime handles those mid-run.\n"
)


def _check_plan_or_block(
    result: DagPlan | BlockedPlan | ClarifyPlan,
    registry: ToolRegistry,
    *,
    known_params: frozenset[str],
    allow_clarify: bool = False,
) -> list[str]:
    if isinstance(result, ClarifyPlan):
        if not allow_clarify:
            return [
                "status='CLARIFY' is not permitted on this pass; "
                "return status='OK' (DAG) or status='BLOCKED'."
            ]
        return []
    if isinstance(result, BlockedPlan):
        if not result.missing_capabilities:
            return [
                "status='BLOCKED' requires a non-empty missing_capabilities list; "
                "re-check TOOL REGISTRY for composable tools or name the exact "
                "missing/prohibited capability."
            ]
        return []
    return validate_dag(result, registry, known_params=known_params)


def build_planner_messages(
    task_text: str,
    registry: ToolRegistry,
    *,
    validation_errors: list[str] | None = None,
    previous_plan: DagPlan | BlockedPlan | ClarifyPlan | None = None,
    allow_clarify: bool = False,
) -> tuple[ChatMessage, ...]:
    """Build deterministic registry-grounded messages for the large-tier planner."""
    system_prompt = _SYSTEM_TEMPLATE.format(registry_json=registry.to_prompt_summary())
    if allow_clarify:
        system_prompt += _CLARIFY_PLANNER_ADDENDUM
    messages: list[ChatMessage] = [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="user", content=f"Task: {task_text}"),
    ]
    if validation_errors:
        if previous_plan is not None:
            messages.append(
                ChatMessage(role="assistant", content=previous_plan.model_dump_json())
            )
        err_block = "\n".join(f"- {err}" for err in validation_errors)
        messages.append(
            ChatMessage(
                role="user",
                content=(
                    "Your previous DAG failed validation with these errors:\n"
                    f"{err_block}\n"
                    "Fix every error and return a valid JSON DAG or status='BLOCKED'."
                ),
            )
        )
    return tuple(messages)


@overload
async def plan_task(
    router: ModelRouter,
    registry: ToolRegistry,
    task_text: str,
    *,
    request_id: str = ...,
    known_params: frozenset[str] = ...,
    max_tokens: int = ...,
    allow_clarify: Literal[False] = ...,
) -> DagPlan | BlockedPlan: ...


@overload
async def plan_task(
    router: ModelRouter,
    registry: ToolRegistry,
    task_text: str,
    *,
    request_id: str = ...,
    known_params: frozenset[str] = ...,
    max_tokens: int = ...,
    allow_clarify: Literal[True],
) -> DagPlan | BlockedPlan | ClarifyPlan: ...


async def plan_task(
    router: ModelRouter,
    registry: ToolRegistry,
    task_text: str,
    *,
    request_id: str = "plan-1",
    known_params: frozenset[str] = frozenset({"row"}),
    max_tokens: int = 2048,
    allow_clarify: bool = False,
) -> DagPlan | BlockedPlan | ClarifyPlan:
    """Plan a task on the large tier, retrying once if DAG validation fails (FS-3)."""
    messages = build_planner_messages(task_text, registry, allow_clarify=allow_clarify)
    req = ChatRequest(
        messages=messages,
        role="plan",
        request_id=request_id,
        json_mode=True,
        max_tokens=max_tokens,
    )
    envelope, _ = await chat_structured(router, req, PlannerEnvelope)
    plan_or_block = envelope.to_plan(fallback_task=task_text)
    if isinstance(plan_or_block, DagPlan):
        plan_or_block = plan_or_block.model_copy(update={"task": task_text})
    errors = _check_plan_or_block(
        plan_or_block, registry, known_params=known_params, allow_clarify=allow_clarify
    )
    if not errors:
        return plan_or_block

    # Exactly 1 repair retry with full validation error context (Doc 1 FS-3, FR-PLN-05)
    repair_messages = build_planner_messages(
        task_text,
        registry,
        validation_errors=errors,
        previous_plan=plan_or_block,
        allow_clarify=allow_clarify,
    )
    repair_req = ChatRequest(
        messages=repair_messages,
        role="plan",
        request_id=f"{request_id}:dag-repair",
        json_mode=True,
        max_tokens=max_tokens,
    )
    repaired_env, _ = await chat_structured(router, repair_req, PlannerEnvelope)
    repaired = repaired_env.to_plan(fallback_task=task_text)
    if isinstance(repaired, DagPlan):
        repaired = repaired.model_copy(update={"task": task_text})
    second_errors = _check_plan_or_block(
        repaired, registry, known_params=known_params, allow_clarify=allow_clarify
    )
    if second_errors:
        raise PlanValidationError(tuple(second_errors))
    return repaired


_AMBIGUITY_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(most\s+\w+|best|top|latest|newest|oldest)\b", re.IGNORECASE),
        "Which exact ranking criterion, source, or date window should be used?",
    ),
    (
        re.compile(r"\b(clean\s+up|organize|tidy)\b", re.IGNORECASE),
        "Which target folder and exact collision/deletion rule should be applied?",
    ),
)


class AmbiguityCheckResult(BaseModel):
    """Pre-execution ambiguity detection outcome (PLN-04, FR-INT-05)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    clear: bool
    questions: tuple[str, ...] = ()


def detect_task_ambiguities(task_text: str) -> AmbiguityCheckResult:
    """Offline fallback ambiguity check when no ModelRouter is supplied (PLN-04)."""
    questions: list[str] = []
    for pattern, question in _AMBIGUITY_RULES:
        if pattern.search(task_text) and question not in questions:
            questions.append(question)
    return AmbiguityCheckResult(clear=not questions, questions=tuple(questions))


async def clarify_if_ambiguous(
    task_text: str,
    *,
    gate_queue: GateQueue,
    run_id: str,
    gate_id: str | None = None,
) -> tuple[bool, str | None]:
    """Open one batched pre-execution clarification gate when rule-checked (PLN-04)."""
    check = detect_task_ambiguities(task_text)
    if check.clear:
        return (True, None)
    gid = gate_id or f"{run_id}-clarify"
    candidates = [{"label": f"Q{i + 1}", "question": q} for i, q in enumerate(check.questions)]
    summary = (
        check.questions[0]
        if len(check.questions) == 1
        else "\n".join(f"{i + 1}. {q}" for i, q in enumerate(check.questions))
    )
    gate_queue.open_gate(
        build_g3_request(
            gate_id=gid,
            run_id=run_id,
            step_index=0,
            intended_action=f"ask_user({check.questions[0]!r})",
            candidates=candidates,
            question=summary,
            prompt_purpose="clarify",
            reason="Clarify goal before execution (FR-INT-05)",
        )
    )
    decision = await gate_queue.wait_for_decision(gid)
    if decision.outcome == "abort":
        return (False, None)
    answer = decision.note.strip()
    if decision.edited_action is not None:
        raw_ans = decision.edited_action.get("answer")
        if isinstance(raw_ans, str) and raw_ans.strip():
            answer = raw_ans.strip()
    return (True, answer or None)


def compute_affected_branch(plan: DagPlan, failed_node_id: str) -> set[str]:
    """Return failed_node_id plus only its transitive downstream dependents (PLN-05)."""
    dependents: dict[str, list[str]] = {n.id: [] for n in plan.nodes}
    if failed_node_id not in dependents:
        raise KeyError(f"Unknown node id in DAG: {failed_node_id!r}")
    for node in plan.nodes:
        for dep in node.after:
            if dep in dependents:
                dependents[dep].append(node.id)

    affected: set[str] = {failed_node_id}
    queue: deque[str] = deque([failed_node_id])
    while queue:
        cur = queue.popleft()
        for child in dependents.get(cur, ()):
            if child not in affected:
                affected.add(child)
                queue.append(child)
    return affected


async def replan_failed_branch(
    router: ModelRouter,
    registry: ToolRegistry,
    original_plan: DagPlan,
    *,
    failed_node_id: str,
    failure_reason: str,
    completed_node_ids: frozenset[str] = frozenset(),
    current_url: str | None = None,
    compact_state: str = "",
    completed_summary: str = "",
    new_alerts: tuple[str, ...] = (),
    request_id: str = "replan-1",
    known_params: frozenset[str] = frozenset({"row"}),
    max_tokens: int = 2048,
) -> DagPlan:
    """Regenerate ONLY the failed branch using live DOM ground truth (PLN-05)."""
    affected = compute_affected_branch(original_plan, failed_node_id)
    preserved_nodes = tuple(n for n in original_plan.nodes if n.id not in affected)
    preserved_ids = {n.id for n in preserved_nodes}

    preserved_outputs = [
        f"{n.id} ({n.tool}) -> ${n.output}" if n.output else f"{n.id} ({n.tool}) -> (no output)"
        for n in preserved_nodes
    ]
    live_parts: list[str] = []
    if current_url:
        live_parts.append(f"Current URL: {current_url}")
    if completed_summary.strip():
        live_parts.append(f"Completed actions so far:\n{completed_summary.strip()[:1200]}")
    if new_alerts:
        live_parts.append(f"Live UI alerts/toasts: {list(new_alerts)}")
    if compact_state.strip():
        live_parts.append(
            f"Live observed compact state (secrets masked):\n{compact_state.strip()[:6000]}"
        )
    live_block = ("\n" + "\n".join(live_parts) + "\n") if live_parts else ""
    replan_prompt = (
        f"Original task: {original_plan.task}\n"
        f"Completed nodes (DO NOT modify): {sorted(completed_node_ids)}\n"
        f"Preserved untouched nodes (DO NOT modify): {sorted(preserved_ids)}\n"
        "Available outputs from preserved nodes (reference by $output, NEVER by node ID): "
        f"{preserved_outputs}\n"
        f"Failed node: {failed_node_id}\n"
        f"Failure reason: {failure_reason}\n"
        f"{live_block}"
        f"Nodes to replace (failed branch ONLY): {sorted(affected)}\n"
        "Ground-truth rule: Live observed state is authoritative for what controls exist; "
        "Original task is authoritative for the goal. Adapt replacement nodes to real "
        "controls shown above (never invent missing controls). If the page drifted off "
        "section, include browser.back before retrying. If genuinely ambiguous or "
        "impossible, return status='BLOCKED' with a clear reason.\n"
        "Return a JSON DAG containing ONLY replacement nodes for the failed branch "
        "(keeping valid 'after' references to preserved/completed node IDs and referencing "
        "data strictly via $output_name)."
    )
    req = ChatRequest(
        messages=(
            ChatMessage(
                role="system",
                content=_SYSTEM_TEMPLATE.format(registry_json=registry.to_prompt_summary()),
            ),
            ChatMessage(role="user", content=replan_prompt),
        ),
        role="replan",
        request_id=request_id,
        json_mode=True,
        max_tokens=max_tokens,
    )
    env, _ = await chat_structured(router, req, PlannerEnvelope)
    if env.status == "BLOCKED":
        raise PlanValidationError((f"Replan blocked: {env.reason}",))

    # Keep preserved & completed nodes verbatim; reject attempts to overwrite them.
    replacement_nodes = tuple(n for n in env.nodes if n.id not in preserved_ids)
    if not replacement_nodes:
        raise PlanValidationError(("Replanner returned no replacement nodes for failed branch",))

    merged = DagPlan(task=original_plan.task, nodes=preserved_nodes + replacement_nodes)
    errors = validate_dag(merged, registry, known_params=known_params)
    if errors:
        raise PlanValidationError(tuple(errors))
    return merged