"""Benchmark task specification schema and suite validator (EVAL-01, Doc 1 §7)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from merlin.core.dsl.models import GateKind

TaskCategory = Literal["web", "desktop", "hybrid", "drift"]
TargetClass = Literal["W1", "W2", "D1", "hybrid"]
EXPECTED_SUITE_COUNTS: dict[TaskCategory, int] = {
    "web": 8,
    "desktop": 6,
    "hybrid": 4,
    "drift": 2,
}


class TaskStepSpec(BaseModel):
    """Single step definition inside a benchmark task specification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_index: int = Field(ge=0)
    description: str = Field(min_length=1)
    tool: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    irreversible: bool = False
    gate_kind: GateKind | None = None
    expect_kind: str | None = None


class TaskSpec(BaseModel):
    """Formal specification for one MERLIN benchmark task (Doc 3 EVAL-01)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, pattern=r"^[A-Z0-9][A-Z0-9_-]*$")
    category: TaskCategory
    target_class: TargetClass
    target_ref: str = Field(min_length=1)
    goal: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    expected_gates: tuple[GateKind, ...] = ()
    drift_mutation: dict[str, Any] | None = None
    success_definition: str = Field(min_length=1)
    steps: tuple[TaskStepSpec, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_drift_and_indices(self) -> TaskSpec:
        if self.category == "drift" and not self.drift_mutation:
            raise ValueError(f"Drift task {self.id!r} requires non-empty drift_mutation")
        indices = [s.step_index for s in self.steps]
        if indices != list(range(len(self.steps))):
            raise ValueError(f"Task {self.id!r} step_index values must be contiguous from 0")
        return self


def load_and_validate_suite(
    tasks_dir: Path = Path("evals/tasks"),
    *,
    strict_suite_counts: bool = True,
) -> tuple[TaskSpec, ...]:
    """Load and validate all *.json task specs inside tasks_dir."""
    if not tasks_dir.is_dir():
        raise FileNotFoundError(f"Tasks directory not found: {tasks_dir}")
    paths = sorted(tasks_dir.glob("*.json"))
    if not paths:
        raise ValueError(f"No task specs found in {tasks_dir}")

    specs: list[TaskSpec] = []
    seen_ids: set[str] = set()
    counts: dict[TaskCategory, int] = {"web": 0, "desktop": 0, "hybrid": 0, "drift": 0}

    for path in paths:
        spec = TaskSpec.model_validate_json(path.read_text(encoding="utf-8"))
        if spec.id in seen_ids:
            raise ValueError(f"Duplicate task id: {spec.id!r}")
        seen_ids.add(spec.id)
        counts[spec.category] += 1
        specs.append(spec)

    if strict_suite_counts and counts != EXPECTED_SUITE_COUNTS:
        raise ValueError(
            f"Suite composition mismatch: got {counts}, expected {EXPECTED_SUITE_COUNTS}"
        )
    return tuple(specs)