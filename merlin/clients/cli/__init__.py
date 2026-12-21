"""MERLIN Phase-1 operator CLI surface (CLI-01, CLI-02)."""

from merlin.clients.cli.app import main, prompt_for_task, run_dry_plan, submit_plan_to_kernel
from merlin.clients.cli.params import (
    CliInputError,
    load_rows_file,
    merge_row_context,
    parse_param_pairs,
)
from merlin.clients.cli.renderer import CliProgressRenderer

__all__ = [
    "CliInputError",
    "CliProgressRenderer",
    "load_rows_file",
    "main",
    "merge_row_context",
    "parse_param_pairs",
    "prompt_for_task",
    "run_dry_plan",
    "submit_plan_to_kernel",
]