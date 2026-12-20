"""INV-5 Golden Invariant: merlin/core/ must remain target-blind."""

from __future__ import annotations

import re
from pathlib import Path

CORE_DIR = Path(__file__).resolve().parents[2] / "merlin" / "core"

_FORBIDDEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"https?://", re.IGNORECASE),
    re.compile(
        r"\b(the-internet|herokuapp|github\.com|todomvc|wikipedia|"
        r"toffeeshare|googleadservices)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(notepad|calculator|mspaint|winword|code\.exe|explorer\.exe)\b",
        re.IGNORECASE,
    ),
)


def test_inv5_core_contains_no_target_names_or_urls() -> None:
    py_files = sorted(CORE_DIR.rglob("*.py"))
    assert py_files, "Expected Python modules under merlin/core/"

    violations: list[str] = []
    for file_path in py_files:
        text = file_path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), start=1):
            for pattern in _FORBIDDEN_PATTERNS:
                if pattern.search(line):
                    rel = file_path.relative_to(CORE_DIR.parents[1])
                    violations.append(f"{rel}:{line_no}: matched {pattern.pattern!r}")

    assert not violations, "INV-5 kernel blindness violations:\n" + "\n".join(violations)