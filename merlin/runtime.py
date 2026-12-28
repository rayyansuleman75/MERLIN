"""Multi-body runtime connecting KernelLoop and ReplayExecutor to all Phase 2 adapters."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, ConfigDict

from merlin.adapters.action.cdp import WebActuator, register_web_executors
from merlin.adapters.action.fsops import (
    CollisionPolicy,
    FsOperator,
    QuarantineStore,
    register_fs_executors,
)
from merlin.adapters.action.uia_act import UiaActuator, register_desktop_executors
from merlin.adapters.perception.dom import (
    PlaywrightManager,
    extract_dom_elements,
    observe_web_page,
)
from merlin.adapters.perception.escalation import (
    EscalationCounter,
    EscalationExhaustedError,
    PerceptionEscalator,
)
from merlin.adapters.perception.profiles import PerceptionMode, TreeQuality
from merlin.adapters.perception.uia import UiaDesktopManager
from merlin.adapters.tools.executors import (
    NotifyFn,
    SearchFn,
    ToolFn,
    build_default_tool_executors,
    llm_summarize,
)
from merlin.core.audit import ArtifactStore, AuditStore
from merlin.core.compact import (
    CompactPageState,
    ElementRecord,
    RenderedCompactState,
    render_compact_state,
)
from merlin.core.distiller import TrajectoryStore
from merlin.core.dsl import (
    Action,
    ActionDispatcher,
    AskUserAction,
    ClickAction,
    FsAction,
    GateKind,
    LaunchAction,
    NavigateAction,
    PressAction,
    ReadAction,
    ResultEnvelope,
    ScrollAction,
    ScrollDirection,
    SelectAction,
    TypeAction,
    parse_action,
)
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import (
    CheckpointStore,
    EventHook,
    KernelLoop,
    KernelState,
    PlanStep,
    RunPlan,
    RunStatus,
    TrajectoryEntry,
    TrajectoryHook,
)
from merlin.core.planning import DagNode, DagPlan, ToolRegistry, topological_order
from merlin.core.planning.planner import replan_failed_branch
from merlin.core.planning.scheduler import resolve_arg
from merlin.core.planning.validator import PlanValidationError
from merlin.core.verify import (
    DEFAULT_POLL_INTERVAL_S,
    DEFAULT_POLL_TIMEOUT_S,
    LadderHop,
    ObservationContext,
    ObservedElement,
    UrlContainsSpec,
    VerificationResult,
    poll_postcondition,
)
from merlin.pool import ChatMessage, ChatRequest, ModelRouter, PoolError, chat_json

logger = logging.getLogger(__name__)

ActiveBody = Literal["web", "desktop"]

LIVE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "browser.navigate",
        "browser.click",
        "browser.select",
        "browser.type",
        "browser.submit",
        "browser.scroll",
        "browser.press",
        "uia.focus",
        "uia.click",
        "uia.type",
    }
)

_SCROLL_DIRS: frozenset[str] = frozenset({"up", "down", "left", "right"})
_REF_TOKEN_RE = re.compile(r"\$([a-zA-Z_][a-zA-Z0-9_]*)((?:\.[a-zA-Z0-9_]+)*)")
_SELECTOR_ID_RE = re.compile(r'^(?:uia:id=|\[data-merlin-id=")(\d+)(?:"\])?$')


def resolve_adapter_element_id(rendered: RenderedCompactState, action_n: int) -> int:
    """Translate compact prompt [n] back to its adapter element ID via selector_hint."""
    if action_n not in rendered.element_map:
        return action_n
    hint = rendered.element_map[action_n].selector_hint or ""
    match = _SELECTOR_ID_RE.match(hint)
    return int(match.group(1)) if match is not None else action_n


_FILTER_GOAL_RE = re.compile(r"\b(?:filter|facet|narrow)\b", re.IGNORECASE)
_SUBMIT_LABEL_RE = re.compile(r"\b(?:submit|register|save|send)\b", re.IGNORECASE)
_COMPACT_ID_PREFIX_RE = re.compile(r"^\[(\d+)\]\s")


def _clicked_was_collapsed(rendered: RenderedCompactState, action_obj: Action) -> bool:
    if not isinstance(action_obj, ClickAction):
        return False
    for compact_n, elem in rendered.element_map.items():
        if resolve_adapter_element_id(rendered, compact_n) == action_obj.n:
            return elem.expanded is False
    return False


def _is_cross_path_link(page_url: str | None, role: str, value: str | None) -> bool:
    if role != "link" or not value or not page_url:
        return False
    cur = urlparse(page_url)
    dst = urlparse(urljoin(page_url, value))
    if dst.scheme not in ("http", "https", "file"):
        return False
    return (
        dst.netloc.lower() != cur.netloc.lower()
        or dst.path.rstrip("/") != cur.path.rstrip("/")
    )


def _has_in_page_filter_candidate(page_url: str | None, rendered: RenderedCompactState) -> bool:
    for elem in rendered.element_map.values():
        if elem.role in ("checkbox", "radio", "select"):
            return True
        if elem.role == "button" and elem.expanded is False:
            return True
        if (
            elem.role == "link"
            and elem.value
            and "?" in elem.value
            and not _is_cross_path_link(page_url, elem.role, elem.value)
        ):
            return True
    return False


def _strip_cross_path_links(
    page_url: str | None,
    rendered: RenderedCompactState,
) -> tuple[RenderedCompactState, set[int]]:
    excluded_compact: set[int] = set()
    excluded_adapter: set[int] = set()
    for compact_n, elem in rendered.element_map.items():
        if _is_cross_path_link(page_url, elem.role, elem.value):
            excluded_compact.add(compact_n)
            excluded_adapter.add(resolve_adapter_element_id(rendered, compact_n))
    kept_lines: list[str] = []
    for line in rendered.text.splitlines():
        m = _COMPACT_ID_PREFIX_RE.match(line)
        if m is not None and int(m.group(1)) in excluded_compact:
            continue
        kept_lines.append(line)
    kept_map = {k: v for k, v in rendered.element_map.items() if k not in excluded_compact}
    filtered = rendered.model_copy(
        update={
            "text": "\n".join(kept_lines),
            "element_map": kept_map,
            "retained_count": len(kept_map),
        }
    )
    return filtered, excluded_adapter


class _DecisionWithTarget(BaseModel):
    """Parsed LLM decision plus optional target element metadata for ask_user."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: Action
    target_compact_n: int | None = None
    target_adapter_n: int | None = None
    target_element: ElementRecord | None = None


def _find_missing_required_fields(
    rendered: RenderedCompactState,
) -> list[tuple[int, int, ElementRecord]]:
    """Return visible, enabled, editable required fields currently missing values."""
    missing: list[tuple[int, int, ElementRecord]] = []
    for compact_n in sorted(rendered.element_map):
        elem = rendered.element_map[compact_n]
        if not elem.required or not elem.enabled:
            continue
        if elem.attributes.get("readonly") == "true":
            continue
        if elem.role in ("input", "textarea", "select"):
            is_missing = (elem.value or "").strip() == ""
        elif elem.role in ("checkbox", "radio"):
            is_missing = elem.checked is False
        else:
            is_missing = False
        if is_missing:
            adapter_n = resolve_adapter_element_id(rendered, compact_n)
            missing.append((compact_n, adapter_n, elem))
    return missing


def _is_submit_click(rendered: RenderedCompactState, action: Action) -> bool:
    """True when ClickAction targets a submit-class button element."""
    if not isinstance(action, ClickAction):
        return False
    for compact_n, elem in rendered.element_map.items():
        if resolve_adapter_element_id(rendered, compact_n) == action.n:
            if elem.role != "button":
                return False
            return elem.attributes.get("type") == "submit" or bool(
                _SUBMIT_LABEL_RE.search(elem.label)
            )
    return False


def _find_element_by_adapter_id(
    rendered: RenderedCompactState,
    adapter_n: int,
) -> ElementRecord | None:
    for compact_n, elem in rendered.element_map.items():
        if resolve_adapter_element_id(rendered, compact_n) == adapter_n:
            return elem
    return None


def _find_equivalent_element_id(
    rendered: RenderedCompactState,
    target: ElementRecord,
) -> int | None:
    """Re-resolve an element after DOM re-walk (handles clearStamps ID shifts)."""
    matches: list[int] = []
    for compact_n, elem in rendered.element_map.items():
        if elem.role != target.role:
            continue
        if target.automation_id:
            if elem.automation_id == target.automation_id:
                matches.append(resolve_adapter_element_id(rendered, compact_n))
        elif (
            elem.label == target.label
            and elem.attributes.get("type") == target.attributes.get("type")
        ):
            matches.append(resolve_adapter_element_id(rendered, compact_n))
    return matches[0] if len(matches) == 1 else None


