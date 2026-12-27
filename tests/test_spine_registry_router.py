"""Deterministic offline unit tests for Native Model Spine registry, ledger, and router."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from fom.engine.providers import ProviderClient
from fom.engine.registry import (
    VENDOR_PRESETS,
    ProviderRegistry,
    get_global_home,
    mask_headers,
    read_spine_config,
    spine_config_path,
    update_spine_config,
)
from fom.engine.router import (
    ROUTING_STRATEGIES,
    STAYS_MODES,
    ModelRouter,
    RouteTarget,
)
from fom.engine.usage_ledger import UsageLedger, parse_duration_seconds
from fom.runtime.redact import RedactionConfig, RedactionSession


class _EphemeralHTTP:
    """Context manager wrapping a local ThreadingHTTPServer on 127.0.0.1:0."""

    def __init__(self, handler_fn):
        self._handler_fn = handler_fn
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer._handler_fn(self)

            def do_POST(self) -> None:  # noqa: N802
                outer._handler_fn(self)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _EphemeralHTTP:
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3.0)


class SpineRegistryRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = Path(tempfile.mkdtemp(prefix="fom-spine-test-"))

    def tearDown(self) -> None:
        # Strict Windows handle-hygiene assertion: rmtree must succeed without ignore_errors!
        shutil.rmtree(self._tmp_dir)

    # ------------------------------------------------------------------
    # 1. Presets, Global Home, Atomic Config & Sibling Key Preservation
    # ------------------------------------------------------------------

    def test_all_18_presets_and_global_home_preservation(self) -> None:
        expected_ids = {
            "openai",
            "anthropic",
            "google",
            "deepseek",
            "moonshot",
            "moonshot-cn",
            "zhipu",
            "minimax",
            "qwen",
            "volcengine",
            "mistral",
            "groq",
            "xai",
            "openrouter",
            "ollama",
            "lmstudio",
            "vllm",
            "magpie",
        }
        self.assertGreaterEqual(len(VENDOR_PRESETS), 18)
        self.assertTrue(expected_ids.issubset(set(VENDOR_PRESETS)))

        with mock.patch.dict(os.environ, {"FOM_GLOBAL_HOME": str(self._tmp_dir / "env_home")}):
            resolved = get_global_home()
            self.assertEqual(resolved, (self._tmp_dir / "env_home").resolve())
            self.assertTrue(resolved.is_dir())

        # Seed unknown top-level keys (e.g. from redaction & gateway modules)
        update_spine_config(
            lambda cfg: cfg.update(
                {
                    "redaction": {"mode": "strict", "reversible": True},
                    "gateway_keys": [{"id": "gk-1", "name": "cli"}],
                    "custom_top_key": {"keep": 42},
                }
            ),
            self._tmp_dir,
        )

        reg = ProviderRegistry(self._tmp_dir)
        presets = reg.list_presets()
        self.assertGreaterEqual(len(presets), 18)
        by_id = {p["id"]: p for p in presets}
        self.assertEqual(by_id["google"]["protocol"], "gemini")
        self.assertEqual(by_id["anthropic"]["protocol"], "anthropic")
        self.assertTrue(by_id["ollama"]["local"])
        self.assertTrue(by_id["ollama"]["free"])
        self.assertFalse(by_id["magpie"]["local"])

        reg.add_provider("deepseek", api_key="sk-ds-secret-key-1234567890")
        router = ModelRouter(reg)
        router.add_group("coding", models=["deepseek/deepseek-chat"])

        raw_cfg = read_spine_config(self._tmp_dir)
        self.assertEqual(raw_cfg["redaction"], {"mode": "strict", "reversible": True})
        self.assertEqual(raw_cfg["gateway_keys"], [{"id": "gk-1", "name": "cli"}])
        self.assertEqual(raw_cfg["custom_top_key"], {"keep": 42})
        self.assertIn("deepseek", raw_cfg["providers"])
        self.assertIn("coding", raw_cfg["groups"])
        self.assertTrue(spine_config_path(self._tmp_dir).is_file())

    # ------------------------------------------------------------------
    # 2. Zero Raw Secret Leakage Across All Public Views
    # ------------------------------------------------------------------

    def test_secret_masking_never_leaks_raw_keys_or_headers(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        secret_k1 = "sk-proj-UltraSecretAlpha9876543210"
        secret_k2 = "sk-proj-UltraSecretBeta1122334455"
        short_secret = "tinykey7"
        header_secret = "Bearer super-secret-header-token-xyz123"

        p1 = reg.add_provider(
            "openai",
            api_key=secret_k1,
            headers={
                "Authorization": header_secret,
                "X-Custom-Api-Key": short_secret,
                "X-Title": "FoM-Spine",
            },
        )
        p2 = reg.add_key("openai", secret_k2, label="backup", weight=2, daily_usd_cap=5.0)
        p3 = reg.update_provider("openai", label="OpenAI Prod")
        p4 = reg.get_provider("openai")
        p_list = reg.list_providers()
        m_list = reg.list_models()

        router = ModelRouter(reg)
        plan = router.plan_route("openai/gpt-4.1")
        self.assertGreaterEqual(len(plan.candidates), 2)

        # Internal RouteTarget carries raw api_key for ProviderClient, but public dict MUST NOT!
        internal_keys = {c.api_key for c in plan.candidates}
        self.assertEqual(internal_keys, {secret_k1, secret_k2})

        public_blobs = [
            json.dumps(p1),
            json.dumps(p2),
            json.dumps(p3),
            json.dumps(p4),
            json.dumps(p_list),
            json.dumps(m_list),
            json.dumps(plan.to_public_dict(reveal_keys=True)),
            json.dumps(plan.to_public_dict(reveal_keys=False)),
        ]
        for blob in public_blobs:
            self.assertNotIn(secret_k1, blob)
            self.assertNotIn(secret_k2, blob)
            self.assertNotIn(short_secret, blob)
            self.assertNotIn("super-secret-header-token-xyz123", blob)

        assert p4 is not None
        self.assertEqual(p4["headers"]["X-Title"], "FoM-Spine")
        self.assertEqual(p4["key_count"], 2)
        for mk in p4["masked_keys"]:
            self.assertNotIn("key", mk)
            self.assertIn("••••", mk["masked"])

        # Remove key and verify remaining pool
        after_rm = reg.remove_key("openai", "k1")
        self.assertEqual(after_rm["key_count"], 1)
        self.assertEqual(after_rm["masked_keys"][0]["id"], "k2")

    # ------------------------------------------------------------------
    # 3. Provider Validation Rules
    # ------------------------------------------------------------------

    def test_validation_errors_on_invalid_provider_config(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        with self.assertRaises(ValueError):
            reg.add_provider("../escape", api_base="https://example.com/v1", protocol="openai-chat")
        with self.assertRaises(ValueError):
            reg.add_provider("-bad-id", api_base="https://example.com/v1", protocol="openai-chat")
        with self.assertRaises(ValueError):
            reg.add_provider("custom", api_base="ftp://example.com/v1", protocol="openai-chat")
        with self.assertRaises(ValueError):
            reg.add_provider("custom", api_base="https:///nohost", protocol="openai-chat")
        with self.assertRaises(ValueError):
            reg.add_provider("custom", api_base="https://example.com/v1", protocol="soap-rpc")

    # ------------------------------------------------------------------
    # 4. api_key_env Resolution, Keyless Local & Temporary Pause Expiry
    # ------------------------------------------------------------------

    def test_api_key_env_keyless_local_and_temporary_disable_expiry(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        env_var = "FOM_TEST_ANTHROPIC_KEY_V09"

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(env_var, None)
            reg.add_provider("anthropic", api_key_env=env_var)
            self.assertEqual(reg.resolve_credentials("anthropic"), [])

            router = ModelRouter(reg)
            plan_missing = router.plan_route("anthropic/claude-sonnet-4-5")
            self.assertEqual(plan_missing.candidates, [])
            self.assertEqual(plan_missing.skipped[0]["reason"], "missing_credentials")

            os.environ[env_var] = "sk-ant-env-resolved-key-99887766"
            creds = reg.resolve_credentials("anthropic")
            self.assertEqual(len(creds), 1)
            self.assertEqual(creds[0]["api_key"], "sk-ant-env-resolved-key-99887766")
            self.assertNotIn("sk-ant-env-resolved-key-99887766", creds[0]["masked"])

            # Temporary pause off_for_seconds auto-expiry
            t0 = 1_700_000_000.0
            paused = reg.set_enabled("anthropic", False, off_for_seconds=30.0, now=t0)
            self.assertFalse(paused["enabled"])
            self.assertEqual(paused["disabled_until"], t0 + 30.0)

            plan_paused = router.plan_route("anthropic/claude-sonnet-4-5", now=t0 + 15.0)
            self.assertEqual(plan_paused.candidates, [])
            self.assertEqual(plan_paused.skipped[0]["reason"], "provider_disabled")

            # After 31s -> auto-re-enabled!
            plan_awake = router.plan_route("anthropic/claude-sonnet-4-5", now=t0 + 31.0)
            self.assertEqual(len(plan_awake.candidates), 1)
            self.assertEqual(plan_awake.candidates[0].provider_id, "anthropic")
            refreshed = reg.get_provider("anthropic", now=t0 + 31.0)
            assert refreshed is not None
            self.assertTrue(refreshed["enabled"])
            self.assertIsNone(refreshed["disabled_until"])

        # Keyless local (ollama) and federated (magpie) slots
        reg.add_provider("ollama")
        reg.add_provider("magpie", models=["gs-ds/deepseek-chat"])
        ollama_slots = reg.resolve_credentials("ollama")
        magpie_slots = reg.resolve_credentials("magpie")
        self.assertEqual(len(ollama_slots), 1)
        self.assertEqual(ollama_slots[0]["key_id"], "local")
        self.assertEqual(ollama_slots[0]["api_key"], "")
        self.assertEqual(len(magpie_slots), 1)
        self.assertEqual(magpie_slots[0]["key_id"], "local")

    # ------------------------------------------------------------------
    # 5. Cooldown Exponential Backoff (60s -> 120s -> ... -> 1800s cap)
    # ------------------------------------------------------------------

    def test_cooldown_exponential_backoff_and_clear(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider("groq", api_key="gsk_1234567890abcdef12345678")
        t0 = 2_000_000_000.0

        expected_durations = [60.0, 120.0, 240.0, 480.0, 960.0, 1800.0, 1800.0]
        cur = t0
        for dur in expected_durations:
            reg.mark_cooldown("groq", "k1", reason="HTTP 429 rate limit", status_code=429, now=cur)
            # Still resting 1s before expiry
            self.assertEqual(reg.resolve_credentials("groq", now=cur + dur - 1.0), [])
            # Active right after expiry (also verify across a fresh ProviderRegistry instance!)
            reg2 = ProviderRegistry(self._tmp_dir)
            self.assertEqual(len(reg2.resolve_credentials("groq", now=cur + dur + 0.1)), 1)
            cur = cur + dur + 1.0

        reg.mark_cooldown("groq", None, reason="provider outage", seconds=500.0, now=cur)
        self.assertEqual(reg.resolve_credentials("groq", now=cur + 100.0), [])
        reg.clear_cooldown("groq")
        self.assertEqual(len(reg.resolve_credentials("groq", now=cur + 100.0)), 1)

    # ------------------------------------------------------------------
    # 6. sync_models & test_provider + SSRF 302 Redirect Rejection
    # ------------------------------------------------------------------

    def test_sync_models_and_test_provider_with_gemini_and_ssrf_redirect_block(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        seen_requests: list[tuple[str, dict[str, str]]] = []
        canary_hits = 0

        def _canary_handler(h: BaseHTTPRequestHandler) -> None:
            nonlocal canary_hits
            canary_hits += 1
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.end_headers()
            h.wfile.write(b'{"data":[{"id":"ssrf-leaked-model"}]}')

        with _EphemeralHTTP(_canary_handler) as canary_srv:

            def _upstream_handler(h: BaseHTTPRequestHandler) -> None:
                seen_requests.append((h.path, {k.lower(): v for k, v in h.headers.items()}))
                if h.path == "/v1/models":
                    body = json.dumps(
                        {
                            "data": [
                                {"id": "deepseek-chat"},
                                {"id": "deepseek-coder-next", "context_window": 256000},
                            ]
                        }
                    ).encode("utf-8")
                    h.send_response(200)
                    h.send_header("Content-Type", "application/json")
                    h.end_headers()
                    h.wfile.write(body)
                elif h.path == "/v1beta/models":
                    body = json.dumps(
                        {
                            "models": [
                                {
                                    "name": "models/gemini-2.5-pro",
                                    "displayName": "Gemini 2.5 Pro",
                                    "inputTokenLimit": 1048576,
                                    "outputTokenLimit": 65536,
                                }
                            ]
                        }
                    ).encode("utf-8")
                    h.send_response(200)
                    h.send_header("Content-Type", "application/json")
                    h.end_headers()
                    h.wfile.write(body)
                elif h.path == "/redirect/models":
                    h.send_response(302)
                    h.send_header("Location", f"{canary_srv.base_url}/v1/models")
                    h.end_headers()
                else:
                    h.send_response(401)
                    h.send_header("Content-Type", "text/plain")
                    h.end_headers()
                    h.wfile.write(b"Invalid token sk-leaked-upstream-echo-123456789")

            with _EphemeralHTTP(_upstream_handler) as srv:
                # 1. OpenAI-compatible sync_models merges preset pricing metadata
                reg.add_provider(
                    "deepseek",
                    api_base=f"{srv.base_url}/v1",
                    api_key="sk-ds-test-key-1234567890",
                )
                sync_res = reg.sync_models("deepseek")
                self.assertTrue(sync_res["ok"])
                self.assertEqual(sync_res["models_found"], 2)
                models_by_id = {m["id"]: m for m in sync_res["models"]}
                # Preserved preset pricing on deepseek-chat!
                self.assertIsNotNone(models_by_id["deepseek-chat"]["pricing"])
                self.assertEqual(models_by_id["deepseek-coder-next"]["context_window"], 256000)

                probe_ok = reg.test_provider("deepseek", model="deepseek-chat")
                self.assertTrue(probe_ok["ok"])
                self.assertGreaterEqual(probe_ok["latency_ms"], 0.0)
                self.assertIsNone(probe_ok["error"])

                # 2. Gemini protocol uses x-goog-api-key header (never query param)
                gemini_key = "AIzaSyTestGeminiSecretKey1234567890"
                reg.add_provider(
                    "google",
                    api_base=f"{srv.base_url}/v1beta",
                    protocol="gemini",
                    api_key=gemini_key,
                )
                g_sync = reg.sync_models("google")
                self.assertEqual(g_sync["models"][0]["id"], "gemini-2.5-pro")
                gemini_reqs = [(p, hdrs) for p, hdrs in seen_requests if "/v1beta/models" in p]
                self.assertEqual(len(gemini_reqs), 1)
                self.assertNotIn(gemini_key, gemini_reqs[0][0])
                self.assertEqual(gemini_reqs[0][1].get("x-goog-api-key"), gemini_key)

                # 3. SSRF 302 redirect MUST be blocked without touching canary server!
                reg.add_provider(
                    "evil-redirect",
                    api_base=f"{srv.base_url}/redirect",
                    protocol="openai-chat",
                    api_key="sk-evil-test-key-1234567890",
                    models=["m1"],
                )
                with self.assertRaises(RuntimeError) as ctx:
                    reg.sync_models("evil-redirect")
                self.assertIn("302", str(ctx.exception))
                self.assertEqual(canary_hits, 0)

                probe_redir = reg.test_provider("evil-redirect")
                self.assertFalse(probe_redir["ok"])
                self.assertIn("302", probe_redir["error"] or "")
                self.assertEqual(canary_hits, 0)

                # 4. Error redaction when upstream echoes secret in 401 body
                reg.add_provider(
                    "bad-auth",
                    api_base=f"{srv.base_url}/bad",
                    protocol="openai-chat",
                    api_key="sk-leaked-upstream-echo-123456789",
                    models=["m1"],
                )
                probe_401 = reg.test_provider("bad-auth")
                self.assertFalse(probe_401["ok"])
                self.assertNotIn("sk-leaked-upstream-echo-123456789", probe_401["error"] or "")

    # ------------------------------------------------------------------
    # 7. All 7 Routing Strategies
    # ------------------------------------------------------------------

    def test_all_seven_routing_strategies(self) -> None:
        self.assertEqual(
            set(ROUTING_STRATEGIES),
            {"order", "rotate", "weight", "fast", "cheap", "free-cheap", "fit"},
        )
        self.assertEqual(set(STAYS_MODES), {"off", "turn", "session"})

        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider("openai", api_key="sk-oai-1234567890abcdef")
        reg.add_provider("deepseek", api_key="sk-ds-1234567890abcdef")
        reg.add_provider("anthropic", api_key="sk-ant-1234567890abcdef")
        reg.add_provider("ollama")  # local=True, free=True, 32768 ctx

        with UsageLedger(self._tmp_dir) as ledger:
            router = ModelRouter(reg, ledger)

            # 1) order
            router.add_group(
                "g-order",
                models=["anthropic/claude-opus-4-5", "deepseek/deepseek-chat", "openai/gpt-4.1-mini"],
                routing="order",
                stays="off",
            )
            p_order = router.plan_route("group/g-order")
            self.assertEqual(
                [c.candidate_id for c in p_order.candidates],
                ["anthropic/claude-opus-4-5", "deepseek/deepseek-chat", "openai/gpt-4.1-mini"],
            )

            # 2) rotate
            router.add_group(
                "g-rotate",
                models=["openai/gpt-4.1", "deepseek/deepseek-chat", "anthropic/claude-haiku-4-5"],
                routing="rotate",
                stays="off",
            )
            r_winners = [router.plan_route("group/g-rotate").candidates[0].candidate_id for _ in range(4)]
            self.assertEqual(
                r_winners,
                [
                    "openai/gpt-4.1",
                    "deepseek/deepseek-chat",
                    "anthropic/claude-haiku-4-5",
                    "openai/gpt-4.1",
                ],
            )

            # 3) weight (Smooth Weighted Round-Robin 3:1)
            router.add_group(
                "g-weight",
                models=["deepseek/deepseek-chat", "openai/gpt-4.1-mini"],
                routing="weight",
                stays="off",
                weights={"deepseek/deepseek-chat": 3, "openai/gpt-4.1-mini": 1},
            )
            w_winners = [router.plan_route("group/g-weight").candidates[0].candidate_id for _ in range(8)]
            self.assertEqual(w_winners.count("deepseek/deepseek-chat"), 6)
            self.assertEqual(w_winners.count("openai/gpt-4.1-mini"), 2)
            # Smoothness check: first 4 calls interleave rather than 3-then-1 or vice-versa
            self.assertEqual(w_winners[:4].count("deepseek/deepseek-chat"), 3)
            self.assertEqual(w_winners[:4].count("openai/gpt-4.1-mini"), 1)

            # 4) fast (driven by UsageLedger EWMA latencies)
            now = time.time()
            for i, lat in enumerate((620.0, 580.0, 610.0)):
                ledger.record_request(
                    {
                        "route_id": f"seed-slow-{i}",
                        "epoch_s": now - 30 + i,
                        "served_provider": "anthropic",
                        "served_model": "claude-opus-4-5",
                        "status": "ok",
                        "latency_ms": lat,
                    }
                )
            for i, lat in enumerate((48.0, 42.0, 45.0)):
                ledger.record_request(
                    {
                        "route_id": f"seed-fast-{i}",
                        "epoch_s": now - 20 + i,
                        "served_provider": "deepseek",
                        "served_model": "deepseek-chat",
                        "status": "ok",
                        "latency_ms": lat,
                    }
                )
            router.add_group(
                "g-fast",
                models=["anthropic/claude-opus-4-5", "openai/gpt-4.1-mini", "deepseek/deepseek-chat"],
                routing="fast",
                stays="off",
            )
            p_fast = router.plan_route("group/g-fast")
            # deepseek (~45ms) < unexplored openai (300ms explore baseline) < slow anthropic (~600ms)
            self.assertEqual(
                [c.candidate_id for c in p_fast.candidates],
                ["deepseek/deepseek-chat", "openai/gpt-4.1-mini", "anthropic/claude-opus-4-5"],
            )

            # 5) cheap (by prompt + completion unit price)
            router.add_group(
                "g-cheap",
                models=["anthropic/claude-opus-4-5", "openai/gpt-4.1-mini", "deepseek/deepseek-chat"],
                routing="cheap",
                stays="off",
            )
            p_cheap = router.plan_route("group/g-cheap")
            # deepseek (1.37e-6) < gpt-4.1-mini (2.0e-6) < claude-opus (90e-6)
            self.assertEqual(
                [c.candidate_id for c in p_cheap.candidates],
                ["deepseek/deepseek-chat", "openai/gpt-4.1-mini", "anthropic/claude-opus-4-5"],
            )

            # 6) free-cheap (free/local first, then cheapest paid)
            router.add_group(
                "g-free-cheap",
                models=["openai/gpt-4.1-mini", "deepseek/deepseek-chat", "ollama/qwen2.5-coder:7b"],
                routing="free-cheap",
                stays="off",
            )
            p_fc = router.plan_route("group/g-free-cheap")
            self.assertEqual(
                [c.candidate_id for c in p_fc.candidates],
                ["ollama/qwen2.5-coder:7b", "deepseek/deepseek-chat", "openai/gpt-4.1-mini"],
            )

            # 7) fit (smallest context_window >= estimated_tokens * 1.25)
            # Windows: ollama=32,768 | deepseek=128,000 | anthropic=200,000 | openai=1,047,576
            router.add_group(
                "g-fit",
                models=[
                    "openai/gpt-4.1-mini",
                    "anthropic/claude-haiku-4-5",
                    "deepseek/deepseek-chat",
                    "ollama/qwen2.5-coder:7b",
                ],
                routing="fit",
                stays="off",
            )
            self.assertEqual(
                router.plan_route("group/g-fit", estimated_tokens=10_000).candidates[0].candidate_id,
                "ollama/qwen2.5-coder:7b",
            )
            self.assertEqual(
                router.plan_route("group/g-fit", estimated_tokens=50_000).candidates[0].candidate_id,
                "deepseek/deepseek-chat",
            )
            self.assertEqual(
                router.plan_route("group/g-fit", estimated_tokens=140_000).candidates[0].candidate_id,
                "anthropic/claude-haiku-4-5",
            )
            self.assertEqual(
                router.plan_route("group/g-fit", estimated_tokens=300_000).candidates[0].candidate_id,
                "openai/gpt-4.1-mini",
            )

    # ------------------------------------------------------------------
    # 8. stays="session" Stickiness & Cooldown Failover Re-Pinning
    # ------------------------------------------------------------------

    def test_stays_session_stickiness_and_failover(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider("openai", api_key="sk-oai-stick-1234567890")
        reg.add_provider("deepseek", api_key="sk-ds-stick-1234567890")

        with UsageLedger(self._tmp_dir) as ledger:
            router = ModelRouter(reg, ledger)
            router.add_group(
                "sticky-grp",
                models=["openai/gpt-4.1-mini", "deepseek/deepseek-chat"],
                routing="rotate",
                stays="session",
            )

            p1 = router.plan_route("group/sticky-grp", session_id="sess-A")
            self.assertFalse(p1.sticky_hit)
            self.assertEqual(p1.candidates[0].candidate_id, "openai/gpt-4.1-mini")

            # Subsequent turns on sess-A preserve prefix-cache affinity instead of rotating
            p2 = router.plan_route("group/sticky-grp", session_id="sess-A")
            self.assertTrue(p2.sticky_hit)
            self.assertEqual(p2.candidates[0].candidate_id, "openai/gpt-4.1-mini")

            # A different session sess-B rotates normally to deepseek
            p_other = router.plan_route("group/sticky-grp", session_id="sess-B")
            self.assertFalse(p_other.sticky_hit)
            self.assertEqual(p_other.candidates[0].candidate_id, "deepseek/deepseek-chat")

            # Now openai fails mid-execution with HTTP 503 -> router marks cooldown & fails over to deepseek
            def _flaky_call(target: RouteTarget) -> dict[str, Any]:
                if target.provider_id == "openai":
                    raise RuntimeError("Provider openai-chat HTTP 503: upstream overloaded")
                return {
                    "text": "recovered",
                    "usage": {"input_tokens": 100, "output_tokens": 25},
                }

            p3 = router.plan_route("group/sticky-grp", session_id="sess-A")
            resp, trace = router.execute_with_failover(p3, _flaky_call, session_id="sess-A")
            self.assertEqual(resp["text"], "recovered")
            self.assertEqual(trace["winner"]["candidate_id"], "deepseek/deepseek-chat")
            self.assertEqual(len(trace["attempts"]), 2)

            # Next turn on sess-A sees openai in cooldown and stays sticky on deepseek!
            p4 = router.plan_route("group/sticky-grp", session_id="sess-A")
            self.assertEqual(p4.candidates[0].candidate_id, "deepseek/deepseek-chat")
            self.assertTrue(any(s["reason"] == "cooldown" and s["provider_id"] == "openai" for s in p4.skipped))

    # ------------------------------------------------------------------
    # 9. Nested Groups, Cycle Detection & Reasoning Effort Suffixes
    # ------------------------------------------------------------------

    def test_nested_group_cycle_protection_and_effort_suffixes(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider("openai", api_key="sk-oai-cycle-1234567890")
        reg.add_provider("ollama")

        router = ModelRouter(reg)
        router.add_group("a", models=["group/b", "openai/o4-mini:low"])
        router.add_group("b", models=["group/a", "ollama/qwen2.5-coder:7b"])

        plan = router.plan_route("group/a")
        self.assertEqual(
            [c.candidate_id for c in plan.candidates],
            ["ollama/qwen2.5-coder:7b", "openai/o4-mini"],
        )
        # Ollama tag ":7b" stays part of raw_model; ":low" becomes reasoning_effort!
        self.assertEqual(plan.candidates[0].raw_model, "qwen2.5-coder:7b")
        self.assertIsNone(plan.candidates[0].reasoning_effort)
        self.assertEqual(plan.candidates[1].raw_model, "o4-mini")
        self.assertEqual(plan.candidates[1].reasoning_effort, "low")
        self.assertTrue(any(s["reason"] == "group_cycle" for s in plan.skipped))

        # Group update and removal CRUD
        updated = router.update_group("b", note="updated note", routing="cheap")
        self.assertEqual(updated["note"], "updated note")
        self.assertEqual(updated["routing"], "cheap")
        self.assertEqual(len(router.list_groups()), 2)
        self.assertTrue(router.remove_group("b"))
        self.assertIsNone(router.get_group("b"))

    # ------------------------------------------------------------------
    # 10. Hard Egress Invariant: remote_data=False Blocks Primary AND Fallbacks
    # ------------------------------------------------------------------

    def test_remote_data_false_strictly_blocks_primary_and_fallbacks(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider(
            "ollama",
            fallback=["deepseek/deepseek-chat", "openai/gpt-4.1"],
        )
        reg.add_provider(
            "openai",
            api_key="sk-oai-egress-1234567890",
            fallback=["deepseek/deepseek-chat"],
        )
        reg.add_provider("deepseek", api_key="sk-ds-egress-1234567890")

        with UsageLedger(self._tmp_dir) as ledger:
            router = ModelRouter(reg, ledger)

            # Direct remote model + remote fallback -> BOTH blocked with remote_data_blocked!
            p_remote = router.plan_route("openai/gpt-4.1", remote_data=False)
            self.assertEqual(p_remote.candidates, [])
            blocked_ids = {s["candidate_id"] for s in p_remote.skipped if s["reason"] == "remote_data_blocked"}
            self.assertEqual(blocked_ids, {"openai/gpt-4.1", "deepseek/deepseek-chat"})

            with self.assertRaises(PermissionError):
                router.execute_with_failover(p_remote, lambda _t: {"text": "must not run"})

            # Local primary healthy -> local allowed, remote fallbacks stripped and recorded in skipped!
            p_local = router.plan_route("ollama/qwen2.5-coder:7b", remote_data=False)
            self.assertEqual([c.candidate_id for c in p_local.candidates], ["ollama/qwen2.5-coder:7b"])
            fb_blocked = {s["candidate_id"] for s in p_local.skipped if s["reason"] == "remote_data_blocked"}
            self.assertEqual(fb_blocked, {"deepseek/deepseek-chat", "openai/gpt-4.1"})

            # Local primary enters cooldown -> MUST NOT silently fall back to remote!
            reg.mark_cooldown("ollama", "local", reason="ollama down", seconds=120.0)
            p_local_down = router.plan_route("ollama/qwen2.5-coder:7b", remote_data=False)
            self.assertEqual(p_local_down.candidates, [])
            reasons = {s["candidate_id"]: s["reason"] for s in p_local_down.skipped}
            self.assertEqual(reasons["ollama/qwen2.5-coder:7b"], "cooldown")
            self.assertEqual(reasons["deepseek/deepseek-chat"], "remote_data_blocked")

    # ------------------------------------------------------------------
    # 11. Provider & Per-Key Budget Circuit Breakers + Filters
    # ------------------------------------------------------------------

    def test_budget_exhaustion_key_caps_vision_and_allowed_patterns(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider(
            "openai",
            api_key="sk-oai-k1-1234567890abcdef",
            budget_daily_usd=1.00,
            fallback=["deepseek/deepseek-chat"],
        )
        # Set daily_usd_cap=0.40 on k1 and add k2 with no cap
        reg.add_key(
            "openai",
            "sk-oai-k1-1234567890abcdef",
            key_id="k1",
            daily_usd_cap=0.40,
        )
        reg.add_key("openai", "sk-oai-k2-1234567890abcdef", key_id="k2")
        reg.add_provider("deepseek", api_key="sk-ds-fallback-1234567890")

        with UsageLedger(self._tmp_dir) as ledger:
            router = ModelRouter(reg, ledger)
            now = time.time()

            # Spend $0.50 on openai k1 -> k1 exhausted, k2 still serves openai!
            ledger.record_request(
                {
                    "route_id": "spend-k1",
                    "epoch_s": now - 5,
                    "served_provider": "openai",
                    "served_model": "gpt-4.1",
                    "key_id": "k1",
                    "cost_usd": 0.50,
                    "input_tokens": 1000,
                    "output_tokens": 500,
                }
            )
            p_key_cap = router.plan_route("openai/gpt-4.1", now=now)
            self.assertEqual(p_key_cap.candidates[0].provider_id, "openai")
            self.assertEqual(p_key_cap.candidates[0].key_id, "k2")
            self.assertTrue(any(s["reason"] == "key_budget_exhausted" for s in p_key_cap.skipped))

            # Spend another $0.60 on openai k2 -> total $1.10 >= $1.00 provider daily budget -> routes to fallback deepseek!
            ledger.record_request(
                {
                    "route_id": "spend-k2",
                    "epoch_s": now - 2,
                    "served_provider": "openai",
                    "served_model": "gpt-4.1",
                    "key_id": "k2",
                    "cost_usd": 0.60,
                    "input_tokens": 1000,
                    "output_tokens": 500,
                }
            )
            p_prov_cap = router.plan_route("openai/gpt-4.1", now=now)
            self.assertEqual([c.candidate_id for c in p_prov_cap.candidates], ["deepseek/deepseek-chat"])
            self.assertTrue(
                any(
                    s["candidate_id"] == "openai/gpt-4.1" and s["reason"] == "budget_exhausted"
                    for s in p_prov_cap.skipped
                )
            )

            # Vision & allowed_model_patterns filters
            reg.add_provider("google", api_key="AIzaSyVisionTestKey1234567890")
            router.add_group(
                "mixed-vision",
                models=["deepseek/deepseek-chat", "google/gemini-2.5-flash"],
                routing="order",
            )
            p_vis = router.plan_route("group/mixed-vision", require_vision=True, now=now)
            self.assertEqual([c.candidate_id for c in p_vis.candidates], ["google/gemini-2.5-flash"])
            self.assertTrue(any(s["reason"] == "vision_unsupported" for s in p_vis.skipped))

            p_acl = router.plan_route(
                "group/mixed-vision",
                allowed_model_patterns=["deepseek/*"],
                now=now,
            )
            self.assertEqual([c.candidate_id for c in p_acl.candidates], ["deepseek/deepseek-chat"])
            self.assertTrue(any(s["reason"] == "key_disallowed" for s in p_acl.skipped))

    # ------------------------------------------------------------------
    # 12. Backup Addresses & HTTP 400 Non-Retryable vs 401/429 Failover
    # ------------------------------------------------------------------

    def test_backup_addresses_and_http_400_fast_fail_without_cooldown_poison(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider(
            "openai",
            api_base="http://127.0.0.1:19991/v1",
            addresses=["http://127.0.0.1:19992/v1"],
            api_key="sk-oai-addr-1234567890",
            fallback=["deepseek/deepseek-chat"],
        )
        reg.add_provider("deepseek", api_key="sk-ds-addr-1234567890")

        with UsageLedger(self._tmp_dir) as ledger:
            router = ModelRouter(reg, ledger)

            # 1) Primary api_base raises ConnectionError -> backup address on same provider succeeds!
            plan1 = router.plan_route("openai/gpt-4.1-mini")
            self.assertEqual(
                [(c.provider_id, c.api_base) for c in plan1.candidates],
                [
                    ("openai", "http://127.0.0.1:19991/v1"),
                    ("openai", "http://127.0.0.1:19992/v1"),
                    ("deepseek", "https://api.deepseek.com/v1"),
                ],
            )

            def _backup_addr_ok(target: RouteTarget) -> dict[str, Any]:
                if target.api_base.endswith(":19991/v1"):
                    raise ConnectionError("connection refused on primary address")
                return {"text": "from-backup-addr", "usage": {"input_tokens": 50, "output_tokens": 10}}

            resp1, trace1 = router.execute_with_failover(plan1, _backup_addr_ok)
            self.assertEqual(resp1["text"], "from-backup-addr")
            self.assertEqual(trace1["winner"]["api_base"], "http://127.0.0.1:19992/v1")
            # Provider key cooldown was cleared since backup address succeeded
            self.assertEqual(len(reg.resolve_credentials("openai")), 1)

            # 2) HTTP 400 invalid payload -> fail fast on 1st attempt, do NOT mark cooldown or try fallback!
            plan2 = router.plan_route("openai/gpt-4.1-mini")
            calls_400 = 0

            def _bad_payload(_target: RouteTarget) -> dict[str, Any]:
                nonlocal calls_400
                calls_400 += 1
                raise RuntimeError("Provider openai-chat HTTP 400: invalid tool schema")

            with self.assertRaises(RuntimeError):
                router.execute_with_failover(plan2, _bad_payload)
            self.assertEqual(calls_400, 1)
            self.assertEqual(len(reg.resolve_credentials("openai")), 1)

    # ------------------------------------------------------------------
    # 13. UsageLedger Windows, Honest NULL Cost, Route Explainability & CSV
    # ------------------------------------------------------------------

    def test_usage_ledger_windows_null_honesty_explainability_and_csv(self) -> None:
        self.assertEqual(parse_duration_seconds("90m"), 5400.0)
        self.assertEqual(parse_duration_seconds("1.5d"), 129600.0)
        self.assertEqual(parse_duration_seconds("24h"), 86400.0)
        self.assertEqual(parse_duration_seconds(120), 120.0)

        # Anchor timestamp well inside a UTC day (12:00 UTC) for deterministic "today" checks
        ref_now = 1_766_836_800.0  # 2025-12-27T12:00:00Z

        with UsageLedger(self._tmp_dir) as ledger:
            # 1) 10 days ago (costed)
            ledger.record_request(
                {
                    "route_id": "rt-10d",
                    "epoch_s": ref_now - 10 * 86400.0,
                    "source": "native",
                    "workspace": "ws-a",
                    "requested_model": "openai/gpt-4.1",
                    "served_provider": "openai",
                    "served_model": "gpt-4.1",
                    "status": "ok",
                    "latency_ms": 200.0,
                    "input_tokens": 1000,
                    "cached_tokens": 400,
                    "output_tokens": 200,
                    "cost_usd": 0.003,
                    "redactions_count": 2,
                }
            )
            # 2) 2 days ago (costed)
            ledger.record_request(
                {
                    "route_id": "rt-2d",
                    "epoch_s": ref_now - 2 * 86400.0,
                    "source": "gateway",
                    "workspace": "ws-b",
                    "gateway_key_id": "gk-team",
                    "requested_model": "deepseek/deepseek-chat",
                    "served_provider": "deepseek",
                    "served_model": "deepseek-chat",
                    "status": "ok",
                    "latency_ms": 80.0,
                    "input_tokens": 2000,
                    "cached_tokens": 1000,
                    "output_tokens": 500,
                    "cost_usd": 0.001,
                    "redactions_count": 1,
                }
            )
            # 3) 45 minutes ago (HONEST NULL: upstream omitted usage & cost!)
            ledger.record_request(
                {
                    "route_id": "rt-45m-null",
                    "epoch_s": ref_now - 45 * 60.0,
                    "source": "native",
                    "workspace": "ws-a",
                    "requested_model": "custom/unpriced",
                    "served_provider": "custom",
                    "served_model": "unpriced",
                    "status": "ok",
                    "latency_ms": 120.0,
                    "input_tokens": None,
                    "output_tokens": None,
                    "cost_usd": None,
                    "redactions_count": 3,
                }
            )
            # 4) 10 minutes ago (failed request with secret in error string)
            ledger.record_request(
                {
                    "route_id": "rt-10m-err",
                    "epoch_s": ref_now - 10 * 60.0,
                    "source": "gateway",
                    "workspace": "ws-a",
                    "requested_model": "openai/gpt-4.1",
                    "served_provider": "openai",
                    "served_model": "gpt-4.1",
                    "status": "error",
                    "status_code": 401,
                    "latency_ms": 30.0,
                    "error_text": "Auth failed for Bearer sk-super-secret-token-1234567890",
                }
            )

            # Verify window filtering
            self.assertEqual(len(ledger.recent_requests(window="all", now=ref_now)), 4)
            self.assertEqual(len(ledger.recent_requests(window="30d", now=ref_now)), 4)
            self.assertEqual(len(ledger.recent_requests(window="7d", now=ref_now)), 3)
            self.assertEqual(len(ledger.recent_requests(window="today", now=ref_now)), 2)
            self.assertEqual(len(ledger.recent_requests(last="90m", now=ref_now)), 2)
            self.assertEqual(len(ledger.recent_requests(last="20m", now=ref_now)), 1)

            # Verify honest NULL preservation (never coerced to 0!)
            rows_90m = {r["route_id"]: r for r in ledger.recent_requests(last="90m", now=ref_now)}
            null_row = rows_90m["rt-45m-null"]
            self.assertIsNone(null_row["input_tokens"])
            self.assertIsNone(null_row["output_tokens"])
            self.assertIsNone(null_row["cost_usd"])
            err_row = rows_90m["rt-10m-err"]
            self.assertNotIn("sk-super-secret-token-1234567890", err_row["error_text"] or "")

            # Summarize on today's 2 uncosted requests -> with_usage == 0 & with_cost == 0 -> totals are None!
            sum_today = ledger.summarize(window="today", now=ref_now)
            self.assertEqual(sum_today["requests"], 2)
            self.assertEqual(sum_today["succeeded"], 1)
            self.assertEqual(sum_today["failed"], 1)
            self.assertEqual(sum_today["with_usage"], 0)
            self.assertEqual(sum_today["with_cost"], 0)
            self.assertIsNone(sum_today["totals"]["input_tokens"])
            self.assertIsNone(sum_today["totals"]["cached_tokens"])
            self.assertIsNone(sum_today["totals"]["cache_write_tokens"])
            self.assertIsNone(sum_today["totals"]["output_tokens"])
            self.assertIsNone(sum_today["totals"]["cost_usd"])
            self.assertIsNone(sum_today["cache_hit_rate"])
            self.assertEqual(sum_today["totals"]["redactions_count"], 3)

            # Summarize across all 4 requests
            sum_all = ledger.summarize(window="all", now=ref_now)
            self.assertEqual(sum_all["requests"], 4)
            self.assertEqual(sum_all["with_usage"], 2)
            self.assertEqual(sum_all["with_cost"], 2)
            self.assertAlmostEqual(sum_all["totals"]["cost_usd"], 0.004, places=8)
            self.assertEqual(sum_all["totals"]["input_tokens"], 3000)
            self.assertEqual(sum_all["totals"]["cached_tokens"], 1400)
            self.assertAlmostEqual(sum_all["cache_hit_rate"], 1400 / 3000, places=5)
            self.assertTrue(len(sum_all["by_provider"]) >= 3)
            self.assertTrue(len(sum_all["by_model"]) >= 3)
            self.assertTrue(len(sum_all["by_day"]) >= 3)
            self.assertTrue(len(sum_all["by_source"]) == 2)
            self.assertTrue(len(sum_all["by_workspace"]) == 2)

            # CSV export keeps None cells blank ("") instead of "0"
            csv_text = ledger.export_csv(last="90m", now=ref_now)
            parsed_csv = list(csv.DictReader(io.StringIO(csv_text)))
            self.assertEqual(len(parsed_csv), 2)
            csv_by_id = {r["route_id"]: r for r in parsed_csv}
            self.assertEqual(csv_by_id["rt-45m-null"]["cost_usd"], "")
            self.assertEqual(csv_by_id["rt-45m-null"]["input_tokens"], "")

            # Route explainability trace with reveal_keys=False vs True
            raw_key = "sk-route-secret-999888777666"
            ledger.record_route(
                {
                    "route_id": "rt-explain-1",
                    "epoch_s": ref_now,
                    "requested_model": "group/prod",
                    "resolved_group": "prod",
                    "strategy": "order",
                    "candidates": [
                        {
                            "candidate_id": "openai/gpt-4.1",
                            "provider_id": "openai",
                            "key_id": "k1",
                            "api_key": raw_key,
                        }
                    ],
                    "skipped": [{"candidate_id": "anthropic/claude-sonnet-4-5", "reason": "cooldown"}],
                    "attempts": [
                        {
                            "candidate_id": "openai/gpt-4.1",
                            "key_id": "k1",
                            "masked_key": "sk-••••7666",
                            "status": "error",
                            "error": f"Upstream rejected Bearer {raw_key}",
                        }
                    ],
                    "winner": None,
                    "total_ms": 55.2,
                }
            )
            hidden_trace = ledger.get_route("rt-explain-1", reveal_keys=False)
            assert hidden_trace is not None
            hidden_blob = json.dumps(hidden_trace)
            self.assertNotIn(raw_key, hidden_blob)
            self.assertNotIn("7666", hidden_blob)
            self.assertEqual(hidden_trace["candidates"][0]["key_id"], "[masked]")
            self.assertEqual(hidden_trace["candidates"][0]["masked_key"], "••••")

            revealed_trace = ledger.get_route("rt-explain-1", reveal_keys=True)
            assert revealed_trace is not None
            revealed_blob = json.dumps(revealed_trace)
            self.assertNotIn(raw_key, revealed_blob)
            self.assertEqual(revealed_trace["candidates"][0]["key_id"], "k1")
            self.assertIn("••••", revealed_trace["candidates"][0]["masked_key"])

    # ------------------------------------------------------------------
    # 14. Multi-Threaded Ledger Concurrency & Clean Windows Handle Closure
    # ------------------------------------------------------------------

    def test_multithreaded_ledger_writes_and_clean_windows_close(self) -> None:
        sub_dir = self._tmp_dir / "mt_ledger_cleanup"
        ledger = UsageLedger(sub_dir)
        errors: list[Exception] = []

        def _worker(tid: int) -> None:
            try:
                for i in range(12):
                    ledger.record_request(
                        {
                            "route_id": f"mt-{tid}-{i}",
                            "served_provider": "deepseek",
                            "served_model": "deepseek-chat",
                            "latency_ms": 30.0 + i,
                            "input_tokens": 100,
                            "output_tokens": 20,
                            "cost_usd": 0.0001,
                        }
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        self.assertEqual(errors, [])
        self.assertEqual(ledger.summarize(window="all")["requests"], 48)
        ledger.close()
        # Immediate deletion on Windows proves zero open SQLite WAL/SHM handles!
        shutil.rmtree(sub_dir)
        self.assertFalse(sub_dir.exists())

    # ------------------------------------------------------------------
    # 15. Inline Weight Syntax & Multi-Key Pool Rotation on HTTP 401
    # ------------------------------------------------------------------

    def test_inline_group_weights_and_401_key_failover_with_cost_accounting(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider("deepseek", api_key="sk-ds-bad-key-111111111111")
        reg.add_key("deepseek", "sk-ds-good-key-222222222222", label="good")
        reg.add_provider("openai", api_key="sk-oai-good-333333333333")

        with UsageLedger(self._tmp_dir) as ledger:
            router = ModelRouter(reg, ledger)
            grp = router.add_group(
                "inline-w",
                models=["deepseek/deepseek-chat=4", "openai/gpt-4.1-mini=1"],
                routing="weight",
                stays="off",
            )
            self.assertEqual(grp["weights"]["deepseek/deepseek-chat"], 4)
            self.assertEqual(grp["weights"]["openai/gpt-4.1-mini"], 1)

            plan = router.plan_route("deepseek/deepseek-chat")
            self.assertEqual(len(plan.candidates), 2)

            def _call(target: RouteTarget) -> dict[str, Any]:
                if "bad-key" in target.api_key:
                    raise RuntimeError("Provider openai-chat HTTP 401: invalid api key")
                return {
                    "text": "ok-second-key",
                    "usage": {"input_tokens": 1000, "cached_tokens": 200, "output_tokens": 100},
                }

            resp, trace = router.execute_with_failover(
                plan,
                _call,
                source="gateway",
                workspace="proj-x",
                gateway_key_id="gk-99",
                redactions_count=4,
            )
            self.assertEqual(resp["text"], "ok-second-key")
            self.assertEqual(trace["winner"]["key_id"], "k2")

            reqs = ledger.recent_requests(window="today")
            self.assertEqual(len(reqs), 1)
            self.assertEqual(reqs[0]["served_provider"], "deepseek")
            self.assertEqual(reqs[0]["key_id"], "k2")
            self.assertEqual(reqs[0]["redactions_count"], 4)
            self.assertIsNotNone(reqs[0]["cost_usd"])
            self.assertGreater(reqs[0]["cost_usd"], 0.0)

            gw_spend = ledger.spend_in_window(gateway_key_id="gk-99", window="today")
            self.assertEqual(gw_spend["requests"], 1)
            self.assertEqual(gw_spend["tokens"], 1100)
            self.assertGreater(gw_spend["cost_usd"], 0.0)

    # ------------------------------------------------------------------
    # 16. list_models Contract & remove_provider Lifecycle
    # ------------------------------------------------------------------

    def test_list_models_field_contract_and_remove_provider(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider("openai", api_key="sk-oai-cat-1234567890abcd", unmasked=True)
        reg.add_provider("ollama")
        reg.add_provider("mistral", api_key="sk-mis-cat-1234567890abcd", enabled=False)

        enabled_only = reg.list_providers(include_disabled=False)
        self.assertEqual({p["id"] for p in enabled_only}, {"openai", "ollama"})

        catalog = reg.list_models(include_federated_magpie=False)
        self.assertEqual({p["id"] for p in catalog["providers"]}, {"openai", "ollama"})
        self.assertGreaterEqual(len(catalog["models"]), 5)

        required_keys = {
            "id",
            "raw_model",
            "provider_id",
            "provider",
            "label",
            "api_base",
            "context_window",
            "max_output_tokens",
            "pricing",
            "image",
            "reasoning",
            "reasoning_levels",
            "local",
            "free",
            "unmasked",
        }
        by_id = {m["id"]: m for m in catalog["models"]}
        for item in catalog["models"]:
            self.assertTrue(required_keys.issubset(set(item)))

        self.assertEqual(by_id["openai/o4-mini"]["provider"], "openai-responses")
        self.assertTrue(by_id["openai/o4-mini"]["reasoning"])
        self.assertTrue(by_id["openai/o4-mini"]["unmasked"])
        self.assertTrue(by_id["ollama/qwen2.5-coder:7b"]["local"])
        self.assertTrue(by_id["ollama/qwen2.5-coder:7b"]["free"])
        self.assertNotIn("mistral/mistral-large-latest", by_id)

        self.assertTrue(reg.remove_provider("mistral"))
        self.assertFalse(reg.remove_provider("mistral"))
        self.assertIsNone(reg.get_provider("mistral"))

    # ------------------------------------------------------------------
    # 17. Prefix & Bare Model Resolution (native:, magpie:, bare, openrouter)
    # ------------------------------------------------------------------

    def test_prefix_and_bare_model_resolution(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider("deepseek", api_key="sk-ds-res-1234567890abcd")
        reg.add_provider("magpie", models=["gs-ds/deepseek-flash"])
        reg.add_provider("openrouter", api_key="sk-or-res-1234567890abcd")

        router = ModelRouter(reg)

        p_native = router.plan_route("native:deepseek/deepseek-reasoner:high")
        self.assertEqual(p_native.candidates[0].candidate_id, "deepseek/deepseek-reasoner")
        self.assertEqual(p_native.candidates[0].reasoning_effort, "high")

        p_magpie = router.plan_route("magpie:gs-ds/deepseek-flash")
        self.assertEqual(p_magpie.candidates[0].provider_id, "magpie")
        self.assertEqual(p_magpie.candidates[0].raw_model, "gs-ds/deepseek-flash")

        p_bare = router.plan_route("deepseek-chat")
        self.assertEqual(p_bare.candidates[0].candidate_id, "deepseek/deepseek-chat")

        # "openai/gpt-4.1-mini" is not a registered provider "openai", so it resolves via openrouter's model list!
        p_slash = router.plan_route("openai/gpt-4.1-mini")
        self.assertEqual(p_slash.candidates[0].provider_id, "openrouter")
        self.assertEqual(p_slash.candidates[0].raw_model, "openai/gpt-4.1-mini")

    # ------------------------------------------------------------------
    # 18. Monthly USD & Daily Token Budget Circuit Breakers
    # ------------------------------------------------------------------

    def test_monthly_usd_and_daily_token_budgets(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider(
            "anthropic",
            api_key="sk-ant-bud-1234567890abcd",
            budget_monthly_usd=10.0,
            fallback=["groq/llama-3.3-70b-versatile"],
        )
        reg.add_provider(
            "groq",
            api_key="gsk_bud_1234567890abcdef",
            budget_daily_tokens=5000,
        )
        now = time.time()

        with UsageLedger(self._tmp_dir) as ledger:
            router = ModelRouter(reg, ledger)
            # Record $10.50 15 days ago -> exceeds monthly_usd (30d) on anthropic -> falls back to groq
            ledger.record_request(
                {
                    "route_id": "m-spend-1",
                    "epoch_s": now - 15 * 86400.0,
                    "served_provider": "anthropic",
                    "served_model": "claude-sonnet-4-5",
                    "cost_usd": 10.50,
                }
            )
            p1 = router.plan_route("anthropic/claude-sonnet-4-5", estimated_tokens=1000, now=now)
            self.assertEqual([c.candidate_id for c in p1.candidates], ["groq/llama-3.3-70b-versatile"])
            self.assertEqual(p1.skipped[0]["detail"], "monthly_usd")

            # Record 4500 tokens today on groq; request with estimated_tokens=1000 -> exceeds 5000 daily_tokens!
            ledger.record_request(
                {
                    "route_id": "t-spend-1",
                    "epoch_s": now - 60.0,
                    "served_provider": "groq",
                    "served_model": "llama-3.3-70b-versatile",
                    "input_tokens": 3500,
                    "output_tokens": 1000,
                }
            )
            p2 = router.plan_route("groq/llama-3.3-70b-versatile", estimated_tokens=1000, now=now)
            self.assertEqual(p2.candidates, [])
            self.assertEqual(p2.skipped[0]["reason"], "budget_exhausted")
            self.assertEqual(p2.skipped[0]["detail"], "daily_tokens")

    # ------------------------------------------------------------------
    # 19. Custom Header Allowlist Masking (X-Vendor-Sig) & Selected Model Fallback
    # ------------------------------------------------------------------

    def test_custom_header_masking_and_selected_model_fallback(self) -> None:
        custom_sig = "CustomSigTokenValue987654321"
        mh = mask_headers(
            {
                "X-Vendor-Sig": custom_sig,
                "X-Title": "FoM-Spine",
                "Accept": "application/json",
                "User-Agent": "FoM/0.9 Bearer sk-leaked-in-allowlist-1234567890",
            }
        )
        self.assertNotIn(custom_sig, mh["X-Vendor-Sig"])
        self.assertIn("••••", mh["X-Vendor-Sig"])
        self.assertEqual(mh["X-Title"], "FoM-Spine")
        self.assertEqual(mh["Accept"], "application/json")
        self.assertNotIn("sk-leaked-in-allowlist-1234567890", mh["User-Agent"])

        reg = ProviderRegistry(self._tmp_dir)
        # Empty registry -> both selected and explicit_selected are None
        empty_cat = reg.list_models()
        self.assertIsNone(empty_cat["selected"])
        self.assertIsNone(empty_cat["explicit_selected"])
        self.assertIsNone(reg.get_selected_model())

        # Add uncredentialed provider first, then credentialed provider:
        # auto-selected fallback MUST skip uncredentialed openai and pick credentialed deepseek!
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FOM_TEST_MISSING_OPENAI_ENV", None)
            reg.add_provider(
                "openai",
                api_key_env="FOM_TEST_MISSING_OPENAI_ENV",
                headers={"X-Vendor-Sig": custom_sig},
            )
            cat_uncred = reg.list_models()
            self.assertEqual(cat_uncred["selected"], "openai/gpt-4.1")
            self.assertIsNone(cat_uncred["explicit_selected"])

            reg.add_provider("deepseek", api_key="sk-ds-cred-1234567890abcdef")
            cat_auto = reg.list_models()
            self.assertEqual(cat_auto["selected"], "deepseek/deepseek-chat")
            self.assertIsNone(cat_auto["explicit_selected"])

            # Verify X-Vendor-Sig never leaks in list_providers() or UsageLedger.get_route()
            self.assertNotIn(custom_sig, json.dumps(reg.list_providers()))
            with UsageLedger(self._tmp_dir) as ledger:
                ledger.record_route(
                    {
                        "route_id": "rt-hdr-mask",
                        "requested_model": "openai/gpt-4.1",
                        "candidates": [
                            {
                                "candidate_id": "openai/gpt-4.1",
                                "provider_id": "openai",
                                "headers": {"X-Vendor-Sig": custom_sig, "X-Title": "FoM"},
                            }
                        ],
                    }
                )
                tr = ledger.get_route("rt-hdr-mask", reveal_keys=True)
                self.assertNotIn(custom_sig, json.dumps(tr))
                self.assertEqual(tr["candidates"][0]["headers"]["X-Title"], "FoM")

            # Explicit set_selected_model overrides auto fallback, and None restores auto fallback
            set_res = reg.set_selected_model("deepseek/deepseek-reasoner")
            self.assertEqual(set_res["selected"], "deepseek/deepseek-reasoner")
            self.assertEqual(set_res["explicit_selected"], "deepseek/deepseek-reasoner")
            self.assertEqual(reg.get_selected_model(), "deepseek/deepseek-reasoner")
            cat_explicit = reg.list_models()
            self.assertEqual(cat_explicit["selected"], "deepseek/deepseek-reasoner")
            self.assertEqual(cat_explicit["explicit_selected"], "deepseek/deepseek-reasoner")

            clr_res = reg.set_selected_model(None)
            self.assertIsNone(clr_res["explicit_selected"])
            self.assertEqual(clr_res["selected"], "deepseek/deepseek-chat")
            self.assertIsNone(reg.get_selected_model())

    # ------------------------------------------------------------------
    # 20. Scoped allowed_models=["deepseek/*"] Blocks Aggregator openrouter/deepseek/*
    # ------------------------------------------------------------------

    def test_allowed_models_provider_prefix_blocks_openrouter_aggregator_bypass(self) -> None:
        reg = ProviderRegistry(self._tmp_dir)
        reg.add_provider("deepseek", api_key="sk-ds-scope-1234567890")
        reg.add_provider("openrouter", api_key="sk-or-scope-1234567890")
        router = ModelRouter(reg)

        # Direct call to openrouter/deepseek/deepseek-chat MUST be blocked with key_disallowed!
        p_or = router.plan_route(
            "openrouter/deepseek/deepseek-chat",
            allowed_model_patterns=["deepseek/*"],
        )
        self.assertEqual(p_or.candidates, [])
        self.assertEqual(p_or.skipped[0]["candidate_id"], "openrouter/deepseek/deepseek-chat")
        self.assertEqual(p_or.skipped[0]["reason"], "key_disallowed")

        # Direct call to deepseek/deepseek-chat is permitted
        p_ds = router.plan_route(
            "deepseek/deepseek-chat",
            allowed_model_patterns=["deepseek/*"],
        )
        self.assertEqual([c.candidate_id for c in p_ds.candidates], ["deepseek/deepseek-chat"])

        # Group mixing both providers only admits deepseek/deepseek-chat under ["deepseek/*"]
        router.add_group(
            "ds-mix",
            models=["openrouter/deepseek/deepseek-chat", "deepseek/deepseek-chat"],
            routing="order",
        )
        p_grp = router.plan_route("group/ds-mix", allowed_model_patterns=["deepseek/*"])
        self.assertEqual([c.candidate_id for c in p_grp.candidates], ["deepseek/deepseek-chat"])
        self.assertTrue(
            any(
                s["candidate_id"] == "openrouter/deepseek/deepseek-chat"
                and s["reason"] == "key_disallowed"
                for s in p_grp.skipped
            )
        )

    # ------------------------------------------------------------------
    # 21. ProviderClient 302 Redirect Fail-Closed, Error Scrubbing & \u27e6 Tool Restore
    # ------------------------------------------------------------------

    def test_provider_client_302_fail_closed_error_scrubbing_and_u27e6_tool_calls(self) -> None:
        groq_key = "gsk_NonStandardGroqSecretKey123456"
        custom_vendor_key = "zhipu_nonstandard_custom_token_987654321"
        custom_hdr_val = "VendorHmacSecretValue998877"
        seen_wire: list[str] = []

        def _handler(h: BaseHTTPRequestHandler) -> None:
            if h.path.endswith("/redir/v1/chat/completions"):
                h.send_response(302)
                h.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                h.send_header("Content-Type", "application/json")
                h.end_headers()
                h.wfile.write(b'{"redirect": true}')
            elif h.path.endswith("/err401/v1/chat/completions"):
                h.send_response(401)
                h.send_header("Content-Type", "application/json")
                h.end_headers()
                err_payload = {
                    "error": f"Rejected gsk={groq_key} key={custom_vendor_key} sig={custom_hdr_val}"
                }
                h.wfile.write(json.dumps(err_payload).encode("utf-8"))
            else:
                # Non-streaming JSON response with ensure_ascii=True (\u27e6FOM:...\u27e7)
                raw_len = int(h.headers.get("Content-Length") or "0")
                wire_req = h.rfile.read(raw_len).decode("utf-8", errors="replace")
                seen_wire.append(wire_req)
                tc_args = json.dumps(
                    {"gsk": "⟦FOM:SECRET:1⟧", "tok": "⟦FOM:WORD:2⟧"},
                    ensure_ascii=True,
                )
                self.assertIn("\\u27e6FOM:SECRET:1\\u27e7", tc_args)
                self.assertIn("\\u27e6FOM:WORD:2\\u27e7", tc_args)
                resp_obj = {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_u27e6",
                                        "type": "function",
                                        "function": {"name": "use_secret", "arguments": tc_args},
                                    }
                                ],
                            },
                        }
                    ]
                }
                body = json.dumps(resp_obj, ensure_ascii=True).encode("utf-8")
                h.send_response(200)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(body)))
                h.end_headers()
                h.wfile.write(body)

        with _EphemeralHTTP(_handler) as srv:
            client = ProviderClient()

            # 1) HTTP 302 redirect fails closed instead of returning empty 200 ModelResponse
            with self.assertRaises(RuntimeError) as redir_ctx:
                client.chat_stream(
                    [{"role": "user", "content": "hi"}],
                    model="m1",
                    api_base=f"{srv.base_url}/redir/v1",
                    api_key=custom_vendor_key,
                    stream=False,
                )
            self.assertIn("HTTP 302", str(redir_ctx.exception))
            self.assertIn("redirect blocked", str(redir_ctx.exception))

            # 2) HTTP 401 error scrubs Groq gsk_*, non-sk-* api_key, AND custom header secret
            with self.assertRaises(RuntimeError) as err_ctx:
                client.chat_stream(
                    [{"role": "user", "content": "hi"}],
                    model="m1",
                    api_base=f"{srv.base_url}/err401/v1",
                    api_key=custom_vendor_key,
                    extra_headers={"X-Vendor-Sig": custom_hdr_val},
                    stream=False,
                )
            err_str = str(err_ctx.exception)
            self.assertNotIn(groq_key, err_str)
            self.assertNotIn(custom_vendor_key, err_str)
            self.assertNotIn(custom_hdr_val, err_str)

            # 3) Direct ProviderClient.chat_stream(..., redaction=...) restores \u27e6 in tool_calls
            tricky_sec = 'pa"ss\nword\\secret'
            red_sess = RedactionSession(
                RedactionConfig(mode="secrets", redact_words=(tricky_sec,), reversible=True)
            )
            resp = client.chat_stream(
                [
                    {
                        "role": "user",
                        "content": f"Use Groq key {groq_key} and secret {tricky_sec}",
                    }
                ],
                model="m1",
                api_base=f"{srv.base_url}/ok/v1",
                api_key="sk-ok-1234567890",
                redaction=red_sess,
                stream=False,
            )
            self.assertEqual(len(seen_wire), 1)
            self.assertNotIn(groq_key, seen_wire[0])
            self.assertNotIn("word\\\\secret", seen_wire[0])
            self.assertEqual(len(resp.tool_calls), 1)
            self.assertEqual(
                json.loads(resp.tool_calls[0]["arguments_json"]),
                {"gsk": groq_key, "tok": tricky_sec},
            )


if __name__ == "__main__":
    unittest.main()
