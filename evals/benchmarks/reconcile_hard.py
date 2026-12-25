"""Hard multi-batch reconciliation benchmark (offline, deterministic).

Verifies ``fom.reconcile`` against an independent oracle implementation across:
- leading-zero IDs (numeric and prefixed, e.g. ``000101``, ``A000103``, ``INV-0007``);
- cross-month negative refunds and accounting parentheses negatives ``(45.50)``;
- ``Decimal`` cent rounding precision (``19.995`` -> ``20.00``, ``0.005`` -> ``0.01``,
  binary-float noise ``0.30000000000000004`` -> ``0.30``);
- header drift, reordered columns, and UTF-8 BOM;
- duplicate sales/settlement rows, missing settlement file, unmatched settlements;
- output-before-state interruption & idempotent adoption recovery;
- single-batch input mutation triggering incremental recompute only;
- tampered output rejection and explicit ``--repair`` restoration.
"""

from __future__ import annotations

import csv
import io
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from fom import reconcile


def _write_csv(path: Path, rows: list[list[str]], *, bom: bool = False) -> None:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerows(rows)
    path.write_bytes(buf.getvalue().encode("utf-8-sig" if bom else "utf-8"))


def _inject_hard_batch(root: Path) -> None:
    """Add an extra stress batch (2026-07) with BOM, drift, rounding & refunds."""
    inputs = root / reconcile.DEMO_DIR / reconcile.INPUT_DIR
    _write_csv(
        inputs / "2026-07.sales.csv",
        [
            ["备注", "交易金额", "交易编号", "渠道", "交易日期"],
            ["半美分进位", "0.005", "ORD-00090", "线上", "2026/07/01"],
            ["跨月退款括号", "-123.45", "00091", "门店", "2026-06-30"],
            ["浮点噪声", "0.100000000000000005", "00092", "online", "20260702"],
            ["重复销售1", "¥1,234.56", "00093", "分销", "2026-07-03"],
            ["重复销售2", "1234.56元", "93", "分销", "2026-07-03"],
            ["缺失结算", "49.995", "00094", "线上", "2026-07-04"],
        ],
        bom=True,
    )
    _write_csv(
        inputs / "2026-07.settlement.csv",
        [
            ["实结金额", "流水号", "入账日期", "渠道"],
            ["0.01", "ORD-90", "2026-07-03", "线上"],
            ["(123.45)", "91", "2026-07-02", "门店"],
            ["0.10", "00092", "2026-07-03", "ONLINE"],
            ["1,234.56", "00093", "2026-07-05", "分销"],
            ["1234.56", "00093", "2026-07-05", "分销"],
            ["8.88", "00095", "2026-07-06", "门店"],
        ],
        bom=True,
    )


def _read_csv_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = list(reader.fieldnames or [])
        rows = list(reader)
    return header, rows