async def _decide_action_with_target(
    runtime: MultiBodyRuntime,
    step: PlanStep,
    rendered: RenderedCompactState,
    page_url: str | None,
    *,
    allow_done: bool = False,
) -> _DecisionWithTarget:
    is_overridden = (
        type(runtime).decide is not MultiBodyRuntime.decide
        or "decide" in vars(runtime)
    )
    if is_overridden:
        dec = _DecisionWithTarget(
            action=await runtime.decide(step, rendered, allow_done=allow_done)
        )
    else:
        dec = await runtime.decide_with_target(step, rendered, allow_done=allow_done)

    action = dec.action
    if isinstance(action, ClickAction):
        for compact_n, elem in rendered.element_map.items():
            if resolve_adapter_element_id(rendered, compact_n) == action.n:
                if elem.role == "select" and elem.options:
                    retry_step = step.model_copy(
                        update={
                            "description": (
                                f"{step.description} (element [{compact_n}] is a <select> "
                                "dropdown — you MUST return verb='select' with one of its "
                                "options, NOT verb='click')"
                            )
                        }
                    )
                    dec = (
                        _DecisionWithTarget(
                            action=await runtime.decide(
                                retry_step, rendered, allow_done=allow_done
                            )
                        )
                        if is_overridden
                        else await runtime.decide_with_target(
                            retry_step, rendered, allow_done=allow_done
                        )
                    )
                    action = dec.action
                break
    if (
        not page_url
        or not _FILTER_GOAL_RE.search(step.description)
        or not isinstance(action, ClickAction)
    ):
        return dec
    if not _has_in_page_filter_candidate(page_url, rendered):
        return dec
    filtered, excluded_adapter = _strip_cross_path_links(page_url, rendered)
    if action.n not in excluded_adapter:
        return dec
    logger.info(
        "Filter step %d picked cross-path nav link n=%d on %s; retrying with in-page controls",
        step.step_index,
        action.n,
        page_url,
    )
    retry_dec = (
        _DecisionWithTarget(
            action=await runtime.decide(step, filtered, allow_done=allow_done)
        )
        if is_overridden
        else await runtime.decide_with_target(step, filtered, allow_done=allow_done)
    )
    if isinstance(retry_dec.action, ClickAction) and retry_dec.action.n in excluded_adapter:
        raise RuntimeError(
            f"Filter step {step.step_index} selected cross-path nav link "
            f"n={retry_dec.action.n} after excluding navigation links."
        )
    return retry_dec


async def _decide_for_step(
    runtime: MultiBodyRuntime,
    step: PlanStep,
    rendered: RenderedCompactState,
    page_url: str | None,
    *,
    allow_done: bool = False,
) -> Action:
    return (
        await _decide_action_with_target(
            runtime, step, rendered, page_url, allow_done=allow_done
        )
    ).action


class ProfileLookup(Protocol):
    def select_perception_mode(
        self,
        *,
        window_title: str | None = None,
        url: str | None = None,
    ) -> tuple[PerceptionMode, Any]: ...


class UnsupportedLiveToolError(Exception):
    """Raised when a DagPlan includes a tool not yet implemented for --live execution."""


def dag_to_run_plan(dag: DagPlan, registry: ToolRegistry) -> RunPlan:
    """Translate a validated DagPlan into an executable RunPlan for live dynamic runs."""
    ordered = topological_order(dag, registry)
    steps: list[PlanStep] = []

    for idx, node in enumerate(ordered):
        if node.tool not in LIVE_TOOL_NAMES:
            raise UnsupportedLiveToolError(
                f"No live executor registered for tool {node.tool!r}; use --dry-plan."
            )
        spec = registry.get(node.tool)

        if node.tool == "browser.navigate":
            url = str(node.args["url"])
            parsed_url = urlparse(url)
            target_sub = (
                f"{parsed_url.netloc}{parsed_url.path.rstrip('/')}"
                if parsed_url.netloc
                else ""
            )
            expect = UrlContainsSpec(substring=target_sub) if target_sub else None
            steps.append(
                PlanStep(
                    step_index=idx,
                    description=node.description or f"Navigate to {url}",
                    action=NavigateAction(url=url),
                    expect=expect,
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                )
            )
        elif node.tool == "browser.scroll":
            raw_dir = str(node.args.get("direction", "down")).lower()
            direction: ScrollDirection = raw_dir if raw_dir in _SCROLL_DIRS else "down"  # type: ignore[assignment]
            amount = max(1, int(node.args.get("amount", 1)))
            steps.append(
                PlanStep(
                    step_index=idx,
                    description=node.description or f"Scroll {direction}",
                    action=ScrollAction(direction=direction, amount=amount),
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                )
            )
        elif node.tool == "browser.press":
            key = str(node.args["key"])
            steps.append(
                PlanStep(
                    step_index=idx,
                    description=node.description or f"Press {key}",
                    action=PressAction(key=key),
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                )
            )
        elif node.tool == "uia.focus":
            title = str(node.args["window_title"])
            steps.append(
                PlanStep(
                    step_index=idx,
                    description=node.description or f"Focus or launch {title}",
                    action=LaunchAction(app=title),
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                )
            )
        else:
            # Strip planner's blind 'n' guess so it does not bias live UI element selection.
            clean_args = {k: v for k, v in node.args.items() if k != "n"}
            args_json = json.dumps(clean_args, sort_keys=True)
            desc = node.description or f"Execute {node.tool}"
            steps.append(
                PlanStep(
                    step_index=idx,
                    description=f"[{node.tool}] {desc} | args={args_json}",
                    action=None,
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                )
            )

    return RunPlan(plan_id=f"live-{len(steps)}", task_text=dag.task, steps=tuple(steps))


