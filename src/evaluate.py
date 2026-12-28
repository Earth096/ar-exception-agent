"""Labelled eval for the triage core.

Accuracy alone is the wrong headline here. The number that decides whether
this can run unattended is the false auto-close rate: cases labelled as
exceptions that the triage marked matched. One of those writes off real
money silently. Automation rate (share auto-applied) only counts alongside
it. Counts are reported as cases and as invoice expectations separately:
a multi-invoice case carries more than one expectation.

Run: PYTHONPATH=src python3 -m evaluate examples/cases.jsonl
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import date
from typing import Any

from ar_agent import Invoice, triage


def load_cases(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def run_eval(cases: Sequence[dict[str, Any]]) -> dict[str, Any]:
    rows: list[dict[str, str]] = []
    for case in cases:
        invoices = [Invoice(**i) for i in case["invoices"]]
        paid_on = date.fromisoformat(case["paid_on"]) if case.get("paid_on") else None
        seen: set[str] = set()
        # Some cases replay an earlier remittance first (duplicate detection,
        # and checking a disputed remittance does not poison a clean one).
        for prior in case.get("prior", []):
            triage(invoices, prior, paid_on=paid_on, seen=seen)
        results = triage(invoices, case["email"], paid_on=paid_on, seen=seen)
        got = {r.invoice_id: r.status for r in results}
        for inv_id, expected in case["expected"].items():
            rows.append({"case": case["name"], "invoice": inv_id,
                         "expected": expected, "got": got.get(inv_id, "missing")})
    total = len(rows)
    correct = sum(r["expected"] == r["got"] for r in rows)
    false_close = [r for r in rows if r["got"] == "matched" and r["expected"] != "matched"]
    auto = sum(r["got"] == "matched" for r in rows)
    confusion = Counter((r["expected"], r["got"]) for r in rows if r["expected"] != r["got"])
    return {
        "cases": len(cases),
        "expectations": total,
        "accuracy": round(correct / total, 4) if total else 0,
        "automation_rate": round(auto / total, 4) if total else 0,
        "false_auto_close": len(false_close),
        "false_auto_close_cases": false_close,
        "errors": [{"expected": e, "got": g, "count": n}
                   for (e, g), n in sorted(confusion.items())],
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    path = args[0] if args else "examples/cases.jsonl"
    report = run_eval(load_cases(path))
    print(json.dumps(report, indent=2))
    # Gate: a false auto-close fails the run, accuracy alone does not save it.
    return 1 if report["false_auto_close"] else 0


if __name__ == "__main__":
    sys.exit(main())
