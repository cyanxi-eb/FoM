"""Desktop v1.0 unit and Bridge integration tests."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.bridge import Bridge
from fom.engine.gateway import stop_in_process_gateway
from fom.engine.store import SessionStore
from fom.engine.translator import TranslationRouter

REPO = Path(__file__).resolve().parents[1]


class _MockTranslateHandler(http.server.BaseHTTPRequestHandler):
    received_bodies: list[str] = []

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/bing/auth"):
            body = b"mock-bing-jwt-token"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/google/translate"):
            body = json.dumps([[["你好，[[FOM_CODE_0]] 世界", "Hello [[FOM_CODE_0]] world"]]]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        type(self).received_bodies.append(raw)
        if self.path.startswith("/bing/translate"):
            payload = json.loads(raw)
            src = payload[0]["Text"]
            body = json.dumps([{"translations": [{"text": f"译:{src}", "to": "zh-Hans"}]}]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *_args):
        return


class DesktopV10Tests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._td.cleanup)
        self.addCleanup(stop_in_process_gateway)
        self.base = Path(self._td.name)
        self.home = self.base / "desktop_home"
        self.work = self.base / "workspace"
        self.global_dir = self.base / "global_home"
        self.fake_user_home = self.base / "user_home"
        self.work.mkdir(parents=True)
        self.fake_user_home.mkdir(parents=True)
        self._env = patch.dict(
            os.environ,
            {
                "FOM_GLOBAL_HOME": str(self.global_dir),
                "FOM_DESKTOP_HOME": str(self.home),
                "FOM_USER_CONFIG": str(self.base / "no_user_policy.toml"),
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.api = Bridge(self.home, self.work)
        self.addCleanup(self.api.close)

    def test_slash_commands_list_and_dynamic_skills(self):
        skill_dir = self.work / ".fom" / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: 自定义演示技能\n---\n\n# Demo\n",
            encoding="utf-8",
        )
        resp = self.api.request("list_slash_commands")
        self.assertNotIn("error", resp)
        cmds = resp["value"]
        names = [c["name"] for c in cmds]
        for expected in (
            "btw",
            "goal",
            "compact",
            "schedule",
            "browser",
            "plan",
            "grill-me",
            "teamwork",
            "learn",
            "boost",
            "migrate-agent-settings",
            "migrate-workflows",
            "plugin",
            "run-workflow",
            "swarm",
        ):
            self.assertIn(expected, names)
        self.assertIn("demo-skill", names)

        filtered = self.api.request("list_slash_commands", {"prefix": "mig"})
        self.assertNotIn("error", filtered)
        f_names = [c["name"] for c in filtered["value"]]
        self.assertIn("migrate-agent-settings", f_names)
        self.assertIn("migrate-workflows", f_names)

    def test_exec_slash_btw_compact_and_plan(self):
        # /plan resolves read-only directive
        plan_res = self.api.request("exec_slash_command", {"text": "/plan 规划数据库迁移"})
        self.assertNotIn("error", plan_res)
        self.assertTrue(plan_res["value"]["read_only"])
        self.assertEqual(plan_res["value"]["mode"], "plan")

        # /btw runs ephemerally and does NOT pollute main chat
        fake_res = {
            "returncode": 0,
            "text": "快速回答：用 re.compile 即可。",
            "reasoning_text": "quick reasoning",
            "model": "mock/fast",
        }
        with patch("desktop.bridge.engine_service.execute", return_value=fake_res):
            btw = self.api.request("exec_slash_command", {"text": "/btw Python 正则怎么预编译？"})
        self.assertNotIn("error", btw)
        self.assertTrue(btw["value"]["ok"])
        self.assertTrue(btw["value"]["ephemeral"])
        self.assertIn("re.compile", btw["value"]["answer"])
        snap = self.api.request("snapshot")["value"]
        self.assertEqual(len(snap["chats"]), 0)

        # /compact with active session compacts older messages
        with SessionStore(self.work) as store:
            sess = store.create_session(title="compact-test", model="mock/m")
            for idx in range(10):
                store.append_message(sess["id"], "user" if idx % 2 == 0 else "assistant", f"msg {idx} " + ("x" * 200))
        comp = self.api.request("exec_slash_command", {"text": "/compact --keep 2", "session_id": sess["id"]})
        self.assertNotIn("error", comp)
        self.assertTrue(comp["value"]["ok"])
        self.assertEqual(comp["value"]["command"], "compact")

    def test_schedule_crud_actions(self):
        added = self.api.request("schedule_add", {"spec": "every 10m", "prompt": "检查测试状态"})
        self.assertNotIn("error", added)
        job_id = added["value"]["id"]
        self.assertEqual(added["value"]["status"], "active")

        listed = self.api.request("schedule_list")
        self.assertNotIn("error", listed)
        self.assertTrue(any(j["id"] == job_id for j in listed["value"]))

        cancelled = self.api.request("schedule_cancel", {"id": job_id})
        self.assertNotIn("error", cancelled)
        self.assertEqual(cancelled["value"]["status"], "cancelled")

        listed_after = self.api.request("schedule_list")
        self.assertFalse(any(j["id"] == job_id for j in listed_after["value"]))

    def test_plugins_and_secret_safe_migrations(self):
        created = self.api.request(
            "plugin_create",
            {"name": "demo-kit", "scope": "workspace", "description": "Demo plugin"},
        )
        self.assertNotIn("error", created)
        self.assertEqual(created["value"]["name"], "demo-kit")

        plist = self.api.request("plugin_list", {"scope": "both"})
        self.assertNotIn("error", plist)
        self.assertTrue(any(p["name"] == "demo-kit" for p in plist["value"]))

        toggled = self.api.request("plugin_toggle", {"name": "demo-kit", "enabled": False})
        self.assertNotIn("error", toggled)
        self.assertFalse(toggled["value"]["enabled"])

        uninstalled = self.api.request("plugin_uninstall", {"name": "demo-kit"})
        self.assertNotIn("error", uninstalled)
        self.assertTrue(uninstalled["value"]["uninstalled"])

        # Secret-safe external agent migration discovery & apply
        raw_secret = "sk-ant-SuperSecretTokenValue99999"
        claude_json = self.fake_user_home / ".claude.json"
        claude_json.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "demo-mcp": {
                            "command": "npx",
                            "args": ["-y", "demo-server"],
                            "env": {"API_KEY": raw_secret},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        disc = self.api.request("migrate_agent_settings_discover", {"home_dir": str(self.fake_user_home)})
        self.assertNotIn("error", disc)
        self.assertNotIn(raw_secret, json.dumps(disc))
        self.assertEqual(disc["value"]["counts"]["mcp_servers"], 1)
        self.assertEqual(disc["value"]["mcp_servers"]["demo-mcp"]["env"]["API_KEY"], "${API_KEY}")

        applied = self.api.request(
            "migrate_agent_settings_apply",
            {"home_dir": str(self.fake_user_home), "plugin_name": "migrated-demo", "scope": "workspace", "apply": True},
        )
        self.assertNotIn("error", applied)
        self.assertTrue(applied["value"]["applied"])
        self.assertNotIn(raw_secret, json.dumps(applied))

        # Workflow migration preview & apply
        wf_dir = self.work / ".agents" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "deploy-check.md").write_text("# Deploy Check\nRun tests first.\n", encoding="utf-8")
        wf_prev = self.api.request("migrate_workflows", {"home_dir": str(self.fake_user_home), "apply": False})
        self.assertNotIn("error", wf_prev)
        self.assertEqual(wf_prev["value"]["total_discovered"], 1)
        wf_apply = self.api.request("migrate_workflows", {"home_dir": str(self.fake_user_home), "apply": True})
        self.assertNotIn("error", wf_apply)
        self.assertEqual(wf_apply["value"]["migrated_count"], 1)
        self.assertTrue((self.work / ".fom" / "skills" / "deploy-check" / "SKILL.md").is_file())

    def test_swarm_and_run_workflow_actions(self):
        created = self.api.request(
            "swarm_create",
            {
                "title": "Desktop Swarm",
                "goal": "Verify board",
                "workers": [{"name": "worker-a", "brief": "Inspect logs"}],
            },
        )
        self.assertNotIn("error", created)
        sid = created["value"]["swarm"]["id"]

        listed = self.api.request("swarm_list")
        self.assertNotIn("error", listed)
        self.assertTrue(any(s["id"] == sid for s in listed["value"]))

        posted = self.api.request("swarm_post", {"swarm_id": sid, "sender": "user", "text": "@worker-a please check"})
        self.assertNotIn("error", posted)
        self.assertIn("worker-a", posted["value"]["post"]["mentions"])

        status = self.api.request("swarm_status", {"swarm_id": sid})
        self.assertNotIn("error", status)
        self.assertEqual(status["value"]["swarm"]["id"], sid)
        self.assertGreaterEqual(len(status["value"]["posts"]), 2)

        wf = self.api.request(
            "run_workflow",
            {
                "script": "with phase('p1'):\n    log('hello workflow')\nresult = {'answer': 42}\n",
            },
        )
        self.assertNotIn("error", wf)
        self.assertTrue(wf["value"]["ok"])

        # Regression (#29-1): async agent() call forwards role/model/workspace_path/schema
        seen_calls = []

        def _mock_wf_exec(**kw):
            seen_calls.append(kw)
            return {
                "returncode": 0,
                "text": "reviewed ok",
                "usage": {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
            }

        with patch("desktop.bridge.engine_service.execute", side_effect=_mock_wf_exec):
            wf_agent = self.api.request(
                "run_workflow",
                {
                    "script": (
                        "async def main():\n"
                        "    return await agent('hi', role='reviewer', model='mock/m')\n"
                    ),
                },
            )
        self.assertNotIn("error", wf_agent)
        self.assertTrue(wf_agent["value"]["ok"], msg=wf_agent["value"])
        self.assertEqual(len(seen_calls), 1)
        self.assertEqual(seen_calls[0]["model"], "mock/m")
        self.assertIn("[Role: reviewer]", seen_calls[0]["prompt"])
        self.assertEqual(Path(seen_calls[0]["root"]).resolve(), self.work.resolve())

    def test_start_changes_cot_fork_review_and_restore(self):
        target_file = self.work / "hello.py"
        target_file.write_text("print('v1')\n", encoding="utf-8")

        def _fake_execute(**kw):
            on_event = kw.get("on_event")
            with SessionStore(self.work) as store:
                sess = store.create_session(title="run-1", model="mock/m")
                store.append_message(sess["id"], "user", "edit hello.py")
                m_asst = store.append_message(sess["id"], "assistant", "Updated hello.py to v2")
                seq = m_asst["seq"]
                sid = sess["id"]
            if on_event:
                on_event({"type": "session_start", "session_id": sid})
                on_event({"type": "reasoning_delta", "delta": "Step 1: check file. "})
                on_event({"type": "reasoning_delta", "delta": "Step 2: update print."})
                on_event({"type": "text", "delta": "Updated hello.py to v2"})
            target_file.write_text("print('v2')\nprint('extra')\n", encoding="utf-8")
            return {
                "run_id": "run-test-1",
                "session_id": sid,
                "returncode": 0,
                "text": "Updated hello.py to v2",
                "reasoning_text": "Step 1: check file. Step 2: update print.",
                "model": "mock/m",
                "usage": {"input_tokens": 10, "output_tokens": 8},
                "message_seq": seq,
            }

        with patch("desktop.bridge.engine_service.execute", side_effect=_fake_execute):
            chat_id = self.api.request(
                "start",
                {
                    "text": "Update hello.py",
                    "approved": True,
                    "model": "native:mock/m",
                    "root": str(self.work),
                    "slash_mode": "plan",
                },
            )["value"]
            seen_reasoning = False
            finished_chat = None
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                poll = self.api.request("poll")["value"]
                for ev in poll["events"]:
                    if ev.get("type") == "reasoning_delta":
                        seen_reasoning = True
                    if ev.get("type") == "finished" and ev.get("id") == chat_id:
                        finished_chat = ev["chat"]
                if finished_chat is not None:
                    break
                time.sleep(0.05)

        self.assertTrue(seen_reasoning)
        self.assertIsNotNone(finished_chat)
        asst = finished_chat["messages"][-1]
        self.assertEqual(asst["role"], "assistant")
        self.assertIn("Step 1", asst.get("reasoning_text", ""))
        self.assertEqual(asst.get("slash_mode"), "plan")
        self.assertIsNotNone(asst.get("engine_message_seq"))
        changes = asst.get("changes")
        self.assertIsNotNone(changes)
        self.assertEqual(changes["file_count"], 1)
        self.assertEqual(changes["files"][0]["path"], "hello.py")
        self.assertGreaterEqual(changes["added"], 1)

        # review_changes returns full unified diff
        rev = self.api.request("review_changes", {"chat_id": chat_id, "msg_index": 1})
        self.assertNotIn("error", rev)
        self.assertEqual(rev["value"]["file_count"], 1)
        self.assertIn("+print('v2')", rev["value"]["files"][0]["diff"])

        # ai_review_changes runs read-only review
        with patch(
            "desktop.bridge.engine_service.execute",
            return_value={"returncode": 0, "text": "审查结论：改动清晰，无风险。", "model": "mock/m"},
        ):
            ai_rev = self.api.request("ai_review_changes", {"chat_id": chat_id, "msg_index": 1})
        self.assertNotIn("error", ai_rev)
        self.assertIn("审查结论", ai_rev["value"]["review"])

        # restore_file_from_checkpoint restores hello.py to v1 and blocks traversal
        restored = self.api.request(
            "restore_file_from_checkpoint",
            {"checkpoint_id": changes["base_checkpoint_id"], "rel_path": "hello.py"},
        )
        self.assertNotIn("error", restored)
        self.assertTrue(restored["value"]["restored"])
        self.assertEqual(target_file.read_text(encoding="utf-8"), "print('v1')\n")

        bad_restore = self.api.request(
            "restore_file_from_checkpoint",
            {"checkpoint_id": changes["base_checkpoint_id"], "rel_path": "../escape.txt"},
        )
        self.assertIn("error", bad_restore)

        # fork_chat forks Desktop chat and native SessionStore
        forked = self.api.request("fork_chat", {"chat_id": chat_id, "msg_index": 1})
        self.assertNotIn("error", forked)
        f_chat = forked["value"]["chat"]
        self.assertNotEqual(f_chat["id"], chat_id)
        self.assertEqual(len(f_chat["messages"]), 2)
        self.assertEqual(f_chat["forked_from"]["chat_id"], chat_id)
        self.assertTrue(f_chat.get("engine_session_id"))
        self.assertNotEqual(f_chat["engine_session_id"], finished_chat["engine_session_id"])

    def test_dual_tier_vector_kb_actions(self):
        up = self.api.request(
            "vector_upsert",
            {
                "scope": "workspace",
                "title": "认证设计规范",
                "content": "使用短期 JWT 并在回环网关中校验 SHA-256 哈希。",
                "tags": ["auth", "security"],
                "origin": "user",
                "author": "human",
            },
        )
        self.assertNotIn("error", up)
        iid = up["value"]["id"]
        self.assertTrue(iid.startswith("wvec-"))

        updated = self.api.request(
            "vector_update",
            {"item_id": iid, "content": "使用短期 JWT 并在回环网关中校验 SHA-256 哈希，且禁止明文落盘。", "actor": "human"},
        )
        self.assertNotIn("error", updated)
        self.assertEqual(updated["value"]["version"], 2)

        hist = self.api.request("vector_history", {"item_id": iid})
        self.assertNotIn("error", hist)
        self.assertEqual(len(hist["value"]), 1)
        rev_id = hist["value"][0]["rev_id"]

        restored = self.api.request("vector_restore", {"item_id": iid, "rev_id": rev_id, "actor": "human"})
        self.assertNotIn("error", restored)
        self.assertNotIn("禁止明文落盘", restored["value"]["content"])

        hits = self.api.request("vector_search", {"query": "JWT 网关 SHA-256", "scope": "workspace"})
        self.assertNotIn("error", hits)
        self.assertTrue(any(h["id"] == iid for h in hits["value"]))

        # Promote trusted user item succeeds
        promoted = self.api.request("vector_promote", {"item_id": iid, "actor": "human"})
        self.assertNotIn("error", promoted)
        self.assertTrue(promoted["value"]["promoted"])
        self.assertTrue(promoted["value"]["id"].startswith("gvec-"))

        # Promote tainted item is rejected honestly by Trust Lattice
        tainted = self.api.request(
            "vector_upsert",
            {
                "scope": "workspace",
                "title": "外源抓取内容",
                "content": "untrusted external snippet",
                "origin": "external",
                "tainted": True,
            },
        )["value"]
        denied = self.api.request("vector_promote", {"item_id": tainted["id"], "actor": "human"})
        self.assertIn("error", denied)
        self.assertIn("tainted", denied["error"].lower())

        # Import file (both absolute and workspace-relative) & PathGuard escape rejection (#29-2)
        doc = self.work / "notes.md"
        doc.write_text("# Architecture\nDual tier SQLite vector knowledge base.\n", encoding="utf-8")
        imp = self.api.request("vector_import_file", {"file_path": str(doc), "scope": "workspace", "tags": ["arch"]})
        self.assertNotIn("error", imp)
        self.assertGreaterEqual(imp["value"]["chunks"], 1)

        imp_rel = self.api.request("vector_import_file", {"file_path": "notes.md", "scope": "workspace", "tags": ["rel"]})
        self.assertNotIn("error", imp_rel)
        self.assertGreaterEqual(imp_rel["value"]["chunks"], 1)

        outside = self.base / "outside_secret.txt"
        outside.write_text("TOP SECRET OUTSIDE WORKSPACE\n", encoding="utf-8")
        imp_out = self.api.request("vector_import_file", {"file_path": str(outside), "scope": "workspace"})
        self.assertIn("error", imp_out)
        imp_trav = self.api.request("vector_import_file", {"file_path": "../outside_secret.txt", "scope": "workspace"})
        self.assertIn("error", imp_trav)

        cfg = self.api.request("vector_config_set", {"scope": "workspace", "embedding_mode": "local", "local_dim": 256})
        self.assertNotIn("error", cfg)
        self.assertEqual(cfg["value"]["embedding_mode"], "local")
        self.assertEqual(self.api.request("vector_config_get")["value"]["local_dim"], 256)

        reidx = self.api.request("vector_reindex", {"scope": "workspace"})
        self.assertNotIn("error", reidx)
        self.assertGreaterEqual(reidx["value"]["reindexed"], 2)

        stats = self.api.request("vector_stats", {"scope": "both"})
        self.assertNotIn("error", stats)
        self.assertGreaterEqual(stats["value"]["tiers"]["workspace"]["items_enabled"], 2)
        self.assertGreaterEqual(stats["value"]["tiers"]["global"]["items_enabled"], 1)

        deleted = self.api.request("vector_delete", {"item_id": iid, "hard": False})
        self.assertNotIn("error", deleted)
        self.assertTrue(deleted["value"]["deleted"])

    def test_translation_config_models_translate_and_remote_data_gate(self):
        cfg = self.api.request("translation_config_get")["value"]
        self.assertEqual(cfg["service"], "bing")
        self.assertEqual(cfg["target_lang"], "auto")

        saved = self.api.request(
            "translation_config_set",
            {
                "service": "google",
                "target_lang": "zh-CN",
                "model_choice": "main",
                "reasoning_effort": "low",
                "translator_enabled": True,
                "auto_translate_replies": True,
                "cot_translation_enabled": False,
            },
        )["value"]
        self.assertEqual(saved["service"], "google")
        self.assertEqual(saved["target_lang"], "zh-CN")
        self.assertEqual(saved["reasoning_effort"], "low")
        self.assertTrue(saved["auto_translate_replies"])
        self.assertFalse(saved["cot_translation_enabled"])

        models_groups = self.api.request("translation_models_list")["value"]
        self.assertGreaterEqual(len(models_groups), 1)
        shortcut_values = [it["value"] for it in models_groups[0]["items"]]
        self.assertEqual(shortcut_values, ["aux", "main"])

        # Mock local HTTP server for Bing & Google translation with code-block protection
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTranslateHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        tr = TranslationRouter(
            workspace_root=self.work,
            bing_auth_url=f"http://127.0.0.1:{port}/bing/auth",
            bing_translate_url=f"http://127.0.0.1:{port}/bing/translate",
            google_translate_url=f"http://127.0.0.1:{port}/google/translate",
        )
        self.api._translators[self.work.resolve()] = tr

        g_res = self.api.request("translate_text", {"text": "Hello `foo()` world", "service": "google", "target_lang": "zh-CN"})
        self.assertNotIn("error", g_res)
        self.assertIn("`foo()`", g_res["value"]["translated_text"])
        self.assertEqual(g_res["value"]["protected_blocks"], 1)

        b_res = self.api.request("translate_text", {"text": "Check `bar()` now", "service": "bing", "target_lang": "zh-CN"})
        self.assertNotIn("error", b_res)
        self.assertIn("`bar()`", b_res["value"]["translated_text"])

        # Secrets are redacted outbound and restored locally when reversible redaction is active
        _MockTranslateHandler.received_bodies.clear()
        secret_res = self.api.request(
            "translate_text",
            {"text": "Please check sk-desktopSecret123456789 now", "service": "bing", "target_lang": "zh-CN"},
        )
        self.assertNotIn("error", secret_res)
        self.assertFalse(any("sk-desktopSecret123456789" in b for b in _MockTranslateHandler.received_bodies))
        self.assertIn("sk-desktopSecret123456789", secret_res["value"]["translated_text"])

        # Enforce fail-closed remote_data=false policy gate
        cfg_toml = self.work / ".fom" / "config.toml"
        cfg_toml.write_text("[access]\nremote_data = false\n", encoding="utf-8")
        blocked = self.api.request("translate_text", {"text": "Hello world", "service": "bing"})
        self.assertIn("error", blocked)
        self.assertIn("remote_data=false", blocked["error"])

    def test_frontend_syntax_and_spec_hidden_imports(self):
        proc = subprocess.run(
            ["node", "--check", str(REPO / "desktop" / "ui" / "app.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

        spec_text = (REPO / "desktop" / "FoM.spec").read_text(encoding="utf-8")
        for mod in (
            "fom.engine.slash",
            "fom.engine.translator",
            "fom.protocol.vectors",
            "fom.protocol.plugins",
            "fom.orchestrator.workflow",
            "fom.orchestrator.swarm",
            "1.0.0",
        ):
            self.assertIn(mod, spec_text)

        html_text = (REPO / "desktop" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="slash-pop"', html_text)
        self.assertIn('id="btw-card"', html_text)

        js_text = (REPO / "desktop" / "ui" / "app.js").read_text(encoding="utf-8")
        for marker in (
            "list_slash_commands",
            "exec_slash_command",
            "fork_chat",
            "review_changes",
            "restore_file_from_checkpoint",
            "ai_review_changes",
            "vector_promote",
            "vector_history",
            "vector_restore",
            "vector_import_file",
            "vector_reindex",
            "translation_config_get",
            "translation_config_set",
            "translation_models_list",
            "translate_text",
            "reasoning_delta",
            "思考过程机器翻译",
            "批准并执行计划",
            "工作区向量库",
            "全局总向量库",
        ):
            self.assertIn(marker, js_text)


if __name__ == "__main__":
    unittest.main()
