"""Action execution dispatch interface and standardized ResultEnvelope routing (DSL-03)."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from merlin.core.dsl.models import Action, ResultEnvelope

ActionHandler = Callable[[Action], Awaitable[Any]]


class DispatchError(Exception):
    """Raised when an action has no registered executor handler."""


class ActionDispatcher:
    """Routes validated Action DSL objects to registered adapter handlers."""

    def __init__(self) -> None:
        self._handlers: dict[str, ActionHandler] = {}

    def register(self, verb: str, handler: ActionHandler) -> None:
        """Register an async handler for an action verb."""
        self._handlers[verb] = handler

    def has_handler(self, verb: str) -> bool:
        return verb in self._handlers

    async def execute(self, action: Action, *, action_id: str = "act-1") -> ResultEnvelope:
        """Execute action, measure latency, and package standard ResultEnvelope."""
        handler = self._handlers.get(action.verb)
        if handler is None:
            return ResultEnvelope(
                action_id=action_id,
                verb=action.verb,
                success=False,
                error=f"No executor registered for verb: {action.verb!r}",
                latency_ms=0.0,
            )

        t0 = time.perf_counter()
        try:
            output = await handler(action)
            latency_ms = (time.perf_counter() - t0) * 1000.0
            artifacts: dict[str, str] = {}
            if isinstance(output, dict) and "artifacts" in output:
                arts = output.get("artifacts")
                if isinstance(arts, dict):
                    artifacts = {str(k): str(v) for k, v in arts.items()}
            return ResultEnvelope(
                action_id=action_id,
                verb=action.verb,
                success=True,
                output=output,
                latency_ms=round(latency_ms, 2),
                artifacts=artifacts,
            )
        except Exception as exc:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return ResultEnvelope(
                action_id=action_id,
                verb=action.verb,
                success=False,
                error=f"{type(exc).__name__}: {exc}",
                latency_ms=round(latency_ms, 2),
            )