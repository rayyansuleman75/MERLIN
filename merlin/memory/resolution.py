"""L0 -> L1 -> L2 -> L3 + G3 target resolution cascade with temporal write-back (FS-14)."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from merlin.adapters.action.fsops import EsUnavailableError, es_search, leveled_scan
from merlin.core.gates import EvidencePack, GateQueue, GateRequest
from merlin.memory.store import ResolutionLayer, ResolutionMetricsStore, TargetMemoryStore

ExistsFn = Callable[[Path], bool]
IndexSearchFn = Callable[[str, Path | None], tuple[str, ...]]
DeepScanFn = Callable[[str, Sequence[Path]], tuple[dict[str, Any], ...]]


def _similarity(query_key: str, prior_name: str | None, candidate_name: str) -> float:
    q = query_key.casefold()
    c = candidate_name.casefold()
    if c == q:
        return 1.0
    score = SequenceMatcher(None, q, c).ratio()
    if q in c:
        score = max(score, 0.78)
    if prior_name:
        score = max(score, SequenceMatcher(None, prior_name.casefold(), c).ratio())
    return round(score, 4)


def _candidate_evidence(path: Path, score: float) -> dict[str, Any]:
    """Gather G3 evidence fields: counts, sizes, recency (Doc 1 §6.7)."""
    count = 0
    size_bytes = 0
    mtime_utc = ""
    try:
        st = path.stat()
        mtime_utc = datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat()
        if path.is_file():
            count = 1
            size_bytes = int(st.st_size)
        elif path.is_dir():
            with os.scandir(path) as entries:
                for entry in entries:
                    count += 1
                    try:
                        if entry.is_file(follow_symlinks=False):
                            size_bytes += int(entry.stat(follow_symlinks=False).st_size)
                    except OSError:
                        pass
    except OSError:
        pass
    return {
        "path": str(path),
        "count": count,
        "size_bytes": size_bytes,
        "modified_utc": mtime_utc,
        "score": round(score, 4),
    }


def _default_index_search(query: str, root: Path | None) -> tuple[str, ...]:
    try:
        res = es_search(query, root=root, limit=10, folders_only=True)
        if res.hits:
            return res.hits
        return es_search(query, root=root, limit=10, folders_only=False).hits
    except EsUnavailableError:
        return ()


def _default_deep_scan(query: str, roots: Sequence[Path]) -> tuple[dict[str, Any], ...]:
    candidates: list[dict[str, Any]] = []
    q = query.casefold()
    for root in roots:
        if not root.is_dir():
            continue
        scan = leveled_scan(root, max_depth=3, time_box_s=10.0)
        for raw_dir in scan.directories:
            p = Path(raw_dir)
            score = _similarity(q, None, p.name)
            if score >= 0.70 or q in p.name.casefold():
                candidates.append(_candidate_evidence(p, score))
        for raw_file in scan.files:
            p = Path(raw_file)
            score = _similarity(q, None, p.stem)
            if score >= 0.78 or q in p.name.casefold():
                candidates.append(_candidate_evidence(p, score))
    candidates.sort(key=lambda item: float(item["score"]), reverse=True)
    return tuple(candidates[:10])


@dataclass(frozen=True)
class ResolutionResult:
    query_key: str
    layer: ResolutionLayer
    resolved_path: str | None
    latency_ms: float
    candidates: tuple[dict[str, Any], ...] = ()
    gate_id: str | None = None
    aborted: bool = False


class TargetResolver:
    """Executes L0 verify -> L1 heal -> L2 index -> L3 deep scan + G3 write-back."""

    def __init__(
        self,
        memory: TargetMemoryStore,
        metrics: ResolutionMetricsStore,
        *,
        gate_queue: GateQueue | None = None,
        index_root: Path | None = None,
        scan_roots: Sequence[Path] = (),
        exists_fn: ExistsFn | None = None,
        index_search_fn: IndexSearchFn | None = None,
        deep_scan_fn: DeepScanFn | None = None,
        l1_threshold: float = 0.70,
    ) -> None:
        self._memory = memory
        self._metrics = metrics
        self._gates = gate_queue
        self._index_root = index_root
        self._scan_roots = tuple(scan_roots)
        self._exists_fn: ExistsFn = exists_fn if exists_fn is not None else (lambda p: p.exists())
        self._index_search_fn: IndexSearchFn = (
            index_search_fn if index_search_fn is not None else _default_index_search
        )
        self._deep_scan_fn: DeepScanFn = (
            deep_scan_fn if deep_scan_fn is not None else _default_deep_scan
        )
        self._l1_threshold = l1_threshold

    def _finish(
        self,
        *,
        query_key: str,
        layer: ResolutionLayer,
        resolved_path: str | None,
        t0: float,
        candidates: tuple[dict[str, Any], ...] = (),
        gate_id: str | None = None,
        aborted: bool = False,
    ) -> ResolutionResult:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self._metrics.record(
            query_key=query_key,
            resolved_layer=layer,
            resolved_path=resolved_path,
            latency_ms=latency_ms,
        )
        return ResolutionResult(
            query_key=query_key,
            layer=layer,
            resolved_path=resolved_path,
            latency_ms=latency_ms,
            candidates=candidates,
            gate_id=gate_id,
            aborted=aborted,
        )

    async def resolve(
        self,
        semantic_key: str,
        *,
        run_id: str = "resolve",
        step_index: int = 0,
    ) -> ResolutionResult:
        """Resolve semantic target reference without guessing on ambiguity."""
        t0 = time.perf_counter()

        # L0: Verify cached active memory fact (~1 ms)
        active = self._memory.get_active(semantic_key)
        stale_prior: Path | None = None
        if active is not None:
            prior_path = Path(active.resolved_path)
            if self._exists_fn(prior_path):
                self._memory.record_hit(active.id)
                return self._finish(
                    query_key=semantic_key,
                    layer="L0",
                    resolved_path=str(prior_path),
                    t0=t0,
                )
            # Temporal semantics: expire stale fact; never delete it.
            self._memory.expire_fact(active.id)
            stale_prior = prior_path

        # L1: Nearby heal around stale prior's parent directory
        if stale_prior is not None and stale_prior.parent.is_dir():
            scored: list[tuple[float, Path]] = []
            for sibling in stale_prior.parent.iterdir():
                if not self._exists_fn(sibling):
                    continue
                sim = _similarity(semantic_key, stale_prior.name, sibling.name)
                if sim >= self._l1_threshold:
                    scored.append((sim, sibling))
            scored.sort(key=lambda pair: pair[0], reverse=True)
            if scored and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.05):
                healed = str(scored[0][1])
                self._memory.write_fact(semantic_key, healed, confirmed_by="l1_heal")
                return self._finish(
                    query_key=semantic_key,
                    layer="L1",
                    resolved_path=healed,
                    t0=t0,
                )

        # L2: Everything index search (degrades cleanly to L3 when unavailable)
        index_hits = self._index_search_fn(semantic_key, self._index_root)
        valid_hits = [Path(h) for h in index_hits if self._exists_fn(Path(h))]
        if len(valid_hits) == 1:
            found = str(valid_hits[0])
            self._memory.write_fact(semantic_key, found, confirmed_by="l2_index")
            return self._finish(
                query_key=semantic_key,
                layer="L2",
                resolved_path=found,
                t0=t0,
            )

        # L3: Deep time-boxed scan + G3 human disambiguation
        if len(valid_hits) > 1:
            candidates = tuple(
                _candidate_evidence(p, _similarity(semantic_key, None, p.name))
                for p in valid_hits
            )
        else:
            candidates = self._deep_scan_fn(semantic_key, self._scan_roots)

        if not candidates:
            return self._finish(
                query_key=semantic_key,
                layer="MISS",
                resolved_path=None,
                t0=t0,
            )

        if self._gates is None:
            return self._finish(
                query_key=semantic_key,
                layer="L3",
                resolved_path=None,
                t0=t0,
                candidates=candidates,
            )

        gate_id = f"g3-{uuid.uuid4().hex[:10]}"
        req = GateRequest(
            gate_id=gate_id,
            run_id=run_id,
            step_index=step_index,
            kind="G3",
            evidence=EvidencePack(
                intended_action=f"resolve_target({semantic_key!r})",
                candidates=candidates,
                reason=f"Select target path for {semantic_key!r}",
            ),
        )
        self._gates.open_gate(req)
        decision = await self._gates.wait_for_decision(gate_id)
        if decision.outcome == "abort":
            return self._finish(
                query_key=semantic_key,
                layer="MISS",
                resolved_path=None,
                t0=t0,
                candidates=candidates,
                gate_id=gate_id,
                aborted=True,
            )

        selected: str | None = None
        if decision.edited_action is not None:
            raw_sel = decision.edited_action.get("selected_path") or decision.edited_action.get(
                "path"
            )
            if isinstance(raw_sel, str):
                selected = raw_sel
        elif decision.outcome == "approve" and len(candidates) == 1:
            selected = str(candidates[0]["path"])
        elif decision.note.strip():
            selected = decision.note.strip()

        allowed_paths = {str(c["path"]) for c in candidates}
        if selected is None or selected not in allowed_paths:
            raise ValueError(
                f"G3 decision {decision.gate_id!r} did not select a valid candidate path: "
                f"{selected!r}"
            )

        self._memory.write_fact(semantic_key, selected, confirmed_by=decision.decided_by)
        return self._finish(
            query_key=semantic_key,
            layer="L3",
            resolved_path=selected,
            t0=t0,
            candidates=candidates,
            gate_id=gate_id,
        )