class MultiBodyRuntime:
    """Routes perception, actuation, fsops, tools, profiles, and escalation across bodies."""

    def __init__(
        self,
        *,
        headless: bool = True,
        router: ModelRouter | None = None,
        user_data_dir: Path | None = None,
        artifact_store: ArtifactStore | None = None,
        download_dir: Path | None = None,
        quarantine: QuarantineStore | None = None,
        collision_policy: CollisionPolicy = "ask",
        profile_store: ProfileLookup | None = None,
        escalator: PerceptionEscalator | None = None,
        tool_executors: dict[str, ToolFn] | None = None,
        search_fn: SearchFn | None = None,
        notify_fn: NotifyFn | None = None,
        es_root: Path | None = None,
        run_id: str = "live",
        on_download: Callable[[dict[str, Any]], None] | None = None,
        decide_compact_tokens: int = 3000,
        decide_max_tokens: int = 1024,
    ) -> None:
        self._artifact_store = artifact_store if artifact_store is not None else ArtifactStore()
        self._run_id = run_id
        self._pw = PlaywrightManager(headless=headless, user_data_dir=user_data_dir)
        self._web = WebActuator(
            self._pw,
            artifact_store=self._artifact_store,
            run_id=run_id,
            download_dir=download_dir,
            on_download=on_download,
        )
        self._uia = UiaDesktopManager()
        self._desktop = UiaActuator(self._uia)
        self._fs_op = FsOperator(quarantine=quarantine, collision_policy=collision_policy)
        self._router = router
        self._profiles = profile_store
        self._escalator = escalator
        base_tools: dict[str, ToolFn] = (
            dict(tool_executors)
            if tool_executors is not None
            else build_default_tool_executors(
                router=router,
                search_fn=search_fn,
                notify_fn=notify_fn,
                es_root=es_root,
                collision_policy=collision_policy,
            )
        )
        base_tools.setdefault("browser.back", self._tool_browser_back)
        base_tools.setdefault("browser.extract", self._tool_browser_extract)
        self._tool_executors = base_tools
        self._active_body: ActiveBody = "web"
        self._active_tree_quality: TreeQuality = "rich"
        self._last_read_value: str | None = None
        self._step_counter = 0
        self._decide_compact_tokens = decide_compact_tokens
        self._decide_max_tokens = decide_max_tokens

        self._web_dispatcher = ActionDispatcher()
        register_web_executors(self._web_dispatcher, self._web)

        self._desktop_dispatcher = ActionDispatcher()
        register_desktop_executors(self._desktop_dispatcher, self._desktop)

        self._fs_dispatcher = ActionDispatcher()
        register_fs_executors(self._fs_dispatcher, self._fs_op)

    @property
    def active_body(self) -> ActiveBody:
        return self._active_body

    @property
    def artifact_store(self) -> ArtifactStore:
        return self._artifact_store

    @property
    def escalation_counter(self) -> EscalationCounter | None:
        return self._escalator.counter if self._escalator is not None else None

    @property
    def web_actuator(self) -> WebActuator:
        return self._web

    @property
    def desktop_manager(self) -> UiaDesktopManager:
        return self._uia

    @property
    def decide_compact_tokens(self) -> int:
        return self._decide_compact_tokens

    @property
    def router(self) -> ModelRouter | None:
        return self._router

    async def capture_gate_screenshot(
        self,
        run_id: str,
        step_index: int,
        gate_kind: GateKind,
    ) -> str | None:
        """Capture and archive a run-scoped gate evidence screenshot (FR-AUD-02)."""
        if self._active_body != "web":
            return None
        path = self._artifact_store.allocate_screenshot_path(
            run_id=run_id,
            label=f"gate_s{step_index}_{gate_kind}",
            kind="gate",
        )
        await self._pw.capture_screenshot(path)
        return str(path)

    async def _tool_browser_back(self, _args: dict[str, Any]) -> dict[str, Any]:
        self._active_body = "web"
        return await self._web.go_back()

    async def _tool_browser_extract(self, args: dict[str, Any]) -> dict[str, Any]:
        self._active_body = "web"
        raw_cap = args.get("max_chars")
        raw_sel = args.get("selector")
        return await self._web.extract_text(
            max_chars=int(raw_cap) if raw_cap is not None else None,
            selector=str(raw_sel) if raw_sel is not None else None,
        )

    def set_run_id(self, run_id: str) -> None:
        """Scope run artifacts (AUD-02) and escalation logs to run_id."""
        self._run_id = run_id
        self._web.set_run_id(run_id)
        self._step_counter = 0

    def _check_profile(
        self,
        *,
        url: str | None = None,
        window_title: str | None = None,
    ) -> None:
        if self._profiles is None:
            self._active_tree_quality = "rich"
            return
        _mode, prof = self._profiles.select_perception_mode(url=url, window_title=window_title)
        self._active_tree_quality = prof.tree_quality if prof is not None else "rich"

    async def perceive(self) -> CompactPageState:
        """Observe active body; escalate via OCR/vision only if structure is absent/none."""
        page = None
        if self._active_body == "web":
            page = await self._pw.page()
            state = await observe_web_page(page)
        else:
            state = self._uia.observe_window()

        step_idx = self._step_counter
        self._step_counter += 1

        if self._escalator is None:
            return state
        if state.elements and self._active_tree_quality != "none":
            self._escalator.counter.record(
                run_id=self._run_id,
                step_index=step_idx,
                tier="structure",
                reason="structure_sufficient",
                element_count=len(state.elements),
            )
            return state

        # Never waste OCR or remote vision egress on an unloaded initial about:blank tab.
        if (
            page is not None
            and not state.elements
            and (state.url or "") in ("", "about:blank")
            and not state.title.strip()
        ):
            is_empty_blank = bool(
                await page.evaluate(
                    "() => !document.body || "
                    "(document.body.childElementCount === 0 "
                    "&& !(document.body.textContent || '').trim())"
                )
            )
            if is_empty_blank:
                return state

        shot_path: Path | None = None
        if self._active_body == "web":
            shot_path = self._artifact_store.allocate_screenshot_path(
                run_id=self._run_id,
                label=f"esc_s{step_idx}",
                kind="tier3",
            )
            await self._pw.capture_screenshot(shot_path)

        try:
            esc_res = await self._escalator.resolve(
                structure_elements=state.elements,
                run_id=self._run_id,
                step_index=step_idx,
                screenshot_path=shot_path,
                tree_quality=self._active_tree_quality,
                task_hint=state.title,
            )
            mode: PerceptionMode = (
                state.mode
                if esc_res.tier == "structure"
                else ("ocr" if esc_res.tier == "ocr" else "vision")
            )
            return CompactPageState(
                title=state.title,
                url=state.url,
                mode=mode,
                elements=esc_res.elements,
                window_metadata=state.window_metadata,
            )
        except (EscalationExhaustedError, PoolError) as exc:
            logger.warning("Perception escalation unavailable (%s: %s)", type(exc).__name__, exc)
            return state

    async def decide_with_target(
        self,
        step: PlanStep,
        rendered: RenderedCompactState,
        *,
        allow_done: bool = False,
    ) -> _DecisionWithTarget:
        """Select next Action DSL verb plus optional target_n metadata for ask_user."""
        if self._router is None:
            raise RuntimeError(
                f"Step {step.step_index} ({step.description}) has no pre-bound action "
                "and no ModelRouter was provided."
            )
        done_rule = (
            "7. If the step goal is already fully satisfied after the previous click "
            "(e.g., only expanding a panel was requested), return "
            '{"verb": "done", "summary": "..."}.\n'
            if allow_done
            else ""
        )
        ask_rule = (
            "8. For a <select> dropdown, if the task instruction expresses semantic intent "
            "matching one of the element's options (e.g., 'lowest price' -> 'Price, low to "
            "high'), ALWAYS emit 'select' with that exact option — NEVER emit 'ask_user'. "
            "Only emit 'ask_user' when a required or user-specific value (e.g., name, email, "
            "phone, password, address, or an unstated choice) has NO verbatim or semantic "
            "match in the task instruction or prior step outputs; never invent fake personal "
            "data. Format:\n"
            '   {"verb": "ask_user", "question": "Please provide the <label> for <role> '
            '[<n>].", "options": [], "target_n": <n>}\n'
            '   (Populate "options" with the element\'s options when target is a <select>.)\n'
        )
        prompt = (
            "You are choosing the single best Action DSL v1 JSON object for this step.\n"
            f"Active body: {self._active_body}\n"
            f"Step goal: {step.description}\n\n"
            f"Current UI elements:\n{rendered.text}\n\n"
            "Selection Rules:\n"
            "1. Match element [n] strictly by role and label to the target field.\n"
            "2. For typing ('type'), pick an editable element (e.g., 'input', 'document', "
            "'combobox'). NEVER type into a 'link' or 'button'.\n"
            "3. For clicking ('click'), pick an interactive element (e.g., 'button', 'link', "
            "'checkbox', 'radio', 'menuitem').\n"
            "4. Use 'select' for dropdowns, 'press' for shortcuts (e.g., 'enter', 'ctrl+s'), "
            "or 'scroll_into_view' to reveal off-screen rows.\n"
            "5. Set \"press_enter\": true on 'type' whenever the step asks to press Enter "
            "or submit the field (default is false).\n"
            "6. For in-page filtering, narrowing, or faceting steps, NEVER pick a 'link' "
            "whose URL path differs from the current page path. Pick a 'checkbox', 'radio', "
            "'select', same-path '?query' filter link, or a 'collapsed' facet 'button' "
            "(even if its label names the category rather than the specific value).\n"
            f"{done_rule}"
            f"{ask_rule}"
            "Return ONLY a JSON object, for example:\n"
            '  {"verb": "type", "n": 3, "text": "...", "press_enter": true}\n'
            '  {"verb": "click", "n": 4}\n'
            '  {"verb": "select", "n": 5, "option": "Option 2"}\n'
        )
        req = ChatRequest(
            messages=(
                ChatMessage(role="system", content="Emit a single valid Action DSL v1 JSON."),
                ChatMessage(role="user", content=prompt),
            ),
            role="decide",
            request_id=f"decide-s{step.step_index}",
            json_mode=True,
            max_tokens=self._decide_max_tokens,
        )
        raw, _ = await chat_json(self._router, req)
        target_compact_n: int | None = None
        target_adapter_n: int | None = None
        target_elem: ElementRecord | None = None
        raw_for_parse: str | dict[str, Any] = raw
        if isinstance(raw, dict) and raw.get("verb") == "ask_user":
            raw_dict = dict(raw)
            raw_tn = raw_dict.pop("target_n", None)
            if isinstance(raw_tn, int) and not isinstance(raw_tn, bool) and raw_tn >= 1:
                target_compact_n = raw_tn
                target_adapter_n = resolve_adapter_element_id(rendered, raw_tn)
                target_elem = rendered.element_map.get(raw_tn)
            raw_for_parse = raw_dict

        action = parse_action(raw_for_parse)
        action_n = getattr(action, "n", None)
        if isinstance(action_n, int):
            real_n = resolve_adapter_element_id(rendered, action_n)
            if real_n != action_n:
                action = action.model_copy(update={"n": real_n})
        return _DecisionWithTarget(
            action=action,
            target_compact_n=target_compact_n,
            target_adapter_n=target_adapter_n,
            target_element=target_elem,
        )

    async def decide(
        self,
        step: PlanStep,
        rendered: RenderedCompactState,
        *,
        allow_done: bool = False,
    ) -> Action:
        """Select next Action DSL verb using ModelRouter small tier."""
        return (
            await self.decide_with_target(step, rendered, allow_done=allow_done)
        ).action

    async def execute_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        step_index: int = 0,
    ) -> ResultEnvelope:
        """Execute a registered non-GUI tool from registry.json (EI-SW-1)."""
        t0 = time.perf_counter()
        fn = self._tool_executors.get(tool_name)
        if fn is None:
            return ResultEnvelope(
                action_id=f"tool-{step_index}",
                verb=tool_name,
                success=False,
                error=f"No executor registered for tool {tool_name!r}",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        try:
            output = await fn(args)
            return ResultEnvelope(
                action_id=f"tool-{step_index}",
                verb=tool_name,
                success=True,
                output=output,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        except Exception as exc:
            return ResultEnvelope(
                action_id=f"tool-{step_index}",
                verb=tool_name,
                success=False,
                error=f"{type(exc).__name__}: {exc}",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

    def _record_last_value(self, action: Action, res: ResultEnvelope) -> None:
        """Store ONLY real read-back values from adapters — never echo action.text (FS-9)."""
        if not res.success:
            if isinstance(action, (TypeAction, ReadAction)):
                self._last_read_value = None
            return
        if isinstance(action, TypeAction):
            if isinstance(res.output, dict) and "read_back_value" in res.output:
                rb = res.output["read_back_value"]
                self._last_read_value = str(rb) if rb is not None else None
            else:
                self._last_read_value = None
        elif isinstance(action, ReadAction) and isinstance(res.output, dict):
            val = res.output.get("value")
            self._last_read_value = str(val) if val is not None else None

    async def act(self, action: Action, step_index: int) -> ResultEnvelope:
        """Dispatch Action DSL verb to Web, Desktop, or FSOP dispatcher."""
        act_id = f"step-{step_index}"
        if isinstance(action, FsAction):
            return await self._fs_dispatcher.execute(action, action_id=act_id)

        if isinstance(action, NavigateAction):
            t0 = time.perf_counter()
            try:
                self._check_profile(url=action.url)
            except PermissionError as exc:
                return ResultEnvelope(
                    action_id=act_id,
                    verb="navigate",
                    success=False,
                    error=str(exc),
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
            self._active_body = "web"
            await self._web.attach_download_listener()
            return await self._web_dispatcher.execute(action, action_id=act_id)

        if isinstance(action, LaunchAction):
            self._active_body = "desktop"
            stem = Path(action.app).stem
            t0 = time.perf_counter()
            try:
                self._check_profile(window_title=stem)
            except PermissionError as exc:
                return ResultEnvelope(
                    action_id=act_id,
                    verb="launch",
                    success=False,
                    error=str(exc),
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
            existing_win = None
            try:
                existing_win = self._uia.find_window(stem)
            except RuntimeError:
                existing_win = None
            if existing_win is not None:
                self._uia.observe_window(existing_win)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return ResultEnvelope(
                    action_id=act_id,
                    verb="launch",
                    success=True,
                    output={"app": action.app, "attached_existing": True},
                    latency_ms=elapsed_ms,
                )
            res = await self._desktop_dispatcher.execute(action, action_id=act_id)
            if res.success:
                for attempt in range(15):
                    try:
                        win = self._uia.find_window(stem)
                        state = self._uia.observe_window(win)
                        if any("ValuePattern" in e.patterns for e in state.elements) or (
                            attempt >= 10 and state.elements
                        ):
                            break
                    except RuntimeError:
                        pass
                    await asyncio.sleep(0.25)
            return res

        dispatcher = (
            self._web_dispatcher if self._active_body == "web" else self._desktop_dispatcher
        )
        res = await dispatcher.execute(action, action_id=act_id)
        self._record_last_value(action, res)
        return res

    async def probe(self) -> ObservationContext:
        """Probe current Web or Desktop state for postcondition verification."""
        if self._active_body == "web":
            page = await self._pw.page()
            elems = await extract_dom_elements(page)
            obs_map = {
                idx: ObservedElement(
                    enabled=e.enabled,
                    checked=e.checked,
                    expanded=e.expanded,
                    value=e.value,
                    text=e.label,
                )
                for idx, e in enumerate(elems, start=1)
            }
            return ObservationContext(
                url=page.url,
                elements=obs_map,
                last_value=self._last_read_value,
            )

        if getattr(self._uia, "_active_window", None) is None:
            return ObservationContext(url=None, elements={}, last_value=self._last_read_value)

        state = self._uia.observe_window()
        obs_map = {
            idx: ObservedElement(
                enabled=e.enabled,
                checked=e.checked,
                expanded=e.expanded,
                value=e.value,
                text=e.label,
            )
            for idx, e in enumerate(state.elements, start=1)
        }
        return ObservationContext(
            url=None,
            elements=obs_map,
            last_value=self._last_read_value,
        )

    async def close(self) -> None:
        await self._pw.close()


class LiveDagReport(BaseModel):
    """Structured result emitted by execute_live_dag across mixed GUI/tool DAGs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    status: RunStatus
    steps_total: int
    steps_completed: int
    outputs: dict[str, Any]
    final_output: Any = None
    duration_ms: float
    inv1_violations: int
    inv6_valid: bool
    cost_usd: float


def _resolve_live_arg(value: Any, outputs: Mapping[str, Any]) -> Any:
    return resolve_arg(value, outputs, strict_full_ref=True)


def _targets_password_element(rendered: RenderedCompactState, action: Action) -> bool:
    if not isinstance(action, TypeAction):
        return False
    for compact_n, elem in rendered.element_map.items():
        if resolve_adapter_element_id(rendered, compact_n) == action.n:
            return elem.is_password
    return False


def _validate_gate_edit(tool_name: str, edited_obj: Action) -> str | None:
    if tool_name == "fs.delete":
        if not isinstance(edited_obj, FsAction) or edited_obj.op != "delete":
            return (
                f"Gate edited fs.delete to incompatible action "
                f"{edited_obj.verb!r}; refusing execution."
            )
        return None
    if isinstance(edited_obj, FsAction):
        return f"Gate edited GUI tool {tool_name!r} to FsAction; refusing execution."
    return None


def _http_status_precheck(
    node: DagNode,
    _action: Action | None,
    result: ResultEnvelope,
) -> VerificationResult | None:
    if node.tool == "browser.navigate" and isinstance(result.output, dict):
        http_status = result.output.get("status")
        if isinstance(http_status, int) and http_status >= 400:
            return VerificationResult(
                passed=False,
                kind="http_status",
                reason=f"navigate returned HTTP {http_status}",
            )
    return None


def _build_action_for_node(
    node: DagNode,
    resolved_args: dict[str, Any],
) -> tuple[Action | None, UrlContainsSpec | None]:
    if node.tool == "browser.navigate":
        url = str(resolved_args["url"])
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.")
        return (NavigateAction(url=url), UrlContainsSpec(substring=host) if host else None)
    if node.tool == "browser.scroll":
        raw_dir = str(resolved_args.get("direction", "down")).lower()
        direction: ScrollDirection = (
            raw_dir if raw_dir in _SCROLL_DIRS else "down"  # type: ignore[assignment]
        )
        amt = max(1, int(resolved_args.get("amount", 1)))
        return (ScrollAction(direction=direction, amount=amt), None)
    if node.tool == "browser.press":
        return (PressAction(key=str(resolved_args["key"])), None)
    if node.tool == "uia.focus":
        return (LaunchAction(app=str(resolved_args["window_title"])), None)
    if node.tool == "fs.delete":
        # fs.move/fs.copy/fs.scan route via execute_tool to preserve collision & time_box_s.
        return (
            FsAction(
                op="delete",
                path=str(resolved_args["path"]) if "path" in resolved_args else None,
            ),
            None,
        )
    return (None, None)


def _verify_live_step(
    node: DagNode,
    action_obj: Action | None,
    result: ResultEnvelope,
    *,
    require_postcondition: bool = False,
) -> VerificationResult:
    """Honest non-polled verification (FR-VER-01/04): catches empty search & unverified steps."""
    if node.tool == "web.search" and isinstance(result.output, list) and len(result.output) == 0:
        return VerificationResult(
            passed=False,
            kind="search_non_empty",
            reason="web.search returned 0 results",
        )
    if isinstance(action_obj, TypeAction):
        if isinstance(result.output, dict) and result.output.get("read_back_matched") is True:
            return VerificationResult(
                passed=True,
                kind="value_read_back",
                reason="field read-back matched typed text",
            )
        actual = (
            result.output.get("read_back_value") if isinstance(result.output, dict) else None
        )
        return VerificationResult(
            passed=False,
            kind="value_read_back",
            reason=f"field read-back mismatch or unavailable: got {actual!r}",
        )
    if isinstance(action_obj, SelectAction):
        if isinstance(result.output, dict) and result.output.get("selection_verified") is True:
            return VerificationResult(
                passed=True,
                kind="value_read_back",
                reason=f"selected option verified ({result.output.get('values')})",
            )
        return VerificationResult(
            passed=False,
            kind="value_read_back",
            reason=f"select option verification failed or unavailable: {result.output!r}",
        )
    if (
        isinstance(action_obj, ClickAction)
        and isinstance(result.output, dict)
        and result.output.get("navigated") is True
    ):
        return VerificationResult(
            passed=True,
            kind="url_changed",
            reason=f"click navigated to {result.output.get('url')}",
        )
    if action_obj is not None:
        return VerificationResult(
            passed=not require_postcondition,
            kind="unverified_action",
            reason=(
                "unverifiable action rejected (no typed postcondition; FR-VER-01/04)"
                if require_postcondition
                else "no typed postcondition attached (unverified action)"
            ),
        )
    if node.tool == "xls.write":
        raw_path = (
            result.output.get("path")
            if isinstance(result.output, dict)
            else result.output
        )
        if not isinstance(raw_path, str) or not raw_path.strip():
            return VerificationResult(
                passed=False,
                kind="file_exists",
                reason=f"xls.write returned invalid path output: {result.output!r}",
            )
        written = Path(raw_path)
        size = written.stat().st_size if written.is_file() else 0
        ok = written.is_file() and size > 0
        return VerificationResult(
            passed=ok,
            kind="file_exists",
            reason=f"csv/xlsx written ({size} bytes)" if ok else "empty/missing",
        )
    return VerificationResult(
        passed=True,
        kind="tool_result",
        reason="tool executed successfully",
    )


async def execute_live_dag(
    dag: DagPlan,
    registry: ToolRegistry,
    runtime: MultiBodyRuntime,
    *,
    audit_store: AuditStore,
    gate_queue: GateQueue,
    checkpoint_store: CheckpointStore,
    kill_switch: KillSwitch,
    run_id: str,
    on_event: EventHook | None = None,
    pre_run_request_ids: tuple[str, ...] = (),
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    require_postcondition: bool = False,
    max_expand_substeps: int = 2,
    trajectory_store: TrajectoryStore | None = None,
    on_trajectory: TrajectoryHook | None = None,
    allow_replan: bool = True,
    max_replan_attempts: int = 1,
    backoff_base_s: float = 0.2,
    max_retries: int = 2,
) -> LiveDagReport:
    """Execute a mixed GUI + tool DagPlan via canonical KernelLoop (ARCH-01a)."""
    t0 = time.perf_counter()

    def _emit(ev_type: str, payload: dict[str, Any]) -> None:
        if on_event is not None:
            on_event(ev_type, payload)

    def _record_traj(entry: TrajectoryEntry) -> None:
        if trajectory_store is not None:
            trajectory_store.record(entry)
        if on_trajectory is not None:
            on_trajectory(entry)

    loop = KernelLoop(
        audit_store=audit_store,
        gate_queue=gate_queue,
        checkpoint_store=checkpoint_store,
        kill_switch=kill_switch,
        perceive=runtime.perceive,
        decide=runtime.decide,
        act=runtime.act,
        probe=runtime.probe,
        on_trajectory=(
            _record_traj
            if (trajectory_store is not None or on_trajectory is not None)
            else None
        ),
        on_event=on_event,
        screenshot_on_gate=runtime.capture_gate_screenshot,
        poll_interval_s=poll_interval_s,
        poll_timeout_s=poll_timeout_s,
        require_postcondition=require_postcondition,
        compact_max_tokens=runtime.decide_compact_tokens,
        backoff_base_s=backoff_base_s,
    )
    loop.machine.transition("PLANNING")
    current_dag = dag
    ordered = topological_order(current_dag, registry)
    runtime.set_run_id(run_id)
    try:
        audit_store.get_run_record(run_id)
        audit_store.update_run_plan(
            run_id=run_id,
            task_text=current_dag.task,
            plan_json=current_dag.model_dump_json(),
        )
    except KeyError:
        audit_store.start_run(
            run_id=run_id, task_text=current_dag.task, plan_json=current_dag.model_dump_json()
        )

    loop.machine.transition("VALIDATING")
    loop.machine.transition("EXECUTING")

    run_cost_usd = 0.0
    seen_ledger_ids: set[int] = set()
    active_router = runtime.router
    if active_router is not None:
        for entry in active_router.ledger.list_entries():
            seen_ledger_ids.add(entry.id)
            if pre_run_request_ids and any(
                entry.request_id == p or entry.request_id.startswith(f"{p}:")
                for p in pre_run_request_ids
            ):
                audit_store.record_llm_call(
                    run_id=run_id,
                    step_index=0,
                    request_id=entry.request_id,
                    provider=entry.provider,
                    model=entry.model,
                    role=entry.role,
                    total_tokens=entry.total_tokens,
                    latency_ms=entry.latency_ms,
                )
                run_cost_usd += entry.cost_usd

    def _mirror_new_llm_calls(step_index: int) -> None:
        nonlocal run_cost_usd
        if active_router is None:
            return
        for entry in active_router.ledger.list_entries():
            if entry.id in seen_ledger_ids:
                continue
            seen_ledger_ids.add(entry.id)
            audit_store.record_llm_call(
                run_id=run_id,
                step_index=step_index,
                request_id=entry.request_id,
                provider=entry.provider,
                model=entry.model,
                role=entry.role,
                total_tokens=entry.total_tokens,
                latency_ms=entry.latency_ms,
            )
            run_cost_usd += entry.cost_usd

    outputs: dict[str, Any] = {}
    completed: list[int] = []
    completed_node_ids: set[str] = set()
    final_output: Any = None
    last_verified: int | None = None
    next_step_idx = 0
    cursor = 0
    replan_attempts = 0

    def _finish_report(status: RunStatus, reason: str) -> LiveDagReport:
        _mirror_new_llm_calls(step_index=max(0, next_step_idx - 1))
        ckpt_state: KernelState = "REPORTING" if status == "COMPLETED" else "HALTED"
        checkpoint_store.save(
            run_id=run_id,
            last_verified_step_index=last_verified,
            completed_steps=tuple(completed),
            state=ckpt_state,
            reason=reason,
        )
        inv1 = audit_store.count_ungated_irreversible(run_id=run_id)
        inv6 = audit_store.verify_run_integrity(run_id).valid
        rep = LiveDagReport(
            run_id=run_id,
            status=status,
            steps_total=len(ordered),
            steps_completed=len(completed_node_ids),
            outputs=outputs,
            final_output=final_output,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            inv1_violations=inv1,
            inv6_valid=inv6,
            cost_usd=round(run_cost_usd, 6),
        )
        audit_store.finish_run(run_id=run_id, status=status, report_json=rep.model_dump_json())
        if status == "HALTED":
            if loop.machine.state != "HALTED":
                loop.machine.transition("HALTED")
        else:
            if loop.machine.state != "REPORTING":
                loop.machine.transition("REPORTING")
        loop.machine.transition("IDLE")
        _emit("run_finished", {"run_id": run_id, "status": status})
        return rep

    async def _run_branch_replan(
        failed_node: DagNode,
        step_idx: int,
        fail_reason: str,
    ) -> DagPlan | None:
        nonlocal replan_attempts
        if not allow_replan or runtime.router is None or replan_attempts >= max_replan_attempts:
            return None
        replan_attempts += 1
        loop.machine.transition("REPLANNING")
        try:
            re_plan = await replan_failed_branch(
                runtime.router,
                registry,
                current_dag,
                failed_node_id=failed_node.id,
                failure_reason=fail_reason,
                completed_node_ids=frozenset(completed_node_ids),
                request_id=f"{run_id}-replan-s{step_idx}",
            )
        except (PlanValidationError, PoolError, KeyError) as replan_exc:
            logger.warning("Replanner could not recover branch: %s", replan_exc)
            return None
        audit_store.update_run_plan(
            run_id=run_id,
            task_text=re_plan.task,
            plan_json=re_plan.model_dump_json(),
        )
        _emit(
            "branch_replanned",
            {
                "run_id": run_id,
                "failed_node_id": failed_node.id,
                "reason": fail_reason,
            },
        )
        return re_plan

    while cursor < len(ordered):
        node = ordered[cursor]
        if node.id in completed_node_ids:
            cursor += 1
            continue

        if kill_switch.is_triggered():
            return _finish_report("HALTED", "Kill switch triggered")

        if loop.machine.state == "VERIFYING":
            loop.machine.transition("EXECUTING")

        step_idx = next_step_idx
        next_step_idx += 1

        spec = registry.get(node.tool)
        resolved_args = {k: _resolve_live_arg(v, outputs) for k, v in node.args.items()}
        is_gui_or_fs = node.tool in LIVE_TOOL_NAMES or node.tool == "fs.delete"

        compact_text = f"[TOOL] {node.tool}"
        action_obj: Action | None = None
        expect: UrlContainsSpec | None = None
        intended_json = json.dumps({"tool": node.tool, "args": resolved_args}, sort_keys=True)
        rendered = RenderedCompactState(
            text=compact_text,
            token_count=0,
            total_candidates=0,
            retained_count=0,
        )
        raw_url: str | None = None
        pstep: PlanStep | None = None
        decided_target_adapter_n: int | None = None
        decided_target_elem: ElementRecord | None = None

        if is_gui_or_fs:
            if node.tool != "fs.delete":
                raw_state = await runtime.perceive()
                rendered = render_compact_state(
                    raw_state, max_tokens=runtime.decide_compact_tokens
                )
                compact_text = rendered.text
                raw_url = raw_state.url
            else:
                raw_url = None

            action_obj, expect = _build_action_for_node(node, resolved_args)
            if action_obj is None:
                clean_args = {k: v for k, v in resolved_args.items() if k != "n"}
                desc = node.description or f"Execute {node.tool}"
                args_json = json.dumps(clean_args, sort_keys=True)
                pstep = PlanStep(
                    step_index=step_idx,
                    description=f"[{node.tool}] {desc} | args={args_json}",
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                )
                dec = await _decide_action_with_target(runtime, pstep, rendered, raw_url)
                action_obj = dec.action
                decided_target_adapter_n = dec.target_adapter_n
                decided_target_elem = dec.target_element
            intended_json = action_obj.model_dump_json()

        async def _run_ask_and_act(
            ask_action: AskUserAction,
            *,
            cur_node: DagNode,
            task_text: str,
            ask_step_idx: int,
            target_adapter_n: int | None,
            target_elem: ElementRecord | None,
            cur_compact: str,
            cur_rendered: RenderedCompactState,
            is_sensitive: bool,
            fill_desc: str,
        ) -> tuple[RunStatus | None, str | None, ResultEnvelope | None, Action | None, str | None]:
            nonlocal next_step_idx, last_verified
            if loop.machine.state == "VERIFYING":
                loop.machine.transition("EXECUTING")

            async def _noop_ask_act(_act: Action | None) -> ResultEnvelope:
                raise RuntimeError("ask_user must be handled inside KernelLoop.execute_step()")

            def _ask_after_cb(
                _act: Action | None,
                _res: ResultEnvelope,
                _si: int = ask_step_idx,
            ) -> None:
                _mirror_new_llm_calls(_si)

            ask_outcome = await loop.execute_step(
                run_id=run_id,
                step_index=ask_step_idx,
                description=ask_action.question,
                compact_state=cur_compact,
                action=ask_action,
                intended_action_json=ask_action.model_dump_json(),
                act_fn=_noop_ask_act,
                expect=None,
                irreversible=False,
                gate_kind="G3",
                prior_completed=tuple(completed),
                is_gui_or_fs=True,
                on_after_attempt=_ask_after_cb,
                gate_sensitive=is_sensitive,
            )
            if ask_outcome.status == "HALTED":
                return ("HALTED", ask_outcome.error or "Kill switch triggered", None, None, None)
            if ask_outcome.status == "ABORTED":
                return (
                    "ABORTED",
                    ask_outcome.error or f"Operator aborted {ask_outcome.gate_id}",
                    None,
                    None,
                    None,
                )
            if ask_outcome.status != "VERIFIED":
                return (
                    "FAILED",
                    f"Step {ask_step_idx} (ask_user) failed: "
                    f"{ask_outcome.error or 'verification failed'}",
                    None,
                    None,
                    None,
                )
            completed.append(ask_step_idx)
            last_verified = ask_step_idx

            if is_sensitive:
                secret_val = gate_queue.pop_ephemeral_secret(ask_outcome.gate_id or "")
                if secret_val is None:
                    return (
                        "FAILED",
                        "Sensitive G3 answer unavailable in memory "
                        "(cross-process secret transfer requires DPAPI).",
                        None,
                        None,
                        None,
                    )
                raw_answer = secret_val
                outputs[f"user_input_s{ask_step_idx}"] = "***"
            else:
                out_dict = (
                    ask_outcome.result.output
                    if (
                        ask_outcome.result is not None
                        and isinstance(ask_outcome.result.output, dict)
                    )
                    else {}
                )
                raw_answer = str(out_dict.get("answer", ""))
                outputs[f"user_input_s{ask_step_idx}"] = raw_answer

            if target_elem is None or target_adapter_n is None:
                if is_sensitive:
                    return (
                        "FAILED",
                        "Cannot apply sensitive operator answer without target_n (SEC-1).",
                        None,
                        None,
                        None,
                    )
                return (None, None, ask_outcome.result, ask_action, raw_answer)

            if (
                not is_sensitive
                and target_elem.role in ("input", "textarea")
                and raw_answer.strip().lower().startswith("/ai ")
            ):
                ai_inst = raw_answer.strip()[4:].strip()
                draft_text = ""
                draft_err: str | None = None
                if runtime.router is None:
                    draft_err = "no ModelRouter configured"
                else:
                    ctx_text = (
                        f"Original task:\n{task_text}\n\n"
                        "Current page state (already filled values, secrets masked):\n"
                        f"{cur_compact}"
                    )
                    sys_inst = (
                        f"Draft ONLY the text to enter into field '{fill_desc}' following this "
                        f"instruction: {ai_inst}. Return plain text only (no quotes, no "
                        "markdown fences, no preamble). Use ONLY facts present in the context; "
                        "do not invent credentials, degrees, employers, or contact details."
                    )
                    try:
                        draft_text = (
                            await llm_summarize(
                                runtime.router,
                                ctx_text,
                                instruction=sys_inst,
                                request_id=f"{run_id}-draft-s{ask_step_idx}",
                                max_tokens=512,
                            )
                        ).strip()
                    except (PoolError, ValueError, RuntimeError) as exc:
                        draft_err = f"{type(exc).__name__}: {exc}"
                    finally:
                        _mirror_new_llm_calls(ask_step_idx)

                confirm_si = next_step_idx
                next_step_idx += 1
                if loop.machine.state == "VERIFYING":
                    loop.machine.transition("EXECUTING")
                if draft_text:
                    confirm_q = (
                        f"Proposed AI draft for '{fill_desc}':\n\n{draft_text}\n\n"
                        "Type 'use' to accept, 'x' to abort, or enter replacement text:"
                    )
                else:
                    confirm_q = (
                        f"AI draft unavailable ({draft_err or 'empty output'}). "
                        f"Enter value manually for '{fill_desc}' (or 'x' to abort):"
                    )

                async def _noop_confirm_act(_act: Action | None) -> ResultEnvelope:
                    raise RuntimeError(
                        "ask_user confirm must be handled inside KernelLoop.execute_step()"
                    )

                confirm_outcome = await loop.execute_step(
                    run_id=run_id,
                    step_index=confirm_si,
                    description=confirm_q,
                    compact_state=cur_compact,
                    action=AskUserAction(question=confirm_q),
                    intended_action_json=AskUserAction(question=confirm_q).model_dump_json(),
                    act_fn=_noop_confirm_act,
                    expect=None,
                    irreversible=False,
                    gate_kind="G3",
                    prior_completed=tuple(completed),
                    is_gui_or_fs=True,
                    gate_sensitive=False,
                )
                if confirm_outcome.status == "HALTED":
                    return (
                        "HALTED",
                        confirm_outcome.error or "Kill switch triggered",
                        None,
                        None,
                        None,
                    )
                if confirm_outcome.status == "ABORTED":
                    return (
                        "ABORTED",
                        confirm_outcome.error or f"Operator aborted {confirm_outcome.gate_id}",
                        None,
                        None,
                        None,
                    )
                if confirm_outcome.status != "VERIFIED":
                    return (
                        "FAILED",
                        f"Step {confirm_si} (ask_user confirm) failed: "
                        f"{confirm_outcome.error or 'verification failed'}",
                        None,
                        None,
                        None,
                    )
                completed.append(confirm_si)
                last_verified = confirm_si
                confirm_out = (
                    confirm_outcome.result.output
                    if (
                        confirm_outcome.result is not None
                        and isinstance(confirm_outcome.result.output, dict)
                    )
                    else {}
                )
                confirm_reply = str(confirm_out.get("answer", "")).strip()
                if draft_text and confirm_reply.lower() in ("use", "yes", "y", "ok", "accept"):
                    raw_answer = draft_text
                else:
                    raw_answer = confirm_reply
                outputs[f"user_input_s{ask_step_idx}"] = raw_answer

            if target_elem.role == "select":
                fill_action: Action = SelectAction(n=target_adapter_n, option=raw_answer)
            elif target_elem.role in ("checkbox", "radio"):
                if raw_answer.strip().lower() in (
                    "no",
                    "n",
                    "false",
                    "0",
                    "skip",
                    "uncheck",
                    "unchecked",
                    "off",
                    "disable",
                    "disabled",
                    "decline",
                ):
                    return (None, None, ask_outcome.result, ask_action, None)
                fill_action = ClickAction(n=target_adapter_n)
            else:
                fill_action = TypeAction(n=target_adapter_n, text=raw_answer, clear=True)

            fill_step_idx = next_step_idx
            next_step_idx += 1
            if loop.machine.state == "VERIFYING":
                loop.machine.transition("EXECUTING")

            async def _fill_act_cb(
                act_obj: Action | None,
                _default: Action = fill_action,
                _si: int = fill_step_idx,
            ) -> ResultEnvelope:
                return await runtime.act(act_obj if act_obj is not None else _default, _si)

            def _fill_verify_cb(
                act: Action | None,
                res: ResultEnvelope,
                _n: DagNode = cur_node,
            ) -> VerificationResult:
                return _verify_live_step(_n, act, res, require_postcondition=require_postcondition)

            def _fill_after_cb(
                _act: Action | None,
                _res: ResultEnvelope,
                _si: int = fill_step_idx,
            ) -> None:
                _mirror_new_llm_calls(_si)

            def _fill_sensitive_cb(
                act: Action,
                _r: RenderedCompactState = cur_rendered,
                _sens: bool = is_sensitive,
            ) -> bool:
                return _sens or _targets_password_element(_r, act)

            fill_outcome = await loop.execute_step(
                run_id=run_id,
                step_index=fill_step_idx,
                description=fill_desc,
                compact_state=cur_compact,
                action=fill_action,
                intended_action_json=fill_action.model_dump_json(),
                act_fn=_fill_act_cb,
                expect=None,
                irreversible=False,
                gate_kind=None,
                max_retries=max_retries,
                prior_completed=tuple(completed),
                verify_fallback=_fill_verify_cb,
                is_gui_or_fs=True,
                on_after_attempt=_fill_after_cb,
                is_sensitive_action=_fill_sensitive_cb,
            )
            if fill_outcome.status == "HALTED":
                return ("HALTED", fill_outcome.error or "Kill switch triggered", None, None, None)
            if fill_outcome.status == "ABORTED":
                return (
                    "ABORTED",
                    fill_outcome.error or f"Operator aborted {fill_outcome.gate_id}",
                    None,
                    None,
                    None,
                )
            if fill_outcome.status != "VERIFIED":
                return (
                    "FAILED",
                    f"Step {fill_step_idx} ({fill_action.verb}) failed: "
                    f"{fill_outcome.error or 'verification failed'}",
                    None,
                    None,
                    None,
                )
            completed.append(fill_step_idx)
            last_verified = fill_step_idx
            return (None, None, fill_outcome.result, fill_outcome.action, None)

        if isinstance(action_obj, AskUserAction):
            ask_sens = (
                decided_target_elem.is_password if decided_target_elem is not None else False
            )
            term_status, term_err, ask_res, _ask_act, open_ans = await _run_ask_and_act(
                action_obj,
                cur_node=node,
                task_text=current_dag.task,
                ask_step_idx=step_idx,
                target_adapter_n=decided_target_adapter_n,
                target_elem=decided_target_elem,
                cur_compact=compact_text,
                cur_rendered=rendered,
                is_sensitive=ask_sens,
                fill_desc=node.description or node.tool,
            )
            if term_status is not None:
                return _finish_report(term_status, term_err or "ask_user failed")
            if decided_target_elem is not None and decided_target_adapter_n is not None:
                completed_node_ids.add(node.id)
                if ask_res is not None:
                    final_output = ask_res.output
                    if node.output is not None:
                        outputs[node.output] = ask_res.output
                cursor += 1
                continue
            if pstep is None:
                return _finish_report(
                    "FAILED",
                    f"Step {step_idx} emitted ask_user without target_n or step context.",
                )
            re_step = pstep.model_copy(
                update={"description": f"{pstep.description} (operator answered: {open_ans})"}
            )
            re_dec = await _decide_action_with_target(runtime, re_step, rendered, raw_url)
            if isinstance(re_dec.action, AskUserAction):
                return _finish_report(
                    "FAILED",
                    f"Step {step_idx} repeatedly emitted ask_user without acting.",
                )
            action_obj = re_dec.action
            intended_json = action_obj.model_dump_json()
            step_idx = next_step_idx
            next_step_idx += 1
            if loop.machine.state == "VERIFYING":
                loop.machine.transition("EXECUTING")

        if (
            is_gui_or_fs
            and node.tool != "fs.delete"
            and isinstance(action_obj, ClickAction)
            and _is_submit_click(rendered, action_obj)
        ):
            orig_submit_elem = _find_element_by_adapter_id(rendered, action_obj.n)
            missing = _find_missing_required_fields(rendered)
            if missing:
                guard_ran = False
                asked_keys: set[tuple[str, str, str | None]] = set()
                while missing:
                    next_missing = next(
                        (
                            item
                            for item in missing
                            if (item[2].role, item[2].label, item[2].automation_id)
                            not in asked_keys
                        ),
                        None,
                    )
                    if next_missing is None:
                        break
                    c_n, a_n, elem = next_missing
                    asked_keys.add((elem.role, elem.label, elem.automation_id))
                    lbl = elem.label or f"{elem.role} [{c_n}]"
                    if elem.role == "select":
                        q_text = f"Required selection '{lbl}' is empty. Choose an option:"
                        q_opts = elem.options
                    elif elem.role in ("checkbox", "radio"):
                        q_text = f"Required field '{lbl}' is unchecked. Check it before submit?"
                        q_opts = ("yes", "no")
                    else:
                        q_text = f"Required field '{lbl}' is empty. Provide a value:"
                        q_opts = ()
                    if not guard_ran:
                        ask_si = step_idx
                        guard_ran = True
                    else:
                        ask_si = next_step_idx
                        next_step_idx += 1
                    term_status, term_err, _fill_res, fill_act, _open = await _run_ask_and_act(
                        AskUserAction(question=q_text, options=q_opts),
                        cur_node=node,
                        task_text=current_dag.task,
                        ask_step_idx=ask_si,
                        target_adapter_n=a_n,
                        target_elem=elem,
                        cur_compact=compact_text,
                        cur_rendered=rendered,
                        is_sensitive=elem.is_password,
                        fill_desc=f"Fill required field {lbl}",
                    )
                    if term_status is not None:
                        return _finish_report(term_status, term_err or "pre-submit gate failed")
                    if elem.role in ("checkbox", "radio") and isinstance(fill_act, AskUserAction):
                        return _finish_report(
                            "ABORTED",
                            f"Operator declined required field {lbl!r} before submit.",
                        )
                    raw_state = await runtime.perceive()
                    rendered = render_compact_state(
                        raw_state, max_tokens=runtime.decide_compact_tokens
                    )
                    compact_text = rendered.text
                    raw_url = raw_state.url
                    missing = _find_missing_required_fields(rendered)

                refreshed_n = (
                    _find_equivalent_element_id(rendered, orig_submit_elem)
                    if orig_submit_elem is not None
                    else None
                )
                if refreshed_n is not None:
                    action_obj = ClickAction(n=refreshed_n)
                elif pstep is not None:
                    re_submit = await _decide_action_with_target(
                        runtime, pstep, rendered, raw_url
                    )
                    if isinstance(re_submit.action, AskUserAction):
                        return _finish_report(
                            "FAILED",
                            f"Pre-submit re-resolution returned ask_user for {node.tool}.",
                        )
                    action_obj = re_submit.action
                intended_json = action_obj.model_dump_json()
                step_idx = next_step_idx
                next_step_idx += 1
                if loop.machine.state == "VERIFYING":
                    loop.machine.transition("EXECUTING")

        replanned_dag: DagPlan | None = None

        async def _act_cb(
            act_obj: Action | None,
            _n: DagNode = node,
            _ra: dict[str, Any] = resolved_args,
            _si: int = step_idx,
        ) -> ResultEnvelope:
            if act_obj is not None:
                return await runtime.act(act_obj, _si)
            return await runtime.execute_tool(_n.tool, _ra, step_index=_si)

        async def _escalate_cb(
            _last_res: VerificationResult,
            _exp: UrlContainsSpec | None = expect,
        ) -> VerificationResult | None:
            await runtime.perceive()
            if _exp is None:
                return None
            return await poll_postcondition(
                _exp,
                runtime.probe,
                poll_interval_s=poll_interval_s,
                timeout_s=min(poll_timeout_s, 1.0),
            )

        async def _replan_cb(
            ver_res: VerificationResult,
            _hops: tuple[LadderHop, ...],
            _n: DagNode = node,
            _si: int = step_idx,
        ) -> bool:
            nonlocal replanned_dag
            replanned_dag = await _run_branch_replan(_n, _si, ver_res.reason)
            return replanned_dag is not None

        def _pre_verify_cb(
            act: Action | None,
            res: ResultEnvelope,
            _n: DagNode = node,
        ) -> VerificationResult | None:
            return _http_status_precheck(_n, act, res)

        def _verify_cb(
            act: Action | None,
            res: ResultEnvelope,
            _n: DagNode = node,
        ) -> VerificationResult:
            return _verify_live_step(_n, act, res, require_postcondition=require_postcondition)

        def _validate_edit_cb(
            edited: Action,
            _t: str = node.tool,
        ) -> str | None:
            return _validate_gate_edit(_t, edited)

        def _after_attempt_cb(
            _act: Action | None,
            _res: ResultEnvelope,
            _si: int = step_idx,
        ) -> None:
            _mirror_new_llm_calls(_si)

        def _is_sensitive_cb(
            act: Action,
            _r: RenderedCompactState = rendered,
        ) -> bool:
            return _targets_password_element(_r, act)

        can_replan = (
            allow_replan and runtime.router is not None and replan_attempts < max_replan_attempts
        )
        outcome = await loop.execute_step(
            run_id=run_id,
            step_index=step_idx,
            description=node.description or node.tool,
            compact_state=compact_text,
            action=action_obj,
            intended_action_json=intended_json,
            act_fn=_act_cb,
            expect=expect,
            irreversible=spec.irreversible,
            gate_kind=spec.default_gate,
            gate_reason_override=(
                f"Required gate before {node.tool}"
                if (spec.irreversible or spec.default_gate is not None)
                else None
            ),
            max_retries=max_retries,
            prior_completed=tuple(completed),
            pre_verify=_pre_verify_cb,
            verify_fallback=_verify_cb,
            escalate_fn=_escalate_cb if (is_gui_or_fs and node.tool != "fs.delete") else None,
            replan_fn=_replan_cb if can_replan else None,
            validate_gate_edit=_validate_edit_cb,
            is_gui_or_fs=is_gui_or_fs,
            on_after_attempt=_after_attempt_cb,
            is_sensitive_action=_is_sensitive_cb,
        )

        if outcome.status == "HALTED":
            return _finish_report("HALTED", outcome.error or "Kill switch triggered")
        if outcome.status == "ABORTED":
            return _finish_report("ABORTED", outcome.error or f"Operator aborted {outcome.gate_id}")
        if outcome.status == "REPLAN" and replanned_dag is not None:
            current_dag = replanned_dag
            ordered = topological_order(current_dag, registry)
            cursor = 0
            loop.machine.transition("VALIDATING")
            loop.machine.transition("EXECUTING")
            continue
        if outcome.status != "VERIFIED":
            return _finish_report(
                "FAILED",
                f"Step {step_idx} ({node.tool}) failed: {outcome.error or 'verification failed'}",
            )

        completed.append(step_idx)
        last_verified = step_idx
        last_result = outcome.result
        last_action = outcome.action
        last_rendered = rendered

        # LIVE-01 Layer 2: collapsed control clicks run bounded follow-ups via KernelLoop.
        triggered_replan = False
        if (
            last_action is not None
            and is_gui_or_fs
            and last_result is not None
            and last_result.success
            and max_expand_substeps > 0
            and isinstance(last_result.output, dict)
            and not last_result.output.get("navigated")
            and _clicked_was_collapsed(last_rendered, last_action)
        ):
            for _sub_idx in range(1, max_expand_substeps + 1):
                if kill_switch.is_triggered():
                    return _finish_report("HALTED", "Kill switch triggered")
                sub_raw = await runtime.perceive()
                sub_rendered = render_compact_state(
                    sub_raw, max_tokens=runtime.decide_compact_tokens
                )
                sub_step_idx = next_step_idx
                sub_desc = node.description or f"Execute {node.tool}"
                sub_step = PlanStep(
                    step_index=sub_step_idx,
                    description=(
                        f"[{node.tool}] {sub_desc} "
                        "(previous click expanded a collapsed control; take the next "
                        "action on the newly revealed options, or return verb='done' "
                        "if the goal is already satisfied)"
                    ),
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                )
                sub_action = await _decide_for_step(
                    runtime, sub_step, sub_rendered, sub_raw.url, allow_done=True
                )
                _mirror_new_llm_calls(step_index=sub_step_idx)
                if sub_action.verb == "done":
                    break

                next_step_idx += 1
                if loop.machine.state == "VERIFYING":
                    loop.machine.transition("EXECUTING")

                sub_replanned_dag: DagPlan | None = None

                async def _sub_act_cb(
                    act_obj: Action | None,
                    _default: Action = sub_action,
                    _si: int = sub_step_idx,
                ) -> ResultEnvelope:
                    return await runtime.act(act_obj if act_obj is not None else _default, _si)

                async def _sub_replan_cb(
                    ver_res: VerificationResult,
                    _hops: tuple[LadderHop, ...],
                    _n: DagNode = node,
                    _si: int = sub_step_idx,
                ) -> bool:
                    nonlocal sub_replanned_dag
                    sub_replanned_dag = await _run_branch_replan(_n, _si, ver_res.reason)
                    return sub_replanned_dag is not None

                def _sub_after_attempt_cb(
                    _act: Action | None,
                    _res: ResultEnvelope,
                    _si: int = sub_step_idx,
                ) -> None:
                    _mirror_new_llm_calls(_si)

                def _sub_is_sensitive_cb(
                    act: Action,
                    _r: RenderedCompactState = sub_rendered,
                ) -> bool:
                    return _targets_password_element(_r, act)

                sub_can_replan = (
                    allow_replan
                    and runtime.router is not None
                    and replan_attempts < max_replan_attempts
                )
                sub_outcome = await loop.execute_step(
                    run_id=run_id,
                    step_index=sub_step_idx,
                    description=sub_desc,
                    compact_state=sub_rendered.text,
                    action=sub_action,
                    intended_action_json=sub_action.model_dump_json(),
                    act_fn=_sub_act_cb,
                    expect=None,
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                    gate_reason_override=(
                        f"Required gate before {node.tool} substep {_sub_idx}"
                        if (spec.irreversible or spec.default_gate is not None)
                        else None
                    ),
                    max_retries=max_retries,
                    prior_completed=tuple(completed),
                    verify_fallback=_verify_cb,
                    escalate_fn=_escalate_cb,
                    replan_fn=_sub_replan_cb if sub_can_replan else None,
                    validate_gate_edit=_validate_edit_cb,
                    is_gui_or_fs=True,
                    on_after_attempt=_sub_after_attempt_cb,
                    is_sensitive_action=_sub_is_sensitive_cb,
                )
                if sub_outcome.status == "HALTED":
                    return _finish_report("HALTED", sub_outcome.error or "Kill switch triggered")
                if sub_outcome.status == "ABORTED":
                    return _finish_report(
                        "ABORTED",
                        sub_outcome.error or f"Operator aborted {sub_outcome.gate_id}",
                    )
                if sub_outcome.status == "REPLAN" and sub_replanned_dag is not None:
                    current_dag = sub_replanned_dag
                    ordered = topological_order(current_dag, registry)
                    cursor = 0
                    loop.machine.transition("VALIDATING")
                    loop.machine.transition("EXECUTING")
                    triggered_replan = True
                    break
                if sub_outcome.status != "VERIFIED":
                    return _finish_report(
                        "FAILED",
                        f"Step {sub_step_idx} ({node.tool}) substep failed: "
                        f"{sub_outcome.error or 'verification failed'}",
                    )

                completed.append(sub_step_idx)
                last_verified = sub_step_idx
                last_result = sub_outcome.result
                last_action = sub_outcome.action
                last_rendered = sub_rendered
                if (
                    last_result is not None
                    and isinstance(last_result.output, dict)
                    and last_result.output.get("navigated")
                ):
                    break
                if last_action is None or not _clicked_was_collapsed(last_rendered, last_action):
                    break

        if triggered_replan:
            continue

        completed_node_ids.add(node.id)
        if last_result is not None:
            final_output = last_result.output
            if node.output is not None:
                outputs[node.output] = last_result.output
        cursor += 1

    return _finish_report("COMPLETED", f"Completed {len(completed_node_ids)}/{len(ordered)} steps.")