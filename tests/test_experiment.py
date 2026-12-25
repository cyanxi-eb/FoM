"""Tests for the optional offline Lab experiment module."""

import argparse
import json
import tempfile
import unittest
from pathlib import Path

from fom import experiment


def _build_parser(root: Path):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=root)
    subparsers = parser.add_subparsers(dest="command", required=True)
    experiment.register(subparsers)
    return parser


def _run_cli(root: Path, *extra: str) -> dict:
    parser = _build_parser(root)
    args = parser.parse_args(["experiment", "rank", *extra])
    return args.func(args)


def _strip_timing(value):
    timing_keys = {"training_ms", "inference_ms_per_query"}
    if isinstance(value, dict):
        return {k: _strip_timing(v) for k, v in value.items() if k not in timing_keys}
    if isinstance(value, list):
        return [_strip_timing(v) for v in value]
    return value


class ExperimentRankTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp_root = Path(cls._tmp.name)
        cls.report_root = cls.tmp_root / "with_report"
        cls.no_report_root = cls.tmp_root / "no_report"
        cls.alt_root = cls.tmp_root / "alt_seed"
        for path in (cls.report_root, cls.no_report_root, cls.alt_root):
            path.mkdir()
        cls.result = _run_cli(cls.report_root)
        cls.result_again = _run_cli(cls.no_report_root, "--no-report")
        cls.alt_result = _run_cli(cls.alt_root, "--seed", "7", "--no-report")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_cli_returns_json_serializable_result_and_writes_report(self):
        result = self.result
        json.dumps(result, ensure_ascii=False)
        self.assertEqual(result["command"], "experiment rank")
        self.assertTrue(result["synthetic"])
        self.assertEqual(result["dataset"]["candidates"], experiment.CANDIDATE_IDS)
        self.assertEqual(result["dataset"]["candidate_count"], len(experiment.TOOLS))

        report = result["report"]
        self.assertTrue(report["written"])
        report_path = Path(report["path"])
        self.assertEqual(report_path.parent, self.report_root / ".fom")
        self.assertTrue(report_path.exists())
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], experiment.REPORT_SCHEMA)
        self.assertEqual(payload["dataset"], result["dataset"])
        self.assertEqual(payload["methods"], result["methods"])
        self.assertNotIn("report", payload)

    def test_no_report_flag_skips_export(self):
        result = self.result_again
        self.assertEqual(result["report"], {"written": False, "path": None})
        self.assertFalse((self.no_report_root / ".fom" / "experiment-report.json").exists())

    def test_generated_queries_are_multilingual_and_split_by_family(self):
        queries = experiment.generate_queries(experiment.DEFAULT_SEED)
        self.assertEqual(len(queries), len(experiment.FAMILIES) * 6)
        self.assertEqual(len({q["id"] for q in queries}), len(queries))

        families = {q["family"] for q in queries}
        dev_families = {q["family"] for q in queries if q["split"] == "dev"}
        holdout_families = {q["family"] for q in queries if q["split"] == "holdout"}
        self.assertEqual(families, dev_families | holdout_families)
        self.assertFalse(dev_families & holdout_families)

        for q in queries:
            self.assertIn(q["tool"], experiment.CANDIDATE_IDS)
            self.assertIn(q["lang"], {"zh", "en"})
            self.assertTrue(q["text"].strip())
        self.assertEqual({q["lang"] for q in queries if q["split"] == "dev"}, {"zh", "en"})
        self.assertEqual({q["lang"] for q in queries if q["split"] == "holdout"}, {"zh", "en"})
        # Every candidate tool is represented in both splits.
        for tool_id in experiment.CANDIDATE_IDS:
            self.assertIn(tool_id, {q["tool"] for q in queries if q["split"] == "dev"})
            self.assertIn(tool_id, {q["tool"] for q in queries if q["split"] == "holdout"})

        # Same seed is identical; another seed changes some surface queries.
        self.assertEqual(queries, experiment.generate_queries(experiment.DEFAULT_SEED))
        other = experiment.generate_queries(7)
        self.assertEqual([q["id"] for q in queries], [q["id"] for q in other])
        self.assertNotEqual([q["text"] for q in queries], [q["text"] for q in other])

    def test_methods_have_valid_accuracy_and_cost_fields(self):
        result = self.result
        dataset = result["dataset"]
        expected_methods = {
            "fixed_order",
            "lexical_tfidf",
            "handwritten_scoring",
            "direct_params",
            "fit_zero",
            "fit_prior",
        }
        self.assertEqual(set(result["methods"]), expected_methods)
        self.assertEqual(result["dataset"]["dev_query_count"], 60)
        self.assertEqual(result["dataset"]["holdout_query_count"], 60)
        self.assertEqual(result["dataset"]["dev_family_count"], 10)
        self.assertEqual(result["dataset"]["holdout_family_count"], 10)

        for name, entry in result["methods"].items():
            for split in ("dev", "holdout"):
                metrics = entry["metrics"][split]
                self.assertEqual(metrics["n"], dataset[f"{split}_query_count"])
                self.assertGreaterEqual(metrics["top1_accuracy"], 0.0)
                self.assertLessEqual(metrics["top1_accuracy"], metrics["top3_hit_rate"])
                self.assertLessEqual(metrics["top3_hit_rate"], 1.0)
                self.assertGreaterEqual(metrics["mrr"], metrics["top1_accuracy"])
                self.assertLessEqual(metrics["mrr"], metrics["top3_hit_rate"])
                self.assertEqual(sum(v["n"] for v in metrics["by_language"].values()), metrics["n"])
                self.assertEqual(set(metrics["by_language"]), {"en", "zh"})

            cost = entry["cost"]
            self.assertGreaterEqual(cost["training_ms"], 0.0)
            self.assertGreaterEqual(cost["inference_ms_per_query"], 0.0)
            self.assertGreaterEqual(cost["parameter_bytes"], 0)

        for name in ("fit_zero", "fit_prior"):
            entry = result["methods"][name]
            self.assertEqual(entry["cost"]["training_samples"], dataset["dev_query_count"])
            self.assertEqual(entry["cost"]["parameter_count"], experiment.PARAMETER_COUNT)
            self.assertGreater(entry["cost"]["epochs"], 0)
        for name in ("fixed_order", "lexical_tfidf", "handwritten_scoring", "direct_params"):
            self.assertEqual(result["methods"][name]["cost"]["training_samples"], 0)
        self.assertEqual(
            result["methods"]["direct_params"]["cost"]["parameter_count"],
            experiment.PARAMETER_COUNT,
        )

    def test_learning_curve_reports_accuracy_and_cost_by_sample_size(self):
        curve = self.result["learning_curve"]
        self.assertEqual(set(curve["learners"]), {"fit_zero", "fit_prior"})
        dev_n = self.result["dataset"]["dev_query_count"]
        for learner, points in curve["learners"].items():
            sizes = [point["samples"] for point in points]
            self.assertEqual(sizes, sorted(sizes))
            self.assertEqual(len(sizes), len(set(sizes)))
            self.assertEqual(sizes[-1], dev_n)
            self.assertEqual([p["fraction"] for p in points], list(experiment.LEARNING_FRACTIONS))
            for point in points:
                self.assertGreater(point["samples"], 0)
                self.assertGreaterEqual(point["holdout_top1"], 0.0)
                self.assertLessEqual(point["holdout_top1"], point["holdout_top3"])
                self.assertLessEqual(point["holdout_top3"], 1.0)
                self.assertGreaterEqual(point["holdout_mrr"], point["holdout_top1"])
                self.assertLessEqual(point["holdout_mrr"], point["holdout_top3"])
                self.assertGreaterEqual(point["train_top1"], 0.0)
                self.assertLessEqual(point["train_top1"], 1.0)
                self.assertGreater(point["training_ms"], 0.0)
                self.assertGreater(point["inference_ms_per_query"], 0.0)
                self.assertEqual(point["parameter_count"], experiment.PARAMETER_COUNT)
                self.assertEqual(point["epochs"], experiment.EPOCHS)
            final = points[-1]
            holdout = self.result["methods"][learner]["metrics"]["holdout"]
            self.assertEqual(final["holdout_top1"], holdout["top1_accuracy"])
            self.assertEqual(final["holdout_top3"], holdout["top3_hit_rate"])
            self.assertEqual(final["holdout_mrr"], holdout["mrr"])

        for name, value in curve["non_learned_holdout_top1"].items():
            self.assertEqual(value, self.result["methods"][name]["metrics"]["holdout"]["top1_accuracy"])

    def test_same_seed_is_deterministic_and_other_seed_runs(self):
        left = _strip_timing(self.result)
        right = _strip_timing(self.result_again)
        left.pop("report", None)
        right.pop("report", None)
        self.assertEqual(left, right)

        alt = self.alt_result
        json.dumps(alt, ensure_ascii=False)
        self.assertEqual(alt["seed"], 7)
        self.assertEqual(alt["dataset"]["dev_families"], self.result["dataset"]["dev_families"])
        self.assertEqual(alt["dataset"]["holdout_families"], self.result["dataset"]["holdout_families"])
        self.assertNotEqual(alt["methods"], self.result["methods"])

    def test_summary_is_computed_from_measured_results(self):
        methods = self.result["methods"]
        scores = {name: entry["metrics"]["holdout"]["top1_accuracy"] for name, entry in methods.items()}
        best_top1 = max(scores.values())
        expected_best = sorted(name for name, score in scores.items() if score == best_top1)
        summary = self.result["summary"]
        self.assertEqual(summary["best_holdout_top1"], expected_best)
        self.assertEqual(summary["best_holdout_top1_accuracy"], best_top1)
        self.assertEqual(summary["holdout_top1_by_method"], scores)

        mrr_scores = {name: entry["metrics"]["holdout"]["mrr"] for name, entry in methods.items()}
        best_mrr = max(mrr_scores.values())
        self.assertEqual(
            summary["best_holdout_mrr"],
            sorted(name for name, score in mrr_scores.items() if score == best_mrr),
        )
        self.assertEqual(summary["best_holdout_mrr_value"], best_mrr)


if __name__ == "__main__":
    unittest.main()
