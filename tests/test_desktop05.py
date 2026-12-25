"""Track F tests for FoM Desktop v0.5 unified native engine workbench."""

import ast
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.bridge import Bridge
from fom.engine.store import SessionStore
from fom.protocol import LayeredMemory, RegretLedger

REPO = Path(__file__).resolve().parents[1]


class DesktopV05Tests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.home = self.base / "home"
        self.work = self.base / "work"
        self.global_dir = self.base / "global"
        self.work.mkdir(parents=True)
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

    def _settle(self, timeout=4.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.api._running:
                return
            time.sleep(0.02)
        self.fail("Background job did not settle in time")

    def test_native_route_and_steering_queue(self):
        captured = {}
        entered = threading.Event()
        release = threading.Event()

        def fake_execute(**kw):
            captured.update(kw)
            on_event = kw["on_event"]
            on_event({"type": "session_start", "session_id": "sess-native-1"})
            on_event(
                {
                    "type": "why_this",
                    "query": "sqlite",
                    "kind": "memory",
                    "matched": 1,
                    "selected": [{"kind": "memory", "name": "wal", "origin": "user"}],
                }
            )
            on_event({"type": "text", "delta": "hi "})
            entered.set()
            release.wait(3)
            # Drain steering injected mid-turn
            steered = []
            sq = kw["steering_queue"]
            while not sq.empty():
                steered.append(sq.get_nowait())
            captured["steered"] = steered
            return {
                "run_id": "run-n1",
                "session_id": "sess-native-1",
                "text": "hi done",
                "returncode": 0,
                "status": "done",
                "model": "gs-ds/deepseek-flash",
                "usage": {
                    "model_calls": 1,
                    "tool_calls": 0,
                    "input_tokens": 100,
                    "cached_tokens": 60,
                    "output_tokens": 20,
                    "cost_usd": 0.0012,
                },
                "why_this": [
                    {
                        "query": "sqlite",
                        "kind": "memory",
                        "matched": 1,
                        "selected": [
                            {"kind": "memory", "name": "wal", "origin": "user"}
                        ],
                    }
                ],
            }

        with (
            patch("fom.magpie.config", return_value={"model": "gs-ds/deepseek-flash"}),
            patch("desktop.bridge.engine_service.execute", side_effect=fake_execute),
        ):
            res = self.api.request(
                "start",
                {"model": "native", "text": "hello native", "approved": True},
            )
            self.assertNotIn("error", res)
            cid = res["value"]
            self.assertTrue(entered.wait(2))
            steer_res = self.api.request(
                "steer", {"id": cid, "text": "focus on WAL mode"}
            )
            self.assertNotIn("error", steer_res)
            self.assertTrue(steer_res["value"]["queued"])
            release.set()
            self._settle()

        self.assertEqual(captured["model"], "gs-ds/deepseek-flash")
        self.assertEqual(captured["steered"], ["focus on WAL mode"])
        self.assertEqual(captured["approval_mode"], "manual")
        self.assertTrue(captured["remote_data"])
        chat = next(c for c in self.api._data["chats"] if c["id"] == cid)
        self.assertEqual(chat["engine_session_id"], "sess-native-1")
        assistant = chat["messages"][-1]
        self.assertEqual(assistant["usage"]["cost_usd"], 0.0012)
        self.assertEqual(assistant["usage"]["cached_tokens"], 60)
        self.assertEqual(len(assistant["why_this"]), 1)

        # Verify explicit native:<model_id> routing overrides Magpie default
        with patch("desktop.bridge.engine_service.execute", side_effect=fake_execute):
            res2 = self.api.request(
                "start",
                {
                    "model": "native:local/qwen-3.8",
                    "text": "explicit model",
                    "approved": True,
                },
            )
            self.assertNotIn("error", res2)
            self._settle()
        self.assertEqual(captured["model"], "local/qwen-3.8")

    def test_approvals_flow_and_session_allow(self):
        store = SessionStore(self.work)
        self.addCleanup(store.close)
        store.create_session(title="test", model="m1", session_id="sess-apr")
        apr1 = store.create_approval("sess-apr", "shell", "run ls", "ls -la")
        apr2 = store.create_approval("sess-apr", "shell", "run echo", "echo hi")

        pending = self.api.request("pending_approvals")["value"]
        self.assertEqual(len(pending), 2)
        self.assertEqual({p["id"] for p in pending}, {apr1["id"], apr2["id"]})

        r1 = self.api.request(
            "approve_tool", {"approval_id": apr1["id"], "decision": "allow_session"}
        )["value"]
        self.assertEqual(r1["status"], "approved")
        self.assertEqual(r1["decision"], "allow_session")
        self.assertIn("sess-apr", self.api._session_allow)

        r2 = self.api.request(
            "approve_tool", {"approval_id": apr2["id"], "decision": "deny"}
        )["value"]
        self.assertEqual(r2["status"], "denied")
        self.assertEqual(len(self.api.request("pending_approvals")["value"]), 0)

        bad = self.api.request(
            "approve_tool", {"approval_id": apr1["id"], "decision": "invalid"}
        )
        self.assertIn("error", bad)

    def test_poll_cursor_and_no_arg_compat(self):
        store = SessionStore(self.work)
        self.addCleanup(store.close)
        store.create_session(title="wal", model="m", session_id="sess-wal")
        store.emit_event("sess-wal", "session_start", {"model": "m"})
        store.emit_event("sess-wal", "model_call", {"turn": 1})

        # No-arg compatibility mode
        self.api._events.append({"type": "text", "delta": "hello"})
        compat = self.api.request("poll")["value"]
        self.assertEqual(set(compat.keys()), {"events", "running"})
        self.assertEqual(len(compat["events"]), 1)
        self.assertEqual(self.api.request("poll")["value"]["events"], [])

        # Cursor mode returns SQLite WAL events and advances cursor
        cur_res = self.api.request("poll", {"cursor": 0})["value"]
        self.assertIn("cursor", cur_res)
        self.assertIn("events_wal", cur_res)
        self.assertEqual(len(cur_res["events_wal"]), 2)
        c1 = cur_res["cursor"]
        self.assertGreater(c1, 0)

        store.emit_event("sess-wal", "run_end", {"status": "done"})
        cur_res2 = self.api.request("poll", {"cursor": c1})["value"]
        self.assertEqual(len(cur_res2["events_wal"]), 1)
        self.assertEqual(cur_res2["events_wal"][0]["type"], "run_end")
        self.assertGreater(cur_res2["cursor"], c1)

    def test_checkpoints_create_list_rollback(self):
        target = self.work / "note.txt"
        target.write_text("v1", encoding="utf-8")

        created = self.api.request("checkpoint_create", {"label": "before edit"})["value"]
        cp_id = created["checkpoint"]["id"]
        self.assertEqual(created["checkpoints"][0]["id"], cp_id)

        target.write_text("v2-modified", encoding="utf-8")
        extra = self.work / "extra.txt"
        extra.write_text("temp", encoding="utf-8")

        listed = self.api.request("checkpoints")["value"]
        self.assertEqual(len(listed["checkpoints"]), 1)

        rolled = self.api.request("checkpoint_rollback", {"id": cp_id})["value"]
        self.assertIn("note.txt", rolled["result"]["restored"])
        self.assertIn("extra.txt", rolled["result"]["removed"])
        self.assertEqual(target.read_text(encoding="utf-8"), "v1")
        self.assertFalse(extra.exists())
        self.assertGreaterEqual(len(rolled["side_effects"]), 1)

    def test_layered_memory_and_capabilities(self):
        add_proj = self.api.request(
            "layered_memory",
            {"action": "add", "content": "使用 unittest 跑测试", "scope": "project"},
        )["value"]
        self.assertEqual(add_proj["added"]["layer"], "project")

        add_glob = self.api.request(
            "layered_memory",
            {"action": "add", "content": "偏爱克制深色主题", "scope": "user"},
        )["value"]
        self.assertEqual(add_glob["added"]["layer"], "global")

        self.api.request(
            "layered_memory",
            {
                "action": "add_aesthetic",
                "title": "深青高对比卡片",
                "polarity": "positive",
                "reason": "清晰克制",
            },
        )
        found = self.api.request("layered_memory", {"query": ""})["value"]
        layers = {i["layer"] for i in found["items"]}
        self.assertTrue({"project", "global"}.issubset(layers))
        self.assertEqual(len(found["aesthetics"]), 1)

        with (
            patch(
                "desktop.bridge.MCPManager.list_servers",
                return_value=[{"name": "demo", "transport": "stdio", "scope": "project"}],
            ),
            patch(
                "desktop.bridge.MCPManager.discover_tools",
                return_value=[
                    {
                        "server": "demo",
                        "name": "ping",
                        "description": "health check",
                        "arg_names": ["host"],
                        "transport": "stdio",
                        "score": 1.0,
                    }
                ],
            ),
        ):
            cap = self.api.request("capabilities", {"query": ""})["value"]
        self.assertIn("tools", cap)
        self.assertEqual(cap["mcp_servers"][0]["name"], "demo")
        self.assertEqual(cap["mcp_tools"][0]["name"], "ping")
        self.assertIn("skills", cap)

    def test_task_graph_and_run_verify(self):
        t1 = self.api.request(
            "new_dag_task",
            {
                "title": "Step 1",
                "verifier_spec": {
                    "type": "command",
                    "command": [sys.executable, "-c", "print('ok')"],
                    "contains": "ok",
                },
            },
        )["value"]["task"]
        t2 = self.api.request(
            "new_dag_task", {"title": "Step 2", "depends_on": [t1["id"]]}
        )["value"]["task"]

        graph = self.api.request("task_graph")["value"]
        self.assertEqual(graph["summary"]["total"], 2)
        self.assertEqual(len(graph["summary"]["blocked_edges"]), 1)
        self.assertEqual(graph["ready"], [t1["id"]])
        self.assertEqual(t2["depends_on"], [t1["id"]])

        # Claim and submit t1 before verifying (state.task_verify requires status=='submitted')
        from fom import state as fom_state
        claimed = fom_state.task_claim(self.work, t1["id"], owner="worker")
        fom_state.task_submit(
            self.work,
            t1["id"],
            claimed["claim_token"],
            handoff="done",
            result="ok",
            source_refs=["test:step1"],
        )
        vres = self.api.request("run_verify", {"task_id": t1["id"]})
        self.assertNotIn("error", vres)
        self.assertTrue(vres["value"]["passed"])
        graph2 = self.api.request("task_graph")["value"]
        self.assertEqual(graph2["summary"]["counts"]["verified"], 1)
        self.assertIn(t2["id"], graph2["ready"])

    def test_run_evals_context_meter_and_epoch_gc_status(self):
        ev = self.api.request("run_evals", {"suite": "all", "save_report": False})["value"]
        self.assertEqual(ev["mode"], "offline")
        self.assertGreaterEqual(ev["suite_count"], 1)
        self.assertIn("avg_score", ev)

        store = SessionStore(self.work)
        self.addCleanup(store.close)
        store.create_session(
            title="meter", model="gs-ds/deepseek-flash", context_window=100000, session_id="s-m"
        )
        store.update_usage(
            "s-m",
            input_tokens=1000,
            cached_tokens=800,
            output_tokens=200,
            cost_usd=0.005,
            context_tokens=25000,
        )
        meter = self.api.request("context_meter", {"session_id": "s-m"})["value"]
        self.assertEqual(meter["utilization"], 0.25)
        self.assertEqual(meter["cache_hit_rate"], 0.8)
        self.assertEqual(meter["cost_usd"], 0.005)

        ledger = RegretLedger(self.work)
        ledger.record("p1", "issue", "expect", category="model_workaround")
        ledger.record("p2", "issue2", "expect2", category="rare_high_stakes")
        gc_status = self.api.request("epoch_gc_status")["value"]
        self.assertEqual(gc_status["total_count"], 2)
        self.assertEqual(gc_status["active_count"], 2)
        self.assertEqual(gc_status["by_category"]["model_workaround"]["active"], 1)
        self.assertEqual(gc_status["by_category"]["rare_high_stakes"]["active"], 1)

    def test_fom_spec_includes_v05_packages_and_assets(self):
        spec_src = (REPO / "desktop" / "FoM.spec").read_text(encoding="utf-8")
        # Valid Python syntax
        ast.parse(spec_src)
        required_hidden = [
            "fom.engine",
            "fom.engine.providers",
            "fom.engine.store",
            "fom.engine.context",
            "fom.engine.tools",
            "fom.engine.hooks",
            "fom.engine.loop",
            "fom.engine.service",
            "fom.engine.cli",
            "fom.runtime",
            "fom.runtime.job_object",
            "fom.runtime.checkpoint",
            "fom.runtime.budget",
            "fom.runtime.guard",
            "fom.runtime.redact",
            "fom.protocol",
            "fom.protocol.trust",
            "fom.protocol.memory",
            "fom.protocol.mcp_client",
            "fom.protocol.skills",
            "fom.protocol.adaptation",
            "fom.protocol.epoch_gc",
            "fom.orchestrator",
            "fom.orchestrator.dag",
            "fom.orchestrator.verifier",
            "fom.orchestrator.worktree",
            "fom.orchestrator.subagent",
            "fom.orchestrator.scheduler",
            "evals",
            "evals.runner",
        ]
        for mod in required_hidden:
            self.assertIn(f"'{mod}'", spec_src, f"Missing hiddenimport: {mod}")
        self.assertIn("'evals'", spec_src)
        self.assertIn("'extensions'", spec_src)
        self.assertIn("forge_base/fom", spec_src)


if __name__ == "__main__":
    unittest.main()
