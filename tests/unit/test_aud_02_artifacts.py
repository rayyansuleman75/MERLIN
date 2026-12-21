"""Unit tests for AUD-02 run-scoped ArtifactStore and DAT-4 retention policy."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from merlin.core.audit import ArtifactStore


def test_artifact_store_sanitizes_paths_and_retains_by_default(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "audit")
    p1 = store.allocate_screenshot_path(
        run_id="../../escape",
        label="submit / pay!",
        kind="gate",
    )
    p1.write_bytes(b"png-data")

    assert tmp_path / "audit" in p1.parents
    assert "escape" in p1.parent.name
    assert "_gate_" in p1.name
    assert store.list_run_artifacts("../../escape") == [p1]
    assert store.total_bytes() == 8
    # DAT-4 default: no pruning when retention_days and max_total_bytes are None.
    assert store.enforce_retention() == []
    assert p1.is_file()


def test_artifact_store_enforces_age_and_size_caps(tmp_path: Path) -> None:
    base = tmp_path / "audit"
    now = datetime.now(UTC)

    store = ArtifactStore(base, retention_days=7, max_total_bytes=10)
    old_file = store.allocate_screenshot_path(run_id="r-old", label="a", kind="manual")
    old_file.write_bytes(b"123456")
    old_ts = (now - timedelta(days=10)).timestamp()
    os.utime(old_file, (old_ts, old_ts))

    mid_file = store.allocate_screenshot_path(run_id="r-cur", label="b", kind="gate")
    mid_file.write_bytes(b"123456")
    mid_ts = (now - timedelta(days=2)).timestamp()
    os.utime(mid_file, (mid_ts, mid_ts))

    new_file = store.allocate_screenshot_path(run_id="r-cur", label="c", kind="tier3")
    new_file.write_bytes(b"123456")
    new_ts = (now - timedelta(days=1)).timestamp()
    os.utime(new_file, (new_ts, new_ts))

    removed = store.enforce_retention(now_utc=now)
    assert old_file in removed
    assert mid_file in removed
    assert new_file.is_file()
    assert not old_file.parent.exists()


def test_artifact_store_rejects_negative_config(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="retention_days"):
        ArtifactStore(tmp_path / "a", retention_days=-1)
    with pytest.raises(ValueError, match="max_total_bytes"):
        ArtifactStore(tmp_path / "a", max_total_bytes=-5)