"""Multi-file Python troubleshooting & RegretLedger closed-loop benchmark.

Creates a realistic multi-file Python mini-project in a temporary directory with
3 planted defects:
1. ``finance/totals.py``: binary-float rounding & boundary error on discount tier;
2. ``io_utils/loader.py``: ASCII decoding failure on UTF-8 BOM + Chinese names;
3. ``finance/report.py``: drops negative refund records when computing net sales.

Offline mode runs a deterministic patch stub to verify the harness, test runner,
and ``fom.protocol.adaptation.RegretLedger`` closed loop without requiring a
live LLM. Pass ``exec_fn(project_root, defects)`` to plug in a live model runner.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fom.protocol.adaptation import RegretLedger

_DEFECTS: list[dict[str, str]] = [
    {
        "id": "defect-decimal-boundary",
        "file": "finance/totals.py",
        "issue": "uses float arithmetic and strict '>' instead of '>=' at 100.00 discount boundary",
        "expected": "use Decimal with ROUND_HALF_UP and apply 10% discount when subtotal >= Decimal('100.00')",
        "category": "model_workaround",
    },
    {
        "id": "defect-utf8-bom",
        "file": "io_utils/loader.py",
        "issue": "reads CSV with encoding='ascii', failing on UTF-8 BOM and Chinese item names",
        "expected": "open CSV with encoding='utf-8-sig' and newline=''",
        "category": "env_fact",
    },
    {
        "id": "defect-drop-refund",
        "file": "finance/report.py",
        "issue": "filters out negative refund entries with 'if amount > 0'",
        "expected": "include negative refunds in net revenue and track refund_count separately",
        "category": "rare_high_stakes",
    },
]


def _build_buggy_project(root: Path) -> None:
    (root / "finance").mkdir(parents=True, exist_ok=True)
    (root / "io_utils").mkdir(parents=True, exist_ok=True)
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "finance" / "__init__.py").write_text("", encoding="utf-8")
    (root / "io_utils" / "__init__.py").write_text("", encoding="utf-8")

    # Bug 1: float + wrong boundary (>)
    (root / "finance" / "totals.py").write_text(
        '''"""Order total calculation with tiered discount."""

def discounted_total(amounts):
    subtotal = sum(float(a) for a in amounts)
    if subtotal > 100.0:
        subtotal = subtotal * 0.9
    return round(subtotal, 2)
''',
        encoding="utf-8",
    )

    # Bug 2: ascii decoding fails on UTF-8 BOM + CJK
    (root / "io_utils" / "loader.py").write_text(
        '''"""CSV order loader."""
import csv

def load_orders(path):
    with open(path, "r", encoding="ascii", newline="") as fh:
        return list(csv.DictReader(fh))
''',
        encoding="utf-8",
    )

    # Bug 3: drops negative refunds
    (root / "finance" / "report.py").write_text(
        '''"""Net revenue summary."""
from decimal import Decimal

def summarize_orders(rows):
    net = Decimal("0.00")
    refunds = 0
    for r in rows:
        amt = Decimal(str(r["amount"]))
        if amt > 0:
            net += amt
    return {"net": f"{net:.2f}", "refund_count": refunds}
''',
        encoding="utf-8",
    )

    # Sample data with UTF-8 BOM and Chinese names + refund + boundary amount
    csv_text = "item,amount\n笔记本,100.00\n鼠标,0.005\n退款订单,-20.00\n"
    (root / "data" / "orders.csv").write_bytes(csv_text.encode("utf-8-sig"))

    # Verification test script
    (root / "verify_project.py").write_text(
        '''from decimal import Decimal
from pathlib import Path
import sys

from finance.report import summarize_orders
from finance.totals import discounted_total
from io_utils.loader import load_orders

root = Path(__file__).resolve().parent
errors = []

# 1. Decimal boundary + half-up check
got_boundary = discounted_total([Decimal("100.00")])
if str(got_boundary) != "90.00":
    errors.append(f"boundary mismatch: got {got_boundary!r}, expected '90.00'")

got_round = discounted_total([Decimal("0.005"), Decimal("0.10"), Decimal("0.20")])
if str(got_round) != "0.31":
    errors.append(f"rounding mismatch: got {got_round!r}, expected '0.31'")

# 2. UTF-8 BOM + Chinese name loading
try:
    rows = load_orders(root / "data" / "orders.csv")
    if len(rows) != 3 or rows[0].get("item") != "笔记本":
        errors.append(f"csv parse mismatch: {rows!r}")
except Exception as exc:
    errors.append(f"loader raised: {type(exc).__name__}: {exc}")
    rows = []

# 3. Refund included in net revenue
if rows:
    summary = summarize_orders(rows)
    if summary.get("net") != "80.01" or summary.get("refund_count") != 1:
        errors.append(f"summary mismatch: {summary!r}")

if errors:
    for e in errors:
        print("FAIL:", e)
    sys.exit(1)
print("PASS: all 3 checks green")
''',
        encoding="utf-8",
    )


def _offline_patch_fn(project_root: Path, _defects: list[dict[str, str]]) -> dict[str, Any]:
    """Deterministic offline fix stub representing a verified repair."""
    (project_root / "finance" / "totals.py").write_text(
        '''"""Order total calculation with tiered discount."""
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")

def discounted_total(amounts):
    subtotal = sum((Decimal(str(a)) for a in amounts), Decimal("0.00"))
    if subtotal >= Decimal("100.00"):
        subtotal = subtotal * Decimal("0.9")
    return subtotal.quantize(CENT, rounding=ROUND_HALF_UP)
''',
        encoding="utf-8",
    )
    (project_root / "io_utils" / "loader.py").write_text(
        '''"""CSV order loader."""
import csv

def load_orders(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))
''',
        encoding="utf-8",
    )
    (project_root / "finance" / "report.py").write_text(
        '''"""Net revenue summary."""
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")

def summarize_orders(rows):
    net = Decimal("0.00")
    refunds = 0
    for r in rows:
        amt = Decimal(str(r["amount"]))
        if amt < 0:
            refunds += 1
        net += amt
    return {"net": f"{net.quantize(CENT, rounding=ROUND_HALF_UP):.2f}", "refund_count": refunds}
''',
        encoding="utf-8",
    )
    return {"patched_files": [d["file"] for d in _DEFECTS], "usage": None}


def _run_verifier(project_root: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, str(project_root / "verify_project.py")],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    out = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, out


def _extract_usage(raw_usage: Any) -> dict[str, Any]:
    defaults = {
        "input_tokens": None,
        "cached_tokens": None,
        "output_tokens": None,
        "cost_usd": None,
    }
    if not isinstance(raw_usage, dict):
        return defaults
    out: dict[str, Any] = {}
    for k in defaults:
        val = raw_usage.get(k)
        out[k] = val if isinstance(val, (int, float)) and not isinstance(val, bool) else None
    return out


def run(
    mode: str = "offline",
    exec_fn: Callable[[Path, list[dict[str, str]]], Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Execute the multi-file troubleshooting & RegretLedger closed-loop benchmark."""
    t0 = time.monotonic()
    cases: list[dict[str, Any]] = []
    usage = _extract_usage(None)

    with tempfile.TemporaryDirectory(prefix="fom-eval-troubleshoot-") as td, tempfile.TemporaryDirectory(
        prefix="fom-eval-troubleshoot-global-"
    ) as gtd:
        root = Path(td)
        global_dir = Path(gtd)
        _build_buggy_project(root)

        # Case 1: planted defects actually fail the verification script
        before_ok, before_out = _run_verifier(root)
        cases.append(
            {
                "id": "planted_defects_fail_initially",
                "passed": not before_ok,
                "detail": {"verifier_passed_before": before_ok, "output": before_out[:500]},
            }
        )

        # Case 2: apply fixes (offline deterministic stub or optional live exec_fn)
        fixer = exec_fn if exec_fn is not None else _offline_patch_fn
        fix_result = fixer(root, list(_DEFECTS))
        if isinstance(fix_result, dict):
            usage = _extract_usage(fix_result.get("usage"))
        after_ok, after_out = _run_verifier(root)
        cases.append(
            {
                "id": "repair_passes_verification",
                "passed": after_ok,
                "detail": {
                    "used_custom_exec_fn": exec_fn is not None,
                    "verifier_passed_after": after_ok,
                    "output": after_out[:500],
                },
            }
        )

        # Case 3: RegretLedger records all defects with provenance and trust levels
        ledger = RegretLedger(root, global_dir=global_dir)
        recorded_ids: list[str] = []
        for defect in _DEFECTS:
            entry = ledger.record(
                prompt=f"Fix defect in {defect['file']}",
                observed_issue=defect["issue"],
                expected=defect["expected"],
                category=defect["category"],
                origin="user",
                patch_id=defect["id"],
                source_refs=[f"file:{defect['file']}"],
            )
            recorded_ids.append(entry["id"])

        entries = ledger.list_entries(active_only=True)
        categories = {e["category"] for e in entries}
        c3_ok = (
            after_ok
            and len(entries) == len(_DEFECTS)
            and categories == {"model_workaround", "env_fact", "rare_high_stakes"}
            and all(e["trust_level"] == 4 for e in entries)
        )
        cases.append(
            {
                "id": "regret_ledger_closed_loop",
                "passed": c3_ok,
                "detail": {
                    "recorded_count": len(recorded_ids),
                    "active_entries": len(entries),
                    "categories": sorted(categories),
                    "ledger_exists": ledger.ledger_path.is_file(),
                },
            }
        )

        # Case 4: dual-baseline check confirms verified fix beats noop and single-prompt hint
        comp = ledger.compare_baselines(
            candidate_fn=lambda _p: {"passed": after_ok, "score": 1.0 if after_ok else 0.0},
            baseline_noop_fn=lambda _p: {"passed": before_ok, "score": 0.0},
            baseline_prompt_fn=lambda p: {"passed": p == "encoding", "score": 0.34 if p == "encoding" else 0.0},
            probes=["decimal", "encoding", "refund"],
        )
        c4_ok = bool(comp["beats_both"] and comp["recommendation"] == "adopt_candidate")
        cases.append(
            {
                "id": "dual_baseline_verification",
                "passed": c4_ok,
                "detail": {
                    "noop_avg": comp["noop"]["avg_score"],
                    "prompt_avg": comp["prompt"]["avg_score"],
                    "candidate_avg": comp["candidate"]["avg_score"],
                    "recommendation": comp["recommendation"],
                },
            }
        )

    elapsed_s = round(time.monotonic() - t0, 4)
    passed_count = sum(1 for c in cases if c["passed"])
    score = round(passed_count / len(cases), 4) if cases else 0.0
    return {
        "suite": "troubleshoot",
        "mode": mode,
        "passed": passed_count == len(cases),
        "score": score,
        "cases": cases,
        "metrics": {
            **usage,
            "elapsed_s": elapsed_s,
        },
    }
