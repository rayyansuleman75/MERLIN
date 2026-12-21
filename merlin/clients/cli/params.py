"""CLI parameter and batch row-file loading helpers (CLI-01)."""

from __future__ import annotations

import csv
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any


class CliInputError(Exception):
    """Raised when CLI task text, --param flags, or row files are invalid."""


def parse_param_pairs(raw_pairs: Sequence[str]) -> dict[str, str]:
    """Parse repeatable key=value CLI parameters, keeping values as exact strings."""
    params: dict[str, str] = {}
    for pair in raw_pairs:
        if "=" not in pair:
            raise CliInputError(f"Invalid --param {pair!r}: expected key=value format")
        key, value = pair.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            raise CliInputError(f"Invalid --param {pair!r}: parameter key cannot be empty")
        params[clean_key] = value
    return params


def load_rows_file(path: Path) -> list[dict[str, Any]]:
    """Load batch parameter rows from a .json (list of objects) or .csv file."""
    if not path.is_file():
        raise CliInputError(f"Rows file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise CliInputError(f"Invalid JSON in rows file {path}: {exc}") from exc
        if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
            raise CliInputError(f"JSON rows file {path} must contain a list of objects")
        if not raw:
            raise CliInputError(f"Rows file {path} is empty")
        return [dict(r) for r in raw]

    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise CliInputError(f"CSV rows file {path} is missing header row")
            rows: list[dict[str, Any]] = []
            for row in reader:
                normalized = {str(k): str(v or "") for k, v in row.items() if k is not None}
                rows.append(normalized)
        if not rows:
            raise CliInputError(f"CSV rows file {path} contains zero data rows")
        return rows

    raise CliInputError(
        f"Unsupported rows file format {suffix!r} (expected .json or .csv)"
    )


def merge_row_context(
    params: dict[str, str],
    row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Combine CLI params and optional row dictionary for DSL-04 interpolation."""
    context: dict[str, Any] = dict(params)
    if row is not None:
        context["row"] = dict(row)
    return context