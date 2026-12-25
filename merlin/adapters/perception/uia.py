"""Windows UI Automation tree walker and pattern inventory extractor (UIA-01, UIA-02)."""

from __future__ import annotations

import contextlib
import logging
import re
from typing import Any

from pywinauto import Desktop
from pywinauto.controls.uiawrapper import UIAWrapper
from pywinauto.uia_defines import NoPatternInterfaceError

from merlin.core.compact import CompactPageState, ElementRecord

logger = logging.getLogger(__name__)

# Maps UIA ControlType strings to normalized MERLIN roles
_UIA_ROLE_MAP: dict[str, str] = {
    "Button": "button",
    "Edit": "input",
    "Document": "document",
    "MenuItem": "menuitem",
    "CheckBox": "checkbox",
    "RadioButton": "radio",
    "ComboBox": "combobox",
    "ListItem": "listitem",
    "TabItem": "tab",
    "Hyperlink": "link",
    "TreeItem": "treeitem",
    "Group": "group",
    "Text": "text",
    "Pane": "group",
    "ToolBar": "group",
    "MenuBar": "group",
    "Tab": "group",
    "List": "group",
    "Window": "group",
    "Custom": "group",
}

_KNOWN_PATTERNS: tuple[str, ...] = (
    "InvokePattern",
    "ValuePattern",
    "TogglePattern",
    "ExpandCollapsePattern",
    "SelectionItemPattern",
    "ScrollPattern",
    "TextPattern",
)


def get_uia_pattern(wrapper: UIAWrapper, attr_name: str) -> Any | None:
    """Safely fetch a pywinauto UIA COM pattern interface without hasattr traps."""
    try:
        return getattr(wrapper, attr_name)
    except (AttributeError, NoPatternInterfaceError, ValueError, OSError):
        return None


def _detect_patterns(wrapper: UIAWrapper) -> tuple[str, ...]:
    """Inspect COM pattern support on a UIA control without side effects."""
    detected: list[str] = []
    for pattern_name in _KNOWN_PATTERNS:
        attr_name = f"iface_{pattern_name.removesuffix('Pattern').lower()}"
        if pattern_name == "ExpandCollapsePattern":
            attr_name = "iface_expand_collapse"
        elif pattern_name == "SelectionItemPattern":
            attr_name = "iface_selection_item"

        if get_uia_pattern(wrapper, attr_name) is not None:
            detected.append(pattern_name)
    return tuple(detected)


def _extract_element_value(wrapper: UIAWrapper, patterns: tuple[str, ...]) -> str | None:
    """Read value from ValuePattern if supported, else return None."""
    if "ValuePattern" in patterns:
        iface = get_uia_pattern(wrapper, "iface_value")
        if iface is not None:
            with contextlib.suppress(ValueError, OSError, AttributeError):
                val = iface.CurrentValue
                return str(val) if val is not None else ""
    return None


class UiaDesktopManager:
    """Manages Windows UI Automation window enumeration and tree walking (UIA-01, UIA-02)."""

    def __init__(self) -> None:
        self._desktop = Desktop(backend="uia")
        self._active_window: UIAWrapper | None = None
        self._element_cache: dict[int, UIAWrapper] = {}

    def list_windows(self) -> list[dict[str, Any]]:
        """List visible top-level application windows with titles."""
        windows = self._desktop.windows(visible_only=True)
        results: list[dict[str, Any]] = []
        for win in windows:
            title = win.window_text().strip()
            if title and title not in ("Program Manager", ""):
                results.append({
                    "title": title,
                    "handle": win.handle,
                    "class_name": win.class_name(),
                })
        return results

    def find_window(self, title_re: str) -> UIAWrapper:
        """Locate a top-level window by title regex."""
        regex = re.compile(title_re, re.IGNORECASE)
        windows = self._desktop.windows(visible_only=True)
        for win in windows:
            title = win.window_text().strip()
            if regex.search(title):
                self._active_window = win
                return win
        raise RuntimeError(f"Window matching {title_re!r} not found among visible windows")

    def observe_window(
        self,
        window: UIAWrapper | None = None,
    ) -> CompactPageState:
        """Walk window descendants, inventory patterns, and return CompactPageState."""
        target = window or self._active_window
        if target is None:
            raise RuntimeError("No active window to observe — call find_window first")

        self._element_cache.clear()
        title = target.window_text().strip()
        interactive_pairs: list[tuple[UIAWrapper, ElementRecord]] = []
        passive_pairs: list[tuple[UIAWrapper, ElementRecord]] = []

        try:
            descendants = target.descendants()
        except Exception as exc:
            raise RuntimeError(f"Failed to query UIA descendants: {exc}") from exc

        for child in descendants:
            try:
                rect = child.rectangle()
                if rect.width() <= 0 or rect.height() <= 0:
                    continue

                ctrl_type = child.element_info.control_type or "Unknown"
                role = _UIA_ROLE_MAP.get(ctrl_type)
                if not role:
                    continue

                name = child.window_text().strip()
                patterns = _detect_patterns(child)
                val = _extract_element_value(child, patterns)

                is_pwd = False
                elem_raw = child.element_info.element
                if hasattr(elem_raw, "CurrentIsPassword"):
                    with contextlib.suppress(Exception):
                        is_pwd = bool(elem_raw.CurrentIsPassword)

                bounds = (rect.left, rect.top, rect.right, rect.bottom)
                auto_id = child.automation_id() or None

                is_interactive = bool(
                    patterns
                    or role in ("button", "input", "document", "menuitem", "checkbox")
                )

                record = ElementRecord(
                    role=role,
                    label=name,
                    value=val,
                    options=(),
                    required=False,
                    enabled=child.is_enabled(),
                    is_password=is_pwd,
                    interactive=is_interactive,
                    patterns=patterns,
                    bounds=bounds,
                    automation_id=auto_id,
                    selector_hint=None,
                )
                if is_interactive:
                    interactive_pairs.append((child, record))
                else:
                    passive_pairs.append((child, record))
            except (
                AttributeError,
                NoPatternInterfaceError,
                ValueError,
                OSError,
                RuntimeError,
            ) as exc:
                logger.debug("Skipping UIA element: %s: %s", type(exc).__name__, exc)
                continue

        # Assign 1-based IDs in interactive-first order matching compact.render_compact_state().
        records: list[ElementRecord] = []
        for elem_id, (child, rec) in enumerate([*interactive_pairs, *passive_pairs], start=1):
            self._element_cache[elem_id] = child
            records.append(rec.model_copy(update={"selector_hint": f"uia:id={elem_id}"}))

        return CompactPageState(
            title=title,
            url=None,
            mode="uia",
            elements=tuple(records),
            window_metadata=(),
        )

    def get_element(self, element_id: int) -> UIAWrapper:
        """Retrieve the live UIA wrapper for a given 1-based element ID."""
        if element_id not in self._element_cache:
            raise KeyError(f"Element ID {element_id} not found in active UIA cache")
        return self._element_cache[element_id]