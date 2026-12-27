"""Unit and CLI integration tests for FoM v0.8 LimbWorkshop."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fom import artifacts, catalog, policy, state
from fom.protocol import LimbWorkshop, ProprioceptionStore, ReflexRegistry
from fom.protocol.limb import _build_synthetic_xlsx_bytes
from fom.runtime import db


class LimbWorkshopTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fom-limb-test-")
        self.root = Path(self._tmp.name).resolve()
        self._env = patch.dict(os.environ, FOM_USER_CONFIG=str(self.root / "user.toml"))
        self._env.start()
        state.init(self.root)
        (self.root / ".fom" / "config.toml").write_text(policy.DEFAULT, encoding="utf-8")
        # Ensure catalog.db is seeded.
        catalog.search_tools(self.root, "sqlite", limit=3)

    def tearDown(self) -> None:
        catalog._invalidate(self.root)
        db.reset_init_cache(self.root / ".fom" / "catalog.db")
        self._env.stop()
        self._tmp.cleanup()

    def cli(self, *args: str, ok: bool = True) -> dict:
        proc = subprocess.run(
            [sys.executable, "-m", "fom", "--root", str(self.root), *args],
            text=True,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0 if ok else 1, (proc.stderr, proc.stdout))
        return json.loads(proc.stdout if ok else proc.stderr)

    def test_diagnose_all_five_stages(self) -> None:
        ws = LimbWorkshop(self.root)

        # 1. missing_capability (explicit absent tool & tabular query)
        d1 = ws.diagnose("anything", target_tool="nonexistent-magic-tool")
        self.assertEqual(d1["stage"], "missing_capability")
        self.assertEqual(d1["recommended_limb"], "artifact_tool")

        d1b = ws.diagnose("查看 xlsx 隐藏工作表 和 合并单元格")
        self.assertEqual(d1b["stage"], "missing_capability")
        self.assertEqual(d1b["recommended_limb"], "artifact_tool")

        # 2. unavailable_env (registered tool with missing command)
        catalog.register_tool(
            self.root,
            "missing_bin_tool",
            summary="Synthetic unavailable tool",
            keywords="unavailtool",
            command="definitely_nonexistent_binary_xyz_999",
        )
        d2 = ws.diagnose("unavailtool", target_tool="missing_bin_tool")
        self.assertEqual(d2["stage"], "unavailable_env")
        self.assertEqual(d2["recommended_limb"], "env_fact")

        # 3. recall_miss (available tool absent from search hits)
        d3 = ws.diagnose("totally_unrelated_xyz_token_123", target_tool="sqlite")
        self.assertEqual(d3["stage"], "recall_miss")
        self.assertEqual(d3["recommended_limb"], "tool_note")

        # 4. rank_miss (available tool recalled at rank > 1)
        catalog.register_tool(
            self.root,
            "rank_decoy_top",
            title="Alpha Beta Gamma",
            summary="alpha beta gamma delta decoy tool",
            keywords="alpha beta gamma delta decoy",
        )
        catalog.register_tool(
            self.root,
            "rank_target_low",
            title="Other",
            summary="something else alpha",
            keywords="alpha",
        )
        d4 = ws.diagnose("alpha beta gamma", target_tool="rank_target_low")
        self.assertEqual(d4["stage"], "rank_miss")
        self.assertEqual(d4["recommended_limb"], "reranker")
        self.assertGreater(d4["rank"], 1)

        # 5a. selection_or_env_boundary -> when_to_use_note
        d5a = ws.diagnose("sqlite 数据库 表 查询", target_tool="sqlite")
        self.assertEqual(d5a["stage"], "selection_or_env_boundary")
        self.assertEqual(d5a["recommended_limb"], "when_to_use_note")
        self.assertEqual(d5a["rank"], 1)

        # 5b. selection_or_env_boundary -> reflex when exec_failure targets tool
        ProprioceptionStore(self.root).record_signal(
            "exec_failure",
            session_id="s1",
            origin="tool",
            payload={"limb_id": "sqlite", "error": "database locked"},
        )
        d5b = ws.diagnose("sqlite 数据库 表 查询", target_tool="sqlite")
        self.assertEqual(d5b["stage"], "selection_or_env_boundary")
        self.assertEqual(d5b["recommended_limb"], "reflex")

    def test_forge_structural_tool_xlsx_and_csv(self) -> None:
        ws = LimbWorkshop(self.root)
        res = ws.forge_structural_tool(name="table-outline", adopt_now=True)
        self.assertTrue(res["verification"]["ok"], res["verification"])
        self.assertTrue(res["readonly"])
        self.assertTrue(res["adopted"])
        self.assertIsNotNone(res["evaluation"])
        self.assertEqual(res["evaluation"]["verdict"], "adopt_recommended")
        self.assertIsNotNone(res["evaluation"]["amortization"]["break_even_uses"])

        # Real multi-sheet .xlsx with 1 hidden sheet + merged cell A1:C1 + sharedStrings
        xlsx_path = self.root / "report.xlsx"
        xlsx_path.write_bytes(_build_synthetic_xlsx_bytes())
        out_xlsx = artifacts.execute_tool(
            self.root, "table-outline", {"path": str(xlsx_path), "max_sample_rows": 3}
        )
        self.assertTrue(out_xlsx["ok"], out_xlsx)
        self.assertLess(len(out_xlsx["output"].encode("utf-8")), 1200)
        parsed_xlsx = json.loads(out_xlsx["stdout"])
        self.assertEqual(parsed_xlsx["format"], "xlsx")
        self.assertEqual(parsed_xlsx["sheet_count"], 2)
        self.assertIn("HiddenAudit", parsed_xlsx["hidden_sheets"])
        self.assertIn("A1:C1", parsed_xlsx["sheets"][0]["merged_cells"])
        self.assertIn("0001", out_xlsx["stdout"])

        # CSV with UTF-8 BOM & leading zero
        csv_path = self.root / "ledger.csv"
        csv_path.write_bytes(
            ("\ufeffid,amount,note\n" + "".join(f"{i:04d},{i}.50,desc-{i}\n" for i in range(1, 200))).encode("utf-8")
        )
        out_csv = artifacts.execute_tool(
            self.root, "table-outline", {"path": str(csv_path), "max_sample_rows": 2}
        )
        self.assertTrue(out_csv["ok"], out_csv)
        self.assertLess(len(out_csv["output"].encode("utf-8")), 1200)
        parsed_csv = json.loads(out_csv["stdout"])
        self.assertTrue(parsed_csv["utf8_bom"])
        self.assertEqual(parsed_csv["data_rows"], 199)
        self.assertEqual(parsed_csv["sample_rows"][0][0], "0001")

        # SQLite read-only structural check
        db_path = self.root / "sample.sqlite"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE items(code TEXT, qty INT)")
            conn.execute("INSERT INTO items VALUES('0007', 42)")
            conn.commit()
        finally:
            conn.close()
        out_db = artifacts.execute_tool(self.root, "table-outline", {"path": str(db_path)})
        self.assertTrue(out_db["ok"], out_db)
        parsed_db = json.loads(out_db["stdout"])
        self.assertEqual(parsed_db["format"], "sqlite")
        self.assertEqual(parsed_db["tables"][0]["name"], "items")
        self.assertEqual(parsed_db["tables"][0]["rows"], 1)

        # After adopting table-outline, catalog diagnosis no longer reports missing_capability
        d_after = ws.diagnose("xlsx 隐藏工作表 合并单元格")
        self.assertNotEqual(d_after["stage"], "missing_capability")

    def test_fit_reranker_live_lift_and_disable(self) -> None:
        catalog.register_tool(
            self.root,
            "generic_parser",
            title="Report Parser",
            summary="report query tool for metrics",
            keywords="report query metrics alpha",
        )
        catalog.register_tool(
            self.root,
            "exact_metrics",
            title="Special",
            summary="report query metrics specialized",
            keywords="metrics",
        )
        before_hits = catalog.search_tools(self.root, "report query metrics", limit=5)
        self.assertEqual(before_hits[0]["name"], "generic_parser")

        ws = LimbWorkshop(self.root)
        res = ws.fit_reranker(
            train_pairs=[("report query metrics", "exact_metrics")] * 3,
            holdout_pairs=[("report query metrics", "exact_metrics")],
            negative_pairs=[("sqlite 数据库 表 查询", "sqlite")],
            epochs=200,
            lr=0.8,
            l2=0.002,
            apply_if_better=True,
        )
        self.assertEqual(res["evaluation"]["verdict"], "adopt_recommended")
        self.assertTrue(res["applied"])

        after_hits = catalog.search_tools(self.root, "report query metrics", limit=5)
        self.assertEqual(after_hits[0]["name"], "exact_metrics")

        # Disable restores original ranking
        self.assertTrue(catalog.disable_reranker(self.root))
        restored_hits = catalog.search_tools(self.root, "report query metrics", limit=5)
        self.assertEqual(restored_hits[0]["name"], "generic_parser")

    def test_evaluate_candidate_verdicts_and_amortization(self) -> None:
        ws = LimbWorkshop(self.root)

        # Negative control regression rejected
        catalog.register_tool(
            self.root,
            "neg_anchor",
            title="Anchor",
            summary="zephyr widget helper",
            keywords="zephyr",
        )
        catalog.register_tool(
            self.root,
            "neg_hijack",
            title="Hijack",
            summary="unrelated utility",
            keywords="unrelated",
        )
        ev_neg = ws.evaluate_candidate(
            {
                "kind": "tool_note",
                "target": "neg_hijack",
                "change": "zephyr widget helper",
                "field": "keywords",
                "append": True,
            },
            target_probes=[{"query": "zephyr widget", "expect_top1": "neg_hijack"}],
            negative_controls=[{"query": "zephyr widget", "expect_top1": "neg_anchor"}],
        )
        self.assertEqual(ev_neg["verdict"], "reject_negative_regression")
        self.assertTrue(ev_neg["negative_regression"])

        # No lift -> keep_noop
        ev_noop = ws.evaluate_candidate(
            {
                "kind": "tool_note",
                "target": "sqlite",
                "change": "数据库",
                "field": "keywords",
                "append": True,
            },
            target_probes=[{"query": "sqlite 数据库 表 查询", "expect_top1": "sqlite"}],
            creation_cost_tokens=500,
        )
        self.assertEqual(ev_noop["verdict"], "keep_noop")
        self.assertIsNone(ev_noop["amortization"]["break_even_uses"])

        # Amortization break_even_uses with real forged tool
        forged = ws.forge_structural_tool(name="amort-outline", adopt_now=False)
        amort = forged["evaluation"]["amortization"]
        self.assertGreater(amort["per_use_saving_tokens"], 0)
        self.assertIsInstance(amort["break_even_uses"], int)
        self.assertGreaterEqual(amort["break_even_uses"], 1)

        # Reranker beats noop but tied with one-line prompt baseline & 0 saving -> keep_one_line_prompt
        catalog.register_tool(
            self.root,
            "tie_decoy",
            title="Tie Decoy",
            summary="cobalt lookup helper",
            keywords="cobalt lookup helper",
        )
        catalog.register_tool(
            self.root,
            "tie_target",
            title="Other",
            summary="cobalt lookup",
            keywords="lookup",
        )
        overlay = {
            "schema": 1,
            "enabled": True,
            "category": "model_workaround",
            "feature_names": list(catalog.FEATURE_NAMES),
            "weights": [1.0, 1.0, 1.0, 0.5, 0.4, 0.6, 0.3],
            "biases": {"tie_target": 5.0},
        }
        ev_prompt = ws.evaluate_candidate(
            {
                "kind": "reranker",
                "overlay": overlay,
                "prompt_baseline": {"target": "tie_target", "keywords": "cobalt lookup helper unique_tie"},
            },
            target_probes=[{"query": "cobalt lookup helper unique_tie", "expect_top1": "tie_target"}],
        )
        self.assertEqual(ev_prompt["verdict"], "keep_one_line_prompt")

    def test_reflect_noop_proposals_and_once_steering(self) -> None:
        ws = LimbWorkshop(self.root)

        # Clean workspace -> noop
        r_clean = ws.reflect()
        self.assertEqual(r_clean["status"], "noop")
        self.assertEqual(r_clean["proposals"], [])

        # Record once steering -> ignored (still noop)
        store = ProprioceptionStore(self.root)
        store.record_signal(
            "user_steering",
            session_id="s1",
            origin="user",
            payload={"scope": "once", "text": "这次先直接跳过检查"},
        )
        r_once = ws.reflect()
        self.assertEqual(r_once["status"], "noop")
        self.assertEqual(len(r_once["ignored"]), 1)

        # Add discover_reformulation + xlsx spill_churn + persistent steering
        store.record_signal(
            "discover_reformulation",
            session_id="s2",
            origin="tool",
            payload={
                "initial_query": "find_db_store_magic",
                "recovered_query": "sqlite",
                "recovered_items": ["sqlite"],
            },
        )
        store.record_signal(
            "spill_churn",
            session_id="s3",
            origin="tool",
            payload={"limb_id": "shell", "extensions": [".xlsx"]},
        )
        store.record_signal(
            "user_steering",
            session_id="s4",
            origin="user",
            payload={"scope": "persistent", "text": "以后每次处理 Excel 先看隐藏表"},
        )
        r_full = ws.reflect()
        self.assertEqual(r_full["status"], "proposals_ready")
        actions = [p["action"] for p in r_full["proposals"]]
        self.assertIn("tool_note", actions)
        self.assertIn("forge_structural_tool", actions)
        # Persistent steering produces a proposal (not ignored)
        self.assertTrue(any(p.get("signal_type") == "user_steering" for p in r_full["proposals"]))

    def test_cli_limb_improve_offline_and_epoch_gc_audit(self) -> None:
        # status
        st = self.cli("limb", "status")
        self.assertIn("artifact_tools", st)
        self.assertIn("reflexes", st)
        self.assertIn("epoch_gc", st)

        # diagnose
        diag = self.cli("limb", "diagnose", "sqlite 数据库", "--target", "sqlite")
        self.assertEqual(diag["stage"], "selection_or_env_boundary")

        # reflect
        ref = self.cli("limb", "reflect")
        self.assertEqual(ref["status"], "noop")

        # forge-table
        ft = self.cli("limb", "forge-table", "--adopt")
        self.assertTrue(ft["adopted"])
        self.assertTrue(ft["verification"]["ok"])

        # reflex-add / list / toggle
        added = self.cli(
            "limb",
            "reflex-add",
            "--title",
            "warn-rm",
            "--event",
            "PreToolUse",
            "--effect",
            "advisory_note",
            "--message",
            "double check path",
            "--tool",
            "fom_shell",
            "--contains",
            "rm -rf",
            "--origin",
            "user",
        )
        rid = added["id"]
        listed = self.cli("limb", "reflex-list", "--active")
        self.assertTrue(any(r["id"] == rid for r in listed["reflexes"]))

        toggled = self.cli("limb", "reflex-toggle", rid, "--disable")
        self.assertFalse(toggled["enabled"])
        active_after = self.cli("limb", "reflex-list", "--active")
        self.assertFalse(any(r["id"] == rid for r in active_after["reflexes"]))

        # rerank --disable (graceful when absent)
        rr = self.cli("limb", "rerank", "--disable")
        self.assertFalse(rr["disabled"])

        # improve --offline with --negative-probe
        imp = self.cli(
            "improve",
            "sqlite",
            "custom_offline_alias_token",
            "--offline",
            "--probe",
            "custom_offline_alias_token",
            "--negative-probe",
            "文件内容搜索",
        )
        self.assertEqual(imp["source_run"], "offline")
        self.assertTrue(imp["negative_controls_ok"])
        self.assertIn("sqlite", imp["comparison"][0]["candidate"])

        # epoch-gc audit
        aud = self.cli("epoch-gc", "audit", "--model", "v2-model")
        self.assertEqual(aud["new_model"], "v2-model")
        self.assertIn("live_patch_count", aud)
        self.assertIn("retire_candidates", aud)


if __name__ == "__main__":
    unittest.main()
