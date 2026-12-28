"""Playbook v1 schema and local versioned store (Doc 1 §6.6.1, DIST-04, RPLY-01)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from merlin.core.dsl.models import DSL_VERSION, Action, GateKind
from merlin.core.verify import Postcondition


class PlaybookError(Exception):
    """Base error for playbook schema or storage failures."""


class ElementFingerprint(BaseModel):
    """Multi-signal UI identity stored at distillation for future healing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: str = Field(min_length=1)
    label: str = ""
    automation_id: str | None = None
    bounds: tuple[int, int, int, int] | None = None
    selector_hint: str | None = None


class PlaybookContext(BaseModel):
    """Execution environment metadata recorded alongside a playbook."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: str = "local"
    app_profile: str = "default"
    locale: str = "en-PK"
    screen: str = ""


class PlaybookStats(BaseModel):
    """Execution counters maintained across deterministic replays (FR-PB-08)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    runs: int = Field(default=0, ge=0)
    heals: int = Field(default=0, ge=0)
    fails: int = Field(default=0, ge=0)


class PlaybookProvenance(BaseModel):
    """Traceability metadata linking a playbook back to its source run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(min_length=1)
    confirmed_by: str = "user"
    created: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    stats: PlaybookStats = Field(default_factory=PlaybookStats)


class PlaybookStep(BaseModel):
    """Single deterministic replay step with optional fingerprint, gate, and verification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int = Field(ge=1)
    tool: str = Field(min_length=1)
    action: Action
    fingerprint: ElementFingerprint | None = None
    verify: Postcondition | None = None
    heal: bool = True
    irreversible: bool = False
    gate_kind: GateKind | None = None


class PlaybookGate(BaseModel):
    """Preserved gate checkpoint attached to a playbook step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    after_step: int = Field(ge=1)
    kind: GateKind
    manifest: str = ""


class PlaybookV1(BaseModel):
    """Version-stamped Playbook Schema v1 (Doc 1 §6.6.1)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = Field(default=1, alias="schema")
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    name: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
    dsl_version: Literal[1] = DSL_VERSION
    params: tuple[str, ...] = ()
    context: PlaybookContext = Field(default_factory=PlaybookContext)
    steps: tuple[PlaybookStep, ...] = Field(min_length=1)
    gates: tuple[PlaybookGate, ...] = ()
    provenance: PlaybookProvenance


class PlaybookStore:
    """Manages local git-ignored Playbook v1 JSON artifacts."""

    def __init__(self, root_dir: Path = Path("playbooks")) -> None:
        self._root = root_dir
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root_dir(self) -> Path:
        return self._root

    def path_for(self, name: str) -> Path:
        safe = "".join(ch for ch in name if ch.isalnum() or ch in ("_", "-"))
        if not safe:
            raise PlaybookError(f"Invalid playbook name: {name!r}")
        return self._root / f"{safe}.json"

    def list_playbooks(self) -> tuple[Path, ...]:
        """List stored PlaybookV1 JSON files sorted deterministically (DIST-04)."""
        if not self._root.is_dir():
            return ()
        return tuple(sorted(p for p in self._root.glob("*.json") if p.is_file()))

    def save(self, playbook: PlaybookV1) -> Path:
        target = self.path_for(playbook.name)
        target.write_text(playbook.model_dump_json(by_alias=True, indent=2), encoding="utf-8")
        return target

    def load(self, name_or_path: str | Path) -> PlaybookV1:
        candidate = Path(name_or_path)
        target = candidate if candidate.is_file() else self.path_for(str(name_or_path))
        if not target.is_file():
            raise PlaybookError(f"Playbook not found: {name_or_path!r}")
        try:
            return PlaybookV1.model_validate_json(target.read_text(encoding="utf-8"))
        except ValidationError as exc:
            raise PlaybookError(f"Invalid PlaybookV1 schema in {target}: {exc}") from exc

    def update_stats(
        self,
        name_or_path: str | Path,
        *,
        ran: bool = True,
        heals: int = 0,
        failed: bool = False,
    ) -> PlaybookV1:
        if heals < 0:
            raise ValueError("heals must be >= 0")
        candidate = Path(name_or_path)
        target = candidate if candidate.is_file() else self.path_for(str(name_or_path))
        pb = self.load(target)
        old = pb.provenance.stats
        new_stats = PlaybookStats(
            runs=old.runs + (1 if ran else 0),
            heals=old.heals + heals,
            fails=old.fails + (1 if failed else 0),
        )
        new_prov = pb.provenance.model_copy(update={"stats": new_stats})
        updated = pb.model_copy(update={"provenance": new_prov})
        target.write_text(updated.model_dump_json(by_alias=True, indent=2), encoding="utf-8")
        return updated