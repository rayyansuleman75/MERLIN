"""MERLIN benchmark evaluation harness, schemas, and metrics (EVAL-01..04)."""

from merlin.evals.metrics import EvalMetricsTable, compute_eval_table, format_eval_markdown
from merlin.evals.runner import (
    EvalMode,
    EvalResultStore,
    TaskEvalRow,
    run_eval_suite,
)
from merlin.evals.schema import (
    EXPECTED_SUITE_COUNTS,
    TaskCategory,
    TaskSpec,
    TaskStepSpec,
    load_and_validate_suite,
)

__all__ = [
    "EXPECTED_SUITE_COUNTS",
    "EvalMetricsTable",
    "EvalMode",
    "EvalResultStore",
    "TaskCategory",
    "TaskEvalRow",
    "TaskSpec",
    "TaskStepSpec",
    "compute_eval_table",
    "format_eval_markdown",
    "load_and_validate_suite",
    "run_eval_suite",
]