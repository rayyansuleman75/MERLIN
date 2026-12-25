"""Multi-body runtime connecting KernelLoop and ReplayExecutor to all Phase 2 adapters."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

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
from merlin.adapters.tools.executors import NotifyFn, SearchFn, ToolFn, build_default_tool_executors
from merlin.core.audit import ArtifactStore
from merlin.core.compact import CompactPageState, RenderedCompactState
from merlin.core.dsl import (
    Action,
    ActionDispatcher,
    FsAction,
    LaunchAction,
    NavigateAction,
    ReadAction,
    ResultEnvelope,
    TypeAction,
    parse_action,
)
from merlin.core.loop import PlanStep, RunPlan
from merlin.core.planning import DagPlan, ToolRegistry, topological_order
from merlin.core.verify import ObservationContext, ObservedElement, UrlContainsSpec
from merlin.pool import ChatMessage, ChatRequest, ModelRouter, PoolError, chat_json

logger = logging.getLogger(__name__)

ActiveBody = Literal["web", "desktop"]

LIVE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "browser.navigate",
        "browser.click",
        "browser.type",
        "browser.submit",
        "uia.focus",
        "uia.click",
        "uia.type",
    }
)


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
        self._tool_executors: dict[str, ToolFn] = (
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
        self._active_body: ActiveBody = "web"
        self._active_tree_quality: TreeQuality = "rich"
        self._last_read_value: str | None = None
        self._step_counter = 0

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

    async def decide(self, step: PlanStep, rendered: RenderedCompactState) -> Action:
        """Select next Action DSL verb using ModelRouter small tier."""
        if self._router is None:
            raise RuntimeError(
                f"Step {step.step_index} ({step.description}) has no pre-bound action "
                "and no ModelRouter was provided."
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
            "Return ONLY a JSON object, for example:\n"
            '  {"verb": "type", "n": 3, "text": "...", "press_enter": true}\n'
            '  {"verb": "click", "n": 4}\n'
        )
        req = ChatRequest(
            messages=(
                ChatMessage(role="system", content="Emit a single valid Action DSL v1 JSON."),
                ChatMessage(role="user", content=prompt),
            ),
            role="decide",
            request_id=f"decide-s{step.step_index}",
            json_mode=True,
            max_tokens=512,
        )
        raw, _ = await chat_json(self._router, req)
        return parse_action(raw)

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
        if not res.success:
            return
        if isinstance(action, TypeAction):
            self._last_read_value = action.text
        elif isinstance(action, ReadAction) and isinstance(res.output, dict):
            val = res.output.get("value")
            if val is not None:
                self._last_read_value = str(val)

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
                for _ in range(15):
                    try:
                        win = self._uia.find_window(stem)
                        self._uia.observe_window(win)
                        break
                    except RuntimeError:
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