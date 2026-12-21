"""Playwright CDP action executors and ActionDispatcher binding (CDP-01, CDP-04)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from playwright.async_api import Page

from merlin.adapters.perception.dom import PlaywrightManager, extract_dom_elements
from merlin.core.dsl import (
    ActionDispatcher,
    ClickAction,
    DoneAction,
    FailAction,
    NavigateAction,
    ReadAction,
    ScreenshotAction,
    SelectAction,
    TypeAction,
    WaitUntilAction,
)


class WebActuator:
    """Executes Action DSL v1 verbs on Chromium via Playwright (CDP-01)."""

    def __init__(self, manager: PlaywrightManager) -> None:
        self.manager = manager

    async def _get_page(self) -> Page:
        return await self.manager.page()

    async def _ensure_stamped(self, page: Page) -> None:
        """Ensure interactive elements have data-merlin-id stamps before acting.

        Checks main DOM, open Shadow DOM, and same-origin iframes so pages whose
        controls live inside frames/shadow roots are not re-walked and re-numbered.
        """
        has_stamps = await page.evaluate(
            """
            () => {
              function hasStamp(root) {
                if (!root) return false;
                if (root.querySelector && root.querySelector('[data-merlin-id]')) return true;
                const nodes = root.querySelectorAll ? root.querySelectorAll('*') : [];
                for (const el of nodes) {
                  if (el.shadowRoot && hasStamp(el.shadowRoot)) return true;
                  if (el.tagName === 'IFRAME') {
                    try {
                      const win = el.contentWindow;
                      const doc = el.contentDocument || (win && win.document);
                      if (doc && hasStamp(doc)) return true;
                    } catch (e) {
                      // Cross-origin iframe blocked by browser security boundary
                    }
                  }
                }
                return false;
              }
              return hasStamp(document);
            }
            """
        )
        if not has_stamps:
            await extract_dom_elements(page)

    async def navigate(self, action: NavigateAction) -> dict[str, Any]:
        page = await self._get_page()
        resp = await page.goto(action.url, wait_until="domcontentloaded")
        status = resp.status if resp else 200
        title = await page.title()
        return {"url": page.url, "title": title, "status": status}

    async def click(self, action: ClickAction) -> dict[str, Any]:
        page = await self._get_page()
        await self._ensure_stamped(page)
        locator = page.locator(f'[data-merlin-id="{action.n}"]')
        await locator.click()
        return {"clicked_n": action.n}

    async def type(self, action: TypeAction) -> dict[str, Any]:
        page = await self._get_page()
        await self._ensure_stamped(page)
        locator = page.locator(f'[data-merlin-id="{action.n}"]')
        if action.clear:
            await locator.fill("")
        await locator.fill(action.text)
        if action.press_enter:
            await locator.press("Enter")
        return {"typed_n": action.n, "length": len(action.text)}

    async def select(self, action: SelectAction) -> dict[str, Any]:
        page = await self._get_page()
        await self._ensure_stamped(page)
        locator = page.locator(f'[data-merlin-id="{action.n}"]')
        # Try label match first, fall back to value
        try:
            selected = await locator.select_option(label=action.option)
        except Exception:
            selected = await locator.select_option(value=action.option)
        return {"selected_n": action.n, "option": action.option, "values": selected}

    async def read(self, action: ReadAction) -> dict[str, Any]:
        page = await self._get_page()
        await self._ensure_stamped(page)
        locator = page.locator(f'[data-merlin-id="{action.n}"]')
        tag = await locator.evaluate("el => el.tagName.toUpperCase()")
        if tag in ("INPUT", "TEXTAREA", "SELECT"):
            val = await locator.input_value()
        else:
            val = await locator.inner_text()
        return {"read_n": action.n, "value": val}

    async def wait_until(self, action: WaitUntilAction) -> dict[str, Any]:
        page = await self._get_page()
        timeout_ms = action.timeout_s * 1000.0
        # If condition is a selector, wait for selector; otherwise wait for load state
        if action.condition in ("domcontentloaded", "load", "networkidle"):
            await page.wait_for_load_state(action.condition, timeout=timeout_ms)  # type: ignore[arg-type]
        else:
            await page.wait_for_selector(action.condition, timeout=timeout_ms)
        return {"condition": action.condition, "satisfied": True}

    async def screenshot(self, action: ScreenshotAction) -> dict[str, Any]:
        dest_dir = Path("screenshots")
        dest_dir.mkdir(parents=True, exist_ok=True)
        filename = f"capture_{abs(hash(action.note or 'web'))}.png"
        path = dest_dir / filename
        await self.manager.capture_screenshot(path)
        return {"artifacts": {"screenshot": str(path)}, "note": action.note}

    async def done(self, action: DoneAction) -> dict[str, Any]:
        return {"completed": True, "summary": action.summary}

    async def fail(self, action: FailAction) -> dict[str, Any]:
        return {"completed": False, "reason": action.reason}


def register_web_executors(dispatcher: ActionDispatcher, actuator: WebActuator) -> None:
    """Register all web-capable Action DSL executors into an ActionDispatcher."""
    dispatcher.register("navigate", actuator.navigate)  # type: ignore[arg-type]
    dispatcher.register("click", actuator.click)  # type: ignore[arg-type]
    dispatcher.register("type", actuator.type)  # type: ignore[arg-type]
    dispatcher.register("select", actuator.select)  # type: ignore[arg-type]
    dispatcher.register("read", actuator.read)  # type: ignore[arg-type]
    dispatcher.register("wait_until", actuator.wait_until)  # type: ignore[arg-type]
    dispatcher.register("screenshot", actuator.screenshot)  # type: ignore[arg-type]
    dispatcher.register("done", actuator.done)  # type: ignore[arg-type]
    dispatcher.register("fail", actuator.fail)  # type: ignore[arg-type]