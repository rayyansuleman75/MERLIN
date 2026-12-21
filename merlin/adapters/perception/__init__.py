"""Perception adapters (DOM web walker, UIA desktop walker, OCR, Vision)."""

from merlin.adapters.perception.dom import (
    PlaywrightManager,
    extract_dom_elements,
    observe_web_page,
)
from merlin.adapters.perception.uia import UiaDesktopManager

__all__ = [
    "PlaywrightManager",
    "UiaDesktopManager",
    "extract_dom_elements",
    "observe_web_page",
]