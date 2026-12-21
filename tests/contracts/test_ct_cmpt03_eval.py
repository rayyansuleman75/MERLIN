"""Contract tests for CMPT-03 recall fixtures and EVAL-01..04 20-task benchmark suite."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from merlin.evals import (
    EXPECTED_SUITE_COUNTS,
    compute_eval_table,
    format_eval_markdown,
    load_and_validate_suite,
    run_eval_suite,
)


def test_cmpt03_ten_tricky_fixtures_pass_recall_and_safety_checks(tmp_path: Path) -> None:
    out_file = tmp_path / "cmpt_recall.json"
    proc = subprocess.run(
        [sys.executable, "scripts/cmpt_recall_report.py", "--out", str(out_file)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["fixture_count"] == 10
    assert report["aggregate_recall"] == 1.0
    assert report["all_checks_ok"] is True


def test_eval01_03_twenty_task_suite_validates_against_gm0_targets() -> None:
    specs = load_and_validate_suite(Path("evals/tasks"), strict_suite_counts=True)
    assert len(specs) == 20
    counts: dict[str, int] = {"web": 0, "desktop": 0, "hybrid": 0, "drift": 0}
    for spec in specs:
        counts[spec.category] += 1
    assert counts == EXPECTED_SUITE_COUNTS


async def test_eval02_04_harness_runs_20_tasks_and_computes_honest_table(tmp_path: Path) -> None:
    specs = load_and_validate_suite(Path("evals/tasks"), strict_suite_counts=True)
    db_path = tmp_path / "eval.db"

    # live_eval strictly forbids auto_approve_harness_gates (INV-1)
    with pytest.raises(ValueError, match="INV-1"):
        await run_eval_suite(
            specs,
            db_path=db_path,
            suite_run_id="bad-live",
            mode="live_eval",
            auto_approve_harness_gates=True,
        )

    rows = await run_eval_suite(
        specs,
        db_path=db_path,
        suite_run_id="smoke-1",
        mode="harness_smoke",
        auto_approve_harness_gates=True,
    )
    assert len(rows) == 20
    table = compute_eval_table(rows)
    assert table.mode == "harness_smoke"
    assert table.executable_rate == 1.0
    assert table.sr == 1.0
    assert table.gm2_executable_ok is True
    assert table.gm2_sr_floor_ok is True
    assert table.inv1_violations == 0
    assert table.inv6_all_valid is True
    assert table.total_cost_usd == 0.0
    assert table.healing_rate is None
    assert table.human_baseline_ratio is None

    md = format_eval_markdown(table, rows)
    assert "`harness_smoke`" in md
    assert "`unmeasured`" in md


def test_eval_report_script_emits_markdown_table(tmp_path: Path) -> None:
    out_md = tmp_path / "eval_v0.md"
    db_file = tmp_path / "eval_cli.db"
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/eval_report.py",
            "--db",
            str(db_file),
            "--out",
            str(out_md),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    text = out_md.read_text(encoding="utf-8")
    assert "MERLIN Eval Table" in text
    assert "`INV-1=0`" in text