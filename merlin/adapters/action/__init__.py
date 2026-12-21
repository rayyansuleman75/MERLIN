"""Action adapters (CDP web actuator, UIA desktop actuator, SendInput, FS)."""

from merlin.adapters.action.cdp import WebActuator, register_web_executors
from merlin.adapters.action.uia_act import UiaActuator, register_desktop_executors

__all__ = [
    "UiaActuator",
    "WebActuator",
    "register_desktop_executors",
    "register_web_executors",
]