"""Perception adapters (DOM web walker, UIA desktop walker, OCR, Vision)."""

from merlin.adapters.perception.dom import (
    PlaywrightManager,
    extract_dom_elements,
    observe_web_page,
)

__all__ = [
    "PlaywrightManager",
    "extract_dom_elements",
    "observe_web_page",
]