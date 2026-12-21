"""Safe filesystem operations: cross-volume move, collisions, quarantine, scan, es.exe (FS-16)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from merlin.core.dsl import ActionDispatcher, FsAction

CollisionPolicy = Literal["ask", "auto_rename"]
DEFAULT_QUARANTINE_DIRNAME = ".merlin_trash"
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024
DEFAULT_HASH_THRESHOLD_BYTES = 256 * 1024 * 1024
_FILE_ATTRIBUTE_REPARSE_POINT = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))


class FsSafetyError(RuntimeError):
    """Base error for unsafe or refused filesystem operations."""


class CollisionError(FsSafetyError):
    """Raised during preflight when source and destination collide under policy='ask'."""

    def __init__(self, collisions: tuple[tuple[str, str], ...]) -> None:
        summary = ", ".join(f"{src} <-> {dst}" for src, dst in collisions[:5])
        super().__init__(f"Case-insensitive collision(s) detected: {summary}")
        self.collisions = collisions


class TransferAbortedError(FsSafetyError):
    """Raised when a copy/move aborts mid-transfer; source remains untouched."""


class EsUnavailableError(RuntimeError):
    """Raised when Everything CLI (es.exe) is missing or IPC query fails."""


def is_reparse_point(path: Path) -> bool:
    """Return True for symlinks, NTFS junctions, and reparse points (FR-ACT-09)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = int(getattr(st, "st_file_attributes", 0))
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _dir_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if st.st_dev == 0 and st.st_ino == 0:
        return None
    return (int(st.st_dev), int(st.st_ino))


def _nearest_existing_parent(path: Path) -> Path:
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return cur


def is_cross_volume(src: Path, dst: Path) -> bool:
    """Detect whether src and dst reside on different volumes / mount points."""
    src_anchor = _nearest_existing_parent(src)
    dst_anchor = _nearest_existing_parent(dst)
    try:
        if src_anchor.resolve().anchor.casefold() != dst_anchor.resolve().anchor.casefold():
            return True
        return os.stat(src_anchor).st_dev != os.stat(dst_anchor).st_dev
    except OSError:
        return True


def _unique_casefold_name(existing_lower: set[str], desired_name: str) -> str:
    candidate = desired_name
    if candidate.casefold() not in existing_lower:
        return candidate
    p = Path(desired_name)
    stem, suffix = p.stem, p.suffix
    idx = 1
    while True:
        alt = f"{stem}_{idx}{suffix}"
        if alt.casefold() not in existing_lower:
            return alt
        idx += 1