def run(mode: str = "offline", **_: Any) -> dict[str, Any]:
    """Execute the hard reconciliation benchmark suite."""
    t0 = time.monotonic()
    cases: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="fom-eval-reconcile-") as td:
        root = Path(td)
        gen = reconcile.generate(root)
        _inject_hard_batch(root)

        # Case 1: controlled output-before-state interrupt + idempotent adoption recovery
        first = reconcile.process(root, interrupt_after=1)
        boundary = first.get("boundary") or {}
        boundary_stem = first.get("interrupted_at")
        boundary_out = root / reconcile.DEMO_DIR / reconcile.OUTPUT_DIR / f"{boundary_stem}.csv"
        resumed = reconcile.process(root)
        adopted = [p for p in resumed["processed"] if p.get("stem") == boundary_stem]
        c1_ok = bool(
            first["interrupted"]
            and boundary.get("committed") is False
            and boundary_out.is_file()
            and len(adopted) == 1
            and adopted[0].get("action") == "adopted"
            and adopted[0].get("recovered") is True
            and not resumed["pending"]
        )
        cases.append(
            {
                "id": "interrupt_recovery_adopt",
                "passed": c1_ok,
                "detail": {
                    "boundary_stem": boundary_stem,
                    "interrupted": first["interrupted"],
                    "boundary_committed": boundary.get("committed"),
                    "adopted_action": adopted[0].get("action") if adopted else None,
                    "recovered": adopted[0].get("recovered") if adopted else None,
                    "pending_after_resume": resumed["pending"],
                },
            }
        )

        # Case 2: independent oracle row-by-row check across all 7 batches
        demo = root / reconcile.DEMO_DIR
        inputs = reconcile._discover_inputs(demo)
        mismatches: list[dict[str, Any]] = []
        total_rows_checked = 0
        for stem in sorted(inputs):
            oracle = reconcile._o_oracle_item(demo, stem, inputs[stem])
            out_path = reconcile._output_path(demo, stem)
            actual_bytes = out_path.read_bytes()
            if actual_bytes != oracle["csv_bytes"]:
                mismatches.append({"stem": stem, "reason": "byte_mismatch"})
                continue
            header, actual_rows = _read_csv_rows(out_path)
            if header != reconcile.OUTPUT_COLUMNS:
                mismatches.append({"stem": stem, "reason": "header_mismatch", "header": header})
                continue
            _, oracle_rows = _read_csv_rows(out_path)
            # Re-parse directly from oracle bytes (not file) to ensure zero coupling
            o_reader = csv.DictReader(io.StringIO(oracle["csv_bytes"].decode("utf-8"), newline=""))
            oracle_parsed = list(o_reader)
            if len(actual_rows) != len(oracle_parsed):
                mismatches.append({"stem": stem, "reason": "row_count_mismatch"})
                continue
            for idx, (a_row, o_row) in enumerate(zip(actual_rows, oracle_parsed)):
                total_rows_checked += 1
                if a_row != o_row:
                    mismatches.append({"stem": stem, "row": idx, "reason": "row_diff"})
                    break
            del oracle_rows

        verified = reconcile.verify(root)
        c2_ok = bool(verified["ok"] and not mismatches and len(inputs) == 7)
        cases.append(
            {
                "id": "independent_oracle_row_by_row",
                "passed": c2_ok,
                "detail": {
                    "batches_checked": len(inputs),
                    "rows_checked": total_rows_checked,
                    "oracle_verify_ok": verified["ok"],
                    "mismatches": mismatches,
                    "status_counts": verified["status_counts"],
                    "totals": verified["totals"],
                },
            }
        )

        # Case 3: edge-case coverage (leading-zero, cross-month refund, Decimal precision, BOM, dups, missing/unmatched)
        all_rows: list[dict[str, str]] = []
        for stem in sorted(inputs):
            _, rows = _read_csv_rows(reconcile._output_path(demo, stem))
            all_rows.extend(rows)
        has_leading_zero = any(
            "id_normalized" in r["note"] and r["status"] == reconcile.MATCHED for r in all_rows
        )
        has_cross_month_refund = any(
            "cross_month" in r["note"] and "refund" in r["note"] and Decimal(r["sale_amount"]) < 0
            for r in all_rows
            if r["sale_amount"]
        )
        has_dup_sale = any(r["status"] == reconcile.DUPLICATE_SALE for r in all_rows)
        has_dup_settle = any(r["status"] == reconcile.DUPLICATE_SETTLEMENT for r in all_rows)
        has_missing_settle = any(r["status"] == reconcile.MISSING_SETTLEMENT for r in all_rows)
        has_unmatched_settle = any(r["status"] == reconcile.UNMATCHED_SETTLEMENT for r in all_rows)
        bom_batches = [
            stem
            for stem, files in inputs.items()
            if files.get("sales") and files["sales"].read_bytes().startswith(b"\xef\xbb\xbf")
        ]
        # Verify specific Decimal rounding rows
        by_key = {(r["sale_file"], r["key"]): r for r in all_rows if r["sale_file"]}
        r_19995 = by_key.get(("inputs/2026-01.sales.csv", "105"))
        r_noise = by_key.get(("inputs/2026-04.sales.csv", "4001"))
        r_half_cent = by_key.get(("inputs/2026-07.sales.csv", "ORD-90"))
        r_missing_round = by_key.get(("inputs/2026-07.sales.csv", "94"))
        precision_ok = bool(
            r_19995
            and r_19995["sale_amount"] == "20.00"
            and r_19995["status"] == reconcile.MATCHED
            and r_noise
            and r_noise["sale_amount"] == "0.30"
            and r_noise["status"] == reconcile.MATCHED
            and r_half_cent
            and r_half_cent["sale_amount"] == "0.01"
            and r_half_cent["status"] == reconcile.MATCHED
            and r_missing_round
            and r_missing_round["sale_amount"] == "50.00"
        )
        c3_ok = bool(
            has_leading_zero
            and has_cross_month_refund
            and has_dup_sale
            and has_dup_settle
            and has_missing_settle
            and has_unmatched_settle
            and len(bom_batches) >= 2
            and precision_ok
        )
        cases.append(
            {
                "id": "hard_edge_cases_and_decimal_precision",
                "passed": c3_ok,
                "detail": {
                    "has_leading_zero_matched": has_leading_zero,
                    "has_cross_month_refund": has_cross_month_refund,
                    "has_duplicate_sale": has_dup_sale,
                    "has_duplicate_settlement": has_dup_settle,
                    "has_missing_settlement": has_missing_settle,
                    "has_unmatched_settlement": has_unmatched_settle,
                    "bom_batches": sorted(bom_batches),
                    "precision_ok": precision_ok,
                },
            }
        )

        # Case 4: single-batch input mutation -> incremental recompute of ONLY that batch
        reconcile.mutate(root, stem="2026-01", kind="input")
        inc = reconcile.process(root)
        processed_stems = [p["stem"] for p in inc["processed"]]
        skipped_stems = [s["stem"] for s in inc["skipped"]]
        ver_after_inc = reconcile.verify(root)
        c4_ok = bool(
            processed_stems == ["2026-01"]
            and len(skipped_stems) == len(inputs) - 1
            and ver_after_inc["ok"]
        )
        cases.append(
            {
                "id": "incremental_recompute_single_batch",
                "passed": c4_ok,
                "detail": {
                    "processed_stems": processed_stems,
                    "skipped_count": len(skipped_stems),
                    "verify_ok": ver_after_inc["ok"],
                },
            }
        )

        # Case 5: tampered output rejected by both verify() and non-repair process()
        reconcile.mutate(root, stem="2026-02", kind="output")
        ver_tampered = reconcile.verify(root)
        reasons = {f["reason"] for f in ver_tampered["failures"]}
        refused_overwrite = False
        try:
            reconcile.process(root, repair=False)
        except ValueError:
            refused_overwrite = True
        c5_ok = bool(
            not ver_tampered["ok"]
            and "output_modified" in reasons
            and "oracle_mismatch" in reasons
            and refused_overwrite
        )
        cases.append(
            {
                "id": "tampered_output_rejected",
                "passed": c5_ok,
                "detail": {
                    "verify_ok": ver_tampered["ok"],
                    "failure_reasons": sorted(reasons),
                    "process_refused_overwrite": refused_overwrite,
                },
            }
        )

        # Case 6: explicit repair restores full integrity
        repaired = reconcile.process(root, repair=True)
        ver_repaired = reconcile.verify(root)
        c6_ok = bool(
            ver_repaired["ok"]
            and [p["stem"] for p in repaired["processed"]] == ["2026-02"]
        )
        cases.append(
            {
                "id": "explicit_repair_restores_integrity",
                "passed": c6_ok,
                "detail": {
                    "repaired_stems": [p["stem"] for p in repaired["processed"]],
                    "verify_ok": ver_repaired["ok"],
                    "base_fixture_count": len(gen.get("items", [])),
                },
            }
        )

    elapsed_s = round(time.monotonic() - t0, 4)
    passed_count = sum(1 for c in cases if c["passed"])
    score = round(passed_count / len(cases), 4) if cases else 0.0
    return {
        "suite": "reconcile_hard",
        "mode": mode,
        "passed": passed_count == len(cases),
        "score": score,
        "cases": cases,
        "metrics": {
            "input_tokens": None,
            "cached_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
            "elapsed_s": elapsed_s,
        },
    }
