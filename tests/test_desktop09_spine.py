"""Desktop-0.9 unit and Bridge integration tests for Native Model Spine."""

from __future__ import annotations

import ast
import http.server
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from desktop.bridge import Bridge, plugin
from fom.engine.gateway import stop_in_process_gateway
from fom.engine.store import SessionStore
from fom.engine.usage_ledger import UsageLedger

REPO = Path(__file__).resolve().parents[1]


class _MockUpstreamHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.endswith("/models"):
            body = json.dumps(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": "local-qwen-coder",
                            "label": "Local Qwen Coder",
                            "context_window": 65536,
                            "max_output_tokens": 8192,
                        }
                    ],
                }
            ).encode("utf-8")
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


class DesktopV09SpineTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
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

    def test_builtin_spine_panel_in_snapshot(self):
        snap = self.api.request("snapshot")
        self.assertNotIn("error", snap)
        plugins = snap["value"]["plugins"]
        spine_plugin = next((p for p in plugins if p["id"] == "core.spine"), None)
        self.assertIsNotNone(spine_plugin)
        self.assertEqual(spine_plugin["name"], "模型中枢")
        self.assertEqual(spine_plugin["icon"], "sliders-horizontal")
        self.assertEqual(spine_plugin["panels"][0]["slot"], "left")
        self.assertEqual(spine_plugin["panels"][0]["blocks"], [{"type": "spine"}])

        # Verify custom JSON extension validator also permits "spine" block type
        ext_path = self.base / "spine_ext.json"
        ext_path.write_text(
            json.dumps(
                {
                    "api": 1,
                    "id": "custom.spine",
                    "name": "Spine Mirror",
                    "panels": [
                        {
                            "id": "main",
                            "title": "中枢视图",
                            "slot": "right",
                            "blocks": [{"type": "spine"}],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        parsed = plugin(ext_path)
        self.assertEqual(parsed["panels"][0]["blocks"][0]["type"], "spine")

    def test_spine_status_presets_and_zero_secret_leakage(self):
        raw_api_key = "sk-live-SuperSecretCredentialValue9876"
        added = self.api.request(
            "spine_action",
            {
                "action": "provider_add",
                "preset_or_id": "deepseek",
                "api_key": raw_api_key,
                "budget_daily_usd": 5.0,
            },
        )
        self.assertNotIn("error", added)
        self.assertNotIn(raw_api_key, json.dumps(added))

        gk = self.api.request(
            "spine_action",
            {
                "action": "gateway_key_add",
                "name": "unit-client",
                "access": "full",
                "allowed_models": ["deepseek/*"],
                "max_usd": 2.5,
            },
        )
        self.assertNotIn("error", gk)
        raw_gk_token = gk["value"]["token"]
        self.assertTrue(raw_gk_token.startswith("fom-gk-"))

        status_resp = self.api.request("spine_status")
        self.assertNotIn("error", status_resp)
        status = status_resp["value"]

        self.assertEqual(len(status["presets"]), 18)
        serialized = json.dumps(status, ensure_ascii=False)
        self.assertNotIn(raw_api_key, serialized)
        self.assertNotIn("sk-live-", serialized)
        self.assertNotIn(raw_gk_token, serialized)

        ds = next(p for p in status["providers"] if p["id"] == "deepseek")
        self.assertEqual(ds["key_count"], 1)
        self.assertTrue(ds["masked_keys"][0]["masked"].endswith("9876"))
        self.assertEqual(len(status["gateway_keys"]), 1)
        self.assertTrue(status["gateway_keys"][0]["masked"].startswith("fom-gk-••••"))

    def test_provider_toggle_groups_and_models_merge_when_magpie_offline(self):
        offline_magpie = {
            "selected": None,
            "models": [],
            "error": "URLError: <urlopen error [Errno 10061] Connection refused>",
        }
        with patch("desktop.bridge.magpie.discover", return_value=offline_magpie):
            initial = self.api.request("models")["value"]
            self.assertIsNotNone(initial["error"])
            self.assertEqual(initial["models"], [])

            self.api.request(
                "spine_action",
                {"action": "provider_add", "preset_or_id": "ollama"},
            )
            self.api.request(
                "spine_action",
                {
                    "action": "provider_add",
                    "preset_or_id": "deepseek",
                    "api_key": "sk-testKeyForRouting123456",
                },
            )
            grp = self.api.request(
                "spine_action",
                {
                    "action": "group_add",
                    "name": "fast",
                    "models": ["ollama/qwen2.5-coder:7b", "deepseek/deepseek-chat"],
                    "routing": "fast",
                    "stays": "session",
                },
            )
            self.assertNotIn("error", grp)
            self.assertEqual(grp["value"]["ref"], "group/fast")

            merged = self.api.request("models")["value"]
            self.assertIsNone(merged["error"])
            self.assertIn("spine_gateway", merged)
            self.assertEqual(merged["selected"], "group/fast")
            ids = [m["id"] for m in merged["models"]]
            self.assertIn("group/fast", ids)
            self.assertIn("ollama/qwen2.5-coder:7b", ids)
            self.assertIn("deepseek/deepseek-chat", ids)
            self.assertIn("group/fast", self.api._gateway)
            grp_meta = self.api._gateway["group/fast"]
            self.assertTrue(grp_meta["is_group"])
            self.assertFalse(grp_meta["local"])
            self.assertIsNotNone(grp_meta["context_window"])
            self.assertIsNotNone(grp_meta["pricing"])

            # Local-only group aggregates local=True, and provider_select overrides selected model
            self.api.request(
                "spine_action",
                {
                    "action": "group_add",
                    "name": "local-only",
                    "models": ["ollama/qwen2.5-coder:7b"],
                    "routing": "order",
                },
            )
            sel_res = self.api.request(
                "spine_action",
                {"action": "provider_select", "model_id": "group/local-only"},
            )
            self.assertNotIn("error", sel_res)
            self.assertEqual(sel_res["value"]["selected_model"], "group/local-only")
            merged2 = self.api.request("models")["value"]
            self.assertEqual(merged2["selected"], "group/local-only")
            self.assertTrue(self.api._gateway["group/local-only"]["local"])
            self.api.request("spine_action", {"action": "provider_select", "clear": True})
            self.api.request("spine_action", {"action": "group_remove", "id": "local-only"})

            # Disable deepseek -> removed from active models list
            tog = self.api.request(
                "spine_action",
                {"action": "provider_toggle", "id": "deepseek", "enabled": False},
            )
            self.assertNotIn("error", tog)
            self.assertFalse(tog["value"]["enabled"])
            after_off = [m["id"] for m in self.api.request("models")["value"]["models"]]
            self.assertNotIn("deepseek/deepseek-chat", after_off)
            self.assertIn("ollama/qwen2.5-coder:7b", after_off)

            # Remove group and provider
            rm_grp = self.api.request("spine_action", {"action": "group_remove", "id": "fast"})
            self.assertTrue(rm_grp["value"]["removed"])
            rm_prov = self.api.request("spine_action", {"action": "provider_remove", "id": "deepseek"})
            self.assertTrue(rm_prov["value"]["removed"])

    def test_provider_test_and_sync_against_local_upstream(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        add_res = self.api.request(
            "spine_action",
            {
                "action": "provider_add",
                "preset_or_id": "vllm",
                "provider_id": "local-vllm",
                "api_base": f"http://127.0.0.1:{port}/v1",
                "label": "Mock Local vLLM",
            },
        )
        self.assertNotIn("error", add_res)

        probe = self.api.request(
            "spine_action",
            {"action": "provider_test", "id": "local-vllm"},
        )
        self.assertNotIn("error", probe)
        self.assertTrue(probe["value"]["ok"])
        self.assertEqual(probe["value"]["models_found"], 1)

        synced = self.api.request(
            "spine_action",
            {"action": "provider_sync", "id": "local-vllm"},
        )
        self.assertNotIn("error", synced)
        self.assertEqual(synced["value"]["models_found"], 1)
        self.assertEqual(synced["value"]["models"][0]["id"], "local-qwen-coder")

    def test_redaction_save_preview_and_policy_floor(self):
        saved = self.api.request(
            "spine_action",
            {
                "action": "redaction_save",
                "patch": {
                    "mode": "strict",
                    "redact_personal": True,
                    "redact_paths": True,
                    "reversible": True,
                },
            },
        )
        self.assertNotIn("error", saved)
        self.assertEqual(saved["value"]["effective"]["mode"], "strict")

        sample = "Token sk-secretTokenValue123456789 for bob@example.org at C:\\Users\\bob\\keys.txt"
        prev = self.api.request(
            "spine_action",
            {"action": "redaction_preview", "text": sample},
        )
        self.assertNotIn("error", prev)
        pv = prev["value"]
        self.assertGreaterEqual(pv["count"], 3)
        self.assertNotIn("sk-secretTokenValue123456789", pv["redacted"])
        self.assertNotIn("bob@example.org", pv["redacted"])
        self.assertNotIn("\\bob\\", pv["redacted"])
        self.assertIn("⟦FOM:", pv["redacted"])
        self.assertEqual(pv["restored"], sample)
        self.assertTrue(pv["restored_matches_original"])

        # Enforce policy floor via workspace .fom/config.toml
        cfg_file = self.work / ".fom" / "config.toml"
        cfg_file.write_text(
            cfg_file.read_text(encoding="utf-8") + '\n[privacy]\nredaction = "strict"\n',
            encoding="utf-8",
        )
        downgrade = self.api.request(
            "spine_action",
            {"action": "redaction_save", "patch": {"mode": "off"}},
        )
        self.assertNotIn("error", downgrade)
        self.assertTrue(downgrade["value"]["locked_by_policy"])
        self.assertEqual(downgrade["value"]["effective"]["mode"], "strict")

    def test_in_process_gateway_start_ephemeral_live_endpoints_and_stop(self):
        self.api.request(
            "spine_action",
            {"action": "provider_add", "preset_or_id": "ollama"},
        )
        self.api.request(
            "spine_action",
            {
                "action": "provider_add",
                "preset_or_id": "deepseek",
                "api_key": "sk-deepseekGatewayTest123456",
            },
        )
        self.api.request(
            "spine_action",
            {
                "action": "group_add",
                "name": "hybrid",
                "models": ["ollama/qwen2.5-coder:7b", "deepseek/deepseek-chat"],
                "routing": "free-cheap",
            },
        )

        started = self.api.request(
            "spine_action",
            {"action": "gateway_start", "port": 0, "require_auth": False},
        )
        self.assertNotIn("error", started)
        gw_info = started["value"]
        self.assertTrue(gw_info["running"])
        port = int(gw_info["port"])
        self.assertGreater(port, 0)
        self.assertNotEqual(port, 3426)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=3.0) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(health["ok"])

        with opener.open(f"http://127.0.0.1:{port}/v1/models", timeout=3.0) as resp:
            catalog_data = json.loads(resp.read().decode("utf-8"))
        served_ids = {m["id"] for m in catalog_data["data"]}
        self.assertIn("ollama/qwen2.5-coder:7b", served_ids)
        self.assertIn("deepseek/deepseek-chat", served_ids)
        self.assertIn("group/hybrid", served_ids)

        # Issue scoped gateway key allowing only ollama/*
        gk_res = self.api.request(
            "spine_action",
            {
                "action": "gateway_key_add",
                "name": "ollama-only",
                "access": "read-only",
                "allowed_models": ["ollama/*"],
            },
        )["value"]
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/models",
            headers={"Authorization": f"Bearer {gk_res['token']}"},
        )
        with opener.open(req, timeout=3.0) as resp:
            scoped_models = {m["id"] for m in json.loads(resp.read().decode("utf-8"))["data"]}
        self.assertIn("ollama/qwen2.5-coder:7b", scoped_models)
        self.assertNotIn("deepseek/deepseek-chat", scoped_models)

        rm_key = self.api.request(
            "spine_action",
            {"action": "gateway_key_remove", "id": gk_res["id"]},
        )
        self.assertTrue(rm_key["value"]["removed"])

        stopped = self.api.request("spine_action", {"action": "gateway_stop"})
        self.assertNotIn("error", stopped)
        self.assertFalse(stopped["value"]["running"])
        self.assertFalse(self.api.request("spine_status")["value"]["gateway"]["running"])

    def test_sessions_permission_gating_search_and_show(self):
        with SessionStore(self.work) as store:
            store.create_session(
                title="Spine 路由压测笔记",
                model="ollama/qwen2.5-coder:7b",
                session_id="sess-spine-01",
            )
            store.append_message("sess-spine-01", "user", "请验证 SQLite WAL 与路由溯源 uniqueMarkerAlpha")
            store.append_message("sess-spine-01", "assistant", "已完成验证，零句柄泄漏。")

        codex_dir = self.fake_user_home / ".codex" / "sessions"
        codex_dir.mkdir(parents=True)
        (codex_dir / "rollout-1.jsonl").write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "timestamp": "2026-12-27T08:00:00Z",
                    "payload": {"id": "cx-99", "cwd": str(self.work), "model": "o4-mini"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "response_item",
                    "timestamp": "2026-12-27T08:00:05Z",
                    "payload": {"role": "user", "content": "codexCrossAgentMarker in external log"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=self.fake_user_home):
            perms0 = self.api.request("spine_status")["value"]["session_permissions"]
            self.assertTrue(perms0["fom"])
            self.assertFalse(perms0["codex"])

            # Searching unpermitted external agent fails closed
            denied = self.api.request(
                "spine_action",
                {"action": "sessions_search", "query": "codexCrossAgentMarker", "agent": "codex"},
            )
            self.assertIn("error", denied)

            # FoM native session is searchable immediately
            fom_hits = self.api.request(
                "spine_action",
                {"action": "sessions_search", "query": "uniqueMarkerAlpha"},
            )
            self.assertNotIn("error", fom_hits)
            self.assertEqual(len(fom_hits["value"]["hits"]), 1)
            self.assertEqual(fom_hits["value"]["hits"][0]["ref"], "fom:sess-spine-01")

            # Explicitly grant read permission to codex
            granted = self.api.request(
                "spine_action",
                {"action": "sessions_permission", "agents": ["codex"], "enabled": True},
            )
            self.assertNotIn("error", granted)
            self.assertTrue(granted["value"]["codex"])

            cx_hits = self.api.request(
                "spine_action",
                {"action": "sessions_search", "query": "codexCrossAgentMarker", "agent": "codex"},
            )
            self.assertNotIn("error", cx_hits)
            self.assertEqual(len(cx_hits["value"]["hits"]), 1)
            self.assertEqual(cx_hits["value"]["hits"][0]["ref"], "codex:cx-99")

            shown = self.api.request(
                "spine_action",
                {"action": "sessions_show", "ref": "fom:sess-spine-01"},
            )
            self.assertNotIn("error", shown)
            self.assertIn("uniqueMarkerAlpha", shown["value"]["formatted"])

    def test_spine_usage_route_inspect_and_windows_handle_cleanup(self):
        isolated_td = tempfile.TemporaryDirectory()
        iso_root = Path(isolated_td.name)
        iso_global = iso_root / "global"
        iso_home = iso_root / "home"
        iso_work = iso_root / "work"
        iso_work.mkdir(parents=True)

        with patch.dict(
            os.environ,
            {
                "FOM_GLOBAL_HOME": str(iso_global),
                "FOM_DESKTOP_HOME": str(iso_home),
                "FOM_USER_CONFIG": str(iso_root / "none.toml"),
            },
        ):
            bridge = Bridge(iso_home, iso_work)
            with UsageLedger(iso_global) as lg:
                lg.record_request(
                    {
                        "route_id": "rt-test-001",
                        "source": "native",
                        "workspace": str(iso_work),
                        "requested_model": "group/fast",
                        "group_id": "fast",
                        "served_provider": "deepseek",
                        "served_model": "deepseek-chat",
                        "status": "ok",
                        "latency_ms": 142.5,
                        "input_tokens": 500,
                        "cached_tokens": 200,
                        "output_tokens": 120,
                        "cost_usd": 0.00042,
                        "redactions_count": 2,
                    }
                )
                lg.record_route(
                    {
                        "route_id": "rt-test-001",
                        "requested_model": "group/fast",
                        "resolved_group": "fast",
                        "strategy": "fast",
                        "skipped": [
                            {
                                "candidate_id": "openai/gpt-4.1-mini",
                                "provider_id": "openai",
                                "reason": "cooldown",
                            }
                        ],
                        "candidates": [
                            {
                                "candidate_id": "deepseek/deepseek-chat",
                                "provider_id": "deepseek",
                                "raw_model": "deepseek-chat",
                                "protocol": "openai-chat",
                                "api_base": "https://api.deepseek.com/v1",
                                "api_key": "sk-neverPersistRawKey9999",
                                "key_id": "k1",
                            }
                        ],
                        "attempts": [{"candidate_id": "deepseek/deepseek-chat", "status": "ok", "latency_ms": 142.5}],
                        "winner": {
                            "candidate_id": "deepseek/deepseek-chat",
                            "provider_id": "deepseek",
                            "raw_model": "deepseek-chat",
                            "protocol": "openai-chat",
                            "api_base": "https://api.deepseek.com/v1",
                            "key_id": "k1",
                            "masked_key": "sk-••••9999",
                        },
                        "total_ms": 143.0,
                    }
                )

            usage_resp = bridge.request("spine_usage", {"window": "30d", "csv": True})
            self.assertNotIn("error", usage_resp)
            u = usage_resp["value"]
            self.assertEqual(u["requests"], 1)
            self.assertEqual(u["totals"]["input_tokens"], 500)
            self.assertEqual(u["totals"]["cached_tokens"], 200)
            self.assertEqual(u["totals"]["output_tokens"], 120)
            self.assertEqual(u["totals"]["redactions_count"], 2)
            self.assertAlmostEqual(u["totals"]["cost_usd"], 0.00042, places=7)
            self.assertIn("route_id,created_at,source", u["csv"])
            self.assertIn("rt-test-001", u["csv"])

            trace_resp = bridge.request(
                "spine_action",
                {"action": "route_inspect", "route_id": "rt-test-001"},
            )
            self.assertNotIn("error", trace_resp)
            trace = trace_resp["value"]
            self.assertEqual(trace["winner"]["candidate_id"], "deepseek/deepseek-chat")
            self.assertEqual(trace["winner"]["key_id"], "[masked]")
            self.assertEqual(trace["skipped"][0]["reason"], "cooldown")
            self.assertNotIn("sk-neverPersistRawKey9999", json.dumps(trace))

            bridge.close()

        # Must delete cleanly on Windows with zero open SQLite WAL handles (no WinError 32)
        isolated_td.cleanup()
        self.assertFalse(iso_root.exists())

    def test_ui_and_spec_v09_contract_markers(self):
        app_js = (REPO / "desktop" / "ui" / "app.js").read_text(encoding="utf-8")
        css = (REPO / "desktop" / "ui" / "style.css").read_text(encoding="utf-8")
        spec = (REPO / "desktop" / "FoM.spec").read_text(encoding="utf-8")
        ast.parse(spec)

        for js_marker in [
            'api("spine_status")',
            'api("spine_action"',
            'api("spine_usage"',
            "模型中枢 · 供应商 / 路由 / 网关 / 脱敏 / 会话",
            "可开关与可逆隐私脱敏",
            "redact-preview-btn",
            "内置多协议回环网关",
            "供应商与预设",
            "智能路由组与决策溯源",
            "跨端会话中枢",
            "请求级用量台账 (Spine Usage Ledger)",
            "复制 CSV",
            "gw.require_auth || gw.auth_required",
            "unmasked 已受策略锁定",
        ]:
            self.assertIn(js_marker, app_js)

        for css_marker in [
            ".spine-sec",
            ".spine-redact-grid",
            ".spine-token-box",
            ".spine-trace-box",
            ".spine-usage-card",
        ]:
            self.assertIn(css_marker, css)

        for hidden_mod in [
            "fom.engine.registry",
            "fom.engine.router",
            "fom.engine.usage_ledger",
            "fom.engine.gateway",
            "fom.engine.sessions_hub",
            "evals.benchmarks.model_spine",
        ]:
            self.assertIn(f"'{hidden_mod}'", spec)

    def test_bridge_start_native_route_resolves_spine_model_when_magpie_offline(self):
        class _ChatMockHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.end_headers()
                frame = json.dumps(
                    {
                        "choices": [
                            {"delta": {"content": "bridge-native-ok"}, "finish_reason": "stop"}
                        ]
                    }
                )
                usage = json.dumps(
                    {"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 3}}
                )
                self.wfile.write(f"data: {frame}\n\ndata: {usage}\n\ndata: [DONE]\n\n".encode("utf-8"))
                self.wfile.flush()

            def log_message(self, *_args):
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ChatMockHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        offline_magpie = {"selected": None, "models": [], "error": "Connection refused"}
        with patch("desktop.bridge.magpie.discover", return_value=offline_magpie), patch(
            "desktop.bridge.magpie.config", return_value={}
        ):
            self.api.request(
                "spine_action",
                {
                    "action": "provider_add",
                    "preset_or_id": "vllm",
                    "provider_id": "local-vllm",
                    "api_base": f"http://127.0.0.1:{port}/v1",
                    "models": ["qwen-bridge"],
                },
            )
            started = self.api.request(
                "start",
                {
                    "root": str(self.work),
                    "text": "hello native spine",
                    "model": "native",
                    "approved": True,
                },
            )
            self.assertNotIn("error", started, started)
            chat_id = started["value"]
            deadline = threading.Event()
            for _ in range(80):
                polled = self.api.request("poll", {})["value"]
                if not polled["running"]:
                    break
                deadline.wait(0.05)
            snap = self.api.request("snapshot")["value"]
            chat_obj = next(c for c in snap["chats"] if c["id"] == chat_id)
            self.assertEqual(chat_obj["resolved"], "local-vllm/qwen-bridge")
            self.assertEqual(chat_obj["messages"][-1]["text"], "bridge-native-ok")
            self.assertIsNone(chat_obj["messages"][-1].get("error"))


if __name__ == "__main__":
    unittest.main()
