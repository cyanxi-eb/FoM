"""Tests for the extended FoM v0.8 ``limb_evolution`` eval suite."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from evals.runner import EXTENDED_SUITES, SUITES, run_all, run_suite

REPO_ROOT = Path(__file__).resolve().parents[1]


class LimbEvolutionEvalTests(unittest.TestCase):
    def test_baseline_suites_preserved_and_extended_registered(self):
        self.assertEqual(
            SUITES,
            ("reconcile_hard", "tool_scale", "troubleshoot", "epoch_gc_bench"),
        )
        self.assertIn("limb_evolution", EXTENDED_SUITES)

    def test_limb_evolution_suite_passes_with_honest_null_metrics(self):
        rep = run_suite("limb_evolution", mode="offline", save_report=False)
        self.assertTrue(rep["passed"], json.dumps(rep, ensure_ascii=False, indent=2))
        self.assertEqual(rep["score"], 1.0)
        self.assertEqual(len(rep["cases"]), 6)
        for key in ("input_tokens", "cached_tokens", "output_tokens", "cost_usd"):
            self.assertIsNone(rep["metrics"][key])
        case_map = {c["id"]: c for c in rep["cases"]}
        self.assertTrue(case_map["forged_xlsx_csv_tool_closed_loop"]["detail"]["lying_readonly_rejected"])
        self.assertTrue(case_map["forged_xlsx_csv_tool_closed_loop"]["detail"]["tamper_blocked"])
        self.assertTrue(case_map["live_epoch_gc_real_subtraction"]["detail"]["rhs_protected"])
        self.assertLess(case_map["live_epoch_gc_real_subtraction"]["detail"]["rollback_elapsed_s"], 1.0)

    def test_run_all_default_vs_extended(self):
        expected_total = len(SUITES) + len(EXTENDED_SUITES)
        with tempfile.TemporaryDirectory() as td:
            base = run_all(mode="offline", report_dir=td, save_report=True)
            self.assertEqual(base["suite_count"], len(SUITES))
            self.assertTrue(base["passed"])
            ext = run_all(mode="offline", report_dir=td, save_report=True, include_extended=True)
            self.assertEqual(ext["suite_count"], expected_total)
            self.assertEqual(ext["passed_suites"], expected_total)
            self.assertEqual(ext["avg_score"], 1.0)
            self.assertTrue(ext["passed"])

    def test_cli_extended_no_save(self):
        expected_total = len(SUITES) + len(EXTENDED_SUITES)
        proc = subprocess.run(
            [sys.executable, "-m", "evals.runner", "--suite", "extended", "--no-save"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["suite_count"], expected_total)
        self.assertEqual(payload["avg_score"], 1.0)


if __name__ == "__main__":
    unittest.main()
