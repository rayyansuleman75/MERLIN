"""BOOT-03 smoke test: verifies core imports, headless Chromium, UIA, and es.exe."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


def check_imports() -> tuple[bool, str]:
    import pydantic
    import pywinauto
    import yaml
    from playwright.sync_api import sync_playwright

    _ = (pydantic, pywinauto, yaml, sync_playwright)
    return True, f"Python {sys.version.split()[0]} + core imports OK"


def check_chromium() -> tuple[bool, str]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content("<html><body><button>ok</button></body></html>")
            text = page.locator("button").inner_text()
            if text != "ok":
                return False, f"Unexpected DOM text: {text!r}"
        finally:
            browser.close()
    return True, "Headless Chromium launch + DOM read OK"


def check_uia() -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, f"Unsupported platform: {sys.platform} (Windows required)"
    from pywinauto import Desktop

    _ = Desktop(backend="uia")
    return True, "Windows UIA backend initialization OK"


def check_es(skip_ipc: bool) -> tuple[bool, str]:
    override = os.environ.get("ES_EXE_PATH", "").strip()
    es_path = override if override and Path(override).is_file() else shutil.which("es")
    if not es_path:
        if skip_ipc:
            return True, "SKIP (CI mode: es.exe not installed on runner)"
        return False, "es.exe not found on PATH (and ES_EXE_PATH not set)"

    ver = subprocess.run([es_path, "-version"], capture_output=True, text=True, check=False)
    if ver.returncode != 0:
        return False, f"es.exe -version failed ({ver.returncode}): {ver.stderr.strip()}"
    version_str = ver.stdout.strip()

    if skip_ipc:
        return True, f"es.exe located ({version_str}); IPC SKIP (CI mode)"

    query = subprocess.run(
        [es_path, "-n", "1", "pyproject.toml"],
        capture_output=True,
        text=True,
        check=False,
    )
    if query.returncode != 0:
        return (
            False,
            f"es.exe IPC query failed ({query.returncode}) — ensure Everything 1.4 "
            f"(not Lite) is running: {query.stderr.strip() or query.stdout.strip()}",
        )
    if not query.stdout.strip():
        return False, "es.exe returned 0 hits for pyproject.toml — verify D: is indexed"
    first_hit = query.stdout.strip().splitlines()[0]
    return True, f"es.exe OK ({version_str}) | sample hit: {first_hit}"


def main() -> int:
    parser = argparse.ArgumentParser(description="MERLIN BOOT-03 smoke test")
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Skip live Everything IPC service check on headless CI runners.",
    )
    args = parser.parse_args()

    checks = [
        ("imports", check_imports),
        ("chromium", check_chromium),
        ("uia", check_uia),
        ("es_exe", lambda: check_es(skip_ipc=args.ci)),
    ]

    failed = False
    for name, fn in checks:
        try:
            ok, msg = fn()
        except Exception as exc:
            ok, msg = False, f"{type(exc).__name__}: {exc}"
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {name}: {msg}")
        if not ok:
            failed = True

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())