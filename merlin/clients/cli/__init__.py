"""MERLIN operator CLI surface (CLI-01..03, CLI-05; CLI-04 deferred post-KRN-03)."""

from merlin.clients.cli.app import main, prompt_for_task, run_dry_plan, submit_plan_to_kernel
from merlin.clients.cli.gates_prompt import prompt_gate_decision_sync, run_gate_prompt_loop
from merlin.clients.cli.params import (
    CliInputError,
    load_rows_file,
    merge_row_context,
    parse_param_pairs,
)
from merlin.clients.cli.renderer import CliProgressRenderer
from merlin.clients.cli.reports import format_pool_stats, format_run_report

__all__ = [
    "CliInputError",
    "CliProgressRenderer",
    "format_pool_stats",
    "format_run_report",
    "load_rows_file",
    "main",
    "merge_row_context",
    "parse_param_pairs",
    "prompt_for_task",
    "prompt_gate_decision_sync",
    "run_dry_plan",
    "run_gate_prompt_loop",
    "submit_plan_to_kernel",
]