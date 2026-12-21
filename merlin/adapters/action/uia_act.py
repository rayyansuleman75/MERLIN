"""Windows Desktop pattern-first action executors (UIAA-01, FS-8)."""

from __future__ import annotations

import asyncio
import subprocess
from typing import Any

from merlin.adapters.perception.uia import UiaDesktopManager, get_uia_pattern
from merlin.core.dsl import (
    ActionDispatcher,
    ClickAction,
    DoneAction,
    FailAction,
    LaunchAction,
    ReadAction,
    TypeAction,
)


class UiaActuator:
    """Executes Action DSL v1 verbs on Windows desktop pattern-first (UIAA-01)."""

    def __init__(self, manager: UiaDesktopManager) -> None:
        self.manager = manager

    async def click(self, action: ClickAction) -> dict[str, Any]:
        """Click element pattern-first (Invoke -> Toggle -> ExpandCollapse)."""
        wrapper = self.manager.get_element(action.n)

        invoke_iface = get_uia_pattern(wrapper, "iface_invoke")
        if invoke_iface is not None:
            invoke_iface.Invoke()
            return {"clicked_n": action.n, "method": "InvokePattern"}

        toggle_iface = get_uia_pattern(wrapper, "iface_toggle")
        if toggle_iface is not None:
            toggle_iface.Toggle()
            return {"clicked_n": action.n, "method": "TogglePattern"}

        expand_iface = get_uia_pattern(wrapper, "iface_expand_collapse")
        if expand_iface is not None:
            expand_iface.Expand()
            return {"clicked_n": action.n, "method": "ExpandCollapsePattern"}

        # Fallback to synthetic click only when no actionable pattern exists
        wrapper.click_input()
        return {"clicked_n": action.n, "method": "native"}

    async def type(self, action: TypeAction) -> dict[str, Any]:
        """Set text pattern-first via ValuePattern without synthetic keystrokes."""
        wrapper = self.manager.get_element(action.n)

        value_iface = get_uia_pattern(wrapper, "iface_value")
        if value_iface is not None:
            if action.clear:
                value_iface.SetValue("")
            value_iface.SetValue(action.text)
            return {
                "typed_n": action.n,
                "length": len(action.text),
                "method": "ValuePattern",
            }

        # Fallback to type_keys only when ValuePattern is unavailable
        wrapper.type_keys(action.text, with_spaces=True)
        return {"typed_n": action.n, "length": len(action.text), "method": "native"}

    async def read(self, action: ReadAction) -> dict[str, Any]:
        """Read value or text from element."""
        wrapper = self.manager.get_element(action.n)
        val = ""

        value_iface = get_uia_pattern(wrapper, "iface_value")
        if value_iface is not None:
            try:
                val = str(value_iface.CurrentValue or "")
            except (AttributeError, ValueError, OSError):
                val = ""

        if not val:
            val = wrapper.window_text() or ""

        return {"read_n": action.n, "value": val}

    async def launch(self, action: LaunchAction) -> dict[str, Any]:
        """Launch Windows application asynchronously without blocking on launcher stub."""
        cmd = [action.app, *action.args]
        proc = subprocess.Popen(cmd, shell=False)
        await asyncio.sleep(1.0)
        return {"app": action.app, "pid": proc.pid}

    async def done(self, action: DoneAction) -> dict[str, Any]:
        return {"completed": True, "summary": action.summary}

    async def fail(self, action: FailAction) -> dict[str, Any]:
        return {"completed": False, "reason": action.reason}


def register_desktop_executors(dispatcher: ActionDispatcher, actuator: UiaActuator) -> None:
    """Register all desktop Action DSL executors into an ActionDispatcher."""
    dispatcher.register("click", actuator.click)  # type: ignore[arg-type]
    dispatcher.register("type", actuator.type)  # type: ignore[arg-type]
    dispatcher.register("read", actuator.read)  # type: ignore[arg-type]
    dispatcher.register("launch", actuator.launch)  # type: ignore[arg-type]
    dispatcher.register("done", actuator.done)  # type: ignore[arg-type]
    dispatcher.register("fail", actuator.fail)  # type: ignore[arg-type]