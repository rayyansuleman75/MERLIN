"""Multi-body runtime connecting KernelLoop and ReplayExecutor to Web and Desktop adapters."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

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
from merlin.core.loop import PlanStep
from merlin.core.verify import ObservationContext, ObservedElement
from merlin.pool import ChatMessage, ChatRequest, ModelRouter, chat_json

ActiveBody = Literal["web", "desktop"]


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
            "Choose the single best Action DSL v1 JSON object for this step.\n"
            f"Step goal: {step.description}\n\n"
            f"Current UI:\n{rendered.text}\n\n"
            'Return ONLY a JSON object such as {"verb": "click", "n": 1} or '
            '{"verb": "type", "n": 2, "text": "..."}.'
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
            res = await self._desktop_dispatcher.execute(action, action_id=act_id)
            if res.success:
                stem = Path(action.app).stem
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