"""Registry-grounded large-tier DAG planner with single validation repair retry (PLN-02)."""

from __future__ import annotations

from merlin.core.planning.registry import ToolRegistry
from merlin.core.planning.validator import (
    BlockedPlan,
    DagPlan,
    PlannerEnvelope,
    PlanValidationError,
    validate_dag,
)
from merlin.pool import ChatMessage, ChatRequest, ModelRouter, chat_structured

_SYSTEM_TEMPLATE = """You are MERLIN's task planner. Return ONLY a single valid JSON object.

Rules:
1. You may reference ONLY tools present in the TOOL REGISTRY below. Never invent tools.
2. If any required capability is missing from the registry, return:
   {{"status": "BLOCKED", "reason": "<exact missing capability>", "missing_capabilities": ["..."]}}
3. Otherwise return a strict acyclic JSON DAG:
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
4. Every `$output_name` in `args` must come from a node in `after` (or its ancestors).
5. Include all required parameters for every tool call and never add undocumented parameters.

TOOL REGISTRY:
{registry_json}
"""


def build_planner_messages(
    task_text: str,
    registry: ToolRegistry,
    *,
    validation_errors: list[str] | None = None,
    previous_plan: DagPlan | None = None,
) -> tuple[ChatMessage, ...]:
    """Build deterministic registry-grounded messages for the large-tier planner."""
    system_prompt = _SYSTEM_TEMPLATE.format(registry_json=registry.to_prompt_summary())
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


async def plan_task(
    router: ModelRouter,
    registry: ToolRegistry,
    task_text: str,
    *,
    request_id: str = "plan-1",
    known_params: frozenset[str] = frozenset({"row"}),
    max_tokens: int = 2048,
) -> DagPlan | BlockedPlan:
    """Plan a task on the large tier, retrying once if DAG validation fails (FS-3)."""
    messages = build_planner_messages(task_text, registry)
    req = ChatRequest(
        messages=messages,
        role="plan",
        request_id=request_id,
        json_mode=True,
        max_tokens=max_tokens,
    )
    envelope, _ = await chat_structured(router, req, PlannerEnvelope)
    plan_or_block = envelope.to_plan(fallback_task=task_text)
    if isinstance(plan_or_block, BlockedPlan):
        return plan_or_block

    errors = validate_dag(plan_or_block, registry, known_params=known_params)
    if not errors:
        return plan_or_block

    # Exactly 1 repair retry with full validation error context (Doc 1 FS-3, FR-PLN-05)
    repair_messages = build_planner_messages(
        task_text,
        registry,
        validation_errors=errors,
        previous_plan=plan_or_block,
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
    if isinstance(repaired, BlockedPlan):
        return repaired

    second_errors = validate_dag(repaired, registry, known_params=known_params)
    if second_errors:
        raise PlanValidationError(tuple(second_errors))
    return repaired