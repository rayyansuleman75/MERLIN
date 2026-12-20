"""CT-DOM and CT-CDP contract test suites encoding Doc 1 FS-5, FS-8, and Doc 5 §4.2."""

from __future__ import annotations

from pathlib import Path

from merlin.adapters.action.cdp import WebActuator, register_web_executors
from merlin.adapters.perception.dom import (
    PlaywrightManager,
    extract_dom_elements,
)
from merlin.core.dsl import ActionDispatcher, parse_action

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "web"


async def test_ct_dom_pierces_shadow_dom_and_same_origin_iframe() -> None:
    """CT-DOM #2: Shadow DOM piercing + same-origin iframe traversal finds elements."""
    fixture_url = (FIXTURES_DIR / "shadow_iframe.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(fixture_url)
        elements = await extract_dom_elements(page)

        labels = [e.label for e in elements]
        # Host button
        assert "Host Button" in labels
        # Shadow root controls pierced
        assert "Shadow Button" in labels
        assert "Shadow input" in labels
        # Iframe controls pierced
        assert "Iframe Button" in labels
        assert "Iframe text" in labels
    finally:
        await mgr.close()


async def test_ct_dom_excludes_decorative_nodes() -> None:
    """CT-DOM #1: Interactive elements captured; decorative paragraph nodes excluded."""
    fixture_url = (FIXTURES_DIR / "simple_form.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(fixture_url)
        elements = await extract_dom_elements(page)

        # All captured elements must have an interactive role
        assert all(e.interactive for e in elements)
        labels = [e.label for e in elements]
        assert not any("decorative descriptive text" in lbl.lower() for lbl in labels)
    finally:
        await mgr.close()


async def test_ct_cdp_screenshot_capture_and_wait_until() -> None:
    """CT-CDP #3 & #4: wait_until conditions and screenshot capture stored in artifacts."""
    fixture_url = (FIXTURES_DIR / "simple_form.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        actuator = WebActuator(mgr)
        dispatcher = ActionDispatcher()
        register_web_executors(dispatcher, actuator)

        await dispatcher.execute(parse_action(f'navigate("{fixture_url}")'))

        # Wait until selector
        r_wait = await dispatcher.execute(parse_action('wait_until("#btn-submit", 5.0)'))
        assert r_wait.success is True

        # Screenshot capture
        r_shot = await dispatcher.execute(parse_action('screenshot("audit checkpoint")'))
        assert r_shot.success is True
        shot_path = r_shot.artifacts.get("screenshot")
        assert shot_path is not None
        assert Path(shot_path).is_file()
        assert Path(shot_path).stat().st_size > 0

        # Clean up test screenshot file
        Path(shot_path).unlink(missing_ok=True)
    finally:
        await mgr.close()