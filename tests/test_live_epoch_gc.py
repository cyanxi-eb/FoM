"""Unit & integration tests for live workspace EpochGC (FoM v0.8)."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fom import catalog
from fom.protocol.adaptation import RegretLedger
from fom.protocol.epoch_gc import EpochGC
from fom.protocol.memory import LayeredMemory


class TestLiveEpochGC(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fom-live-gc-")
        self.base = Path(self._tmp.name)
        self.proj = self.base / "proj"
        self.ghome = self.base / "global"
        self.proj.mkdir(parents=True)
        self.ghome.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _populate_all_five_assets(self) -> dict[str, str]:
        """Create one active live asset of each of the 5 types."""
        # 1. Applied catalog lab item (model tool_note -> defaults to model_workaround)
        lab_prop = catalog.propose(
            self.proj,
            kind="tool_note",
            target="everything",
            field="when_to_use",
            change="EXTRA_MODEL_WORKAROUND_HINT",
            append=True,
            origin="model",
            evidence=["test:lab-wa"],
            title="Workaround note for everything",
        )
        catalog.apply(self.proj, lab_prop["id"])

        # Also create a proposed (non-applied) lab item that must NOT be discovered
        catalog.propose(
            self.proj,
            kind="tool_note",
            target="dir_search",
            change="UNAPPLIED_NOTE",
            origin="model",
            evidence=["test:unapplied"],
        )

        # 2. Active LayeredMemory items (project workaround + global rhs + unrelated)
        mem = LayeredMemory(self.proj, global_dir=self.ghome)
        try:
            proj_mem = mem.remember(
                "Always double-check JSON fences before parsing",
                scope="project",
                kind="fact",
                key="workaround:json-fence",
                origin="model",
            )
            glob_rhs = mem.remember(
                "Never drop production tables without explicit confirmation",
                scope="user",
                kind="fact",
                key="rhs:no-prod-drop",
                origin="user",
            )
            mem.remember(
                "Unrelated normal project fact",
                scope="project",
                kind="fact",
                key="normal:info",
                origin="user",
            )
        finally:
            mem.close()

        # 3. Project SKILL.md (model_workaround)
        skill_dir = self.proj / ".fom" / "skills" / "temp-csv-hint"
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_content = (
            "---\n"
            "name: temp-csv-hint\n"
            "category: model_workaround\n"
            "description: CSV 引号提醒技能\n"
            "---\n\n"
            "# CSV Hint\n\n记得处理中文与引号。\n"
        )
        (skill_dir / "SKILL.md").write_bytes(skill_content.encode("utf-8"))

        # 4. Active reflexes.json (1 model_workaround + 1 rare_high_stakes + 1 disabled)
        adapt_dir = self.proj / ".fom" / "adaptation"
        adapt_dir.mkdir(parents=True, exist_ok=True)
        reflexes = {
            "schema": 1,
            "reflexes": [
                {
                    "id": "wa-utf8-remind",
                    "event": "PreToolUse",
                    "effect": "advisory_note",
                    "category": "model_workaround",
                    "origin": "model",
                    "enabled": True,
                    "title": "Remind UTF-8 on shell calls",
                },
                {
                    "id": "rhs-protect-secret",
                    "event": "PreToolUse",
                    "effect": "block_with_hint",
                    "category": "rare_high_stakes",
                    "origin": "user",
                    "enabled": True,
                    "title": "Never leak secrets",
                },
                {
                    "id": "disabled-reflex",
                    "event": "PostToolUse",
                    "effect": "advisory_note",
                    "category": "model_workaround",
                    "origin": "model",
                    "enabled": False,
                    "title": "Already disabled",
                },
            ],
        }
        (adapt_dir / "reflexes.json").write_text(
            json.dumps(reflexes, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # 5. Enabled reranker.json
        reranker = {
            "schema": 1,
            "enabled": True,
            "category": "model_workaround",
            "feature_names": [
                "base_lex_norm",
                "exact_name_hit",
                "keyword_cov",
                "when_cov",
                "summary_cov",
                "char_bigram_cos",
                "avail_flag",
            ],
            "weights": [1.0, 1.0, 0.8, 0.5, 0.4, 0.6, 0.3],
            "biases": {},
            "trained_at": "2026-12-27T00:00:00Z",
            "metrics": {"mrr": 0.9},
        }
        (adapt_dir / "reranker.json").write_text(
            json.dumps(reranker, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        return {
            "lab_id": lab_prop["id"],
            "mem_wa_id": proj_mem["id"],
            "mem_rhs_id": glob_rhs["id"],
            "skill_id": "skill:temp-csv-hint",
            "skill_content": skill_content,
            "reflex_wa_id": "reflex:wa-utf8-remind",
            "reflex_rhs_id": "reflex:rhs-protect-secret",
            "reranker_id": "reranker:catalog",
        }

    def test_discover_live_patches_all_five_types(self) -> None:
        ids = self._populate_all_five_assets()
        gc = EpochGC(self.proj, global_dir=self.ghome)
        patches = gc.discover_live_patches()
        by_id = {p["id"]: p for p in patches}

        # All 5 asset types discovered
        self.assertEqual(
            {p["asset_type"] for p in patches},
            {"lab", "memory", "skill", "reflex", "reranker"},
        )
        # Lab item
        self.assertEqual(by_id[ids["lab_id"]]["category"], "model_workaround")
        self.assertEqual(by_id[ids["lab_id"]]["asset_type"], "lab")
        # Memory items
        self.assertEqual(by_id[ids["mem_wa_id"]]["category"], "model_workaround")
        self.assertEqual(by_id[ids["mem_rhs_id"]]["category"], "rare_high_stakes")
        # Skill item
        self.assertEqual(by_id[ids["skill_id"]]["category"], "model_workaround")
        self.assertTrue(Path(by_id[ids["skill_id"]]["path"]).is_file())
        # Reflex items (disabled excluded)
        self.assertEqual(by_id[ids["reflex_wa_id"]]["category"], "model_workaround")
        self.assertEqual(by_id[ids["reflex_rhs_id"]]["category"], "rare_high_stakes")
        self.assertNotIn("reflex:disabled-reflex", by_id)
        # Reranker item
        self.assertEqual(by_id[ids["reranker_id"]]["category"], "model_workaround")
        self.assertEqual(by_id[ids["reranker_id"]]["title"], "Catalog 7-feature reranker overlay")

        # Required normalized keys present on every patch
        required = {"id", "asset_type", "category", "title", "origin", "source_ref", "meta"}
        for p in patches:
            self.assertTrue(required.issubset(p.keys()), p)

    def test_retire_apply_live_and_restore_all_five_assets(self) -> None:
        ids = self._populate_all_five_assets()
        gc = EpochGC(self.proj, global_dir=self.ghome)

        target_ids = [
            ids["lab_id"],
            ids["mem_wa_id"],
            ids["skill_id"],
            ids["reflex_wa_id"],
            ids["reranker_id"],
        ]

        ret = gc.retire(target_ids, reason="upgraded to strong model", apply_live=True)
        self.assertEqual(set(ret["live_deactivated"]), set(target_ids))
        archive_data = json.loads(Path(ret["archive_path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(archive_data["live_backups"]), 5)

        # Verify all 5 assets are actually deactivated on disk
        lab_info = catalog.inspect(self.proj, ids["lab_id"])
        self.assertEqual(lab_info["status"], "rolledback")
        tool_info = catalog.inspect(self.proj, "everything")
        self.assertNotIn("EXTRA_MODEL_WORKAROUND_HINT", tool_info["when_to_use"])

        mem_info = catalog.inspect(self.proj, ids["mem_wa_id"])
        self.assertFalse(mem_info["enabled"])

        skill_path = self.proj / ".fom" / "skills" / "temp-csv-hint" / "SKILL.md"
        self.assertFalse(skill_path.exists())
        self.assertFalse(skill_path.parent.exists())

        reflexes = json.loads(
            (self.proj / ".fom" / "adaptation" / "reflexes.json").read_text(encoding="utf-8")
        )["reflexes"]
        by_rid = {r["id"]: r for r in reflexes}
        self.assertFalse(by_rid["wa-utf8-remind"]["enabled"])
        self.assertTrue(by_rid["rhs-protect-secret"]["enabled"])

        reranker = json.loads(
            (self.proj / ".fom" / "adaptation" / "reranker.json").read_text(encoding="utf-8")
        )
        self.assertFalse(reranker["enabled"])

        # Restore all 5 assets and verify elapsed < 1.0s
        t0 = time.monotonic()
        res = gc.restore(ret["archive_id"])
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertEqual(set(res["live_restored"]), set(target_ids))

        # Verify every asset is restored identically
        self.assertEqual(catalog.inspect(self.proj, ids["lab_id"])["status"], "applied")
        self.assertIn(
            "EXTRA_MODEL_WORKAROUND_HINT",
            catalog.inspect(self.proj, "everything")["when_to_use"],
        )
        self.assertTrue(catalog.inspect(self.proj, ids["mem_wa_id"])["enabled"])
        self.assertTrue(skill_path.is_file())
        self.assertEqual(skill_path.read_bytes().decode("utf-8"), ids["skill_content"])

        reflexes_after = json.loads(
            (self.proj / ".fom" / "adaptation" / "reflexes.json").read_text(encoding="utf-8")
        )["reflexes"]
        self.assertTrue(
            next(r for r in reflexes_after if r["id"] == "wa-utf8-remind")["enabled"]
        )
        reranker_after = json.loads(
            (self.proj / ".fom" / "adaptation" / "reranker.json").read_text(encoding="utf-8")
        )
        self.assertTrue(reranker_after["enabled"])

    def test_hard_guard_protects_live_rhs_reflex_without_ledger(self) -> None:
        ids = self._populate_all_five_assets()
        # Confirm regret_ledger.jsonl does NOT exist
        self.assertFalse((self.proj / ".fom" / "regret_ledger.jsonl").exists())

        gc = EpochGC(self.proj, global_dir=self.ghome)
        with self.assertRaises(PermissionError):
            gc.retire([ids["reflex_wa_id"], ids["reflex_rhs_id"]], reason="oops", apply_live=True)

        # Ensure NOTHING was archived or deactivated
        archive_dir = self.proj / ".fom" / "epoch_gc" / "archives"
        self.assertFalse(archive_dir.exists() and any(archive_dir.iterdir()))
        reflexes = json.loads(
            (self.proj / ".fom" / "adaptation" / "reflexes.json").read_text(encoding="utf-8")
        )["reflexes"]
        self.assertTrue(all(r["enabled"] for r in reflexes if r["id"] != "disabled-reflex"))

        # Also blocked when apply_live=False
        with self.assertRaises(PermissionError):
            gc.retire([ids["reflex_rhs_id"]], reason="metadata retire attempt")

    def test_skill_path_traversal_blocked_on_restore(self) -> None:
        gc = EpochGC(self.proj, global_dir=self.ghome)
        evil_target = self.proj / "pwned.txt"
        archives = self.proj / ".fom" / "epoch_gc" / "archives"
        archives.mkdir(parents=True, exist_ok=True)
        bad_payloads = [
            "pwned.txt",
            ".fom/skills/../../pwned.txt",
            str(evil_target.resolve()),
        ]
        for idx, bad_rel in enumerate(bad_payloads):
            aid = f"bad-skill-{idx}"
            (archives / f"{aid}.json").write_text(
                json.dumps(
                    {
                        "archive_id": aid,
                        "patch_ids": ["skill:evil"],
                        "live_backups": [
                            {
                                "asset_type": "skill",
                                "id": "skill:evil",
                                "rel_path": bad_rel,
                                "content": "EVIL",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.subTest(rel_path=bad_rel):
                with self.assertRaises(ValueError):
                    gc.restore(aid)
                self.assertFalse(evil_target.exists())

        # Symlink / resolve escape test
        aid = "bad-skill-escape"
        (archives / f"{aid}.json").write_text(
            json.dumps(
                {
                    "archive_id": aid,
                    "patch_ids": ["skill:escape"],
                    "live_backups": [
                        {
                            "asset_type": "skill",
                            "id": "skill:escape",
                            "rel_path": ".fom/skills/escape/SKILL.md",
                            "content": "EVIL",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        real_resolve = Path.resolve

        def fake_resolve(path_self: Path, *args, **kwargs):
            if path_self.name == "SKILL.md" and path_self.parent.name == "escape":
                return evil_target
            return real_resolve(path_self, *args, **kwargs)

        with mock.patch.object(Path, "resolve", fake_resolve):
            with self.assertRaises(ValueError):
                gc.restore(aid)
        self.assertFalse(evil_target.exists())

    def test_audit_workspace_custom_and_default_conservative_replay(self) -> None:
        ids = self._populate_all_five_assets()
        ledger = RegretLedger(self.proj, global_dir=self.ghome)
        ledger.record(
            prompt="Check CSV quoting",
            observed_issue="forgot quoting",
            expected="handled natively",
            category="model_workaround",
            patch_id=ids["skill_id"],
        )
        ledger.record(
            prompt="Check everything search",
            observed_issue="missed es.exe",
            expected="use everything",
            category="model_workaround",
            patch_id=ids["lab_id"],
        )

        gc = EpochGC(self.proj, global_dir=self.ghome)

        # Default conservative replay WITHOUT probe must NOT blindly retire unproven workarounds
        audit_default = gc.audit_workspace("new-model-v3")
        self.assertGreaterEqual(audit_default["live_patch_count"], 5)
        self.assertEqual(audit_default["retire_candidates"], [])
        keep_ids = {k["id"] for k in audit_default["keep"]}
        self.assertIn(ids["skill_id"], keep_ids)
        self.assertIn(ids["lab_id"], keep_ids)
        prot_ids = {p["id"] for p in audit_default["protected"]}
        self.assertIn(ids["reflex_rhs_id"], prot_ids)
        self.assertIn(ids["mem_rhs_id"], prot_ids)

        # Custom replay_fn retires skill only
        def custom_replay(patch: dict, _entry: dict, mode: str = "minimal"):
            if patch["id"] == ids["skill_id"]:
                return {"passed": True, "score": 1.0}
            return {"passed": mode == "patched", "score": 1.0 if mode == "patched" else 0.2}

        audit_custom = gc.audit_workspace("new-model-v3", replay_fn=custom_replay)
        retire_ids = {r["id"] for r in audit_custom["retire_candidates"]}
        self.assertEqual(retire_ids, {ids["skill_id"]})
        self.assertEqual(audit_custom["live_patch_count"], len(audit_custom["live_patches"]))

    def test_audit_workspace_default_retrieval_probe_on_temp_copy(self) -> None:
        # Register a lab tool_note adding a unique keyword "ZEBRA_PROBE_KW" to everything
        lab_prop = catalog.propose(
            self.proj,
            kind="tool_note",
            target="everything",
            field="keywords",
            change="ZEBRA_PROBE_KW",
            append=True,
            origin="model",
            evidence=["test:probe"],
        )
        catalog.apply(self.proj, lab_prop["id"])

        ledger = RegretLedger(self.proj, global_dir=self.ghome)
        entry = ledger.record(
            prompt="Find files with ZEBRA_PROBE_KW",
            observed_issue="missed everything",
            expected="everything",
            category="model_workaround",
            patch_id=lab_prop["id"],
        )

        # Attach executable retrieval probe via replay helper directly
        gc = EpochGC(self.proj, global_dir=self.ghome)
        live = gc.discover_live_patches()
        lab_patch = next(p for p in live if p["id"] == lab_prop["id"])
        probe_entry = dict(entry, query="ZEBRA_PROBE_KW", expected_tool="everything")

        patched_res = gc._default_workspace_replay(lab_patch, probe_entry, mode="patched")
        minimal_res = gc._default_workspace_replay(lab_patch, probe_entry, mode="minimal")
        self.assertTrue(patched_res["passed"])
        self.assertFalse(minimal_res["passed"])
        # Confirm live catalog.db was NOT mutated by replay
        self.assertEqual(catalog.inspect(self.proj, lab_prop["id"])["status"], "applied")

    def test_discover_does_not_create_empty_dbs_when_missing(self) -> None:
        empty_proj = self.base / "empty_proj"
        empty_ghome = self.base / "empty_ghome"
        empty_proj.mkdir()
        empty_ghome.mkdir()
        gc = EpochGC(empty_proj, global_dir=empty_ghome)
        self.assertEqual(gc.discover_live_patches(), [])
        self.assertFalse((empty_proj / ".fom" / "catalog.db").exists())
        self.assertFalse((empty_ghome / "global.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
