"""Tests for FoM v0.5 Track E: behavioral eval harness, 4 suites & quality gate."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from evals import SUITES, run_all, run_suite
from scripts import check_all

REPO_ROOT = Path(__file__).resolve().parents[1]


class EvalRunnerAndSchemaTests(unittest.TestCase):
    def _assert_report_schema(self, report: dict, expected_suite: str) -> None:
        self.assertEqual(report["suite"], expected_suite)
        self.assertIn("timestamp", report)
        self.assertTrue(report["timestamp"].endswith("Z"))
        self.assertEqual(report["mode"], "offline")
        self.assertIsInstance(report["passed"], bool)
        self.assertIsInstance(report["score"], float)
        self.assertGreaterEqual(report["score"], 0.0)
        self.assertLessEqual(report["score"], 1.0)
        self.assertIsInstance(report["cases"], list)
        self.assertGreater(len(report["cases"]), 0)
        for case in report["cases"]:
            self.assertIn("id", case)
            self.assertIsInstance(case["passed"], bool)
            self.assertIsInstance(case["detail"], dict)

        metrics = report["metrics"]
        for key in ("input_tokens", "cached_tokens", "output_tokens", "cost_usd"):
            self.assertIn(key, metrics)
            self.assertIsNone(metrics[key], f"offline {key} must be honest null")
        self.assertIsInstance(metrics["elapsed_s"], (int, float))
        self.assertGreaterEqual(metrics["elapsed_s"], 0.0)

    def test_all_suites_registered_and_pass_offline(self):
        self.assertEqual(
            SUITES,
            ("reconcile_hard", "tool_scale", "troubleshoot", "epoch_gc_bench"),
        )
        with tempfile.TemporaryDirectory() as td:
            agg = run_all(mode="offline", report_dir=td, save_report=True)
            self.assertTrue(agg["passed"])
            self.assertEqual(agg["passed_suites"], 4)
            self.assertEqual(agg["suite_count"], 4)
            self.assertEqual(agg["avg_score"], 1.0)
            written = sorted(Path(td).glob("*.json"))
            self.assertEqual(len(written), 4)
            for suite_report in agg["suites"]:
                self._assert_report_schema(suite_report, suite_report["suite"])
                self.assertTrue(suite_report["passed"])
                rp = Path(suite_report["report_path"])
                self.assertTrue(rp.is_file())
                on_disk = json.loads(rp.read_text(encoding="utf-8"))
                self._assert_report_schema(on_disk, suite_report["suite"])
                # Ensure JSON keeps honest null (not 0) for token/cost fields
                self.assertIsNone(on_disk["metrics"]["cost_usd"])
                self.assertIsNone(on_disk["metrics"]["input_tokens"])

    def test_unknown_suite_and_mode_rejected(self):
        with self.assertRaises(ValueError):
            run_suite("nonexistent_suite", save_report=False)
        with self.assertRaises(ValueError):
            run_suite("reconcile_hard", mode="invalid", save_report=False)

    def test_cli_single_suite_writes_report(self):
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "evals.runner",
                    "--suite",
                    "epoch_gc_bench",
                    "--report-dir",
                    td,
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self._assert_report_schema(payload, "epoch_gc_bench")
            self.assertTrue(payload["passed"])
            self.assertEqual(len(list(Path(td).glob("epoch_gc_bench-*.json"))), 1)


class BenchmarkDetailTests(unittest.TestCase):
    def test_reconcile_hard_cases(self):
        rep = run_suite("reconcile_hard", save_report=False)
        self.assertTrue(rep["passed"])
        case_map = {c["id"]: c for c in rep["cases"]}
        self.assertEqual(case_map["independent_oracle_row_by_row"]["detail"]["batches_checked"], 7)
        self.assertTrue(case_map["hard_edge_cases_and_decimal_precision"]["detail"]["precision_ok"])
        self.assertEqual(
            case_map["incremental_recompute_single_batch"]["detail"]["processed_stems"],
            ["2026-01"],
        )
        self.assertTrue(case_map["tampered_output_rejected"]["detail"]["process_refused_overwrite"])

    def test_tool_scale_5_vs_120_and_static_prefix(self):
        rep = run_suite("tool_scale", save_report=False)
        self.assertTrue(rep["passed"])
        case_map = {c["id"]: c for c in rep["cases"]}
        self.assertEqual(case_map["baseline_5_tools_recall"]["detail"]["eligible_tools"], 5)
        self.assertEqual(case_map["scale_120_tools_recall_at_5"]["detail"]["eligible_tools"], 120)
        self.assertGreaterEqual(
            case_map["scale_120_tools_recall_at_5"]["detail"]["all_recall_at_5"], 0.9
        )
        prefix = case_map["static_5_primitive_prefix_stability"]["detail"]
        self.assertEqual(prefix["primitive_count_at_5_tools"], 5)
        self.assertEqual(prefix["primitive_count_at_120_tools"], 5)
        self.assertLessEqual(prefix["context_chars_at_120"], 900)

    def test_troubleshoot_custom_exec_fn_and_usage_passthrough(self):
        from evals.benchmarks import troubleshoot

        def custom_fixer(project_root: Path, defects: list[dict[str, str]]) -> dict:
            res = troubleshoot._offline_patch_fn(project_root, defects)
            res["usage"] = {
                "input_tokens": 1200,
                "cached_tokens": 800,
                "output_tokens": 300,
                "cost_usd": 0.015,
            }
            return res

        rep = run_suite("troubleshoot", mode="live", exec_fn=custom_fixer, save_report=False)
        self.assertTrue(rep["passed"])
        self.assertEqual(rep["metrics"]["input_tokens"], 1200)
        self.assertEqual(rep["metrics"]["cached_tokens"], 800)
        self.assertEqual(rep["metrics"]["output_tokens"], 300)
        self.assertAlmostEqual(rep["metrics"]["cost_usd"], 0.015)

    def test_epoch_gc_protects_redlines_and_restores(self):
        rep = run_suite("epoch_gc_bench", save_report=False)
        self.assertTrue(rep["passed"])
        case_map = {c["id"]: c for c in rep["cases"]}
        plan = case_map["epoch_gc_plan_classification"]["detail"]
        self.assertEqual(len(plan["retire_candidates"]), 4)
        self.assertEqual(len(plan["protected"]), 2)
        self.assertIn("env-es-exe-path", plan["keep"])
        self.assertIn("mw-win-path-quote", plan["keep"])
        self.assertIn("mw-large-diff-chunk", plan["keep"])
        self.assertTrue(case_map["rare_high_stakes_hard_protected"]["detail"]["permission_error_raised"])
        self.assertLess(case_map["fast_rollback_restore"]["detail"]["rollback_elapsed_s"], 1.0)


class QualityGateHelperTests(unittest.TestCase):
    def test_fom_top_level_count_check(self):
        res = check_all._check_fom_top_level()
        self.assertTrue(res["passed"], f"Expected 16 top-level .py files, got: {res}")
        self.assertEqual(res["actual"], 16)

    def test_releases_integrity_check(self):
        res = check_all._check_releases_intact()
        self.assertTrue(res["passed"], f"releases integrity failed: {res}")
        self.assertTrue(res["git_clean"])
        self.assertEqual(res["missing_items"], [])


if __name__ == "__main__":
    unittest.main()
