"""CLI script executing the 20-task harness smoke or reading persisted eval rows (EVAL-04)."""

from __future__ import annotations

import argparse
import asyncio
import io
import sys
from pathlib import Path

from merlin.evals import (
    compute_eval_table,
    format_eval_markdown,
    load_and_validate_suite,
    run_eval_suite,
)


def main(argv: list[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="MERLIN benchmark eval table generator.")
    parser.add_argument("--tasks-dir", type=Path, default=Path("evals/tasks"))
    parser.add_argument("--db", type=Path, default=Path("artifacts/eval_harness.db"))
    parser.add_argument("--suite-run-id", default="eval-v0-smoke")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    specs = load_and_validate_suite(args.tasks_dir, strict_suite_counts=True)
    rows = asyncio.run(
        run_eval_suite(
            specs,
            db_path=args.db,
            suite_run_id=args.suite_run_id,
            mode="harness_smoke",
            auto_approve_harness_gates=True,
        )
    )
    table = compute_eval_table(rows)
    md = format_eval_markdown(table, rows)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(md + "\n", encoding="utf-8")
    sys.stdout.write(md + "\n")
    ok = (
        table.gm2_executable_ok
        and table.gm2_sr_floor_ok
        and table.inv1_violations == 0
        and table.inv6_all_valid
        and table.total_cost_usd == 0.0
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))