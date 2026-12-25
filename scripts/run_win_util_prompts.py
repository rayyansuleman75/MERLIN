"""5 safe Windows utility natural-language prompt tests via production CLI."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from merlin.clients.cli import main as cli_main
from merlin.core.audit import AuditStore
from merlin.pool import CallLedger


def _write_minimal_pdf(path: Path, text: str) -> None:
    """Write a standards-compliant PDF 1.4 single-page file using pure stdlib."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(buf))


def _remove_db(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def _seed_workspace(ws: Path, cross_vol: Path) -> dict[str, Path]:
    if ws.exists():
        shutil.rmtree(ws)
    if cross_vol.exists():
        shutil.rmtree(cross_vol)
    nested = ws / "nested_q4"
    nested.mkdir(parents=True, exist_ok=True)
    cross_vol.mkdir(parents=True, exist_ok=True)

    budget_csv = nested / "merlin_winutil_budget.csv"
    budget_csv.write_text(
        "item,category,cost_usd\n"
        "Cloud Hosting,Infra,0.00\n"
        "LLM APIs,AI,0.00\n"
        "Everything CLI,Tools,0.00\n"
        "Chromium,Browser,0.00\n"
        "GitHub CI,CI,0.00\n",
        encoding="utf-8",
    )
    brief_pdf = nested / "merlin_winutil_brief.pdf"
    _write_minimal_pdf(
        brief_pdf,
        "MERLIN WinUtil PDF Brief: 20 benchmark tasks, $0.00 runtime cost, 150ms replay target.",
    )
    notes_txt = nested / "merlin_winutil_notes.txt"
    notes_txt.write_text("Synthetic MERLIN note for safe copy testing.\n", encoding="utf-8")
    move_src = ws / "merlin_winutil_move_me.txt"
    move_src.write_text("Synthetic cross-volume move payload.\n", encoding="utf-8")
    trash_src = ws / "merlin_winutil_trash_me.txt"
    trash_src.write_text("Synthetic quarantine delete payload.\n", encoding="utf-8")
    return {
        "nested": nested,
        "budget_csv": budget_csv,
        "brief_pdf": brief_pdf,
        "notes_txt": notes_txt,
        "backup_notes": ws / "backup_notes.txt",
        "move_src": move_src,
        "move_dst": cross_vol / "merlin_winutil_move_me.txt",
        "trash_src": trash_src,
    }


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(Path(".env"))

    local_app = os.getenv("LOCALAPPDATA", "")
    default_cross = (
        Path(local_app) / "merlin_winutil_crossvol"
        if local_app
        else Path("C:/merlin_winutil_crossvol")
    )
    parser = argparse.ArgumentParser(description="Run 5 safe Windows utility CLI prompt tests.")
    parser.add_argument("--workspace", type=Path, default=Path("artifacts/win_util_ws"))
    parser.add_argument("--cross-volume-dir", type=Path, default=default_cross)
    parser.add_argument("--out-dir", type=Path, default=Path("artifacts/win_util_runs"))
    parser.add_argument("--only", default="", help="Optional comma-separated case IDs.")
    parser.add_argument("--index-wait-s", type=float, default=2.0)
    parser.add_argument(
        "--report-md", type=Path, default=Path("docs/evidence/GM2/win_util_prompts.md")
    )
    parser.add_argument(
        "--report-json",
        type=Path,
        default=Path("docs/evidence/GM2/win_util_prompts_summary.json"),
    )
    args = parser.parse_args()

    ws = args.workspace.resolve()
    cross_vol = args.cross_volume_dir.resolve()
    seeded = _seed_workspace(ws, cross_vol)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    if args.index_wait_s > 0:
        time.sleep(args.index_wait_s)

    cases: list[tuple[str, str, str]] = [
        (
            "WIN-01",
            "es.search + fs.scan",
            f"Search the local index for merlin_winutil_budget.csv and scan folder "
            f"{seeded['nested']} with max_depth 1.",
        ),
        (
            "WIN-02",
            "es.search + pdf.extract + llm.summarize",
            f"Find merlin_winutil_brief.pdf using es.search, extract the PDF text from "
            f"{seeded['brief_pdf']}, and summarize the exact facts and numbers strictly "
            f"from the extracted PDF.",
        ),
        (
            "WIN-03",
            "xls.read + llm.summarize",
            f"Read the spreadsheet {seeded['budget_csv']} and summarize total cost and "
            f"categories strictly from the rows.",
        ),
        (
            "WIN-04",
            "fs.copy + Notepad UIA",
            f"Copy {seeded['notes_txt']} to {seeded['backup_notes']} with collision "
            f"auto_rename, focus Notepad, and type MERLIN Win-4 verified into Notepad.",
        ),
        (
            "WIN-05",
            "G1 fs.move (D->C) + G1 fs.delete (.merlin_trash)",
            f"Move {seeded['move_src']} to {seeded['move_dst']} and delete "
            f"{seeded['trash_src']} into quarantine.",
        ),
    ]

    wanted = {c.strip() for c in args.only.split(",") if c.strip()}
    selected = [c for c in cases if not wanted or c[0] in wanted]

    results: list[dict[str, object]] = []
    for cid, desc, prompt in selected:
        db_path = args.out_dir / f"{cid.lower()}.db"
        _remove_db(db_path)
        print("\n" + "=" * 72, flush=True)
        print(f"[{cid}] {desc}", flush=True)
        print(f"Prompt: {prompt}", flush=True)
        if cid == "WIN-05":
            print("OPERATOR ACTION: Press 'a' twice to approve G1 move and G1 delete.", flush=True)

        t0 = time.perf_counter()
        exit_code = cli_main(["run", "--live", "--db", str(db_path), "--task", prompt])
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if cid == "WIN-04":
            print("NOTE: Leaving Notepad open to preserve any user tabs.", flush=True)

        status = "UNKNOWN"
        steps_logged = 0
        gates_logged = 0
        llm_calls = 0
        inv1 = -1
        inv6 = False
        cost_usd = 0.0
        if db_path.exists():
            audit = AuditStore(db_path)
            runs = audit.list_runs(limit=1)
            if runs:
                rec = audit.get_run_record(runs[0].run_id)
                status = rec.status
                steps_logged = len(rec.steps)
                gates_logged = len(rec.gates)
                llm_calls = len(rec.llm_calls)
                inv6 = audit.verify_run_integrity(runs[0].run_id).valid
            inv1 = audit.count_ungated_irreversible()
            cost_usd = CallLedger(db_path).total_cost_usd()

        disk_ok = True
        if cid == "WIN-04":
            disk_ok = seeded["backup_notes"].is_file()
        elif cid == "WIN-05":
            trash_dir = Path(ws.anchor) / ".merlin_trash"
            disk_ok = (
                seeded["move_dst"].is_file()
                and not seeded["move_src"].exists()
                and not seeded["trash_src"].exists()
                and trash_dir.is_dir()
                and any(trash_dir.rglob("*"))
            )

        passed = exit_code == 0 and disk_ok and inv1 == 0 and inv6 and cost_usd == 0.0
        results.append(
            {
                "case_id": cid,
                "capability": desc,
                "exit_code": exit_code,
                "status": status,
                "disk_ok": disk_ok,
                "passed": passed,
                "steps_logged": steps_logged,
                "gates_logged": gates_logged,
                "llm_calls": llm_calls,
                "elapsed_ms": elapsed_ms,
                "inv1": inv1,
                "inv6": inv6,
                "cost_usd": cost_usd,
            }
        )
        print(
            f">>> [{cid}] {'PASS' if passed else 'FAIL'} | status={status} | disk_ok={disk_ok} "
            f"| steps={steps_logged} | gates={gates_logged} | llm={llm_calls} "
            f"| INV-1={inv1} | INV-6={inv6} | ${cost_usd:.2f}",
            flush=True,
        )

    passed_count = sum(1 for r in results if bool(r["passed"]))
    md_lines = [
        "# MERLIN Windows Utility NL Prompt Stress Suite",
        "",
        f"- **Passed:** `{passed_count}/{len(results)}`",
        f"- **Cross-volume:** `{ws.drive} -> {cross_vol.drive}`",
        "",
        "| Case | Capability | Status | Disk | Steps | Gates | LLM | INV-1 | INV-6 | Cost | Pass |",
        "|---|---|---|---|---:|---:|---:|---:|---|---:|---|",
    ]
    for r in results:
        md_lines.append(
            f"| `{r['case_id']}` | {r['capability']} | `{r['status']}` | {r['disk_ok']} | "
            f"{r['steps_logged']} | {r['gates_logged']} | {r['llm_calls']} | "
            f"{r['inv1']} | {r['inv6']} | ${float(str(r['cost_usd'])):.2f} | "
            f"{'PASS' if r['passed'] else 'FAIL'} |"
        )
    args.report_md.parent.mkdir(parents=True, exist_ok=True)
    args.report_md.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    args.report_json.parent.mkdir(parents=True, exist_ok=True)
    args.report_json.write_text(
        json.dumps({"passed": passed_count, "total": len(results), "results": results}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    print("\n" + "\n".join(md_lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())