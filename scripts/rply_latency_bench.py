"""Replay latency benchmark vs. NFR-2 (p50 <= 150 ms/step) across task classes (RPLY-04, FU-04)."""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import tempfile
from pathlib import Path
from typing import Any

from merlin.adapters.action.cdp import WebActuator
from merlin.adapters.action.fsops import FsOperator, register_fs_executors
from merlin.adapters.perception.dom import PlaywrightManager, observe_web_page
from merlin.core.audit import ArtifactStore, AuditStore
from merlin.core.compact import CompactPageState, ElementRecord
from merlin.core.dsl import (
    Action,
    ActionDispatcher,
    ClickAction,
    FsAction,
    NavigateAction,
    ResultEnvelope,
    TypeAction,
)
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.playbook import PlaybookContext, PlaybookProvenance, PlaybookStep, PlaybookV1
from merlin.core.replay import ReplayExecutor, ReplayPerceiveMode
from merlin.core.verify import (
    FileExistsSpec,
    ObservationContext,
    ObservedElement,
    UrlContainsSpec,
    ValueMatchesSpec,
)
from merlin.pool import CallLedger


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


async def _bench_web(
    tmp: Path,
    *,
    perceive_mode: ReplayPerceiveMode,
    runs: int,
) -> dict[str, Any]:
    form = tmp / "form.html"
    form.write_text(
        """<html><title>Form</title><body>
        <input id="acct" type="text" />
        <button id="go" onclick="document.getElementById('acct').dataset.done='1'">Go</button>
        </body></html>""",
        encoding="utf-8",
    )

    pw = PlaywrightManager(headless=True)
    web = WebActuator(pw, artifact_store=ArtifactStore(tmp / "art"))
    pb = PlaybookV1(
        name="bench_web",
        params=("row",),
        context=PlaybookContext(target="W1_fixture"),
        steps=(
            PlaybookStep(
                id=1,
                tool="dsl.navigate",
                action=NavigateAction(url=form.as_uri()),
                verify=UrlContainsSpec(substring="form.html"),
            ),
            PlaybookStep(
                id=2,
                tool="dsl.type",
                action=TypeAction(n=1, text="$row.acct"),
                verify=ValueMatchesSpec(expected="$row.acct"),
            ),
            PlaybookStep(id=3, tool="dsl.click", action=ClickAction(n=2)),
        ),
        provenance=PlaybookProvenance(run_id="bench-src"),
    )

    last_val: list[str | None] = [None]

    async def perceive() -> CompactPageState:
        return await observe_web_page(await pw.page())

    async def act(action: Action, _idx: int) -> ResultEnvelope:
        if isinstance(action, NavigateAction):
            out = await web.navigate(action)
            return ResultEnvelope(
                action_id="a", verb="navigate", success=True, output=out, latency_ms=0.0
            )
        if isinstance(action, TypeAction):
            out = await web.type(action)
            last_val[0] = str(out.get("read_back_value") or "")
            return ResultEnvelope(
                action_id="a", verb="type", success=True, output=out, latency_ms=0.0
            )
        if isinstance(action, ClickAction):
            out = await web.click(action)
            return ResultEnvelope(
                action_id="a", verb="click", success=True, output=out, latency_ms=0.0
            )
        return ResultEnvelope(
            action_id="a",
            verb=action.verb,
            success=False,
            error="unsupported",
            latency_ms=0.0,
        )

    async def probe() -> ObservationContext:
        p = await pw.page()
        return ObservationContext(url=p.url, last_value=last_val[0])

    db_path = tmp / f"web_{perceive_mode}.db"
    audit = AuditStore(db_path)
    ledger = CallLedger(db_path)
    before_calls = len(ledger.list_entries())
    executor = ReplayExecutor(
        audit_store=audit,
        gate_queue=GateQueue(db_path),
        kill_switch=KillSwitch(),
        act=act,
        probe=probe,
        perceive=perceive,
        perceive_mode=perceive_mode,
        poll_interval_s=0.02,
        poll_timeout_s=2.0,
    )
    latencies: list[float] = []
    try:
        await pw.start()
        await executor.replay(
            run_id=f"web-{perceive_mode}-warmup",
            playbook=pb,
            params={"row": {"acct": "PK-WARM"}},
        )
        for r in range(runs):
            rep = await executor.replay(
                run_id=f"web-{perceive_mode}-{r}",
                playbook=pb,
                params={"row": {"acct": f"PK-{r:03d}"}},
            )
            assert rep.status == "COMPLETED"
            latencies.extend(rep.step_latencies_ms)
    finally:
        await pw.close()

    return {
        "task_class": f"web_{perceive_mode}",
        "runs": runs,
        "steps": len(latencies),
        "p50_ms": round(statistics.median(latencies), 2),
        "p95_ms": _percentile(latencies, 95),
        "nfr2_ok": statistics.median(latencies) <= 150.0,
        "ledger_delta": len(ledger.list_entries()) - before_calls,
    }


