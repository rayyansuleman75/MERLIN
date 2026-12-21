"""CT-FSOP contract tests encoding Doc 1 FS-16, R15, and Doc 5 §4.2."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from merlin.adapters.action.fsops import (
    CollisionError,
    EsUnavailableError,
    FsOperator,
    QuarantineStore,
    TransferAbortedError,
    es_search,
    leveled_scan,
    preflight_transfers,
    register_fs_executors,
    transfer_path,
)
from merlin.core.dsl import ActionDispatcher, parse_action

_PATTERN_BLOCK = b"MERLIN_FSOP_DATA" * (256 * 1024)  # 4 MiB non-zero block
_ON_WIN = sys.platform == "win32"


def _write_sized_file(path: Path, total_bytes: int) -> None:
    written = 0
    with path.open("wb") as fh:
        while written < total_bytes:
            chunk = _PATTERN_BLOCK[: min(len(_PATTERN_BLOCK), total_bytes - written)]
            fh.write(chunk)
            written += len(chunk)


def test_ct_fsop01_crash_injection_keeps_source_intact(tmp_path: Path) -> None:
    """CT-FSOP #1a (CI-safe): Mid-copy abort leaves source intact and cleans temp files."""
    src = tmp_path / "src_data.bin"
    dst = tmp_path / "dst_dir" / "src_data.bin"
    size = 10 * 1024 * 1024  # 10 MiB deterministic CI test
    _write_sized_file(src, size)

    with pytest.raises(TransferAbortedError):
        transfer_path(
            src,
            dst,
            op="move",
            force_copy_verify=True,
            abort_after_bytes=4 * 1024 * 1024,
        )

    assert src.is_file()
    assert src.stat().st_size == size
    assert not dst.exists()
    assert not list((tmp_path / "dst_dir").glob(".merlin_part_*"))


def test_ct_fsop01_cross_volume_1_2gb_move_and_crash_injection(tmp_path: Path) -> None:
    """CT-FSOP #1b: Real 1.2 GB cross-volume move (D: <-> C:) verified + crash-injected."""
    if not _ON_WIN:
        pytest.skip("Cross-volume C:/D: check is Windows-only")
    local_app = os.environ.get("LOCALAPPDATA")
    if not local_app:
        pytest.skip("LOCALAPPDATA not set")
    c_root = Path(local_app) / "Temp"
    if not c_root.is_dir():
        pytest.skip("C: temp directory unavailable")
    if c_root.resolve().anchor.casefold() == tmp_path.resolve().anchor.casefold():
        pytest.skip("Test runner temp and LOCALAPPDATA share one volume")
    if (
        shutil.disk_usage(c_root).free < 3 * 1024**3
        or shutil.disk_usage(tmp_path).free < 3 * 1024**3
    ):
        pytest.skip("Insufficient free space (<3 GiB) for 1.2 GB cross-volume test")

    size_1_2gb = int(1.2 * 1024**3)
    src = tmp_path / f"merlin_1_2gb_{uuid.uuid4().hex[:8]}.bin"
    c_dir = c_root / f"merlin_fsop_xv_{uuid.uuid4().hex[:8]}"
    dst = c_dir / src.name
    try:
        c_dir.mkdir(parents=True, exist_ok=True)
        _write_sized_file(src, size_1_2gb)

        # Crash injection mid-copy leaves 1.2 GB source completely intact
        with pytest.raises(TransferAbortedError):
            transfer_path(src, dst, op="move", abort_after_bytes=16 * 1024 * 1024)
        assert src.is_file() and src.stat().st_size == size_1_2gb
        assert not dst.exists()

        # Full cross-volume move succeeds with count+size verification
        res = transfer_path(src, dst, op="move")
        assert res.cross_volume is True
        assert res.file_count == 1
        assert res.total_bytes == size_1_2gb
        assert not src.exists()
        assert dst.is_file() and dst.stat().st_size == size_1_2gb
    finally:
        src.unlink(missing_ok=True)
        shutil.rmtree(c_dir, ignore_errors=True)


def test_ct_fsop02_case_insensitive_collision_preflight(tmp_path: Path) -> None:
    """CT-FSOP #2: sunset.jpg vs Sunset.JPG caught in preflight; auto_rename preserves both."""
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    (src_dir / "Sunset.JPG").write_bytes(b"new-img")
    (dst_dir / "sunset.jpg").write_bytes(b"old-img")

    with pytest.raises(CollisionError):
        preflight_transfers(src_dir / "Sunset.JPG", dst_dir / "Sunset.JPG", collision_policy="ask")

    # Existing destination untouched after refused transfer
    assert (dst_dir / "sunset.jpg").read_bytes() == b"old-img"

    res = transfer_path(
        src_dir / "Sunset.JPG",
        dst_dir / "Sunset.JPG",
        op="copy",
        collision_policy="auto_rename",
    )
    assert res.renamed_count == 1
    assert (dst_dir / "sunset.jpg").read_bytes() == b"old-img"
    assert Path(res.destinations[0]).name == "Sunset_1.JPG"
    assert Path(res.destinations[0]).read_bytes() == b"new-img"


