"""INV-2 / DIST-03 playbook zero-literals audit script for CI and local playbooks/."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from merlin.core.distiller import audit_playbooks_dir


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify stored playbooks contain zero literal user data (INV-2, DIST-03)."
    )
    parser.add_argument(
        "--dir",
        default="playbooks",
        help="Directory containing PlaybookV1 JSON files (default: playbooks).",
    )
    parser.add_argument(
        "--fail-on-empty",
        action="store_true",
        help="Return non-zero if no playbook files exist in --dir.",
    )
    args = parser.parse_args(argv)
    root = Path(args.dir)
    pb_files = sorted(root.glob("*.json")) if root.is_dir() else []

    if args.fail_on_empty and not pb_files:
        print(f"INV-2 AUDIT FAILED: no playbooks found in {root}")
        return 1

    violations = audit_playbooks_dir(root)
    if violations:
        print(f"INV-2 AUDIT FAILED ({len(violations)} playbook(s) with violations):")
        for filename, issues in sorted(violations.items()):
            for issue in issues:
                print(f"  - {filename}: {issue}")
        return 1

    print(f"INV-2 AUDIT PASSED: {len(pb_files)} playbook(s) checked in {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