async def _bench_fs(tmp: Path, *, runs: int) -> dict[str, Any]:
    fs_disp = ActionDispatcher()
    register_fs_executors(fs_disp, FsOperator(collision_policy="auto_rename"))
    src = tmp / "seed.txt"
    src.write_text("merlin-replay-payload", encoding="utf-8")
    pb = PlaybookV1(
        name="bench_fs",
        params=("row",),
        context=PlaybookContext(target="FS_local"),
        steps=(
            PlaybookStep(
                id=1,
                tool="dsl.fs",
                action=FsAction(op="copy", src="$row.src", dst="$row.dst"),
                verify=FileExistsSpec(path="$row.dst", min_size_bytes=5),
            ),
        ),
        provenance=PlaybookProvenance(run_id="bench-fs-src"),
    )

    async def act(action: Action, _idx: int) -> ResultEnvelope:
        return await fs_disp.execute(action, action_id="fs")

    async def probe() -> ObservationContext:
        return ObservationContext()

    db_path = tmp / "fs.db"
    ledger = CallLedger(db_path)
    before_calls = len(ledger.list_entries())
    executor = ReplayExecutor(
        audit_store=AuditStore(db_path),
        gate_queue=GateQueue(db_path),
        kill_switch=KillSwitch(),
        act=act,
        probe=probe,
        poll_interval_s=0.01,
        poll_timeout_s=1.0,
    )
    latencies: list[float] = []
    for r in range(runs):
        dst = tmp / f"out_{r}.txt"
        rep = await executor.replay(
            run_id=f"fs-{r}",
            playbook=pb,
            params={"row": {"src": str(src), "dst": str(dst)}},
        )
        assert rep.status == "COMPLETED"
        latencies.extend(rep.step_latencies_ms)
    return {
        "task_class": "fs_copy",
        "runs": runs,
        "steps": len(latencies),
        "p50_ms": round(statistics.median(latencies), 2),
        "p95_ms": _percentile(latencies, 95),
        "nfr2_ok": statistics.median(latencies) <= 150.0,
        "ledger_delta": len(ledger.list_entries()) - before_calls,
    }


async def _bench_desktop_stub(tmp: Path, *, runs: int) -> dict[str, Any]:
    pb = PlaybookV1(
        name="bench_d1",
        params=("row",),
        context=PlaybookContext(target="D1_pattern_stub"),
        steps=(
            PlaybookStep(
                id=1,
                tool="dsl.type",
                action=TypeAction(n=1, text="$row.msg"),
                verify=ValueMatchesSpec(expected="$row.msg"),
            ),
            PlaybookStep(id=2, tool="dsl.click", action=ClickAction(n=2)),
        ),
        provenance=PlaybookProvenance(run_id="bench-d1-src"),
    )
    last_val: list[str | None] = [None]

    async def perceive() -> CompactPageState:
        return CompactPageState(
            title="Editor",
            mode="uia",
            elements=(
                ElementRecord(role="document", label="Editor", interactive=True),
                ElementRecord(role="button", label="Save", interactive=True),
            ),
        )

    async def act(action: Action, _idx: int) -> ResultEnvelope:
        if isinstance(action, TypeAction):
            last_val[0] = action.text
        return ResultEnvelope(action_id="d1", verb=action.verb, success=True, latency_ms=0.1)

    async def probe() -> ObservationContext:
        return ObservationContext(
            elements={1: ObservedElement(value=last_val[0])},
            last_value=last_val[0],
        )

    db_path = tmp / "d1.db"
    ledger = CallLedger(db_path)
    before_calls = len(ledger.list_entries())
    executor = ReplayExecutor(
        audit_store=AuditStore(db_path),
        gate_queue=GateQueue(db_path),
        kill_switch=KillSwitch(),
        act=act,
        probe=probe,
        perceive=perceive,
        perceive_mode="lazy",
        poll_interval_s=0.01,
        poll_timeout_s=1.0,
    )
    latencies: list[float] = []
    for r in range(runs):
        rep = await executor.replay(
            run_id=f"d1-{r}",
            playbook=pb,
            params={"row": {"msg": f"entry-{r}"}},
        )
        assert rep.status == "COMPLETED"
        latencies.extend(rep.step_latencies_ms)
    return {
        "task_class": "desktop_stub_lazy",
        "runs": runs,
        "steps": len(latencies),
        "p50_ms": round(statistics.median(latencies), 2),
        "p95_ms": _percentile(latencies, 95),
        "nfr2_ok": statistics.median(latencies) <= 150.0,
        "ledger_delta": len(ledger.list_entries()) - before_calls,
    }


async def run_benchmark(*, runs: int = 5) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="merlin_rply_bench_") as td:
        tmp = Path(td)
        return [
            await _bench_web(tmp, perceive_mode="lazy", runs=runs),
            await _bench_web(tmp, perceive_mode="always", runs=runs),
            await _bench_fs(tmp, runs=runs),
            await _bench_desktop_stub(tmp, runs=runs),
        ]


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark replay latency vs NFR-2 (RPLY-04).")
    parser.add_argument("--runs", type=int, default=5, help="Replay iterations per task class.")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON output path.")
    args = parser.parse_args()

    rows = asyncio.run(run_benchmark(runs=max(1, args.runs)))
    print("Task Class         Runs  Steps   p50 (ms)   p95 (ms)  NFR-2 (<=150ms)  LLM Delta")
    print("-" * 82)
    for row in rows:
        print(
            f"{row['task_class']:<18} {row['runs']:>4}  {row['steps']:>5}  "
            f"{row['p50_ms']:>8.2f}   {row['p95_ms']:>8.2f}  "
            f"{str(row['nfr2_ok']):<15}  {row['ledger_delta']:>9}"
        )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
