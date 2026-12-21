"""Kernel revision density counter (KRN-05, NFR-7): counts commits touching merlin/core/."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path


def count_kernel_commits(repo_root: Path, *, target_subpath: str = "merlin/core") -> list[str]:
    """Return one-line git commit entries touching target_subpath."""
    proc = subprocess.run(
        ["git", "log", "--oneline", "--", target_subpath],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Count commits touching merlin/core/ (NFR-7)")
    parser.add_argument("--repo", default=".", help="Path to git repository root.")
    parser.add_argument("--path", default="merlin/core", help="Subpath to track.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args()

    commits = count_kernel_commits(Path(args.repo).resolve(), target_subpath=args.path)
    if args.json:
        print(json.dumps({"path": args.path, "count": len(commits), "commits": commits}, indent=2))
    else:
        print(f"Kernel revisions touching '{args.path}': {len(commits)}")
        for line in commits[:20]:
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())