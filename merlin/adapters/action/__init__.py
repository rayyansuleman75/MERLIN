"""Action adapters (CDP web actuator, UIA desktop actuator, SendInput, FS)."""

from merlin.adapters.action.cdp import WebActuator, register_web_executors

__all__ = [
    "WebActuator",
    "register_web_executors",
]