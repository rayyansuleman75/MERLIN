"""CT-MEM contract tests encoding Doc 1 FS-13/14, §6.8, and Doc 5 §4.5."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from merlin.adapters.perception.profiles import AppProfileStore
from merlin.core.gates import GateDecision, GateQueue
from merlin.memory import (
    MigrationRunner,
    ProfileMemoryStore,
    ResolutionMetricsStore,
    TargetMemoryStore,
    TargetResolver,
)


def test_ct_mem01_migrations_up_down_on_empty_and_populated_db(tmp_path: Path) -> None:
    """CT-MEM #1: Migrations upgrade and downgrade cleanly on empty and populated DBs."""
    db_path = tmp_path / "memory.db"
    runner = MigrationRunner(db_path)
    assert runner.current_version() == 0

    applied = runner.upgrade()
    assert applied == [1]
    assert runner.current_version() == 1

    # Populate tables, then downgrade and re-upgrade cleanly
    mem = TargetMemoryStore(db_path)
    mem.write_fact("images", str(tmp_path / "Images"), confirmed_by="user")
    rolled = runner.downgrade(0)
    assert rolled == [1]
    assert runner.current_version() == 0

    conn = sqlite3.connect(db_path)
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    finally:
        conn.close()
    assert "target_memory" not in tables
    assert "schema_migrations" in tables

    assert runner.upgrade() == [1]
    assert runner.current_version() == 1


async def test_ct_mem02_03_04_cascade_l0_l1_l2_l3_g3_writeback_and_metrics(
    tmp_path: Path,
) -> None:
    """CT-MEM #2..#4: Full L0->L1->L2->L3+G3->L0 loop, temporal expiry, and metrics."""
    db_path = tmp_path / "resolve.db"
    mem = TargetMemoryStore(db_path)
    metrics = ResolutionMetricsStore(db_path)

    # Create two candidate folders for L3 -> G3 disambiguation
    cand_a = tmp_path / "dir_a" / "Images"
    cand_b = tmp_path / "dir_b" / "Images"
    cand_a.mkdir(parents=True)
    cand_b.mkdir(parents=True)
    (cand_a / "a.jpg").write_bytes(b"12345")

    gates = GateQueue(db_path)
    resolver_l3 = TargetResolver(
        mem,
        metrics,
        gate_queue=gates,
        scan_roots=(tmp_path,),
        index_search_fn=lambda _q, _r: (),  # force L2 miss -> L3 deep scan
    )

    async def _approve_cand_b() -> None:
        while not gates.list_pending():
            await asyncio.sleep(0.01)
        pending = gates.list_pending()[0]
        assert pending.request.kind == "G3"
        assert len(pending.request.evidence.candidates) == 2
        gates.submit_decision(
            GateDecision(
                gate_id=pending.request.gate_id,
                outcome="edit",
                decided_by="operator",
                channel="cli",
                edited_action={"selected_path": str(cand_b)},
            )
        )

    approver = asyncio.create_task(_approve_cand_b())
    r_l3 = await resolver_l3.resolve("images", run_id="r-mem", step_index=1)
    await approver
    assert r_l3.layer == "L3"
    assert r_l3.resolved_path == str(cand_b)

    # Next query closes the loop at L0 (<= 1s warm)
    r_l0 = await resolver_l3.resolve("images")
    assert r_l0.layer == "L0"
    assert r_l0.resolved_path == str(cand_b)
    assert r_l0.latency_ms <= 1000.0

    # Rename folder -> L0 stale expires (never deleted!) and L1 heals nearby
    healed_dir = tmp_path / "dir_b" / "MyImages"
    cand_b.rename(healed_dir)
    r_l1 = await resolver_l3.resolve("images")
    assert r_l1.layer == "L1"
    assert r_l1.resolved_path == str(healed_dir)

    history = mem.list_history("images")
    assert len(history) == 2
    assert history[0].valid_until_utc is not None  # Expired, NOT deleted
    assert history[1].valid_until_utc is None

    # L2 index hit on a fresh semantic key
    l2_target = tmp_path / "Invoices"
    l2_target.mkdir()
    resolver_l2 = TargetResolver(
        mem,
        metrics,
        index_search_fn=lambda _q, _r: (str(l2_target),),
    )
    r_l2 = await resolver_l2.resolve("invoices")
    assert r_l2.layer == "L2"
    assert r_l2.resolved_path == str(l2_target)

    # Resolution metrics recorded across all layers
    summary = metrics.summary()
    assert summary["L0"].count == 1
    assert summary["L1"].count == 1
    assert summary["L2"].count == 1
    assert summary["L3"].count == 1
    assert summary["L0"].median_latency_ms >= 0.0


def test_ct_mem05_profile_store_demotes_captcha_heavy_target(tmp_path: Path) -> None:
    """MEM-05: Router consults SQLite app_profiles and demotes CAPTCHA-heavy targets."""
    db_path = tmp_path / "profiles.db"
    store = ProfileMemoryStore(db_path)
    yaml_profiles = AppProfileStore.load_dir(Path("profiles")).list_profiles()
    assert store.sync_from_profiles(yaml_profiles) == 11

    mode, prof = store.select_perception_mode(url="https://toffeeshare.com/share")
    assert mode == "dom"
    assert prof is not None and prof.id == "toffeeshare"

    store.record_captcha("toffeeshare", demote_threshold=2)
    assert store.get("toffeeshare").demoted is False
    store.record_captcha("toffeeshare", demote_threshold=2)
    assert store.get("toffeeshare").demoted is True

    with pytest.raises(PermissionError, match="demoted"):
        store.select_perception_mode(url="https://toffeeshare.com/share")