"""CMPT-03 recall report across 10 hand-labeled tricky compact-state fixtures."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any

from merlin.core.compact import CompactPageState, render_compact_state


def evaluate_cmpt_fixtures(fixtures_dir: Path) -> dict[str, Any]:
    paths = sorted(fixtures_dir.glob("*.json"))
    if not paths:
        raise ValueError(f"No CMPT fixtures found in {fixtures_dir}")

    results: list[dict[str, Any]] = []
    total_expected = 0
    total_found = 0
    all_checks_ok = True

    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        state = CompactPageState.model_validate(payload["state"])
        max_tokens = int(payload.get("max_tokens", 6000))
        rendered = render_compact_state(state, max_tokens=max_tokens)
        expected: list[str] = list(payload.get("expected_labels", []))
        found = [lbl for lbl in expected if lbl in rendered.text]

        forbidden = [s for s in payload.get("forbidden_substrings", []) if s in rendered.text]
        meta_sub = payload.get("expected_meta_substring")
        meta_ok = (meta_sub in rendered.text) if meta_sub else True
        trunc_req = bool(payload.get("expect_truncated", False))
        trunc_ok = (rendered.truncated is True) if trunc_req else True
        cap_ok = rendered.token_count <= max_tokens

        passed = (
            len(found) == len(expected)
            and not forbidden
            and meta_ok
            and trunc_ok
            and cap_ok
        )
        if not passed:
            all_checks_ok = False

        total_expected += len(expected)
        total_found += len(found)
        results.append(
            {
                "name": str(payload["name"]),
                "expected": len(expected),
                "found": len(found),
                "recall": round(len(found) / len(expected), 4) if expected else 1.0,
                "tokens": rendered.token_count,
                "truncated": rendered.truncated,
                "meta_ok": meta_ok,
                "forbidden_hits": forbidden,
                "passed": passed,
            }
        )

    agg_recall = round(total_found / total_expected, 4) if total_expected else 1.0
    return {
        "fixture_count": len(results),
        "total_expected": total_expected,
        "total_found": total_found,
        "aggregate_recall": agg_recall,
        "all_checks_ok": all_checks_ok,
        "fixtures": results,
    }


def main(argv: list[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Compute CMPT-03 fixture recall report.")
    parser.add_argument("--fixtures-dir", type=Path, default=Path("tests/fixtures/cmpt"))
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = evaluate_cmpt_fixtures(args.fixtures_dir)
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    sys.stdout.write(rendered + "\n")
    return 0 if report["all_checks_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))