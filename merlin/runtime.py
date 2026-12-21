"""Multi-body runtime connecting KernelLoop and ReplayExecutor to Web and Desktop adapters."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from merlin.adapters.action.cdp import WebActuator, register_web_executors
from merlin.adapters.action.uia_act import UiaActuator, register_desktop_executors
from merlin.adapters.perception.dom import (
    PlaywrightManager,
    extract_dom_elements,
    observe_web_page,
)
from merlin.adapters.perception.uia import UiaDesktopManager
from merlin.core.compact import CompactPageState, RenderedCompactState
from merlin.core.dsl import (
    Action,
    ActionDispatcher,
    LaunchAction,
    NavigateAction,
    ResultEnvelope,
    parse_action,
)
from merlin.core.loop import PlanStep, RunPlan
from merlin.core.planning import DagPlan, ToolRegistry, topological_order
from merlin.core.verify import ObservationContext, ObservedElement, UrlContainsSpec
from merlin.pool import ChatMessage, ChatRequest, ModelRouter, chat_json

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
            # Strip planner's blind 'n' guess so it does not bias live UI element selection
            clean_args = {k: v for k, v in node.args.items() if k != "n"}
            args_json = json.dumps(clean_args, sort_keys=True)
            desc = node.description or f"Execute {node.tool}"
            steps.append(
                PlanStep(
                    step_index=idx,
                    description=f"[{node.tool}] {desc} | args={args_json}",
                    action=None,  # Resolved dynamically against live CompactState via decide()
                    irreversible=spec.irreversible,
                    gate_kind=spec.default_gate,
                )
            )

    return RunPlan(plan_id=f"live-{len(steps)}", task_text=dag.task, steps=tuple(steps))


class MultiBodyRuntime:
    """Routes perception, actuation, and verification across Playwright (Web) and UIA (Desktop)."""

    def __init__(
        self,
        *,
        headless: bool = True,
        router: ModelRouter | None = None,
        user_data_dir: Path | None = None,
    ) -> None:
        self._pw = PlaywrightManager(headless=headless, user_data_dir=user_data_dir)
        self._web = WebActuator(self._pw)
        self._uia = UiaDesktopManager()
        self._desktop = UiaActuator(self._uia)
        self._router = router
        self._active_body: ActiveBody = "web"

        self._web_dispatcher = ActionDispatcher()
        register_web_executors(self._web_dispatcher, self._web)

        self._desktop_dispatcher = ActionDispatcher()
        register_desktop_executors(self._desktop_dispatcher, self._desktop)

    @property
    def active_body(self) -> ActiveBody:
        return self._active_body

    async def perceive(self) -> CompactPageState:
        """Observe currently active body (DOM or UIA) into CompactPageState."""
        if self._active_body == "web":
            page = await self._pw.page()
            return await observe_web_page(page)
        return self._uia.observe_window()

    async def decide(self, step: PlanStep, rendered: RenderedCompactState) -> Action:
        """Select next Action DSL verb using ModelRouter small tier."""
        if self._router is None:
            raise RuntimeError(
                f"Step {step.step_index} ({step.description}) has no pre-bound action "
                "and no ModelRouter was provided."
            )
        prompt = (
            "You are choosing the single best Action DSL v1 JSON object for this step.\n"
            f"Step goal: {step.description}\n\n"
            f"Current UI elements:\n{rendered.text}\n\n"
            "Selection Rules:\n"
            "1. Match the element [n] strictly by its role and label to the target field.\n"
            "2. For typing ('type'), select an editable element (e.g., role 'input', "
            "'document', or 'combobox')\n"
            "   matching the target field label. NEVER type into a 'link' or 'button'.\n"
            "3. For clicking ('click'), select an interactive element (e.g., role 'button', "
            "'link', 'checkbox', 'radio', or 'menuitem')\n"
            "   matching the target action.\n"
            "Return ONLY a JSON object, for example:\n"
            '  {"verb": "type", "n": 3, "text": "..."}\n'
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

    async def act(self, action: Action, step_index: int) -> ResultEnvelope:
        """Dispatch Action DSL verb to Web or Desktop body, switching body on navigate/launch."""
        act_id = f"step-{step_index}"
        if isinstance(action, NavigateAction):
            self._active_body = "web"
            return await self._web_dispatcher.execute(action, action_id=act_id)

        if isinstance(action, LaunchAction):
            self._active_body = "desktop"
            stem = Path(action.app).stem
            t0 = time.perf_counter()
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

        if self._active_body == "web":
            return await self._web_dispatcher.execute(action, action_id=act_id)
        return await self._desktop_dispatcher.execute(action, action_id=act_id)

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
                )
                for idx, e in enumerate(elems, start=1)
            }
            return ObservationContext(url=page.url, elements=obs_map)

        state = self._uia.observe_window()
        obs_map = {
            idx: ObservedElement(
                enabled=e.enabled,
                checked=e.checked,
                expanded=e.expanded,
                value=e.value,
            )
            for idx, e in enumerate(state.elements, start=1)
        }
        return ObservationContext(url=None, elements=obs_map)

    async def close(self) -> None:
        await self._pw.close()