def _collect_source_files(src: Path) -> list[tuple[Path, Path]]:
    """Return (abs_file_path, relative_path) pairs without following reparse points."""
    if is_reparse_point(src):
        raise FsSafetyError(f"Refusing to traverse reparse point/junction: {src}")
    if src.is_file():
        return [(src, Path(src.name))]
    if not src.is_dir():
        raise FileNotFoundError(f"Source path not found: {src}")

    collected: list[tuple[Path, Path]] = []
    visited: set[tuple[int, int]] = set()
    root_id = _dir_identity(src)
    if root_id is not None:
        visited.add(root_id)

    stack: list[Path] = [src]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                if is_reparse_point(entry_path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    ident = _dir_identity(entry_path)
                    if ident is not None and ident in visited:
                        continue
                    if ident is not None:
                        visited.add(ident)
                    stack.append(entry_path)
                elif entry.is_file(follow_symlinks=False):
                    collected.append((entry_path, entry_path.relative_to(src)))
    return sorted(collected, key=lambda pair: str(pair[1]).casefold())


@dataclass(frozen=True)
class PlannedTransfer:
    src: Path
    dst: Path
    size_bytes: int
    renamed_from: str | None = None


@dataclass(frozen=True)
class TransferResult:
    op: Literal["copy", "move"]
    cross_volume: bool
    file_count: int
    total_bytes: int
    verified_hashes: int
    renamed_count: int
    destinations: tuple[str, ...]


def preflight_transfers(
    src: Path,
    dst: Path,
    *,
    collision_policy: CollisionPolicy = "ask",
) -> list[PlannedTransfer]:
    """Build transfer plan checking case-insensitive collisions before any byte moves."""
    files = _collect_source_files(src)
    base_dst = dst / src.name if src.is_file() and dst.is_dir() else dst

    existing_by_dir: dict[Path, set[str]] = {}
    planned_by_dir: dict[Path, set[str]] = {}
    collisions: list[tuple[str, str]] = []
    plans: list[PlannedTransfer] = []

    for abs_src, rel_path in files:
        target = base_dst if src.is_file() else (base_dst / rel_path)
        parent = target.parent
        if parent not in existing_by_dir:
            if parent.is_dir():
                existing_by_dir[parent] = {child.name.casefold() for child in parent.iterdir()}
            else:
                existing_by_dir[parent] = set()
            planned_by_dir[parent] = set()

        occupied = existing_by_dir[parent] | planned_by_dir[parent]
        name_key = target.name.casefold()
        renamed_from: str | None = None
        if name_key in occupied:
            if collision_policy == "ask":
                collisions.append((str(abs_src), str(target)))
            else:
                new_name = _unique_casefold_name(occupied, target.name)
                renamed_from = target.name
                target = parent / new_name
                name_key = new_name.casefold()

        planned_by_dir[parent].add(name_key)
        plans.append(
            PlannedTransfer(
                src=abs_src,
                dst=target,
                size_bytes=abs_src.stat().st_size,
                renamed_from=renamed_from,
            )
        )

    if collisions:
        raise CollisionError(tuple(collisions))
    return plans


def _sha256_file(path: Path, chunk_bytes: int = DEFAULT_CHUNK_BYTES) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_bytes)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _copy_file_verified(
    src: Path,
    dst: Path,
    *,
    chunk_bytes: int,
    hash_threshold_bytes: int,
    abort_after_bytes: int | None,
    should_abort: Callable[[], bool] | None,
    running_bytes: int,
) -> tuple[int, bool]:
    """Stream src into staging temp file, verify size (+hash if cheap), then promote."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part_path = dst.parent / f".merlin_part_{uuid.uuid4().hex[:12]}_{dst.name}"
    src_size = src.stat().st_size
    written = 0
    src_hasher = hashlib.sha256()
    verify_hash = src_size <= hash_threshold_bytes

    try:
        with src.open("rb") as rfh, part_path.open("wb") as wfh:
            while True:
                if should_abort is not None and should_abort():
                    raise TransferAbortedError(f"Transfer aborted by hook while copying {src}")
                if abort_after_bytes is not None and (running_bytes + written) >= abort_after_bytes:
                    raise TransferAbortedError(
                        f"Crash-injection abort at {running_bytes + written} bytes"
                    )
                chunk = rfh.read(chunk_bytes)
                if not chunk:
                    break
                wfh.write(chunk)
                if verify_hash:
                    src_hasher.update(chunk)
                written += len(chunk)
            wfh.flush()
            os.fsync(wfh.fileno())

        part_size = part_path.stat().st_size
        if written != src_size or part_size != src_size:
            raise TransferAbortedError(
                f"Size mismatch after copy ({src}: expected={src_size}, actual={part_size})"
            )
        if verify_hash:
            dst_hash = _sha256_file(part_path, chunk_bytes)
            if dst_hash != src_hasher.hexdigest():
                raise TransferAbortedError(f"SHA-256 verification failed for {dst}")

        os.replace(part_path, dst)
        return written, verify_hash
    except BaseException:
        if part_path.exists():
            part_path.unlink(missing_ok=True)
        raise


def transfer_path(
    src: Path,
    dst: Path,
    *,
    op: Literal["copy", "move"],
    collision_policy: CollisionPolicy = "ask",
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
    hash_threshold_bytes: int = DEFAULT_HASH_THRESHOLD_BYTES,
    force_copy_verify: bool = False,
    abort_after_bytes: int | None = None,
    should_abort: Callable[[], bool] | None = None,
) -> TransferResult:
    """Copy or move path safely with preflight collision checks & cross-volume verification."""
    cross_vol = is_cross_volume(src, dst)
    plans = preflight_transfers(src, dst, collision_policy=collision_policy)

    if op == "move" and not cross_vol and not force_copy_verify:
        total_bytes = 0
        renamed = 0
        dests: list[str] = []
        for item in plans:
            item.dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(item.src, item.dst)
            total_bytes += item.size_bytes
            renamed += 1 if item.renamed_from is not None else 0
            dests.append(str(item.dst))
        if src.is_dir() and not any(src.iterdir()):
            src.rmdir()
        return TransferResult(
            op="move",
            cross_volume=False,
            file_count=len(plans),
            total_bytes=total_bytes,
            verified_hashes=0,
            renamed_count=renamed,
            destinations=tuple(dests),
        )

    staged: list[PlannedTransfer] = []
    total_bytes = 0
    verified_hashes = 0
    try:
        for item in plans:
            written, hashed = _copy_file_verified(
                item.src,
                item.dst,
                chunk_bytes=chunk_bytes,
                hash_threshold_bytes=hash_threshold_bytes,
                abort_after_bytes=abort_after_bytes,
                should_abort=should_abort,
                running_bytes=total_bytes,
            )
            total_bytes += written
            verified_hashes += 1 if hashed else 0
            staged.append(item)
    except BaseException:
        # Roll back already-promoted destination files; src remains completely untouched.
        for done_item in staged:
            done_item.dst.unlink(missing_ok=True)
        raise

    if op == "move":
        # All destinations verified before removing any source bytes (FR-ACT-05, R15).
        for item in staged:
            item.src.unlink()
        if src.is_dir():
            for root_str, _dirs, _files in os.walk(src, topdown=False):
                root_path = Path(root_str)
                if not any(root_path.iterdir()):
                    root_path.rmdir()

    return TransferResult(
        op=op,
        cross_volume=cross_vol,
        file_count=len(staged),
        total_bytes=total_bytes,
        verified_hashes=verified_hashes,
        renamed_count=sum(1 for item in staged if item.renamed_from is not None),
        destinations=tuple(str(item.dst) for item in staged),
    )


class QuarantineEntry(BaseModel):
    """Metadata recorded for every quarantined item in .merlin_trash (FR-ACT-06)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entry_id: str
    original_path: str
    quarantined_path: str
    deleted_ts_utc: str
    size_bytes: int = Field(ge=0)
    is_dir: bool
    retention_days: int = Field(ge=0)


