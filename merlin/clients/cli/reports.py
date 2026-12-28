"""CLI report renderers for model pool ledger stats (POOL-09) and audit runs (CLI-05)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from merlin.core.audit import AuditStore
from merlin.core.playbook import PlaybookStore
from merlin.pool import CallLedger, PoolConfig


def format_pool_stats(ledger: CallLedger, config: PoolConfig) -> str:
    """Format per-provider ledger counts, today's usage, remaining RPD est., and $0.00 cost."""
    today_prefix = datetime.now(UTC).date().isoformat()
    entries = ledger.list_entries()
    today_calls: dict[str, int] = {}
    today_tokens: dict[str, int] = {}
    for entry in entries:
        if entry.ts_utc.startswith(today_prefix):
            today_calls[entry.provider] = today_calls.get(entry.provider, 0) + 1
            today_tokens[entry.provider] = (
                today_tokens.get(entry.provider, 0) + entry.total_tokens
            )

    all_stats = {s.provider: s for s in ledger.summary_by_provider()}
    lines = [
        f"MERLIN Model Pool Stats (UTC date: {today_prefix})",
        f"Total Cost: ${ledger.total_cost_usd():.2f} | Total Calls: {len(entries)}",
        "-" * 86,
        f"{'Provider':<18} {'Tier':<7} {'Today Calls':>11} {'Today Tok':>10} "
        f"{'Rem RPD Est':>12} {'All Calls':>10}",
        "-" * 86,
    ]
    seen_ids: set[str] = set()
    for p in config.providers:
        seen_ids.add(p.id)
        t_calls = today_calls.get(p.id, 0)
        t_tok = today_tokens.get(p.id, 0)
        total_calls = all_stats[p.id].calls if p.id in all_stats else 0
        rem_rpd = (
            str(max(0, p.limits.rpd - t_calls))
            if p.limits.rpd is not None
            else "unlisted"
        )
        lines.append(
            f"{p.id:<18} {p.tier:<7} {t_calls:>11} {t_tok:>10} "
            f"{rem_rpd:>12} {total_calls:>10}"
        )

    for pid, st in sorted(all_stats.items()):
        if pid not in seen_ids:
            lines.append(
                f"{pid:<18} {'custom':<7} {today_calls.get(pid, 0):>11} "
                f"{today_tokens.get(pid, 0):>10} {'unlisted':>12} {st.calls:>10}"
            )
    return "\n".join(lines)


def format_run_report(audit: AuditStore, *, run_id: str | None = None) -> str:
    """Format a complete audit run summary (defaults to most recent run if run_id is None)."""
    target_id = run_id
    if target_id is None:
        recent = audit.list_runs(limit=1)
        if not recent:
            return "No audit runs recorded in database."
        target_id = recent[0].run_id

    record = audit.get_run_record(target_id)
    integrity = audit.verify_run_integrity(target_id)
    ungated = audit.count_ungated_irreversible()

    lines = [
        f"MERLIN Run Report: {record.run_id}",
        f"  Task         : {record.task_text}",
        f"  Status       : {record.status}",
        f"  Started      : {record.started_ts_utc}",
        f"  Finished     : {record.finished_ts_utc or '-'}",
        f"  Steps Logged : {len(record.steps)}",
        f"  Gates Logged : {len(record.gates)}",
        f"  LLM Calls    : {len(record.llm_calls)}",
        f"  Total Cost   : ${record.cost_usd:.2f}",
        f"  INV-1 Audit  : ungated_irreversible={ungated} (all runs)",
        f"  INV-6 Chain  : valid={integrity.valid} ({integrity.reason})",
    ]
    for step in record.steps:
        gate_note = f" gate={step.gate_id}" if step.gate_id else ""
        lines.append(f"  - step[{step.step_index}] irrev={step.irreversible}{gate_note}")
    return "\n".join(lines)


def format_playbook_stats(
    store: PlaybookStore,
    name_or_path: str | Path | None = None,
) -> str:
    """Format per-playbook runs/heals/fails statistics (FR-PB-08, RPLY-03)."""
    if name_or_path is not None:
        playbooks = [store.load(name_or_path)]
    else:
        paths = store.list_playbooks()
        if not paths:
            return f"No playbooks stored in {store.root_dir}."
        playbooks = [store.load(p) for p in paths]

    lines = [
        f"MERLIN Playbook Stats ({len(playbooks)} playbook(s))",
        "-" * 78,
        f"{'Name':<26} {'Schema/DSL':<11} {'Runs':>6} {'Heals':>6} {'Fails':>6}  Params",
        "-" * 78,
    ]
    for pb in playbooks:
        st = pb.provenance.stats
        ver = f"v{pb.schema_version}/dsl{pb.dsl_version}"
        params = ", ".join(pb.params) if pb.params else "-"
        lines.append(
            f"{pb.name:<26} {ver:<11} {st.runs:>6} {st.heals:>6} {st.fails:>6}  {params}"
        )
    return "\n".join(lines)