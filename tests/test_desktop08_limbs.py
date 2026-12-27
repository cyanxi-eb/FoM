"""v0.8 tests for Desktop Limb Panel, Bridge actions, and SelfMod eval gate."""

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from desktop import forge_runtime as rt
from desktop.bridge import Bridge
from fom import artifacts, catalog, selfmod as s
from fom.protocol import EpochGC, LayeredMemory, ProprioceptionStore, ReflexRegistry, RegretLedger

REPO = Path(__file__).resolve().parents[1]


class DesktopV08LimbTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.home = self.base / "home"
        self.work = self.base / "work"
        self.global_dir = self.base / "global"
        self.work.mkdir(parents=True)
        (self.work / ".fom").mkdir(parents=True)
        self.env = patch.dict(
            os.environ,
            {
                "FOM_GLOBAL_HOME": str(self.global_dir),
                "FOM_USER_CONFIG": str(self.base / "no_user_policy.toml"),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.api = Bridge(self.home, self.work)
        self.addCleanup(self.api.close)

    def _publish_echo_tool(self, filename: str, marker: str):
        src = self.base / filename
        src.write_text(
            f"""import json, sys
TOOL_SPEC = {{
    "title": "Echo {marker}",
    "summary": "readonly echo tool {marker}",
    "when_to_use": "test",
    "keywords": ["echo", "test"],
    "parameters": {{"type": "object", "properties": {{}}, "additionalProperties": False}},
    "readonly": True,
    "probes": [{{"name": "smoke", "args": {{}}, "expect_ok": True, "expect_contains": ["{marker}"]}}],
}}
print(json.dumps({{"ok": True, "marker": "{marker}"}}))
""",
            encoding="utf-8",
        )
        return artifacts.publish(self.work, "echo-limb", src, summary=f"echo {marker}", origin="user")

    def test_limb_status_and_artifact_actions(self):
        v1 = self._publish_echo_tool("echo_v1.py", "M1")
        v2 = self._publish_echo_tool("echo_v2.py", "M2")
        self.assertEqual(v1["version"], "v1")
        self.assertEqual(v2["version"], "v2")

        prop = ProprioceptionStore(self.work)
        prop.record_tool_outcome("tool:echo-limb", ok=True, duration_ms=12.5)
        prop.record_signal("discover_miss", session_id="s1", origin="system", payload={"query": "missing-xyz"})

        # Verify, adopt v1, adopt v2, rollback to v1
        vr = self.api.request("limb_action", {"action": "verify_artifact", "name": "echo-limb", "version": "v1"})
        self.assertNotIn("error", vr)
        self.assertTrue(vr["value"]["ok"])

        a1 = self.api.request("limb_action", {"action": "adopt_artifact", "name": "echo-limb", "version": "v1"})
        self.assertNotIn("error", a1)
        self.assertEqual(a1["value"]["adopted"], "v1")

        a2 = self.api.request("limb_action", {"action": "adopt_artifact", "name": "echo-limb", "version": "v2"})
        self.assertNotIn("error", a2)
        self.assertEqual(a2["value"]["adopted"], "v2")

        rb = self.api.request("limb_action", {"action": "rollback_artifact", "name": "echo-limb"})
        self.assertNotIn("error", rb)
        self.assertEqual(rb["value"]["adopted"], "v1")

        status = self.api.request("limb_status")["value"]
        self.assertEqual(len(status["artifact_tools"]), 1)
        self.assertEqual(status["artifact_tools"][0]["adopted"], "v1")
        self.assertIn("tool:echo-limb", status["tool_stats"])
        self.assertGreaterEqual(len(status["frictions"]), 1)
        self.assertIn("evolution_policy", status)

    def test_reflex_reranker_and_epoch_gc_actions(self):
        # Missing reranker rejects enable
        err_rr = self.api.request("limb_action", {"action": "toggle_reranker", "enabled": True})
        self.assertIn("error", err_rr)

        # Save reranker and toggle off/on
        catalog.save_reranker(
            self.work,
            {
                "enabled": True,
                "category": "model_workaround",
                "weights": [1.0, 1.0, 0.8, 0.5, 0.4, 0.6, 0.3],
            },
        )
        off_rr = self.api.request("limb_action", {"action": "toggle_reranker", "enabled": False})
        self.assertNotIn("error", off_rr)
        self.assertFalse(catalog.load_reranker(self.work)["enabled"])

        on_rr = self.api.request("limb_action", {"action": "toggle_reranker", "enabled": True})
        self.assertNotIn("error", on_rr)
        self.assertTrue(catalog.load_reranker(self.work)["enabled"])

        # Add a model_workaround reflex and toggle it
        reg = ReflexRegistry(self.work)
        rfx = reg.add_reflex(
            reflex_id="rfx-test-wa",
            title="Test workaround",
            event="PreToolUse",
            match={"tool": "shell", "contains": "legacy"},
            effect="advisory_note",
            message="hint",
            category="model_workaround",
            origin="user",
        )
        tog = self.api.request("limb_action", {"action": "toggle_reflex", "id": rfx["id"], "enabled": False})
        self.assertNotIn("error", tog)
        self.assertFalse(tog["value"]["enabled"])
        self.api.request("limb_action", {"action": "toggle_reflex", "id": rfx["id"], "enabled": True})

        # Add a regret case so audit marks rfx-test-wa as retire_candidate
        ledger = RegretLedger(self.work, global_dir=self.global_dir)
        ledger.record(
            prompt="legacy workaround",
            observed_issue="needed hint before",
            expected="avoid legacy",
            category="model_workaround",
            patch_id=f"reflex:{rfx['id']}",
        )

        with patch.object(EpochGC, "_default_workspace_replay", return_value={"passed": True, "score": 1.0}):
            audit = self.api.request("limb_action", {"action": "epoch_gc_audit", "model": "strong-next"})
        self.assertNotIn("error", audit)
        cand_ids = [c["id"] for c in audit["value"]["retire_candidates"]]
        self.assertIn(f"reflex:{rfx['id']}", cand_ids)

        ret = self.api.request(
            "limb_action",
            {"action": "epoch_gc_retire", "patch_ids": [f"reflex:{rfx['id']}"], "reason": "test retire"},
        )
        self.assertNotIn("error", ret)
        archive_id = ret["value"]["archive_id"]
        rfx_after_retire = [r for r in reg.list_reflexes(active_only=False) if r["id"] == rfx["id"]][0]
        self.assertFalse(rfx_after_retire["enabled"])

        res = self.api.request("limb_action", {"action": "epoch_gc_restore", "archive_id": archive_id})
        self.assertNotIn("error", res)
        rfx_after_restore = [r for r in reg.list_reflexes(active_only=False) if r["id"] == rfx["id"]][0]
        self.assertTrue(rfx_after_restore["enabled"])

        # Invalid actions
        self.assertIn("error", self.api.request("limb_action", {"action": "nonexistent_action"}))
        self.assertIn("error", self.api.request("limb_action", "bad"))
        self.assertIn("error", self.api.request("limb_action", {}))

    def test_layered_memory_always_closes(self):
        closed_flag = []
        orig_close = LayeredMemory.close

        def tracked_close(mem_self):
            closed_flag.append(True)
            return orig_close(mem_self)

        with patch.object(LayeredMemory, "close", tracked_close):
            res = self.api.request("layered_memory", {"action": "add", "content": "remember WAL"})
            self.assertNotIn("error", res)
            self.assertEqual(len(closed_flag), 1)

            with patch.object(LayeredMemory, "search_all", side_effect=RuntimeError("boom")):
                err = self.api.request("layered_memory", {"query": "wal"})
                self.assertIn("error", err)
            self.assertEqual(len(closed_flag), 2)

    def test_ui_and_spec_contract_markers(self):
        app_js = (REPO / "desktop" / "ui" / "app.js").read_text(encoding="utf-8")
        css = (REPO / "desktop" / "ui" / "style.css").read_text(encoding="utf-8")
        spec = (REPO / "desktop" / "FoM.spec").read_text(encoding="utf-8")

        for marker in [
            'api("limb_status")',
            'api("limb_action"',
            "forge_table",
            "verify_artifact",
            "adopt_artifact",
            "rollback_artifact",
            "toggle_reflex",
            "toggle_reranker",
            "epoch_gc_audit",
            "epoch_gc_retire",
            "epoch_gc_restore",
            "自锻可执行工具",
            "生成表格结构分析器",
            "条件反射",
            "排序覆盖层",
            "自省诊断",
            "换模减法审计",
        ]:
            self.assertIn(marker, app_js)

        for css_marker in [".limb-card", ".limb-actions", ".limb-list", ".limb-archives", ".limb-out"]:
            self.assertIn(css_marker, css)

        for mod in ["fom.protocol.proprioception", "fom.protocol.reflexes", "fom.protocol.limb"]:
            self.assertIn(mod, spec)


class SelfModEvalGateTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.base = self.root / "base"
        self.state_dir = self.root / "state"
        self.base.mkdir()
        self.state_dir.mkdir()
        for rel in (*s.FILES, "fom/selfmod.py"):
            p = self.base / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("// base\n", encoding="utf-8")
        p_runner = self.base / "evals" / "runner.py"
        p_runner.parent.mkdir(parents=True, exist_ok=True)
        p_runner.write_text("# runner\n", encoding="utf-8")

        self.env = patch.dict(
            os.environ,
            {
                "FOM_FORGE_STATE_DIR": str(self.state_dir),
                "FOM_FORGE_BASE_DIR": str(self.base),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

        p_exec = patch.object(s, "executable", return_value=None)
        p_exec.start()
        self.addCleanup(p_exec.stop)
        p_base = patch.object(s, "base", return_value=self.base)
        p_base.start()
        self.addCleanup(p_base.stop)
        p_rt_root = patch.object(rt, "base_root", return_value=self.base)
        p_rt_root.start()
        self.addCleanup(p_rt_root.stop)
        p_state = patch.object(s, "state", return_value=self.state_dir)
        p_state.start()
        self.addCleanup(p_state.stop)

    def _make_sealed_candidate(self):
        cand = s.start({"title": "test eval gate", "goal": "g"})
        cid = cand["id"]
        s.write_file(cid, "desktop/ui/app.js", b"// changed\n")
        s.seal(cid)
        return cid, s.candidate(cid)

    def _write_valid_adopt_report(self, d: Path, cid: str, extra: dict | None = None):
        manifest = s.read(d / "manifest.json")
        rt = s.runtime()
        actual = rt.file_manifest(d / "workspace")
        changed = [r for r, h in actual.items() if h != s.digest(s.effective_file(r).read_bytes())]
        manifest["manifest_hash"] = s.digest(
            json.dumps(
                {"files": manifest["file_hashes"], "base": manifest["base_signature"], "edition": manifest["edition"]},
                ensure_ascii=True,
                sort_keys=True,
            ).encode()
        )
        rt.write_json_atomic(d / "manifest.json", manifest)
        meta = s.read(d / "meta.json")
        meta.update(changed=changed, manifest_hash=manifest["manifest_hash"])
        s.atomic(d / "meta.json", meta)
        rep = {
            "candidate_id": cid,
            "base_signature": manifest["base_signature"],
            "manifest_hash": manifest["manifest_hash"],
            "files": actual,
            "changed": changed,
            "ok": True,
            "tests": {"ok": True},
            "smoke": {"ok": True},
            "page_handshake": {"ok": True},
            "evidence": {"ok": True},
        }
        if extra:
            rep.update(extra)
        s.atomic(d / "report.json", rep)

    def test_validate_adopt_evals_backcompat_and_enforcement(self):
        cid, d = self._make_sealed_candidate()
        # Legacy report without "evals" must still pass
        self._write_valid_adopt_report(d, cid)
        s.validate_adopt(d)

        # Report with failing "evals" must raise
        self._write_valid_adopt_report(d, cid, {"evals": {"ok": False, "avg_score": 0.5}})
        with self.assertRaises(ValueError) as ctx:
            s.validate_adopt(d)
        self.assertIn("evals", str(ctx.exception))

        # Report with passing "evals" passes
        self._write_valid_adopt_report(d, cid, {"evals": {"ok": True, "avg_score": 1.0}})
        s.validate_adopt(d)

    def test_verify_blocks_smoke_when_evals_fail(self):
        cid, _d = self._make_sealed_candidate()
        calls = []

        def fake_run_checked(cmd, cwd, env, timeout, run_cid=None):
            calls.append(cmd)
            if "evals.runner" in cmd:
                payload = json.dumps({"passed": False, "avg_score": 0.5, "suites": []})
                return {"ok": False, "code": 1, "output": payload, "full_output": payload, "at": time.time()}
            # Write passing selftest.json matching trusted_tests_sha
            tmp_dir = Path(cwd).parent
            sha = s.digest((self.base / "fom" / "selfmod.py").read_bytes())
            s.atomic(tmp_dir / "selftest.json", {"ok": True, "output": "ok", "tests_sha": sha})
            return {"ok": True, "code": 0, "output": "ok", "at": time.time()}

        mock_ev = MagicMock()
        with (
            patch.object(s, "run_checked", side_effect=fake_run_checked),
            patch("desktop.forge_evidence.collect_evidence", mock_ev),
        ):
            report = s.verify(cid)

        self.assertEqual(len(calls), 2)
        self.assertTrue(report["tests"]["ok"])
        self.assertFalse(report["evals"]["ok"])
        self.assertEqual(report["evals"]["avg_score"], 0.5)
        self.assertFalse(report["ok"])
        mock_ev.assert_not_called()

    def test_verify_parses_large_eval_json_and_proceeds_to_smoke(self):
        cid, _d = self._make_sealed_candidate()
        big_json = json.dumps({"passed": True, "avg_score": 1.0, "pad": "x" * 4000})

        def fake_run_checked(cmd, cwd, env, timeout, run_cid=None):
            if "evals.runner" in cmd:
                return {
                    "ok": True,
                    "code": 0,
                    "output": big_json[-2500:],
                    "full_output": big_json,
                    "at": time.time(),
                }
            tmp_dir = Path(cwd).parent
            sha = s.digest((self.base / "fom" / "selfmod.py").read_bytes())
            s.atomic(tmp_dir / "selftest.json", {"ok": True, "output": "ok", "tests_sha": sha})
            return {"ok": True, "code": 0, "output": "ok", "at": time.time()}

        mock_ev = MagicMock(
            return_value={
                "ok": True,
                "candidate_id": cid,
                "steps": [],
                "screenshots": ["a.png"],
                "returncode": 0,
            }
        )
        with (
            patch.object(s, "run_checked", side_effect=fake_run_checked),
            patch("desktop.forge_evidence.collect_evidence", mock_ev),
        ):
            report = s.verify(cid)

        self.assertTrue(report["evals"]["ok"])
        self.assertEqual(report["evals"]["avg_score"], 1.0)
        mock_ev.assert_called_once()


if __name__ == "__main__":
    unittest.main()
