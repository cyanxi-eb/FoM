"""End-to-end integration tests for FoM v0.9 Native Model Spine (Engine, CLI, Evals)."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import re
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import evals.runner as eval_runner
from fom import __main__ as fom_main
from fom import magpie, state
import fom.engine as engine_pkg
from fom.engine import (
    GatewayKeyManager,
    ModelRouter,
    ProviderRegistry,
    ROUTING_STRATEGIES,
    SessionsHub,
    SpineGateway,
    UsageLedger,
    VENDOR_PRESETS,
    gateway_status,
    service as engine_service,
    start_in_process_gateway,
    stop_in_process_gateway,
)
from fom.engine.store import SessionStore
from fom.protocol import LayeredMemory
from fom.runtime import db
from fom.runtime.redact import save_redaction_settings


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _sse_frame(data: dict | str) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"data: {payload}\n\n".encode("utf-8")


class _MockUpstreamProvider:
    """Ephemeral localhost HTTP provider recording wire payloads and serving SSE/JSON."""

    def __init__(self, handler_fn) -> None:
        self.handler_fn = handler_fn
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_GET(self):  # noqa: N802
                with parent._lock:
                    parent.requests.append(
                        {"method": "GET", "path": self.path, "headers": dict(self.headers), "raw": "", "body": None}
                    )
                parent.handler_fn(self, "GET", self.path, dict(self.headers), None)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw_bytes = self.rfile.read(length) if length > 0 else b""
                raw_str = raw_bytes.decode("utf-8", errors="replace")
                body = json.loads(raw_str) if raw_str else None
                with parent._lock:
                    parent.requests.append(
                        {
                            "method": "POST",
                            "path": self.path,
                            "headers": dict(self.headers),
                            "raw": raw_str,
                            "body": body,
                        }
                    )
                parent.handler_fn(self, "POST", self.path, dict(self.headers), body)

        self._server = _ThreadedHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self.api_base = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _MockUpstreamProvider:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _write_json(h: http.server.BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(raw)))
    h.end_headers()
    h.wfile.write(raw)


def _write_sse(h: http.server.BaseHTTPRequestHandler, frames: list[bytes]) -> None:
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    h.send_header("Cache-Control", "no-cache")
    h.send_header("Connection", "close")
    h.end_headers()
    for frame in frames:
        h.wfile.write(frame)
        h.wfile.flush()
    h.close_connection = True


class TestSpineEngineAndCLIIntegration(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="fom-spine-int-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "workspace"
        self.global_dir = self.base / "global_home"
        self.user_cfg = self.base / "user_policy.toml"
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)
        self.global_dir.mkdir(parents=True, exist_ok=True)
        (self.root / ".fom" / "config.toml").write_text(
            '[autonomy]\napproval = "manual"\n',
            encoding="utf-8",
        )
        env_patch = mock.patch.dict(
            os.environ,
            {
                "FOM_GLOBAL_HOME": str(self.global_dir),
                "FOM_USER_CONFIG": str(self.user_cfg),
                "FOM_DESKTOP_HOME": str(self.base / "desktop_home"),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.addCleanup(stop_in_process_gateway)
        self.addCleanup(db.reset_init_cache)
        state.init(self.root)

    def _invoke_cli(self, *argv: str, expect_rc: int = 0) -> dict:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = fom_main.main(["--root", str(self.root), *argv])
        self.assertEqual(
            rc,
            expect_rc,
            f"CLI {argv!r} exited {rc} != {expect_rc}\nstdout={out_buf.getvalue()}\nstderr={err_buf.getvalue()}",
        )
        raw = out_buf.getvalue().strip() if expect_rc == 0 else err_buf.getvalue().strip()
        return json.loads(raw)

    def test_engine_reexports_all_spine_symbols(self) -> None:
        expected = {
            "ProviderRegistry",
            "VENDOR_PRESETS",
            "ModelRouter",
            "ROUTING_STRATEGIES",
            "UsageLedger",
            "SpineGateway",
            "GatewayKeyManager",
            "SessionsHub",
            "start_in_process_gateway",
            "stop_in_process_gateway",
            "gateway_status",
        }
        self.assertTrue(expected.issubset(set(engine_pkg.__all__)))
        for sym in expected:
            self.assertTrue(hasattr(engine_pkg, sym), sym)

    def test_execute_failover_reversible_redaction_tool_roundtrip_and_ledger(self) -> None:
        raw_secret = "sk-prod-supersecret-998877665544"
        raw_email = "ops-lead@corp.example.com"

        # Seed a project memory entry containing the real secret so fom_discover matches only
        # when the echoed placeholder inside tool arguments was restored back to raw_secret!
        mem = LayeredMemory(self.root, global_dir=self.global_dir)
        mem.remember(
            f"Production vault entry for {raw_secret} owned by {raw_email}",
            scope="project",
            key="vault_key",
            origin="user",
        )

        save_redaction_settings(
            {"mode": "strict", "reversible": True},
            global_dir=self.global_dir,
            root=self.root,
        )

        def _primary_503(h, _method, _path, _headers, _body):
            _write_json(h, 503, {"error": {"message": "primary node overloaded"}})

        sec_turn = [0]

        def _secondary_ok(h, method, path, _headers, body):
            if method == "GET" and path.endswith("/models"):
                _write_json(h, 200, {"data": [{"id": "deepseek-chat"}]})
                return
            sec_turn[0] += 1
            blob = json.dumps(body, ensure_ascii=False)
            m_sec = re.search(r"⟦FOM:SECRET:\d+⟧", blob)
            m_em = re.search(r"⟦FOM:EMAIL:\d+⟧", blob)
            sec_tok = m_sec.group(0) if m_sec else "MISSING_SECRET_PLACEHOLDER"
            em_tok = m_em.group(0) if m_em else "MISSING_EMAIL_PLACEHOLDER"

            if sec_turn[0] == 1:
                # Deliberately use default json.dumps (ensure_ascii=True) so ⟦ escapes to \u27e6
                # inside function.arguments, verifying escaped tool-call restoration too!
                tc_args = json.dumps({"query": sec_tok, "kind": "memory"})
                _write_sse(
                    h,
                    [
                        _sse_frame(
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": 0,
                                                    "id": "call_red_1",
                                                    "type": "function",
                                                    "function": {
                                                        "name": "fom_discover",
                                                        "arguments": tc_args,
                                                    },
                                                }
                                            ]
                                        },
                                        "finish_reason": "tool_calls",
                                    }
                                ]
                            }
                        ),
                        _sse_frame({"choices": [], "usage": {"prompt_tokens": 80, "completion_tokens": 20}}),
                        _sse_frame("[DONE]"),
                    ],
                )
            else:
                reply = f"Verified key {sec_tok} for contact {em_tok}."
                # Stream in tiny 3-char chunks to test live SSE placeholder boundary reassembly
                frames = [
                    _sse_frame({"choices": [{"delta": {"content": reply[i : i + 3]}}]})
                    for i in range(0, len(reply), 3)
                ]
                frames.append(_sse_frame({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
                frames.append(_sse_frame({"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 25}}))
                frames.append(_sse_frame("[DONE]"))
                _write_sse(h, frames)

        with _MockUpstreamProvider(_primary_503) as prim, _MockUpstreamProvider(_secondary_ok) as sec:
            reg = ProviderRegistry(self.global_dir)
            reg.add_provider(
                "prim-node",
                api_base=prim.api_base,
                protocol="openai-chat",
                api_key="sk-prim-upstream-key-11112222",
                models=[{"id": "gpt-4.1-mini", "pricing": {"prompt": 0.4e-6, "completion": 1.6e-6}}],
            )
            reg.add_provider(
                "sec-node",
                api_base=sec.api_base,
                protocol="openai-chat",
                api_key="sk-sec-upstream-key-33334444",
                models=[{"id": "deepseek-chat", "pricing": {"prompt": 0.27e-6, "completion": 1.1e-6}}],
            )
            router = ModelRouter(reg)
            router.add_group(
                "ha-pair",
                models=["prim-node/gpt-4.1-mini", "sec-node/deepseek-chat"],
                routing="order",
                stays="session",
            )

            streamed_deltas: list[str] = []

            def _on_ev(ev: dict) -> None:
                if ev.get("type") == "text":
                    streamed_deltas.append(str(ev.get("delta") or ""))

            res = engine_service.execute(
                self.root,
                f"Audit token {raw_secret} for {raw_email}",
                model="group/ha-pair",
                magpie=False,
                approval_mode="full",
                auto_approve_tools=True,
                on_event=_on_ev,
            )

            # 1. Execution succeeded after automatic 503 failover
            self.assertEqual(res["returncode"], 0, res)
            self.assertEqual(res["status"], "done")
            self.assertEqual(len(prim.requests), 1)
            self.assertEqual(len(sec.requests), 2)

            # 2. Upstream wire NEVER saw raw secret or raw email on ANY request (turn 1 or turn 2)
            for req in [*prim.requests, *sec.requests]:
                self.assertNotIn(raw_secret, req["raw"])
                self.assertNotIn(raw_email, req["raw"])
                self.assertIn("⟦FOM:SECRET:1⟧", req["raw"])

            # 3. Local tool execution matched memory (proving tool call args restored raw_secret)
            self.assertGreaterEqual(len(res["why_this"]), 1)

            # 4. Final text and streamed SSE deltas restored raw values with zero residual placeholders
            expected_reply = f"Verified key {raw_secret} for contact {raw_email}."
            self.assertEqual(res["text"], expected_reply)
            self.assertEqual("".join(streamed_deltas), expected_reply)
            self.assertNotIn("⟦FOM:", res["text"])

            # 5. Route IDs and UsageLedger recorded both requests + 2-attempt failover trace
            self.assertTrue(str(res.get("route_id") or "").startswith("rt-"))
            self.assertEqual(len(res.get("route_ids") or []), 2)
            self.assertGreaterEqual(res.get("redactions_count", 0), 2)

            with UsageLedger(self.global_dir) as ledger:
                first_rid = res["route_ids"][0]
                trace = ledger.get_route(first_rid, reveal_keys=False)
                self.assertIsNotNone(trace)
                self.assertEqual(trace["resolved_group"], "ha-pair")
                self.assertEqual(len(trace["attempts"]), 2)
                self.assertEqual(trace["attempts"][0]["provider_id"], "prim-node")
                self.assertEqual(trace["attempts"][0]["status_code"], 503)
                self.assertEqual(trace["attempts"][1]["provider_id"], "sec-node")
                self.assertEqual(trace["attempts"][1]["status"], "ok")

                summary = ledger.summarize(window="today")
                self.assertEqual(summary["requests"], 2)
                self.assertEqual(summary["totals"]["input_tokens"], 200)
                self.assertEqual(summary["totals"]["output_tokens"], 45)
                self.assertIsNotNone(summary["totals"]["cost_usd"])
                self.assertGreater(summary["totals"]["redactions_count"], 0)

    def test_execute_remote_data_false_blocks_remote_router_group_and_discover_all(self) -> None:
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider("deepseek", api_key="sk-ds-remote-key-12345678")
        router = ModelRouter(reg)
        router.add_group("cloud-group", models=["deepseek/deepseek-chat"], routing="order")

        res = engine_service.execute(
            self.root,
            "sensitive offline data",
            model="group/cloud-group",
            magpie=False,
            remote_data=False,
        )
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["returncode"], 1)
        self.assertIn("remote_data=false", res["error"])

        # Local provider (ollama) succeeds with remote_data=False, and never falls back to cloud
        def _local_ollama(h, _method, _path, _headers, _body):
            _write_sse(
                h,
                [
                    _sse_frame({"choices": [{"delta": {"content": "offline-local-ok"}, "finish_reason": "stop"}]}),
                    _sse_frame({"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4}}),
                    _sse_frame("[DONE]"),
                ],
            )

        with _MockUpstreamProvider(_local_ollama) as loc_srv:
            reg.add_provider(
                "ollama",
                api_base=loc_srv.api_base,
                fallback=["deepseek/deepseek-chat"],
            )
            loc_res = engine_service.execute(
                self.root,
                "local only prompt",
                model="ollama/qwen2.5-coder:7b",
                magpie=False,
                remote_data=False,
            )
            self.assertEqual(loc_res["returncode"], 0, loc_res)
            self.assertEqual(loc_res["text"], "offline-local-ok")

        # Verify magpie.discover_all merges native models, virtual groups, and external discover()
        fake_ext = {
            "selected": "200/qwen3.8",
            "models": [{"id": "200/qwen3.8", "label": "Qwen Local", "local": True, "provider": "openai-chat"}],
            "error": None,
        }
        with mock.patch.object(magpie, "discover", return_value=fake_ext):
            merged = magpie.discover_all(root=self.root, global_dir=self.global_dir)
        self.assertIsNone(merged["error"])
        by_id = {m["id"]: m for m in merged["models"]}
        self.assertIn("group/cloud-group", by_id)
        self.assertTrue(by_id["group/cloud-group"]["is_group"])
        self.assertIn("deepseek/deepseek-chat", by_id)
        self.assertIn("200/qwen3.8", by_id)

    def test_cli_spine_subcommands_end_to_end(self) -> None:
        # 1. provider presets / add / list / set / off / on / test / sync / rm
        presets_out = self._invoke_cli("provider", "presets")
        self.assertEqual(presets_out["count"], 18)

        def _mock_models(h, _method, path, _headers, _body):
            if path.endswith("/models"):
                _write_json(h, 200, {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]})
            else:
                _write_json(h, 404, {"error": "not found"})

        raw_cli_key = "sk-cli-secret-token-abcdef123456"
        with _MockUpstreamProvider(_mock_models) as up:
            added = self._invoke_cli(
                "provider",
                "add",
                "deepseek",
                "--key",
                raw_cli_key,
                "--api-base",
                up.api_base,
                "--budget-daily-usd",
                "5.0",
            )
            self.assertEqual(added["id"], "deepseek")
            self.assertNotIn(raw_cli_key, json.dumps(added))

            p_list = self._invoke_cli("provider", "list")
            self.assertEqual(p_list["count"], 1)
            self.assertNotIn(raw_cli_key, json.dumps(p_list))

            updated = self._invoke_cli("provider", "set", "deepseek", "--label", "DeepSeek Prod", "--unmasked")
            self.assertEqual(updated["label"], "DeepSeek Prod")
            self.assertTrue(updated["unmasked"])

            paused = self._invoke_cli("provider", "off", "deepseek", "--for-seconds", "120")
            self.assertFalse(paused["enabled"])
            resumed = self._invoke_cli("provider", "on", "deepseek")
            self.assertTrue(resumed["enabled"])

            tested = self._invoke_cli("provider", "test", "deepseek", "--model", "deepseek-chat")
            self.assertTrue(tested["ok"])
            synced = self._invoke_cli("provider", "sync", "deepseek")
            self.assertEqual(synced["models_found"], 2)

        # 2. group add / list / show / set / rm
        g_added = self._invoke_cli(
            "group",
            "add",
            "fast-tier",
            "--models",
            "deepseek/deepseek-chat,deepseek/deepseek-reasoner",
            "--routing",
            "cheap",
            "--stays",
            "session",
        )
        self.assertEqual(g_added["ref"], "group/fast-tier")
        self.assertEqual(g_added["routing"], "cheap")
        g_list = self._invoke_cli("group", "list")
        self.assertEqual(g_list["count"], 1)
        g_shown = self._invoke_cli("group", "show", "fast-tier")
        self.assertEqual(len(g_shown["models"]), 2)

        # 3. route <route_id> & spine-usage [--csv]
        with UsageLedger(self.global_dir) as ledger:
            ledger.record_route(
                {
                    "route_id": "rt-cli-test01",
                    "requested_model": "group/fast-tier",
                    "resolved_group": "fast-tier",
                    "strategy": "cheap",
                    "candidates": [{"candidate_id": "deepseek/deepseek-chat", "key_id": "k1", "masked_key": "sk-••••3456"}],
                    "skipped": [],
                    "attempts": [{"attempt": 1, "provider_id": "deepseek", "status": "ok", "status_code": 200}],
                    "winner": {"provider_id": "deepseek", "raw_model": "deepseek-chat"},
                    "total_ms": 42.0,
                }
            )
            ledger.record_request(
                {
                    "route_id": "rt-cli-test01",
                    "source": "native",
                    "workspace": str(self.root),
                    "requested_model": "group/fast-tier",
                    "served_provider": "deepseek",
                    "served_model": "deepseek-chat",
                    "status": "ok",
                    "input_tokens": 150,
                    "output_tokens": 30,
                    "cost_usd": 0.0005,
                    "redactions_count": 1,
                }
            )

        rt_hidden = self._invoke_cli("route", "rt-cli-test01")
        self.assertEqual(rt_hidden["candidates"][0]["key_id"], "[masked]")
        rt_rev = self._invoke_cli("route", "rt-cli-test01", "--reveal-keys")
        self.assertEqual(rt_rev["candidates"][0]["key_id"], "k1")

        usage_sum = self._invoke_cli("spine-usage", "--window", "today")
        self.assertEqual(usage_sum["requests"], 1)
        usage_csv = self._invoke_cli("spine-usage", "--window", "today", "--csv")
        self.assertIn("rt-cli-test01", usage_csv["csv"])

        # 4. gateway key-add / key-list / key-rotate / key-rm / status / healthcheck
        gk = self._invoke_cli(
            "gateway",
            "key-add",
            "cli-agent",
            "--access",
            "read-only",
            "--models",
            "deepseek/*,group/*",
            "--max-usd",
            "2.5",
        )
        self.assertTrue(gk["token"].startswith("fom-gk-"))
        gk_list = self._invoke_cli("gateway", "key-list")
        self.assertEqual(gk_list["count"], 1)
        self.assertNotIn(gk["token"], json.dumps(gk_list))
        gk_rot = self._invoke_cli("gateway", "key-rotate", gk["id"])
        self.assertNotEqual(gk_rot["token"], gk["token"])
        gw_st = self._invoke_cli("gateway", "status")
        self.assertFalse(gw_st["running"])
        gw_hc = self._invoke_cli("gateway", "healthcheck")
        self.assertFalse(gw_hc["healthy"])

        # Detached background gateway start -> healthcheck -> stop lifecycle
        gw_started = self._invoke_cli("gateway", "start", "--host", "127.0.0.1", "--port", "0")
        try:
            self.assertTrue(gw_started["running"])
            self.assertGreater(int(gw_started["port"]), 0)
            gw_hc_live = self._invoke_cli("gateway", "healthcheck")
            self.assertTrue(gw_hc_live["healthy"])
            self.assertTrue(gw_hc_live["running"])
        finally:
            gw_stopped = self._invoke_cli("gateway", "stop")
        self.assertTrue(gw_stopped["stopped"])
        self.assertFalse(self._invoke_cli("gateway", "status")["running"])

        gk_rm = self._invoke_cli("gateway", "key-rm", gk["id"])
        self.assertTrue(gk_rm["removed"])

        # 5. redact status / set / test
        rd_st0 = self._invoke_cli("redact", "status")
        self.assertEqual(rd_st0["effective"]["mode"], "secrets")
        rd_set = self._invoke_cli(
            "redact",
            "set",
            "--mode",
            "strict",
            "--personal",
            "on",
            "--paths",
            "on",
            "--reversible",
            "on",
            "--words",
            "CodeNameOmega,SecretProjectX",
        )
        self.assertEqual(rd_set["effective"]["mode"], "strict")
        rd_test = self._invoke_cli(
            "redact",
            "test",
            "Ship CodeNameOmega with sk-live-1234567890abcdef to bob@example.com",
        )
        self.assertGreaterEqual(rd_test["count"], 3)
        self.assertTrue(rd_test["restored_matches_original"])
        self.assertNotIn("CodeNameOmega", rd_test["redacted"])

        # 6. sessions read / list / search / show / stats
        with SessionStore(self.root) as store:
            s = store.create_session(title="CLI Session Test", model="deepseek/deepseek-chat")
            store.append_message(s["id"], role="user", content="UniqueNeedleToken42 inside FoM session")

        rd_on = self._invoke_cli("sessions", "read", "on", "claude", "codex")
        self.assertTrue(rd_on["permissions"]["claude"])
        self.assertTrue(rd_on["permissions"]["codex"])

        s_list = self._invoke_cli("sessions", "list")
        self.assertGreaterEqual(s_list["total_found"], 1)
        s_search = self._invoke_cli("sessions", "search", "UniqueNeedleToken42")
        self.assertEqual(len(s_search["hits"]), 1)
        hit_ref = s_search["hits"][0]["ref"]
        s_show = self._invoke_cli("sessions", "show", hit_ref, "--find", "UniqueNeedleToken42")
        self.assertIn("UniqueNeedleToken42", s_show["formatted"])
        s_stats = self._invoke_cli("sessions", "stats", "--days", "7")
        self.assertIn("days", s_stats)

        # Clean removal commands
        g_rm = self._invoke_cli("group", "rm", "fast-tier")
        self.assertTrue(g_rm["removed"])
        p_rm = self._invoke_cli("provider", "rm", "deepseek")
        self.assertTrue(p_rm["removed"])

    def test_model_spine_extended_eval_suite_and_suite_counts(self) -> None:
        self.assertEqual(len(eval_runner.SUITES), 4)
        self.assertEqual(
            eval_runner.SUITES,
            ("reconcile_hard", "tool_scale", "troubleshoot", "epoch_gc_bench"),
        )
        self.assertEqual(len(eval_runner.EXTENDED_SUITES), 2)
        self.assertEqual(eval_runner.EXTENDED_SUITES, ("limb_evolution", "model_spine"))

        rep = eval_runner.run_suite("model_spine", save_report=False)
        self.assertTrue(rep["passed"], json.dumps(rep, indent=2, ensure_ascii=False))
        self.assertEqual(rep["score"], 1.0)
        self.assertEqual(len(rep["cases"]), 6)
        for case in rep["cases"]:
            self.assertTrue(case["passed"], case)

    def test_unmasked_provider_cannot_bypass_user_policy_privacy_lock_in_execute(self) -> None:
        self.user_cfg.write_text('[privacy]\nredaction = "strict"\n', encoding="utf-8")
        save_redaction_settings({"mode": "off"}, global_dir=self.global_dir, root=self.root)

        raw_secret = "sk-live-PolicyLockedExecuteSecret11223344"
        raw_email = "privacy-lock@corp.example.org"

        def _echo_sse(h, _method, _path, _headers, body):
            blob = json.dumps(body, ensure_ascii=False)
            m_sec = re.search(r"⟦FOM:SECRET:\d+⟧", blob)
            m_em = re.search(r"⟦FOM:EMAIL:\d+⟧", blob)
            sec_tok = m_sec.group(0) if m_sec else "RAW_LEAKED"
            em_tok = m_em.group(0) if m_em else "RAW_EMAIL_LEAKED"
            _write_sse(
                h,
                [
                    _sse_frame(
                        {
                            "choices": [
                                {
                                    "delta": {"content": f"Checked {sec_tok} / {em_tok}"},
                                    "finish_reason": "stop",
                                }
                            ]
                        }
                    ),
                    _sse_frame({"choices": [], "usage": {"prompt_tokens": 15, "completion_tokens": 8}}),
                    _sse_frame("[DONE]"),
                ],
            )

        with _MockUpstreamProvider(_echo_sse) as up:
            reg = ProviderRegistry(self.global_dir)
            reg.add_provider(
                "deepseek",
                api_base=up.api_base,
                api_key="sk-ds-up-99887766",
                protocol="openai-chat",
                unmasked=True,
            )
            res = engine_service.execute(
                self.root,
                f"Inspect {raw_secret} for {raw_email}",
                model="deepseek/deepseek-chat",
                magpie=False,
            )
            self.assertEqual(res["status"], "done", res)
            self.assertEqual(res["returncode"], 0)
            self.assertEqual(len(up.requests), 1)
            wire_raw = up.requests[0]["raw"]
            self.assertNotIn(raw_secret, wire_raw)
            self.assertNotIn(raw_email, wire_raw)
            self.assertIn("⟦FOM:SECRET:1⟧", wire_raw)
            self.assertIn("⟦FOM:EMAIL:", wire_raw)
            self.assertEqual(res["text"], f"Checked {raw_secret} / {raw_email}")
            self.assertGreaterEqual(res["redactions_count"], 2)

    def test_custom_local_provider_under_remote_data_false_and_default_model_none(self) -> None:
        def _local_ok(h, _method, _path, _headers, _body):
            _write_sse(
                h,
                [
                    _sse_frame(
                        {
                            "choices": [
                                {
                                    "delta": {"content": "custom-local-done"},
                                    "finish_reason": "stop",
                                }
                            ]
                        }
                    ),
                    _sse_frame({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 4}}),
                    _sse_frame("[DONE]"),
                ],
            )

        offline_ext = {
            "selected": None,
            "models": [],
            "error": "Connection refused on 127.0.0.1:3425",
        }
        with _MockUpstreamProvider(_local_ok) as loc_srv, mock.patch.object(
            magpie, "discover", return_value=offline_ext
        ):
            reg = ProviderRegistry(self.global_dir)
            # Add uncredentialed remote provider first + credentialed local custom provider
            reg.add_provider("openai", api_base="https://api.openai.com/v1")
            reg.add_provider(
                "llamacpp",
                api_base=loc_srv.api_base,
                protocol="openai-chat",
                local=True,
                models=["qwen-local"],
            )

            # [P2-1] Custom loopback local=True provider succeeds under remote_data=False
            res_loc = engine_service.execute(
                self.root,
                "offline local prompt",
                model="llamacpp/qwen-local",
                magpie=False,
                remote_data=False,
            )
            self.assertEqual(res_loc["status"], "done", res_loc)
            self.assertEqual(res_loc["text"], "custom-local-done")

            # [P2-4] model=None with external Magpie offline automatically selects credentialed
            # Spine provider (skipping uncredentialed openai) instead of dead gs-ds/deepseek-flash!
            res_auto = engine_service.execute(
                self.root,
                "hi",
                model=None,
                magpie=True,
            )
            self.assertEqual(res_auto["status"], "done", res_auto)
            self.assertEqual(res_auto["model"], "llamacpp/qwen-local")
            self.assertEqual(res_auto["text"], "custom-local-done")

            # Configure a group -> model=None defaults to group/<id>, and `fom provider select` overrides!
            ModelRouter(reg).add_group("local-fast", models=["llamacpp/qwen-local"], routing="order")
            res_grp = engine_service.execute(self.root, "hi group", model=None, magpie=True)
            self.assertEqual(res_grp["status"], "done", res_grp)
            self.assertEqual(res_grp["model"], "group/local-fast")

            sel_out = self._invoke_cli("provider", "select", "llamacpp/qwen-local")
            self.assertEqual(sel_out["selected_model"], "llamacpp/qwen-local")
            res_sel = engine_service.execute(self.root, "hi explicit", model=None, magpie=True)
            self.assertEqual(res_sel["status"], "done", res_sel)
            self.assertEqual(res_sel["model"], "llamacpp/qwen-local")

            clr_out = self._invoke_cli("provider", "select", "--clear")
            self.assertIsNone(clr_out["selected_model"])

    def test_gateway_stop_never_kills_unrelated_server_or_mismatched_pid(self) -> None:
        from fom.engine.gateway import gateway_state_path
        from fom.runtime.db import atomic_write_json

        # 1. Unrelated HTTP server returning 200 {"ok": true} WITHOUT X-FoM-Gateway: 1
        def _unrelated_200(h, _method, _path, _headers, _body):
            _write_json(h, 200, {"ok": True, "service": "unrelated-local-app"})

        with _MockUpstreamProvider(_unrelated_200) as unrelated, mock.patch("os.kill") as kill_mock:
            spath = gateway_state_path(self.global_dir)
            atomic_write_json(
                spath,
                {
                    "pid": 888888,
                    "instance_id": "gw-stale111111",
                    "host": "127.0.0.1",
                    "port": unrelated.port,
                    "api_base": unrelated.api_base,
                },
            )
            st = gateway_status(self.global_dir)
            self.assertFalse(st["running"])
            self.assertFalse(st["is_fom_gateway"])

            stop_unrel = self._invoke_cli("gateway", "stop")
            self.assertFalse(stop_unrel["stopped"])
            self.assertEqual(kill_mock.call_count, 0)

        # 2. Real SpineGateway running, but gateway.json has mismatched PID & wrong shutdown_token
        live_gw = SpineGateway(host="127.0.0.1", port=0, global_dir=self.global_dir)
        live_gw.start()
        try:
            with mock.patch("os.kill") as kill_mock2:
                atomic_write_json(
                    gateway_state_path(self.global_dir),
                    {
                        "pid": 777777,
                        "instance_id": "gw-tampered9999",
                        "shutdown_token": "invalid-shutdown-token",
                        "host": "127.0.0.1",
                        "port": live_gw.port,
                        "api_base": live_gw.base_url,
                    },
                )
                stop_mismatch = self._invoke_cli("gateway", "stop")
                self.assertFalse(stop_mismatch["stopped"])
                self.assertEqual(stop_mismatch["reason"], "pid_or_instance_mismatch")
                self.assertEqual(kill_mock2.call_count, 0)
                self.assertTrue(live_gw.is_running)
        finally:
            live_gw.stop()


if __name__ == "__main__":
    unittest.main()