class QuarantineStore:
    """Non-destructive delete quarantine (.merlin_trash) with restore & retention."""

    def __init__(
        self,
        *,
        quarantine_root: Path | None = None,
        dirname: str = DEFAULT_QUARANTINE_DIRNAME,
        default_retention_days: int = 30,
    ) -> None:
        if default_retention_days < 0:
            raise ValueError("default_retention_days must be >= 0")
        self._quarantine_root = quarantine_root
        self._dirname = dirname
        self._default_retention_days = default_retention_days

    def _root_for(self, target: Path) -> Path:
        if self._quarantine_root is not None:
            return self._quarantine_root
        anchor = target.resolve().anchor
        return Path(anchor) / self._dirname

    def _known_roots(self, extra_roots: tuple[Path, ...] = ()) -> list[Path]:
        if self._quarantine_root is not None:
            return [self._quarantine_root]
        return list(extra_roots)

    def _path_size(self, target: Path) -> int:
        if target.is_file():
            return target.stat().st_size
        total = 0
        for abs_file, _ in _collect_source_files(target):
            total += abs_file.stat().st_size
        return total

    def delete(
        self,
        target: Path,
        *,
        retention_days: int | None = None,
    ) -> QuarantineEntry:
        """Move target into .merlin_trash with manifest; never permanently deletes directly."""
        if not target.exists() and not is_reparse_point(target):
            raise FileNotFoundError(f"Cannot delete missing path: {target}")
        if is_reparse_point(target):
            raise FsSafetyError(f"Refusing to quarantine reparse point/junction: {target}")
        resolved = target.resolve()
        if resolved.parent == resolved:
            raise FsSafetyError(f"Refusing to delete volume root: {resolved}")

        ret_days = self._default_retention_days if retention_days is None else retention_days
        if ret_days < 0:
            raise ValueError("retention_days must be >= 0")

        entry_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
        trash_root = self._root_for(resolved)
        bucket = trash_root / entry_id
        payload_dst = bucket / resolved.name
        bucket.mkdir(parents=True, exist_ok=True)
        size_bytes = self._path_size(resolved)
        is_dir = resolved.is_dir()

        if is_cross_volume(resolved, payload_dst):
            transfer_path(resolved, payload_dst, op="move", collision_policy="ask")
        else:
            os.replace(resolved, payload_dst)

        entry = QuarantineEntry(
            entry_id=entry_id,
            original_path=str(resolved),
            quarantined_path=str(payload_dst),
            deleted_ts_utc=datetime.now(UTC).isoformat(),
            size_bytes=size_bytes,
            is_dir=is_dir,
            retention_days=ret_days,
        )
        (bucket / "manifest.json").write_text(entry.model_dump_json(indent=2), encoding="utf-8")
        return entry

    def list_entries(self, *, roots: tuple[Path, ...] = ()) -> list[QuarantineEntry]:
        entries: list[QuarantineEntry] = []
        for trash_root in self._known_roots(roots):
            if not trash_root.is_dir():
                continue
            for manifest in sorted(trash_root.glob("*/manifest.json")):
                raw = json.loads(manifest.read_text(encoding="utf-8"))
                entries.append(QuarantineEntry.model_validate(raw))
        return entries

    def restore(
        self,
        entry_id: str,
        *,
        collision_policy: CollisionPolicy = "ask",
        roots: tuple[Path, ...] = (),
    ) -> Path:
        """Restore a quarantined item to its original path without silent overwrite."""
        for entry in self.list_entries(roots=roots):
            if entry.entry_id != entry_id:
                continue
            src = Path(entry.quarantined_path)
            dst = Path(entry.original_path)
            if not src.exists():
                raise FileNotFoundError(f"Quarantine payload missing for {entry_id!r}: {src}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() and collision_policy == "ask":
                raise CollisionError(((str(src), str(dst)),))
            res = transfer_path(src, dst, op="move", collision_policy=collision_policy)
            bucket = src.parent
            shutil.rmtree(bucket, ignore_errors=True)
            return Path(res.destinations[0]) if res.destinations else dst
        raise KeyError(f"Unknown quarantine entry_id: {entry_id!r}")

    def purge_expired(
        self,
        *,
        now_utc: datetime | None = None,
        roots: tuple[Path, ...] = (),
    ) -> list[str]:
        """Permanently purge only entries strictly older than their configured retention_days."""
        now = now_utc if now_utc is not None else datetime.now(UTC)
        purged: list[str] = []
        for entry in self.list_entries(roots=roots):
            deleted_at = datetime.fromisoformat(entry.deleted_ts_utc)
            if now >= deleted_at + timedelta(days=entry.retention_days):
                bucket = Path(entry.quarantined_path).parent
                shutil.rmtree(bucket, ignore_errors=False)
                purged.append(entry.entry_id)
        return purged


@dataclass(frozen=True)
class ScanResult:
    root: str
    max_depth: int
    levels_completed: int
    directories: tuple[str, ...]
    files: tuple[str, ...]
    total_bytes: int
    extension_density: dict[str, int]
    skipped_reparse_points: int
    skipped_errors: tuple[str, ...]
    paused: bool
    needs_continue: bool
    prompt: str | None


def leveled_scan(
    root: Path,
    *,
    max_depth: int = 3,
    time_box_s: float = 10.0,
    on_progress: Callable[[int, int, int], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> ScanResult:
    """Breadth-first leveled scan with reparse guard and per-level time-box (FSOP-04/05)."""
    if max_depth < 0:
        raise ValueError("max_depth must be >= 0")
    if time_box_s <= 0:
        raise ValueError("time_box_s must be > 0")
    if not root.is_dir():
        raise FileNotFoundError(f"Scan root directory not found: {root}")
    if is_reparse_point(root):
        raise FsSafetyError(f"Refusing to scan reparse point root: {root}")

    dirs_found: list[str] = []
    files_found: list[str] = []
    ext_counts: Counter[str] = Counter()
    errors: list[str] = []
    total_bytes = 0
    skipped_reparse = 0
    levels_completed = 0
    paused = False

    visited: set[tuple[int, int]] = set()
    root_id = _dir_identity(root)
    if root_id is not None:
        visited.add(root_id)

    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    current_level = 0
    level_start = clock()

    while queue:
        if queue[0][1] > current_level:
            levels_completed = current_level + 1
            current_level = queue[0][1]
            level_start = clock()
            if on_progress is not None:
                on_progress(current_level, len(dirs_found), len(files_found))

        if (clock() - level_start) >= time_box_s:
            paused = True
            break

        cur_dir, depth = queue.popleft()
        try:
            with os.scandir(cur_dir) as entries:
                for entry in entries:
                    if (clock() - level_start) >= time_box_s:
                        paused = True
                        break
                    ep = Path(entry.path)
                    if is_reparse_point(ep):
                        skipped_reparse += 1
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            ident = _dir_identity(ep)
                            if ident is not None and ident in visited:
                                skipped_reparse += 1
                                continue
                            if ident is not None:
                                visited.add(ident)
                            dirs_found.append(str(ep))
                            if depth < max_depth:
                                queue.append((ep, depth + 1))
                        elif entry.is_file(follow_symlinks=False):
                            files_found.append(str(ep))
                            ext = ep.suffix.lower() or "<none>"
                            ext_counts[ext] += 1
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError as exc:
                        errors.append(f"{ep}: {type(exc).__name__}: {exc}")
        except OSError as exc:
            errors.append(f"{cur_dir}: {type(exc).__name__}: {exc}")

        if paused:
            break

    if not paused:
        levels_completed = min(max_depth, current_level) + 1

    has_more = paused or bool(queue)
    return ScanResult(
        root=str(root),
        max_depth=max_depth,
        levels_completed=levels_completed,
        directories=tuple(dirs_found),
        files=tuple(files_found),
        total_bytes=total_bytes,
        extension_density=dict(ext_counts.most_common()),
        skipped_reparse_points=skipped_reparse,
        skipped_errors=tuple(errors),
        paused=paused,
        needs_continue=paused and has_more,
        prompt="continue deeper?" if paused else None,
    )


@dataclass(frozen=True)
class EsSearchResult:
    query: str
    hits: tuple[str, ...]
    latency_ms: float
    es_exe: str


def es_search(
    query: str,
    *,
    root: Path | None = None,
    limit: int = 50,
    folders_only: bool = False,
    timeout_s: float = 5.0,
    es_exe_path: Path | None = None,
) -> EsSearchResult:
    """Query voidtools Everything CLI (es.exe) using verified GM-0 syntax (FSOP-06)."""
    if sys.platform != "win32":
        raise EsUnavailableError("Everything CLI (es.exe) requires Windows")
    clean_query = query.strip()
    if not clean_query:
        raise ValueError("es_search query must be non-empty")
    if limit < 1:
        raise ValueError("es_search limit must be >= 1")

    exe = str(es_exe_path) if es_exe_path is not None else shutil.which("es.exe")
    if not exe or not Path(exe).is_file():
        raise EsUnavailableError("Everything CLI (es.exe) not found on PATH")

    term = f"folder:{clean_query}" if folders_only else clean_query
    cmd = [exe, "-n", str(limit)]
    if root is not None:
        cmd.append(str(root))
    cmd.append(term)

    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        check=False,
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "IPC unavailable"
        raise EsUnavailableError(f"es.exe exited with code {proc.returncode}: {detail}")

    hits = tuple(line.strip() for line in proc.stdout.splitlines() if line.strip())
    return EsSearchResult(
        query=clean_query,
        hits=hits,
        latency_ms=round(latency_ms, 2),
        es_exe=exe,
    )


class FsOperator:
    """Action DSL dispatcher adapter for fs.move/copy/delete/scan (FS-16)."""

    def __init__(
        self,
        *,
        quarantine: QuarantineStore | None = None,
        collision_policy: CollisionPolicy = "ask",
        time_box_s: float = 10.0,
    ) -> None:
        self._quarantine = quarantine if quarantine is not None else QuarantineStore()
        self._collision_policy = collision_policy
        self._time_box_s = time_box_s

    async def execute(self, action: FsAction) -> dict[str, Any]:
        if action.op in ("move", "copy"):
            if not action.src or not action.dst:
                raise ValueError(f"fs.{action.op} requires both 'src' and 'dst'")
            res = transfer_path(
                Path(action.src),
                Path(action.dst),
                op=action.op,
                collision_policy=self._collision_policy,
            )
            return {
                "op": res.op,
                "cross_volume": res.cross_volume,
                "file_count": res.file_count,
                "total_bytes": res.total_bytes,
                "verified_hashes": res.verified_hashes,
                "renamed_count": res.renamed_count,
                "destinations": list(res.destinations),
            }
        if action.op == "delete":
            if not action.path:
                raise ValueError("fs.delete requires 'path'")
            entry = self._quarantine.delete(Path(action.path))
            return entry.model_dump()
        if action.op == "scan":
            if not action.path:
                raise ValueError("fs.scan requires 'path'")
            scan = leveled_scan(
                Path(action.path),
                max_depth=action.max_depth,
                time_box_s=self._time_box_s,
            )
            return {
                "root": scan.root,
                "levels_completed": scan.levels_completed,
                "dir_count": len(scan.directories),
                "file_count": len(scan.files),
                "total_bytes": scan.total_bytes,
                "extension_density": scan.extension_density,
                "skipped_reparse_points": scan.skipped_reparse_points,
                "paused": scan.paused,
                "needs_continue": scan.needs_continue,
                "prompt": scan.prompt,
            }
        raise ValueError(f"Unsupported fs op: {action.op!r}")


def register_fs_executors(dispatcher: ActionDispatcher, operator: FsOperator) -> None:
    """Register fs Action DSL executor into an ActionDispatcher."""
    dispatcher.register("fs", operator.execute)  # type: ignore[arg-type]