def test_ct_fsop03_quarantine_restore_and_retention(tmp_path: Path) -> None:
    """CT-FSOP #3: delete -> .merlin_trash -> restore works; retention window configurable."""
    trash_root = tmp_path / ".merlin_trash"
    store = QuarantineStore(quarantine_root=trash_root, default_retention_days=7)

    target = tmp_path / "important.txt"
    target.write_text("keep me safe", encoding="utf-8")

    entry = store.delete(target)
    assert not target.exists()
    assert Path(entry.quarantined_path).is_file()
    assert trash_root in Path(entry.quarantined_path).parents

    # Restore brings content back intact
    restored = store.restore(entry.entry_id)
    assert restored == target.resolve()
    assert target.read_text(encoding="utf-8") == "keep me safe"
    assert store.list_entries() == []

    # Retention pruning only deletes entries strictly past configured window
    e2 = store.delete(target, retention_days=5)
    assert store.purge_expired(now_utc=datetime.now(UTC) + timedelta(days=2)) == []
    assert store.purge_expired(now_utc=datetime.now(UTC) + timedelta(days=6)) == [e2.entry_id]
    assert store.list_entries() == []


def test_ct_fsop04_and_05_leveled_scan_timebox_and_junction_loop(tmp_path: Path) -> None:
    """CT-FSOP #4 & #5: L2 folder found, L3 time-box prompts, junction loop terminates."""
    l1 = tmp_path / "l1"
    l2 = l1 / "images_target"
    l3 = l2 / "deep"
    l3.mkdir(parents=True)
    (l2 / "a.jpg").write_bytes(b"123")
    (l3 / "b.png").write_bytes(b"4567")

    res = leveled_scan(tmp_path, max_depth=2, time_box_s=5.0)
    assert str(l2) in res.directories
    assert res.extension_density[".jpg"] == 1
    assert res.paused is False

    # Deterministic time-box fires "continue deeper?" prompt
    ticks = iter([0.0, 0.0, 11.0, 11.0, 11.0])
    paused = leveled_scan(
        tmp_path,
        max_depth=3,
        time_box_s=10.0,
        clock=lambda: next(ticks, 11.0),
    )
    assert paused.paused is True
    assert paused.needs_continue is True
    assert paused.prompt == "continue deeper?"

    # Real NTFS directory junction cycle guard (Windows, no admin required)
    if _ON_WIN:
        loop_link = l2 / "loop_back"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(loop_link), str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            try:
                cycled = leveled_scan(tmp_path, max_depth=5, time_box_s=5.0)
                assert cycled.skipped_reparse_points >= 1
                assert cycled.paused is False
            finally:
                os.rmdir(loop_link)


def test_ct_fsop06_es_search_under_1s_on_indexed_drive() -> None:
    """CT-FSOP #6: es.exe returns indexed results in < 1000 ms (skips if IPC absent in CI)."""
    if not _ON_WIN:
        pytest.skip("Everything CLI is Windows-only")
    try:
        res = es_search("pyproject.toml", root=Path("D:\\"), limit=10)
    except EsUnavailableError as exc:
        pytest.skip(f"Everything IPC unavailable on runner: {exc}")

    assert res.latency_ms < 1000.0
    assert len(res.hits) >= 1


async def test_fs_operator_dispatcher_integration(tmp_path: Path) -> None:
    src = tmp_path / "note.txt"
    dst = tmp_path / "copied.txt"
    src.write_text("hello fs", encoding="utf-8")

    op = FsOperator(quarantine=QuarantineStore(quarantine_root=tmp_path / ".merlin_trash"))
    disp = ActionDispatcher()
    register_fs_executors(disp, op)

    r_copy = await disp.execute(parse_action(f'fs.copy("{src.as_posix()}", "{dst.as_posix()}")'))
    assert r_copy.success is True
    assert r_copy.output["file_count"] == 1
    assert dst.read_text(encoding="utf-8") == "hello fs"

    r_scan = await disp.execute(parse_action(f'fs.scan("{tmp_path.as_posix()}", 2)'))
    assert r_scan.success is True
    assert r_scan.output["file_count"] >= 2

    r_del = await disp.execute(parse_action(f'fs.delete("{dst.as_posix()}")'))
    assert r_del.success is True
    assert not dst.exists()