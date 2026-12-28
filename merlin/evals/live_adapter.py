"""Live full-stack runtime builder and spec-to-postcondition mapping for GM-2/EVAL."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from merlin.adapters.action.fsops import QuarantineStore
from merlin.adapters.perception.escalation import PerceptionEscalator
from merlin.adapters.perception.ocr import WindowsOcrEngine
from merlin.adapters.perception.profiles import AppProfileStore
from merlin.adapters.perception.vision import EgressAuditStore, RemoteVisionEscalator
from merlin.core.audit import ArtifactStore
from merlin.core.gates import GateQueue
from merlin.core.verify import (
    FileExistsSpec,
    Postcondition,
    UrlContainsSpec,
    ValueMatchesSpec,
)
from merlin.evals.schema import TaskStepSpec
from merlin.memory import (
    ProfileMemoryStore,
    ResolutionMetricsStore,
    TargetMemoryStore,
    TargetResolver,
)
from merlin.pool import ModelRouter
from merlin.runtime import MultiBodyRuntime


@dataclass
class LiveStack:
    """Bundled Phase 2 live stack sharing one SQLite DB and artifact root."""

    runtime: MultiBodyRuntime
    artifacts: ArtifactStore
    egress: EgressAuditStore
    profiles: ProfileMemoryStore
    target_memory: TargetMemoryStore
    resolution_metrics: ResolutionMetricsStore
    resolver: TargetResolver
    escalator: PerceptionEscalator


def build_live_runtime(
    *,
    db_path: Path,
    artifacts_dir: Path = Path("artifacts/audit"),
    profiles_dir: Path = Path("profiles"),
    download_dir: Path | None = None,
    quarantine_root: Path | None = None,
    index_root: Path | None = None,
    scan_roots: tuple[Path, ...] = (),
    router: ModelRouter | None = None,
    gate_queue: GateQueue | None = None,
    headless: bool = True,
    run_id: str = "live",
) -> LiveStack:
    """Assemble the complete Phase 2 runtime with zero hardcoded target paths."""
    artifacts = ArtifactStore(artifacts_dir)
    egress = EgressAuditStore(db_path)
    profiles = ProfileMemoryStore(db_path)
    if profiles_dir.is_dir():
        yaml_profiles = AppProfileStore.load_dir(profiles_dir).list_profiles()
        profiles.sync_from_profiles(yaml_profiles)

    target_memory = TargetMemoryStore(db_path)
    res_metrics = ResolutionMetricsStore(db_path)
    resolver = TargetResolver(
        target_memory,
        res_metrics,
        gate_queue=gate_queue,
        index_root=index_root,
        scan_roots=scan_roots,
    )

    vision = RemoteVisionEscalator(router, artifacts, egress) if router is not None else None
    escalator = PerceptionEscalator(ocr=WindowsOcrEngine(), vision=vision)
    quarantine = QuarantineStore(quarantine_root=quarantine_root)

    notify_log = artifacts_dir.parent / "notifications.log"

    def _default_notify(user: str, text: str) -> bool:
        notify_log.parent.mkdir(parents=True, exist_ok=True)
        with notify_log.open("a", encoding="utf-8") as fh:
            fh.write(f"[{run_id}] {user}: {text}\n")
        return True

    runtime = MultiBodyRuntime(
        headless=headless,
        router=router,
        artifact_store=artifacts,
        download_dir=download_dir,
        quarantine=quarantine,
        profile_store=profiles,
        escalator=escalator,
        notify_fn=_default_notify,
        es_root=index_root,
        run_id=run_id,
    )
    return LiveStack(
        runtime=runtime,
        artifacts=artifacts,
        egress=egress,
        profiles=profiles,
        target_memory=target_memory,
        resolution_metrics=res_metrics,
        resolver=resolver,
        escalator=escalator,
    )


def step_expect_from_spec(step: TaskStepSpec, params: dict[str, Any]) -> Postcondition | None:
    """Derive a typed Postcondition from a TaskStepSpec when concrete args exist."""
    if step.expect_kind == "url_contains" and "url" in step.args:
        raw_url = str(step.args["url"])
        parsed = urlparse(raw_url)
        sub = f"{parsed.netloc}{parsed.path.rstrip('/')}" if parsed.netloc else raw_url
        return UrlContainsSpec(substring=sub) if sub else None

    if step.expect_kind == "file_exists":
        raw_path = step.args.get("dst") or step.args.get("file_path") or step.args.get("path")
        if isinstance(raw_path, str):
            resolved = params.get(raw_path.removeprefix("$row."), raw_path)
            if isinstance(resolved, str) and not resolved.startswith("$"):
                return FileExistsSpec(path=resolved, min_size_bytes=1)

    if step.expect_kind == "value_matches" and "text" in step.args:
        raw_text = str(step.args["text"])
        resolved_txt = str(params.get(raw_text.removeprefix("$row."), raw_text))
        if not resolved_txt.startswith("$"):
            return ValueMatchesSpec(expected=resolved_txt, exact=False)

    return None