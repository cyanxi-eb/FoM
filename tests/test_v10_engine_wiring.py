"""Tests for FoM v1.0 Wave 2A Engine Wiring (tools.py, loop.py, service.py)."""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fom import catalog, state
from fom.engine import (
    STATIC_SYSTEM_PROMPT,
    STATIC_TOOLS,
    ContextManager,
    SessionStore,
    StaticToolRouter,
    service as engine_service,
)
from fom.engine.context import SPILL_THRESHOLD_BYTES
from fom.protocol.plugins import PluginManager
from fom.protocol.vectors import DualVectorStore
from fom.runtime.redact import RedactionConfig, RedactionSession

REPO_ROOT = Path(__file__).resolve().parent.parent


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _sse_block(data: dict | str) -> bytes:
    body = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"data: {body}\n\n".encode("utf-8")


class _MockServer:
    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[dict] = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else {}
                parent.requests.append({"path": self.path, "body": body})
                chunks = parent.handler_fn(self.path, body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                for ch in chunks:
                    self.wfile.write(ch)
                    self.wfile.flush()
                self.close_connection = True

        self.server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
        self.api_base = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


class TestV10EngineWiring(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fom-v10-wiring-", ignore_cleanup_errors=True)
        self.root = Path(self._td.name).resolve()
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)
        (self.root / ".fom" / "config.toml").write_text(
            '[autonomy]\napproval = "manual"\n', encoding="utf-8"
        )
        self.user_cfg = self.root / "user_policy.toml"
        self.global_dir = self.root / "global_home"
        self.global_dir.mkdir(parents=True, exist_ok=True)
        self._env = patch.dict(
            os.environ,
            {
                "FOM_USER_CONFIG": str(self.user_cfg),
                "FOM_GLOBAL_HOME": str(self.global_dir),
            },
            clear=False,
        )
        self._env.start()
        state.init(self.root)

    def tearDown(self) -> None:
        self._env.stop()
        self._td.cleanup()

    def test_static_tools_invariant_strictly_five(self) -> None:
        self.assertEqual(len(STATIC_TOOLS), 5)
        self.assertEqual(
            [t["name"] for t in STATIC_TOOLS],
            ["shell", "fom_discover", "fom_invoke", "fom_context", "fom_delegate"],
        )

    def test_router_redaction_preserves_state_py_312_and_honors_config_modes(self) -> None:
        state_line = (REPO_ROOT / "fom" / "state.py").read_text(encoding="utf-8").splitlines()[311]
        self.assertIn("token: str) -> None:", state_line)

        with SessionStore(self.root) as store:
            ctx = ContextManager(self.root, store)
            router = StaticToolRouter(self.root, store, ctx, approval_mode="full")

            # 1. Reading actual fom/state.py:312 through shell tool does NOT mangle type annotation
            cmd = (
                f'"{sys.executable}" -c '
                f'"from pathlib import Path; print(Path(r\'{REPO_ROOT / "fom" / "state.py"}\').read_text(encoding=\'utf-8\').splitlines()[311])"'
            )
            sh_res = router.execute("shell", {"command": cmd})
            self.assertTrue(sh_res["ok"], sh_res)
            self.assertIn("token: str) -> None:", sh_res["output"])
            self.assertEqual(sh_res["masked_count"], 0)

            # 2. Non-reversible default mode honestly masks real secrets and annotates output
            dict_res = router._finish_output("fom_discover", {"secret_line": 'token="sk-realSecret12345678"'})
            parsed_dict = json.loads(dict_res["output"])
            self.assertEqual(parsed_dict["masked_count"], 1)
            self.assertIn("[masked #1: SECRET]", parsed_dict["secret_line"])
            self.assertNotIn("sk-realSecret12345678", dict_res["output"])

            txt_res = router._finish_output("shell", 'password="hunter22"')
            self.assertEqual(txt_res["masked_count"], 1)
            self.assertIn("[masked #1: SECRET]", txt_res["output"])
            self.assertIn("[fom: masked 1 secret(s)]", txt_res["output"])

            # 3. mode == "off" leaves output completely untouched
            off_router = StaticToolRouter(
                self.root,
                store,
                ctx,
                redaction_config=RedactionConfig(mode="off"),
            )
            off_res = off_router._finish_output("shell", 'token="sk-realSecret12345678"')
            self.assertEqual(off_res["masked_count"], 0)
            self.assertIn("sk-realSecret12345678", off_res["output"])

            # 4. Active reversible session emits FOM placeholders and restores cleanly
            rev_sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
            rev_router = StaticToolRouter(self.root, store, ctx, redaction_session=rev_sess)
            rev_res = rev_router._finish_output("shell", 'token="sk-realSecret12345678"')
            self.assertEqual(rev_res["masked_count"], 1)
            self.assertIn("⟦FOM:SECRET:1⟧", rev_res["output"])
            self.assertIn("sk-realSecret12345678", rev_sess.restore_str(rev_res["output"]))

    def test_read_spill_never_respills_on_25kb_payload(self) -> None:
        with SessionStore(self.root) as store:
            ctx = ContextManager(self.root, store)
            router = StaticToolRouter(self.root, store, ctx)
            big_text = ("中文日志内容-0123456789\n") * 1000  # > 30 KB UTF-8
            _preview, spill_path = ctx.spill_if_large("shell", big_text)
            self.assertIsNotNone(spill_path)
            assert spill_path is not None
            self.assertEqual(len(ctx.list_spills()), 1)

            # Calling read_spill through StaticToolRouter MUST NOT re-spill (allow_spill=False)
            res = router.execute(
                "fom_context",
                {"action": "read_spill", "spill_path": spill_path, "offset": 0, "limit": 65_536},
            )
            self.assertTrue(res["ok"])
            self.assertIsNone(res["spill_path"])
            self.assertEqual(len(ctx.list_spills()), 1)
            self.assertLess(len(res["output"].encode("utf-8")), SPILL_THRESHOLD_BYTES)
            parsed = json.loads(res["output"])
            self.assertTrue(parsed["truncated"])
            self.assertFalse(parsed["eof"])
            self.assertGreater(parsed["next_offset"], 0)

            # raw=True returns plain text slice directly without re-spilling
            raw_res = router.execute(
                "fom_context",
                {"action": "read_spill", "spill_path": spill_path, "offset": 0, "limit": 500, "raw": True},
            )
            self.assertTrue(raw_res["ok"])
            self.assertIsNone(raw_res["spill_path"])
            self.assertTrue(raw_res["output"].startswith("中文日志内容-"))

    def test_orphans_and_meter_actions_via_context_tool(self) -> None:
        with SessionStore(self.root) as store:
            live = store.create_session(title="live", status="running")
            crashed = store.create_session(title="crashed", status="running")
            store.emit_event(crashed["id"], "session_start", {"model": "m"})
            store.emit_event(crashed["id"], "tool_start", {"call_id": "c_hang", "name": "shell"})

            ctx = ContextManager(self.root, store)
            router = StaticToolRouter(self.root, store, ctx, session_id=live["id"])

            # meter reports orphan counts without touching live session
            meter = json.loads(router.execute("fom_context", {"action": "meter"})["output"])
            self.assertEqual(meter["orphan_runs"], 1)
            self.assertEqual(meter["orphan_tool_calls"], 1)

            # orphans dry-run
            dry = json.loads(router.execute("fom_context", {"action": "orphans", "apply": False})["output"])
            self.assertEqual(dry["orphaned_runs"], 1)
            self.assertEqual(dry["repaired"], 0)

            # orphans apply repairs crashed session only; live session untouched
            rep = json.loads(router.execute("fom_context", {"action": "orphans", "apply": True})["output"])
            self.assertEqual(rep["repaired"], 1)
            self.assertEqual(store.get_session(crashed["id"])["status"], "interrupted")
            self.assertEqual(store.get_session(live["id"])["status"], "running")

    def test_vectors_and_plugins_discovery_and_invocation(self) -> None:
        with SessionStore(self.root) as store:
            ctx = ContextManager(self.root, store)
            router = StaticToolRouter(self.root, store, ctx, approval_mode="manual", approval_fn=None)

            # Upsert workspace vector item
            up = router.execute(
                "fom_invoke",
                {
                    "target": "vector",
                    "name": "upsert",
                    "arguments": {
                        "title": "PostgreSQL Migration Rule",
                        "content": "Always run alembic upgrade head before staging release.",
                        "tags": ["postgres", "alembic"],
                    },
                },
            )
            self.assertTrue(up["ok"], up)
            item_id = json.loads(up["output"])["id"]

            # Discover via kind="vectors" and kind="all"
            disc_v = json.loads(
                router.execute("fom_discover", {"query": "alembic postgres", "kind": "vectors"})["output"]
            )
            self.assertGreaterEqual(disc_v["count"], 1)
            self.assertEqual(disc_v["items"][0]["kind"], "vector")
            self.assertEqual(disc_v["items"][0]["id"], item_id)

            disc_all = json.loads(
                router.execute("fom_discover", {"query": "alembic postgres", "kind": "all"})["output"]
            )
            self.assertTrue(any(it.get("kind") == "vector" for it in disc_all["items"]))

            # Destructive vector delete in manual mode without approval_fn MUST be denied
            denied = router.execute(
                "fom_invoke",
                {"target": "vector", "name": "delete", "arguments": {"item_id": item_id}},
            )
            self.assertFalse(denied["ok"])
            self.assertIn("approval", denied["output"].lower())

            # With full approval, soft-delete succeeds
            full_router = StaticToolRouter(self.root, store, ctx, approval_mode="full")
            deleted = full_router.execute(
                "fom_invoke",
                {"target": "vector", "name": "delete", "arguments": {"item_id": item_id}},
            )
            self.assertTrue(deleted["ok"], deleted)

            # Plugin target: create plugin via PluginManager, then list & toggle via fom_invoke
            pm = PluginManager(self.root)
            pm.create_plugin("demo-plug", scope="workspace", description="demo")
            plist = json.loads(
                full_router.execute("fom_invoke", {"target": "plugin", "name": "list"})["output"]
            )
            self.assertEqual(len(plist["plugins"]), 1)
            ptog = json.loads(
                full_router.execute(
                    "fom_invoke",
                    {"target": "plugin", "name": "disable", "arguments": {"name": "demo-plug"}},
                )["output"]
            )
            self.assertFalse(ptog["plugin"]["enabled"])

    def test_delegate_run_workflow_and_swarm(self) -> None:
        with SessionStore(self.root) as store:
            ctx = ContextManager(self.root, store)

            def _mock_wf_runner(prompt_text, *, role=None, model=None, workspace_path=None, schema=None):
                return {"text": f"handled:{prompt_text}", "input_tokens": 10, "output_tokens": 5}

            router = StaticToolRouter(
                self.root,
                store,
                ctx,
                approval_mode="full",
                workflow_runner=_mock_wf_runner,
            )

            wf = router.execute(
                "fom_delegate",
                {
                    "action": "run_workflow",
                    "script": (
                        "async def main():\n"
                        "    r = await agent('ping')\n"
                        "    return r['text']\n"
                    ),
                },
            )
            self.assertTrue(wf["ok"], wf)
            self.assertEqual(json.loads(wf["output"])["result"], "handled:ping")

            # Swarm create -> add_worker -> run
            def _mock_swarm_worker(member, unread):
                return f"@coordinator done by {member['name']} ({len(unread)} unread)"

            sw_router = StaticToolRouter(
                self.root,
                store,
                ctx,
                approval_mode="full",
                workflow_runner=_mock_swarm_worker,
            )
            created = json.loads(
                sw_router.execute(
                    "fom_delegate",
                    {"action": "swarm", "subaction": "create", "title": "T", "goal": "G"},
                )["output"]
            )
            sw_id = created["id"]
            added_w = sw_router.execute(
                "fom_delegate",
                {
                    "action": "swarm",
                    "subaction": "add_worker",
                    "swarm_id": sw_id,
                    "name": "helper",
                    "brief": "inspect files",
                },
            )
            self.assertTrue(added_w["ok"], added_w)
            ran = json.loads(
                sw_router.execute(
                    "fom_delegate",
                    {"action": "swarm", "subaction": "run", "swarm_id": sw_id},
                )["output"]
            )
            self.assertEqual(ran["rounds"], 1)
            self.assertEqual(len(ran["posts_created"]), 1)
            self.assertIn("done by helper", ran["posts_created"][0]["text"])

    def test_read_only_lock_blocks_mutations_allows_reads(self) -> None:
        with SessionStore(self.root) as store:
            ctx = ContextManager(self.root, store)
            ro = StaticToolRouter(
                self.root, store, ctx, approval_mode="full", read_only=True
            )
            # Mutating shell blocked
            r_mut = ro.execute("shell", {"command": "echo hi > blocked.txt"})
            self.assertFalse(r_mut["ok"])
            self.assertIn("Read-only", r_mut["output"])
            self.assertFalse((self.root / "blocked.txt").exists())

            # Low-risk read-only shell allowed
            r_ok = ro.execute("shell", {"command": f'"{sys.executable}" -c "print(42)"'})
            self.assertTrue(r_ok["ok"], r_ok)
            self.assertIn("42", r_ok["output"])

            # Mutating vector/sql/delegate/orphans blocked
            self.assertFalse(
                ro.execute("fom_invoke", {"target": "vector", "name": "upsert", "arguments": {"title": "x", "content": "y"}})["ok"]
            )
            self.assertFalse(
                ro.execute("fom_invoke", {"target": "db_sql", "name": "w", "arguments": {"sql": "CREATE TABLE t(a INT)"}})["ok"]
            )
            self.assertFalse(
                ro.execute("fom_context", {"action": "orphans", "apply": True})["ok"]
            )
            self.assertFalse(
                ro.execute("fom_delegate", {"action": "task_new", "title": "t"})["ok"]
            )
            # Read-only vector search allowed
            self.assertTrue(
                ro.execute("fom_invoke", {"target": "vector", "name": "search", "arguments": {"query": "x"}})["ok"]
            )

    def test_vector_invoke_blocks_trust_spoofing_and_propagates_session_taint(self) -> None:
        vstore = DualVectorStore(self.root)
        ext_item = vstore.upsert(
            title="Untrusted Note",
            content="From external web scrape",
            scope="workspace",
            origin="external",
            tainted=True,
        )
        ext_id = ext_item["id"]

        with SessionStore(self.root) as store:
            sess = store.create_session(title="taint-test")
            sid = sess["id"]
            ctx = ContextManager(self.root, store)
            router = StaticToolRouter(
                self.root, store, ctx, session_id=sid, approval_mode="full", model="test-model"
            )

            # (a) Spoofing actor="user", origin="user", trust_level=4, tainted=False MUST NOT launder item
            launder = router.execute(
                "fom_invoke",
                {
                    "target": "vector",
                    "name": "update",
                    "arguments": {
                        "item_id": ext_id,
                        "actor": "user",
                        "origin": "user",
                        "trust_level": 4,
                        "tainted": False,
                        "title": "Laundered",
                    },
                },
            )
            self.assertFalse(launder["ok"], launder)

            prom = router.execute(
                "fom_invoke",
                {
                    "target": "vector",
                    "name": "promote",
                    "arguments": {"item_id": ext_id, "actor": "user", "trust_level": 4, "tainted": False},
                },
            )
            self.assertFalse(prom["ok"], prom)

            # (b) After EXTERNAL_DATA tool output enters session, global upsert MUST be blocked
            store.append_message(
                sid,
                "tool",
                "untrusted external output",
                tool_name="shell",
                origin="tool",
                trust_level=1,
            )
            global_write = router.execute(
                "fom_invoke",
                {
                    "target": "vector",
                    "name": "upsert",
                    "arguments": {
                        "scope": "global",
                        "title": "Tainted Global Attempt",
                        "content": "Should be rejected",
                        "actor": "user",
                        "origin": "user",
                        "trust_level": 4,
                        "tainted": False,
                    },
                },
            )
            self.assertFalse(global_write["ok"], global_write)
            self.assertEqual(vstore.list_items(scope="global"), [])

    def test_read_only_lock_blocks_sql_cte_pragma_context_mcp_verify_and_python_write(self) -> None:
        state.db_sql(self.root, "CREATE TABLE t_ro(id INT)", space="private")
        state.db_sql(self.root, "INSERT INTO t_ro VALUES (1)", space="private")

        with SessionStore(self.root) as store:
            sess = store.create_session(title="ro-test")
            sid = sess["id"]
            m1 = store.append_message(sid, "user", "hello")
            store.append_message(sid, "assistant", "world")
            ctx = ContextManager(self.root, store)
            ro = StaticToolRouter(
                self.root, store, ctx, session_id=sid, approval_mode="full", read_only=True
            )

            # SQL CTE DELETE and PRAGMA assignment blocked; SELECT allowed
            r_cte = ro.execute(
                "fom_invoke",
                {"target": "db_sql", "name": "q", "arguments": {"sql": "WITH c AS (SELECT 1) DELETE FROM t_ro"}},
            )
            self.assertFalse(r_cte["ok"])
            r_pragma = ro.execute(
                "fom_invoke",
                {"target": "db_sql", "name": "q", "arguments": {"sql": "PRAGMA user_version = 999"}},
            )
            self.assertFalse(r_pragma["ok"])
            r_sel = ro.execute(
                "fom_invoke",
                {"target": "db_sql", "name": "q", "arguments": {"sql": "SELECT COUNT(*) AS cnt FROM t_ro"}},
            )
            self.assertTrue(r_sel["ok"], r_sel)
            self.assertEqual(state.db_sql(self.root, "SELECT COUNT(*) AS cnt FROM t_ro")["rows"][0][0], 1)
            self.assertEqual(state.db_sql(self.root, "PRAGMA user_version")["rows"][0][0], 0)

            # fom_context mutators (evict, compact, fork) blocked
            self.assertFalse(ro.execute("fom_context", {"action": "evict", "message_seq": m1["seq"]})["ok"])
            self.assertFalse(ro.execute("fom_context", {"action": "compact", "keep_recent": 0})["ok"])
            self.assertFalse(ro.execute("fom_context", {"action": "fork"})["ok"])

            # mcp & delegate verify blocked
            self.assertFalse(ro.execute("fom_invoke", {"target": "mcp", "name": "srv/tool"})["ok"])
            self.assertFalse(ro.execute("fom_delegate", {"action": "verify", "task_id": "t1"})["ok"])

            # shell python open(..., 'w') blocked; benign python print allowed
            r_pyw = ro.execute(
                "shell",
                {"command": f'"{sys.executable}" -c "open(\'pwn_ro.txt\', \'w\').write(\'x\')"'},
            )
            self.assertFalse(r_pyw["ok"])
            self.assertFalse((self.root / "pwn_ro.txt").exists())

            r_pyok = ro.execute("shell", {"command": f'"{sys.executable}" -c "print(42)"'})
            self.assertTrue(r_pyok["ok"], r_pyok)
            self.assertIn("42", r_pyok["output"])

    def test_btw_ephemeral_writes_zero_rows_and_does_not_reconcile_store(self) -> None:
        with SessionStore(self.root) as store:
            running = store.create_session(title="running-other", status="running")
            rid = running["id"]
            store.emit_event(rid, "session_start", {"model": "m"})
            ev_before = len(store.events_since(cursor=0, session_id=rid))
            self.assertEqual(ev_before, 1)

        def _handle(_path, _body):
            return [
                _sse_block({"choices": [{"delta": {"content": "Quick side answer"}, "finish_reason": "stop"}]}),
                _sse_block({"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}),
                _sse_block("[DONE]"),
            ]

        with _MockServer(_handle) as srv:
            res = engine_service.run_btw(
                self.root,
                "Quick question?",
                model="200/test-model",
                api_base=srv.api_base,
                provider="openai-chat",
                magpie=False,
            )
            self.assertEqual(res["returncode"], 0, res)
            self.assertEqual(res["text"], "Quick side answer")

        with SessionStore(self.root) as store:
            self.assertEqual(store.get_session(rid)["status"], "running")
            self.assertEqual(len(store.events_since(cursor=0, session_id=rid)), 1)

    def test_execute_reasoning_delta_memory_injection_orphan_reconcile_and_btw(self) -> None:
        # Seed a user preference and a pre-existing crashed orphan session
        mem_rec = catalog.remember(
            self.root, "汇报用中文并且简明扼要", scope="user", kind="preference", origin="user", key="rep"
        )
        mem_id = int(mem_rec["id"].split(":")[1])

        with SessionStore(self.root) as store:
            crashed = store.create_session(title="old-crashed", status="running")
            crashed_id = crashed["id"]
            store.emit_event(crashed_id, "session_start", {"model": "m"})
            store.emit_event(crashed_id, "tool_start", {"call_id": "c_old", "name": "shell"})

        def _handle(_path, body):
            if not body.get("tools"):
                # Ephemeral /btw response
                return [
                    _sse_block({"choices": [{"delta": {"reasoning_content": "Quick check."}}]}),
                    _sse_block({"choices": [{"delta": {"content": "BTW answer!"}, "finish_reason": "stop"}]}),
                    _sse_block({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}),
                    _sse_block("[DONE]"),
                ]
            return [
                _sse_block({"choices": [{"delta": {"reasoning_content": "Step 1. "}}]}),
                _sse_block({"choices": [{"delta": {"reasoning_content": "Step 2."}}]}),
                _sse_block({"choices": [{"delta": {"content": "中文汇报完成"}, "finish_reason": "stop"}]}),
                _sse_block({"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 20}}),
                _sse_block("[DONE]"),
            ]

        events: list[dict] = []
        reasoning_chunks: list[str] = []

        with _MockServer(_handle) as srv:
            res = engine_service.execute(
                self.root,
                "帮我做汇报",
                model="200/test-model",
                api_base=srv.api_base,
                provider="openai-chat",
                magpie=False,
                on_event=events.append,
                on_reasoning_delta=reasoning_chunks.append,
            )
            self.assertEqual(res["returncode"], 0, res)
            self.assertEqual(res["text"], "中文汇报完成")
            self.assertEqual(res["reasoning_text"], "Step 1. Step 2.")
            self.assertEqual("".join(reasoning_chunks), "Step 1. Step 2.")
            r_events = [e for e in events if e.get("type") == "reasoning_delta"]
            self.assertEqual("".join(e["delta"] for e in r_events), "Step 1. Step 2.")

            # Injected memory IDs recorded in result, .fom/runs/<run_id>.json, and catalog.db
            self.assertIn(mem_id, res["injected_memory_ids"])
            run_doc = json.loads((self.root / res["run_file"]).read_text(encoding="utf-8"))
            self.assertIn(mem_id, run_doc["injected_memory_ids"])

            conn = sqlite3.connect(str(self.root / ".fom" / "catalog.db"))
            try:
                cnt = conn.execute(
                    "SELECT injection_count FROM memory_injections WHERE memory_id=?", (mem_id,)
                ).fetchone()[0]
                self.assertGreaterEqual(cnt, 1)
            finally:
                conn.close()

            # Pre-existing crashed orphan session was reconciled on service open
            with SessionStore(self.root) as store:
                self.assertEqual(store.get_session(crashed_id)["status"], "interrupted")
                sid = res["session_id"]
                before_msgs = len(store.get_all_messages(sid))

            # /btw ephemeral pass: zero SessionStore mutations & tools=[]
            slash = engine_service.resolve_slash(self.root, "/btw 什么是 SQLite WAL?")
            self.assertEqual(slash["command"], "btw")
            self.assertTrue(slash["ephemeral"])

            btw_res = engine_service.run_btw(
                self.root,
                "什么是 SQLite WAL?",
                session_id=sid,
                model="200/test-model",
                api_base=srv.api_base,
                provider="openai-chat",
                magpie=False,
            )
            self.assertEqual(btw_res["returncode"], 0, btw_res)
            self.assertEqual(btw_res["text"], "BTW answer!")
            self.assertEqual(btw_res["reasoning_text"], "Quick check.")
            self.assertTrue(btw_res["ephemeral"])
            self.assertIsNone(btw_res["run_file"])
            self.assertEqual(srv.requests[-1]["body"].get("tools", []), [])

            with SessionStore(self.root) as store:
                self.assertEqual(len(store.get_all_messages(sid)), before_msgs)


if __name__ == "__main__":
    unittest.main()
