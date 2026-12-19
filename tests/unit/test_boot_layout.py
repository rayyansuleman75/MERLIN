"""BOOT-01/BOOT-12 repository structure and import sanity tests."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_merlin_package_importable() -> None:
    import merlin
    import merlin.adapters
    import merlin.core
    import merlin.memory
    import merlin.pool

    assert merlin.__file__ is not None
    assert merlin.core.__file__ is not None
    assert merlin.adapters.__file__ is not None
    assert merlin.memory.__file__ is not None
    assert merlin.pool.__file__ is not None


def test_gitignore_protects_secrets_and_playbooks() -> None:
    content = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    lines = {line.strip() for line in content.splitlines()}
    assert ".env" in lines
    assert "playbooks/" in lines
    assert ".merlin_trash/" in lines