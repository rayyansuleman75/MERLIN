"""Metrics computer producing Doc 1 §7 eval table from persisted audit rows (EVAL-04)."""

from __future__ import annotations

import statistics
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from merlin.evals.runner import EvalMode, TaskEvalRow


class EvalMetricsTable(BaseModel):
    """Aggregate benchmark metrics table (never fabricates unmeasured values)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    suite_run_id: str
    mode: EvalMode
    total_tasks: int
    executable_tasks: int
    executable_rate: float
    succeeded_tasks: int
    sr: float
    total_tas_seconds: float
    median_tas_seconds: float
    median_ttr_ms: float
    human_baseline_ratio: float | None = None
    healing_rate: float | None = None
    tier2_rate: float | None = None
    tier3_rate: float | None = None
    total_cost_usd: float
    inv1_violations: int
    inv6_all_valid: bool
    gm2_executable_ok: bool
    gm2_sr_floor_ok: bool


def compute_eval_table(
    rows: Sequence[TaskEvalRow],
    *,
    healing_rate: float | None = None,
    tier2_rate: float | None = None,
    tier3_rate: float | None = None,
    human_baseline_ratio: float | None = None,
) -> EvalMetricsTable:
    """Compute exact Doc 1 §7 metrics strictly from recorded TaskEvalRow entries."""
    if not rows:
        raise ValueError("Cannot compute eval table from empty rows")

    total = len(rows)
    executable = sum(1 for r in rows if r.verifiable_attempt)
    succeeded = sum(1 for r in rows if r.succeeded)
    exec_rate = executable / total
    sr = succeeded / total
    tas_vals = [r.tas_seconds for r in rows]
    dur_vals = [r.duration_ms for r in rows]
    inv1_total = max(r.inv1_violations for r in rows)
    inv6_ok = all(r.inv6_valid for r in rows)
    cost_total = sum(r.cost_usd for r in rows)

    return EvalMetricsTable(
        suite_run_id=rows[0].suite_run_id,
        mode=rows[0].mode,
        total_tasks=total,
        executable_tasks=executable,
        executable_rate=round(exec_rate, 4),
        succeeded_tasks=succeeded,
        sr=round(sr, 4),
        total_tas_seconds=round(sum(tas_vals), 4),
        median_tas_seconds=round(statistics.median(tas_vals), 4),
        median_ttr_ms=round(statistics.median(dur_vals), 2),
        human_baseline_ratio=human_baseline_ratio,
        healing_rate=healing_rate,
        tier2_rate=tier2_rate,
        tier3_rate=tier3_rate,
        total_cost_usd=round(cost_total, 2),
        inv1_violations=inv1_total,
        inv6_all_valid=inv6_ok,
        gm2_executable_ok=exec_rate >= 0.80,
        gm2_sr_floor_ok=sr >= 0.40,
    )


def format_eval_markdown(table: EvalMetricsTable, rows: Sequence[TaskEvalRow]) -> str:
    """Render honest Markdown eval table v0 labeling mode and unmeasured fields clearly."""
    def _opt(val: float | None, fmt: str = "{:.2%}") -> str:
        return fmt.format(val) if val is not None else "unmeasured"

    lines = [
        f"# MERLIN Eval Table ({table.suite_run_id})",
        "",
        f"- **Mode:** `{table.mode}`",
        f"- **Tasks executable (`M2.1 >=80%`):** `{table.executable_tasks}/{table.total_tasks}` "
        f"({table.executable_rate:.1%}) — `{'PASS' if table.gm2_executable_ok else 'FAIL'}`",
        f"- **First-run SR (`M2.5 >=40%` floor):** `{table.succeeded_tasks}/{table.total_tasks}` "
        f"({table.sr:.1%}) — `{'PASS' if table.gm2_sr_floor_ok else 'FAIL'}`",
        f"- **TAS (total / median):** `{table.total_tas_seconds:.4f}s` / "
        f"`{table.median_tas_seconds:.4f}s`",
        f"- **TTR median:** `{table.median_ttr_ms:.2f} ms` "
        f"(vs. human: `{_opt(table.human_baseline_ratio, '{:.2f}x')}`)",
        f"- **HR (Phase 3 rig):** `{_opt(table.healing_rate)}`",
        f"- **Esc (Tier-2 / Tier-3):** `{_opt(table.tier2_rate)}` / `{_opt(table.tier3_rate)}`",
        f"- **Cost ledger:** `${table.total_cost_usd:.2f}`",
        f"- **Invariants:** `INV-1={table.inv1_violations}` · `INV-6={table.inv6_all_valid}`",
        "",
        "| Task | Class | Status | Attempt | Success | Gates | TAS (s) | Duration (ms) | INV-6 |",
        "|---|---|---|---|---|---:|---:|---:|---|",
    ]
    for r in rows:
        lines.append(
            f"| `{r.task_id}` | `{r.target_class}` | `{r.status}` | "
            f"{r.verifiable_attempt} | {r.succeeded} | {r.gate_count} | "
            f"{r.tas_seconds:.4f} | {r.duration_ms:.2f} | {r.inv6_valid} |"
        )
    return "\n".join(lines)