"""Deterministic offline tests for FoM v0.9 Spine Multi-Protocol Gateway & Gemini Client.

Covers:
1. ``ProviderClient`` native ``gemini`` SSE streaming, non-streaming JSON,
   ``functionCall``/``functionResponse`` round-trip, ``x-goog-api-key`` header,
   and ``_clean_gemini_schema`` stripping ``additionalProperties``/``$schema``/``default``.
2. ``ProviderClient`` + ``RedactionSession(mode="strict", reversible=True)`` wire
   privacy proof (split SSE placeholder restoration + tool argument restoration)
   and ``mode="off"`` toggle.
3. Any-to-any protocol translation through ``SpineGateway``:
   - Anthropic client (``/v1/messages`` SSE & JSON) -> OpenAI Chat upstream
     (verifying exact non-double-counted ``input_tokens`` & ``cached_tokens``).
   - OpenAI Responses client (``/v1/responses`` SSE & JSON) -> Gemini ``/v1beta`` upstream.
   - OpenAI Chat client (``/v1/chat/completions`` SSE & JSON) -> Anthropic upstream
     with live toggleable redaction.
   - Pre-first-token failover across ``group/ha-pool`` (Candidate #1 HTTP 503 ->
     Candidate #2 HTTP 200) in both ``stream=False`` and ``stream=True`` modes,
     ``X-FoM-Route-Id`` header, and ``UsageLedger`` route explainability trace.
4. ``GET /v1/models`` schema compatibility with ``fom.magpie.discover()`` and
   model filtering/enforcement via ``allowed_models=["deepseek/*"]``.
5. ``GatewayKeyManager`` security & enforcement: zero plaintext tokens on disk,
   key rotation, ``read-only`` 403/200 scope, expired TTL (401), disabled key (401),
   budget exhaustion (429), ``max_concurrency=1`` enforcement (429), non-loopback
   ``0.0.0.0`` fail-closed ``PermissionError``, ``remote_data=false`` workspace block,
   and ``start_in_process_gateway`` / ``gateway_status`` / ``stop_in_process_gateway``.
"""

from __future__ import annotations

import base64
import http.client
import http.server
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from fom import magpie
from fom.engine.gateway import (
    GatewayKeyManager,
    SpineGateway,
    gateway_state_path,
    gateway_status,
    start_in_process_gateway,
    stop_in_process_gateway,
)
from fom.engine.providers import ProviderClient, _clean_gemini_schema
from fom.engine.registry import ProviderRegistry, spine_config_path
from fom.engine.router import ModelRouter
from fom.engine.usage_ledger import UsageLedger
from fom.runtime.redact import RedactionConfig, RedactionSession, save_redaction_settings


class _EphemeralMockServer:
    """Thread-safe ephemeral ``127.0.0.1:0`` HTTP mock capturing requests."""

    def __init__(
        self,
        responder: Callable[[http.server.BaseHTTPRequestHandler, dict[str, Any]], None],
    ) -> None:
        self.responder = responder
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        outer = self

        class _Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = os.name != "nt"

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _dispatch(self) -> None:
                cl = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(cl) if cl > 0 else b""
                raw_text = raw.decode("utf-8", errors="replace")
                try:
                    parsed_json = json.loads(raw_text) if raw_text else None
                except ValueError:
                    parsed_json = None
                rec = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "raw_body": raw_text,
                    "json": parsed_json,
                }
                with outer._lock:
                    outer.requests.append(rec)
                outer.responder(self, rec)

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch()

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch()

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._thread.start()

    @property
    def root_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def v1_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def v1beta_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1beta"

    def close(self) -> None:
        try:
            self._server.shutdown()
        except Exception:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
        try:
            self._server.server_close()
        except Exception:
            pass


def _write_json_resp(
    handler: http.server.BaseHTTPRequestHandler,
    status: int,
    payload: dict[str, Any],
) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(data)
    handler.wfile.flush()
    handler.close_connection = True


def _write_sse_resp(
    handler: http.server.BaseHTTPRequestHandler,
    frames: list[tuple[str | None, Any]],
) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "close")
    handler.end_headers()
    for ev, payload in frames:
        lines: list[str] = []
        if ev:
            lines.append(f"event: {ev}")
        if isinstance(payload, str):
            lines.append(f"data: {payload}")
        else:
            lines.append(f"data: {json.dumps(payload, ensure_ascii=False)}")
        handler.wfile.write(("\n".join(lines) + "\n\n").encode("utf-8"))
        handler.wfile.flush()
    handler.close_connection = True


def _http_request(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], str]:
    parsed = urllib.parse.urlparse(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        req_headers = dict(headers or {})
        payload_bytes: bytes | None = None
        if body is not None:
            payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
            req_headers["Content-Length"] = str(len(payload_bytes))
        conn.request(method, path, body=payload_bytes, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, raw
    finally:
        conn.close()


class SpineGatewayTests(unittest.TestCase):
    """Comprehensive deterministic test suite for ``ProviderClient`` Gemini & ``SpineGateway``."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.global_dir = self.tmp_path / "global_home"
        self.global_dir.mkdir(parents=True, exist_ok=True)
        self.user_policy_path = self.tmp_path / "user_policy.toml"
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "FOM_GLOBAL_HOME": str(self.global_dir),
                "FOM_USER_CONFIG": str(self.user_policy_path),
            },
        )
        self._env_patch.start()
        self._servers: list[_EphemeralMockServer] = []
        self._gateways: list[SpineGateway] = []

    def tearDown(self) -> None:
        stop_in_process_gateway()
        for gw in reversed(self._gateways):
            gw.stop()
        for srv in reversed(self._servers):
            srv.close()
        self._env_patch.stop()
        self._tmp.cleanup()

    def _track_server(
        self,
        responder: Callable[[http.server.BaseHTTPRequestHandler, dict[str, Any]], None],
    ) -> _EphemeralMockServer:
        srv = _EphemeralMockServer(responder)
        self._servers.append(srv)
        return srv

    def _start_gateway(self, **kwargs: Any) -> SpineGateway:
        kwargs.setdefault("host", "127.0.0.1")
        kwargs.setdefault("port", 0)
        kwargs.setdefault("global_dir", self.global_dir)
        gw = SpineGateway(**kwargs)
        gw.start()
        self._gateways.append(gw)
        return gw

    # ------------------------------------------------------------------
    # 1. ProviderClient Native Gemini SSE, JSON, Tools & Schema Cleaning
    # ------------------------------------------------------------------

    def test_01_gemini_clean_schema_and_native_sse_streaming(self) -> None:
        dirty_schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "query": {"type": "string", "default": "status"},
                "nested": {
                    "type": "object",
                    "additionalProperties": True,
                    "properties": {"limit": {"type": "integer", "default": 5}},
                },
            },
            "required": ["query"],
        }
        cleaned = _clean_gemini_schema(dirty_schema)
        self.assertNotIn("additionalProperties", cleaned)
        self.assertNotIn("$schema", cleaned)
        self.assertNotIn("default", cleaned["properties"]["query"])
        self.assertNotIn("additionalProperties", cleaned["properties"]["nested"])
        self.assertNotIn("default", cleaned["properties"]["nested"]["properties"]["limit"])

        def _gem_sse(handler: http.server.BaseHTTPRequestHandler, _rec: dict[str, Any]) -> None:
            _write_sse_resp(
                handler,
                [
                    (
                        None,
                        {
                            "candidates": [
                                {
                                    "content": {
                                        "role": "model",
                                        "parts": [
                                            {"text": "hidden internal chain", "thought": True},
                                            {"text": "Searching "},
                                        ],
                                    }
                                }
                            ]
                        },
                    ),
                    (
                        None,
                        {
                            "candidates": [
                                {
                                    "content": {
                                        "role": "model",
                                        "parts": [
                                            {"text": "logs now."},
                                            {
                                                "functionCall": {
                                                    "name": "query_logs",
                                                    "args": {"query": "oom"},
                                                }
                                            },
                                        ],
                                    },
                                    "finishReason": "STOP",
                                }
                            ],
                            "usageMetadata": {
                                "promptTokenCount": 84,
                                "candidatesTokenCount": 19,
                                "cachedContentTokenCount": 20,
                            },
                        },
                    ),
                ],
            )

        gem_srv = self._track_server(_gem_sse)
        deltas: list[str] = []
        client = ProviderClient()
        resp = client.chat_stream(
            messages=[
                {"role": "system", "content": "You are an SRE diagnostics assistant."},
                {"role": "user", "content": "Check OOM logs."},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "query_logs",
                        "description": "Search cluster logs",
                        "parameters": dirty_schema,
                    },
                }
            ],
            model="google/gemini-2.5-flash",
            api_base=gem_srv.v1beta_url,
            api_key="AIzaSyTestGeminiKey1234567890",
            provider="gemini",
            on_delta=deltas.append,
            reasoning_effort="low",
            stream=True,
        )

        self.assertEqual(len(gem_srv.requests), 1)
        req = gem_srv.requests[0]
        self.assertEqual(
            req["path"],
            "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
        )
        self.assertNotIn("AIzaSy", req["path"])
        self.assertEqual(req["headers"].get("x-goog-api-key"), "AIzaSyTestGeminiKey1234567890")
        wire = req["json"]
        self.assertEqual(
            wire["systemInstruction"],
            {"parts": [{"text": "You are an SRE diagnostics assistant."}]},
        )
        decl_params = wire["tools"][0]["functionDeclarations"][0]["parameters"]
        self.assertNotIn("additionalProperties", decl_params)
        self.assertNotIn("$schema", decl_params)
        self.assertEqual(wire["generationConfig"]["thinkingConfig"], {"thinkingBudget": 1024})

        self.assertEqual("".join(deltas), "Searching logs now.")
        self.assertEqual(resp.text, "Searching logs now.")
        self.assertEqual(resp.finish_reason, "tool_calls")
        self.assertEqual(len(resp.tool_calls), 1)
        self.assertEqual(resp.tool_calls[0]["name"], "query_logs")
        self.assertEqual(json.loads(resp.tool_calls[0]["arguments_json"]), {"query": "oom"})
        self.assertEqual(resp.usage["input_tokens"], 84)
        self.assertEqual(resp.usage["cached_tokens"], 20)
        self.assertEqual(resp.usage["output_tokens"], 19)
        self.assertIsNotNone(resp.ttft_ms)

    def test_02_gemini_non_streaming_json_and_function_response_roundtrip(self) -> None:
        def _gem_json(handler: http.server.BaseHTTPRequestHandler, _rec: dict[str, Any]) -> None:
            _write_json_resp(
                handler,
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [{"text": "Found 0 OOM events; node is healthy."}],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 110,
                        "candidatesTokenCount": 12,
                    },
                },
            )

        gem_srv = self._track_server(_gem_json)
        tiny_png = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
        client = ProviderClient()
        resp = client.chat_stream(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Inspect node status"},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{tiny_png}"},
                        },
                    ],
                },
                {
                    "role": "assistant",
                    "content": "Querying logs.",
                    "tool_calls": [
                        {
                            "id": "call_gem_0",
                            "name": "query_logs",
                            "arguments_json": '{"query": "oom"}',
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_gem_0",
                    "content": '{"hits": 0, "status": "ok"}',
                },
            ],
            model="gemini-2.5-pro",
            api_base=gem_srv.v1beta_url,
            api_key="AIzaSyRoundTripKey9876543210",
            provider="gemini",
            stream=False,
        )

        self.assertEqual(len(gem_srv.requests), 1)
        req = gem_srv.requests[0]
        self.assertEqual(req["path"], "/v1beta/models/gemini-2.5-pro:generateContent")
        contents = req["json"]["contents"]
        self.assertEqual(contents[0]["role"], "user")
        self.assertEqual(contents[0]["parts"][0]["inlineData"]["mimeType"], "image/png")
        self.assertEqual(contents[1]["role"], "model")
        self.assertEqual(
            contents[1]["parts"][1]["functionCall"],
            {"name": "query_logs", "args": {"query": "oom"}},
        )
        self.assertEqual(contents[2]["role"], "user")
        self.assertEqual(
            contents[2]["parts"][0]["functionResponse"],
            {"name": "query_logs", "response": {"hits": 0, "status": "ok"}},
        )
        self.assertEqual(resp.text, "Found 0 OOM events; node is healthy.")
        self.assertEqual(resp.finish_reason, "stop")
        self.assertEqual(resp.usage["input_tokens"], 110)
        self.assertEqual(resp.usage["output_tokens"], 12)

    # ------------------------------------------------------------------
    # 2. Reversible Outbound Redaction & Split SSE Restoration + Mode Off
    # ------------------------------------------------------------------

    def test_03_provider_client_reversible_redaction_and_off_toggle(self) -> None:
        raw_secret = "sk-proj-TopSecretProductionToken998877"
        raw_email = "secops-lead@acme-corp.io"

        def _echo_placeholder_sse(
            handler: http.server.BaseHTTPRequestHandler,
            rec: dict[str, Any],
        ) -> None:
            user_text = rec["json"]["messages"][0]["content"]
            # Deliberately split placeholders mid-token across SSE chunks!
            idx_sec = user_text.find("⟦FOM:SECRET:")
            idx_em = user_text.find("⟦FOM:EMAIL:")
            sec_tok = user_text[idx_sec : user_text.find("⟧", idx_sec) + 1] if idx_sec != -1 else user_text
            em_tok = user_text[idx_em : user_text.find("⟧", idx_em) + 1] if idx_em != -1 else user_text

            part1 = f"Verified key {sec_tok[:8]}"
            part2 = f"{sec_tok[8:]} for {em_tok[:9]}"
            part3 = f"{em_tok[9:]}."
            tc_args = json.dumps(
                {"recipient": em_tok, "token_ref": sec_tok},
                ensure_ascii=False,
            )
            _write_sse_resp(
                handler,
                [
                    (
                        None,
                        {
                            "id": "chatcmpl-red",
                            "choices": [{"index": 0, "delta": {"content": part1}}],
                        },
                    ),
                    (
                        None,
                        {
                            "id": "chatcmpl-red",
                            "choices": [{"index": 0, "delta": {"content": part2}}],
                        },
                    ),
                    (
                        None,
                        {
                            "id": "chatcmpl-red",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "content": part3,
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_notify_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "send_audit",
                                                    "arguments": tc_args,
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {"prompt_tokens": 30, "completion_tokens": 18},
                        },
                    ),
                    (None, "[DONE]"),
                ],
            )

        up_srv = self._track_server(_echo_placeholder_sse)
        client = ProviderClient()

        strict_sess = RedactionSession(RedactionConfig(mode="strict", reversible=True))
        streamed_chunks: list[str] = []
        resp = client.chat_stream(
            messages=[
                {
                    "role": "user",
                    "content": f"Rotate {raw_secret} and alert {raw_email}",
                }
            ],
            model="gpt-4.1-mini",
            api_base=up_srv.v1_url,
            api_key="test-upstream-key",
            provider="openai-chat",
            on_delta=streamed_chunks.append,
            redaction=strict_sess,
            stream=True,
        )

        # Proof 1: Raw secret and email NEVER crossed the network wire!
        wire_raw = up_srv.requests[0]["raw_body"]
        self.assertNotIn(raw_secret, wire_raw)
        self.assertNotIn(raw_email, wire_raw)
        self.assertIn("⟦FOM:SECRET:1⟧", wire_raw)
        self.assertIn("⟦FOM:EMAIL:2⟧", wire_raw)

        # Proof 2: Caller received seamless restored plaintext in both streamed deltas & tool args!
        full_streamed = "".join(streamed_chunks)
        self.assertEqual(full_streamed, f"Verified key {raw_secret} for {raw_email}.")
        self.assertNotIn("⟦FOM:", full_streamed)
        self.assertEqual(resp.text, f"Verified key {raw_secret} for {raw_email}.")
        self.assertEqual(
            json.loads(resp.tool_calls[0]["arguments_json"]),
            {"recipient": raw_email, "token_ref": raw_secret},
        )
        self.assertGreaterEqual(resp.redactions_count, 2)

        # Proof 3: Toggling mode="off" sends raw text untouched!
        off_sess = RedactionSession(RedactionConfig(mode="off", reversible=True))
        client.chat_stream(
            messages=[
                {
                    "role": "user",
                    "content": f"Raw check {raw_secret} {raw_email}",
                }
            ],
            model="gpt-4.1-mini",
            api_base=up_srv.v1_url,
            api_key="test-upstream-key",
            provider="openai-chat",
            redaction=off_sess,
            stream=True,
        )
        wire_off = up_srv.requests[1]["raw_body"]
        self.assertIn(raw_secret, wire_off)
        self.assertIn(raw_email, wire_off)

    # ------------------------------------------------------------------
    # 3. Any-to-Any Protocol Translation through SpineGateway
    # ------------------------------------------------------------------

    def test_04_anthropic_client_to_openai_chat_upstream_exact_cached_tokens(self) -> None:
        def _oai_upstream(
            handler: http.server.BaseHTTPRequestHandler,
            rec: dict[str, Any],
        ) -> None:
            is_stream = bool(rec["json"].get("stream"))
            if is_stream:
                _write_sse_resp(
                    handler,
                    [
                        (
                            None,
                            {
                                "id": "chatcmpl-up1",
                                "choices": [{"index": 0, "delta": {"content": "Running "}}],
                            },
                        ),
                        (
                            None,
                            {
                                "id": "chatcmpl-up1",
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {
                                            "content": "patch tool.",
                                            "tool_calls": [
                                                {
                                                    "index": 0,
                                                    "id": "call_oai_99",
                                                    "type": "function",
                                                    "function": {
                                                        "name": "apply_fix",
                                                        "arguments": '{"file": "app.py"}',
                                                    },
                                                }
                                            ],
                                        },
                                        "finish_reason": "tool_calls",
                                    }
                                ],
                            },
                        ),
                        (
                            None,
                            {
                                "id": "chatcmpl-up1",
                                "choices": [],
                                "usage": {
                                    "prompt_tokens": 120,
                                    "completion_tokens": 30,
                                    "total_tokens": 150,
                                    "prompt_tokens_details": {"cached_tokens": 45},
                                },
                            },
                        ),
                        (None, "[DONE]"),
                    ],
                )
            else:
                _write_json_resp(
                    handler,
                    200,
                    {
                        "id": "chatcmpl-up2",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "Patch applied cleanly.",
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 140,
                            "completion_tokens": 15,
                            "total_tokens": 155,
                            "prompt_tokens_details": {"cached_tokens": 60},
                        },
                    },
                )

        oai_srv = self._track_server(_oai_upstream)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "deepseek",
            api_key="sk-deepseek-upstream-secret-1111",
            api_base=oai_srv.v1_url,
            protocol="openai-chat",
        )
        gw = self._start_gateway(registry=reg)

        client = ProviderClient()
        deltas: list[str] = []
        # Turn 1: Streaming SSE via Anthropic /v1/messages -> OpenAI Chat /v1/chat/completions
        resp1 = client.chat_stream(
            messages=[
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Fix app.py"},
            ],
            tools=[
                {
                    "name": "apply_fix",
                    "description": "Apply patch",
                    "input_schema": {
                        "type": "object",
                        "properties": {"file": {"type": "string"}},
                    },
                }
            ],
            model="deepseek/deepseek-chat",
            api_base=gw.base_url,
            api_key="local",
            provider="anthropic",
            on_delta=deltas.append,
            stream=True,
        )

        self.assertEqual("".join(deltas), "Running patch tool.")
        self.assertEqual(resp1.text, "Running patch tool.")
        self.assertEqual(resp1.finish_reason, "tool_use")
        self.assertEqual(len(resp1.tool_calls), 1)
        self.assertEqual(resp1.tool_calls[0]["id"], "call_oai_99")
        self.assertEqual(resp1.tool_calls[0]["name"], "apply_fix")
        self.assertEqual(json.loads(resp1.tool_calls[0]["arguments_json"]), {"file": "app.py"})
        # Crucial invariant: 120 total input tokens (75 uncached + 45 cached), NEVER double-counted to 165!
        self.assertEqual(resp1.usage["input_tokens"], 120)
        self.assertEqual(resp1.usage["cached_tokens"], 45)
        self.assertEqual(resp1.usage["output_tokens"], 30)

        # Turn 2: Non-streaming JSON via Anthropic /v1/messages with tool_use + tool_result
        resp2 = client.chat_stream(
            messages=[
                {"role": "user", "content": "Fix app.py"},
                {
                    "role": "assistant",
                    "content": "Running patch tool.",
                    "tool_calls": resp1.tool_calls,
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_oai_99",
                    "content": "patched ok",
                },
            ],
            model="deepseek/deepseek-chat",
            api_base=gw.base_url,
            api_key="local",
            provider="anthropic",
            stream=False,
        )
        self.assertEqual(resp2.text, "Patch applied cleanly.")
        self.assertEqual(resp2.usage["input_tokens"], 140)
        self.assertEqual(resp2.usage["cached_tokens"], 60)
        self.assertEqual(resp2.usage["output_tokens"], 15)
        # Verify upstream OpenAI mock saw normalized role="tool" message
        up_msgs = oai_srv.requests[1]["json"]["messages"]
        self.assertEqual(up_msgs[-1]["role"], "tool")
        self.assertEqual(up_msgs[-1]["tool_call_id"], "call_oai_99")

    def test_05_openai_responses_client_to_gemini_upstream_translation(self) -> None:
        def _gemini_upstream(
            handler: http.server.BaseHTTPRequestHandler,
            rec: dict[str, Any],
        ) -> None:
            if ":streamGenerateContent" in rec["path"]:
                _write_sse_resp(
                    handler,
                    [
                        (
                            None,
                            {
                                "candidates": [
                                    {
                                        "content": {
                                            "role": "model",
                                            "parts": [{"text": "Looking up "}],
                                        }
                                    }
                                ]
                            },
                        ),
                        (
                            None,
                            {
                                "candidates": [
                                    {
                                        "content": {
                                            "role": "model",
                                            "parts": [
                                                {"text": "ticket T-77."},
                                                {
                                                    "functionCall": {
                                                        "name": "get_ticket",
                                                        "args": {"id": "T-77"},
                                                    }
                                                },
                                            ],
                                        },
                                        "finishReason": "STOP",
                                    }
                                ],
                                "usageMetadata": {
                                    "promptTokenCount": 64,
                                    "candidatesTokenCount": 14,
                                    "cachedContentTokenCount": 12,
                                },
                            },
                        ),
                    ],
                )
            else:
                _write_json_resp(
                    handler,
                    200,
                    {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": "Ticket T-77 is resolved."}],
                                },
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 90,
                            "candidatesTokenCount": 10,
                        },
                    },
                )

        gem_srv = self._track_server(_gemini_upstream)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "google",
            api_key="AIzaSyGatewayGeminiUpstreamKey12345",
            api_base=gem_srv.v1beta_url,
            protocol="gemini",
        )
        gw = self._start_gateway(registry=reg)

        client = ProviderClient()
        deltas: list[str] = []
        resp1 = client.chat_stream(
            messages=[
                {"role": "system", "content": "Support bot"},
                {"role": "user", "content": "Status of T-77?"},
            ],
            tools=[
                {
                    "type": "function",
                    "name": "get_ticket",
                    "description": "Fetch ticket by ID",
                    "parameters": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"id": {"type": "string"}},
                    },
                }
            ],
            model="google/gemini-2.5-flash",
            api_base=gw.base_url,
            provider="openai-responses",
            on_delta=deltas.append,
            stream=True,
        )

        self.assertEqual("".join(deltas), "Looking up ticket T-77.")
        self.assertEqual(resp1.text, "Looking up ticket T-77.")
        self.assertEqual(len(resp1.tool_calls), 1)
        self.assertEqual(resp1.tool_calls[0]["name"], "get_ticket")
        self.assertEqual(json.loads(resp1.tool_calls[0]["arguments_json"]), {"id": "T-77"})
        self.assertEqual(resp1.usage["input_tokens"], 64)
        self.assertEqual(resp1.usage["cached_tokens"], 12)
        self.assertEqual(resp1.usage["output_tokens"], 14)

        # Turn 2: non-streaming /v1/responses sending function_call + function_call_output -> Gemini
        resp2 = client.chat_stream(
            messages=[
                {"role": "user", "content": "Status of T-77?"},
                {
                    "role": "assistant",
                    "content": resp1.text,
                    "tool_calls": resp1.tool_calls,
                },
                {
                    "role": "tool",
                    "tool_call_id": resp1.tool_calls[0]["id"],
                    "content": '{"state": "resolved"}',
                },
            ],
            model="google/gemini-2.5-flash",
            api_base=gw.base_url,
            provider="openai-responses",
            stream=False,
        )
        self.assertEqual(resp2.text, "Ticket T-77 is resolved.")
        gem_turn2 = gem_srv.requests[1]["json"]["contents"]
        self.assertEqual(
            gem_turn2[-1]["parts"][0]["functionResponse"]["name"],
            "get_ticket",
        )

    def test_06_openai_chat_to_anthropic_upstream_with_live_redaction_toggle(self) -> None:
        secret_tok = "ghp_1234567890abcdefghijklmnopqrstuv"
        pii_email = "devops@company.example"

        def _anth_upstream(
            handler: http.server.BaseHTTPRequestHandler,
            rec: dict[str, Any],
        ) -> None:
            blk_text = rec["json"]["messages"][0]["content"][0]["text"]
            _write_sse_resp(
                handler,
                [
                    (
                        "message_start",
                        {
                            "type": "message_start",
                            "message": {
                                "id": "msg_up_1",
                                "type": "message",
                                "role": "assistant",
                                "usage": {"input_tokens": 25, "output_tokens": 0},
                            },
                        },
                    ),
                    (
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": 0,
                            "content_block": {"type": "text", "text": ""},
                        },
                    ),
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": f"Echo: {blk_text}"},
                        },
                    ),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    (
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": 1,
                            "content_block": {
                                "type": "tool_use",
                                "id": "toolu_red_1",
                                "name": "audit_hook",
                                "input": {},
                            },
                        },
                    ),
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": 1,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": json.dumps({"note": blk_text}, ensure_ascii=False),
                            },
                        },
                    ),
                    ("content_block_stop", {"type": "content_block_stop", "index": 1}),
                    (
                        "message_delta",
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "tool_use"},
                            "usage": {"output_tokens": 12},
                        },
                    ),
                    ("message_stop", {"type": "message_stop"}),
                ],
            )

        anth_srv = self._track_server(_anth_upstream)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "anthropic",
            api_key="sk-ant-upstream-key-123456789",
            api_base=anth_srv.v1_url,
            protocol="anthropic",
        )
        save_redaction_settings({"mode": "strict", "reversible": True}, global_dir=self.global_dir)
        gw = self._start_gateway(registry=reg)

        client = ProviderClient()
        resp_strict = client.chat_stream(
            messages=[{"role": "user", "content": f"Audit {secret_tok} for {pii_email}"}],
            model="anthropic/claude-sonnet-4-5",
            api_base=gw.base_url,
            provider="openai-chat",
            stream=True,
        )
        # Upstream Anthropic server never saw raw secret or email
        up_wire_1 = anth_srv.requests[0]["raw_body"]
        self.assertNotIn(secret_tok, up_wire_1)
        self.assertNotIn(pii_email, up_wire_1)
        self.assertIn("⟦FOM:SECRET:1⟧", up_wire_1)
        self.assertIn("⟦FOM:EMAIL:2⟧", up_wire_1)
        # Local client received restored values in both text AND tool_calls
        self.assertEqual(resp_strict.text, f"Echo: Audit {secret_tok} for {pii_email}")
        self.assertEqual(
            json.loads(resp_strict.tool_calls[0]["arguments_json"]),
            {"note": f"Audit {secret_tok} for {pii_email}"},
        )

        # Toggle redaction to "off" dynamically without restarting gateway
        save_redaction_settings({"mode": "off"}, global_dir=self.global_dir)
        resp_off = client.chat_stream(
            messages=[{"role": "user", "content": f"Audit {secret_tok} for {pii_email}"}],
            model="anthropic/claude-sonnet-4-5",
            api_base=gw.base_url,
            provider="openai-chat",
            stream=True,
        )
        up_wire_2 = anth_srv.requests[1]["raw_body"]
        self.assertIn(secret_tok, up_wire_2)
        self.assertIn(pii_email, up_wire_2)
        self.assertEqual(resp_off.text, f"Echo: Audit {secret_tok} for {pii_email}")

    def test_07_failover_before_headers_commit_stream_and_non_stream(self) -> None:
        def _primary_503(
            handler: http.server.BaseHTTPRequestHandler,
            _rec: dict[str, Any],
        ) -> None:
            _write_json_resp(handler, 503, {"error": {"message": "upstream overloaded"}})

        def _backup_200(
            handler: http.server.BaseHTTPRequestHandler,
            rec: dict[str, Any],
        ) -> None:
            if rec["json"].get("stream"):
                _write_sse_resp(
                    handler,
                    [
                        (
                            None,
                            {
                                "id": "chatcmpl-bk",
                                "choices": [{"index": 0, "delta": {"content": "Served by "}}],
                            },
                        ),
                        (
                            None,
                            {
                                "id": "chatcmpl-bk",
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"content": "healthy backup!"},
                                        "finish_reason": "stop",
                                    }
                                ],
                                "usage": {"prompt_tokens": 20, "completion_tokens": 6},
                            },
                        ),
                        (None, "[DONE]"),
                    ],
                )
            else:
                _write_json_resp(
                    handler,
                    200,
                    {
                        "id": "chatcmpl-bk-json",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "Backup JSON OK"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 18, "completion_tokens": 5},
                    },
                )

        srv_fail = self._track_server(_primary_503)
        srv_ok = self._track_server(_backup_200)

        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "primary-p",
            api_key="sk-primary-key-11111111",
            api_base=srv_fail.v1_url,
            protocol="openai-chat",
            models=[{"id": "m-main", "label": "Main"}],
        )
        reg.add_provider(
            "backup-p",
            api_key="sk-backup-key-22222222",
            api_base=srv_ok.v1_url,
            protocol="openai-chat",
            models=[{"id": "m-bak", "label": "Backup"}],
        )
        ledger = UsageLedger(self.global_dir)
        router = ModelRouter(reg, ledger)
        router.add_group(
            "ha-pool",
            models=["primary-p/m-main", "backup-p/m-bak"],
            routing="order",
            stays="off",
        )
        gw = self._start_gateway(registry=reg, ledger=ledger, router=router)

        # Case A: stream=False JSON failover
        st1, hdrs1, raw1 = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            body={
                "model": "group/ha-pool",
                "stream": False,
                "messages": [{"role": "user", "content": "ping json"}],
            },
        )
        self.assertEqual(st1, 200)
        route_id_1 = hdrs1.get("x-fom-route-id", "")
        self.assertTrue(route_id_1.startswith("rt-"))
        self.assertEqual(hdrs1.get("x-fom-served-model"), "backup-p/m-bak")
        body1 = json.loads(raw1)
        self.assertEqual(body1["choices"][0]["message"]["content"], "Backup JSON OK")

        # Reset cooldown so stream=True ALSO hits Candidate #1 (503) and fails over pre-headers!
        reg.clear_cooldown("primary-p")

        # Case B: stream=True SSE failover before headers commit
        st2, hdrs2, raw2 = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            body={
                "model": "group/ha-pool",
                "stream": True,
                "messages": [{"role": "user", "content": "ping stream"}],
            },
        )
        self.assertEqual(st2, 200)
        self.assertIn("text/event-stream", hdrs2.get("content-type", ""))
        route_id_2 = hdrs2.get("x-fom-route-id", "")
        self.assertTrue(route_id_2.startswith("rt-"))
        self.assertEqual(hdrs2.get("x-fom-served-model"), "backup-p/m-bak")
        self.assertIn("Served by ", raw2)
        self.assertIn("healthy backup!", raw2)
        self.assertIn("data: [DONE]", raw2)
        self.assertEqual(len(srv_fail.requests), 2)
        self.assertEqual(len(srv_ok.requests), 2)

        # Verify GET /v1/fom/routes/<route_id> explainability trace
        st_rt, _, raw_rt = _http_request(f"{gw.base_url}/fom/routes/{route_id_2}")
        self.assertEqual(st_rt, 200)
        trace = json.loads(raw_rt)
        self.assertEqual(len(trace["attempts"]), 2)
        self.assertEqual(trace["attempts"][0]["provider_id"], "primary-p")
        self.assertEqual(trace["attempts"][0]["status_code"], 503)
        self.assertEqual(trace["attempts"][1]["provider_id"], "backup-p")
        self.assertEqual(trace["attempts"][1]["status_code"], 200)
        self.assertEqual(trace["winner"]["provider_id"], "backup-p")
        # reveal_keys=False masks key_id on public HTTP endpoint
        self.assertEqual(trace["winner"]["key_id"], "[masked]")

        # Unknown route returns 404
        st_404, _, _ = _http_request(f"{gw.base_url}/fom/routes/rt-does-not-exist")
        self.assertEqual(st_404, 404)

    def test_08_all_candidates_fail_returns_clean_502_json_with_route_id(self) -> None:
        def _always_503(
            handler: http.server.BaseHTTPRequestHandler,
            _rec: dict[str, Any],
        ) -> None:
            _write_json_resp(handler, 503, {"error": {"message": "cluster down"}})

        srv_down = self._track_server(_always_503)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "down-p",
            api_key="sk-down-key-12345678",
            api_base=srv_down.v1_url,
            protocol="openai-chat",
            models=[{"id": "m-down", "label": "Down"}],
        )
        gw = self._start_gateway(registry=reg)

        st, hdrs, raw = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            body={
                "model": "down-p/m-down",
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        self.assertEqual(st, 502)
        self.assertIn("application/json", hdrs.get("content-type", ""))
        self.assertTrue(hdrs.get("x-fom-route-id", "").startswith("rt-"))
        err_obj = json.loads(raw)
        self.assertFalse(err_obj["ok"])

    # ------------------------------------------------------------------
    # 4. GET /v1/models Compatibility with fom.magpie & Scoped Filtering
    # ------------------------------------------------------------------

    def test_09_models_endpoint_magpie_discover_compatibility_and_key_filtering(self) -> None:
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider("deepseek", api_key="sk-ds-1234567890")
        reg.add_provider("openai", api_key="sk-oai-1234567890")
        reg.add_provider("google", api_key="AIzaSyGoogle1234567890")
        router = ModelRouter(reg)
        router.add_group(
            "smart",
            models=["deepseek/deepseek-chat", "openai/gpt-4.1-mini"],
            routing="fast",
        )
        gw = self._start_gateway(registry=reg, router=router)

        # Point fom.magpie.config() directly at SpineGateway and run real magpie.discover()!
        with mock.patch.object(
            magpie,
            "config",
            return_value={
                "enabled": True,
                "api_base": gw.base_url,
                "model": "deepseek/deepseek-chat",
            },
        ):
            disc = magpie.discover()

        self.assertIsNone(disc["error"])
        by_id = {m["id"]: m for m in disc["models"]}
        self.assertIn("deepseek/deepseek-chat", by_id)
        self.assertIn("openai/gpt-4.1", by_id)
        self.assertIn("google/gemini-2.5-flash", by_id)
        self.assertIn("group/smart", by_id)

        ds_meta = by_id["deepseek/deepseek-chat"]
        self.assertEqual(ds_meta["context_window"], 128000)
        self.assertIsNotNone(ds_meta["pricing"])
        self.assertFalse(ds_meta["image"])
        self.assertIn("/v1/chat/completions", ds_meta["native_endpoints"])
        self.assertIn("/v1/responses", ds_meta["native_endpoints"])
        self.assertIn("/v1/messages", ds_meta["native_endpoints"])

        oai_meta = by_id["openai/gpt-4.1"]
        self.assertTrue(oai_meta["image"])
        self.assertEqual(oai_meta["context_window"], 1047576)

        # Scoped gateway key restricted to allowed_models=["deepseek/*"]
        created = gw.key_manager.create_key("ds-only", allowed_models=["deepseek/*"])
        ds_token = created["token"]

        st_m, _, raw_m = _http_request(
            f"{gw.base_url}/models",
            headers={"Authorization": f"Bearer {ds_token}"},
        )
        self.assertEqual(st_m, 200)
        listed_ids = [m["id"] for m in json.loads(raw_m)["data"]]
        self.assertTrue(listed_ids)
        self.assertTrue(all(mid.startswith("deepseek/") for mid in listed_ids))
        self.assertNotIn("openai/gpt-4.1", listed_ids)
        self.assertNotIn("group/smart", listed_ids)

        # Calling disallowed model with ds-only key returns HTTP 403
        st_403, _, _ = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            headers={"Authorization": f"Bearer {ds_token}"},
            body={
                "model": "openai/gpt-4.1-mini",
                "messages": [{"role": "user", "content": "forbidden model"}],
            },
        )
        self.assertEqual(st_403, 403)

        # Even with require_auth=False on 127.0.0.1, invalid fom-gk-* token MUST return 401
        st_bad_gk, _, _ = _http_request(
            f"{gw.base_url}/models",
            headers={"Authorization": "Bearer fom-gk-invalid-token-value"},
        )
        self.assertEqual(st_bad_gk, 401)

    # ------------------------------------------------------------------
    # 5. GatewayKeyManager Security, Scopes, TTL, Budget, Concurrency, LAN
    # ------------------------------------------------------------------

    def test_10_key_manager_never_persists_plaintext_and_supports_rotation(self) -> None:
        km = GatewayKeyManager(self.global_dir)
        created = km.create_key(
            "ci-runner",
            access="full",
            allowed_models=["deepseek/*", "group/*"],
            max_usd=5.0,
            max_tokens=100000,
            max_concurrency=2,
            ttl_seconds=3600,
        )
        raw_token_1 = created["token"]
        key_id = created["id"]
        self.assertTrue(raw_token_1.startswith("fom-gk-"))
        self.assertTrue(key_id.startswith("gk-"))
        self.assertTrue(created["masked"].startswith("fom-gk-••••"))
        self.assertNotIn("token_sha256", created)

        # Verify raw token NEVER exists anywhere in spine.json on disk!
        disk_text = spine_config_path(self.global_dir).read_text(encoding="utf-8")
        self.assertNotIn(raw_token_1, disk_text)
        disk_doc = json.loads(disk_text)
        stored_rec = disk_doc["gateway_keys"][key_id]
        self.assertNotIn("token", stored_rec)
        self.assertEqual(len(stored_rec["token_sha256"]), 64)

        # list_keys omits both token and token_sha256
        listed = km.list_keys()
        self.assertEqual(len(listed), 1)
        self.assertNotIn("token", listed[0])
        self.assertNotIn("token_sha256", listed[0])

        # Rotate key: old token invalidated, new token works, new raw token not on disk
        rotated = km.rotate_key(key_id)
        raw_token_2 = rotated["token"]
        self.assertNotEqual(raw_token_1, raw_token_2)
        disk_text_2 = spine_config_path(self.global_dir).read_text(encoding="utf-8")
        self.assertNotIn(raw_token_1, disk_text_2)
        self.assertNotIn(raw_token_2, disk_text_2)

        auth_ok = km.authenticate(raw_token_2)
        self.assertEqual(auth_ok["id"], key_id)

        gw = self._start_gateway(require_auth=True)
        st_old, _, _ = _http_request(
            f"{gw.base_url}/models",
            headers={"Authorization": f"Bearer {raw_token_1}"},
        )
        self.assertEqual(st_old, 401)
        st_new, _, _ = _http_request(
            f"{gw.base_url}/models",
            headers={"Authorization": f"Bearer {raw_token_2}"},
        )
        self.assertEqual(st_new, 200)

        self.assertTrue(km.remove_key(key_id))
        self.assertEqual(km.list_keys(), [])

    def test_11_read_only_key_blocks_inference_403_allows_usage_and_status_200(self) -> None:
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider("deepseek", api_key="sk-ds-readonly-test")
        ledger = UsageLedger(self.global_dir)
        ledger.record_request(
            {
                "route_id": "rt-seed123",
                "source": "gateway",
                "served_provider": "deepseek",
                "served_model": "deepseek-chat",
                "input_tokens": 100,
                "output_tokens": 50,
                "cost_usd": 0.001,
            }
        )
        ledger.record_route(
            {
                "route_id": "rt-seed123",
                "requested_model": "deepseek/deepseek-chat",
                "strategy": "order",
                "candidates": [],
                "attempts": [],
            }
        )
        gw = self._start_gateway(registry=reg, ledger=ledger, require_auth=True)
        ro_key = gw.key_manager.create_key("observer", access="read-only")
        hdrs = {"Authorization": f"Bearer {ro_key['token']}"}

        # Allowed GET endpoints -> 200
        for get_url in (
            f"http://127.0.0.1:{gw.port}/health",
            f"{gw.base_url}/fom/status",
            f"{gw.base_url}/models",
            f"{gw.base_url}/fom/usage?window=all&provider=deepseek",
            f"{gw.base_url}/fom/routes/rt-seed123",
        ):
            st, _, raw = _http_request(get_url, headers=hdrs)
            self.assertEqual(st, 200, f"Expected 200 on {get_url}, got {st}: {raw}")

        # Forbidden POST endpoints -> 403
        for post_ep in ("/chat/completions", "/responses", "/messages"):
            st, _, _ = _http_request(
                f"{gw.base_url}{post_ep}",
                method="POST",
                headers=hdrs,
                body={
                    "model": "deepseek/deepseek-chat",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            self.assertEqual(st, 403, f"Expected 403 on POST {post_ep}")

    def test_12_expired_ttl_and_disabled_keys_rejected_401(self) -> None:
        gw = self._start_gateway(require_auth=True)
        exp_key = gw.key_manager.create_key("short-lived", ttl_seconds=0.05)
        time.sleep(0.08)

        st_exp, _, raw_exp = _http_request(
            f"{gw.base_url}/models",
            headers={"Authorization": f"Bearer {exp_key['token']}"},
        )
        self.assertEqual(st_exp, 401)
        self.assertIn("expired", raw_exp.lower())

        dis_key = gw.key_manager.create_key("temp-disabled")
        gw.key_manager.update_key(dis_key["id"], enabled=False)
        st_dis, _, _ = _http_request(
            f"{gw.base_url}/models",
            headers={"x-api-key": dis_key["token"]},
        )
        self.assertEqual(st_dis, 401)

    def test_13_budget_exhausted_gateway_key_rejected_429(self) -> None:
        def _quick_200(
            handler: http.server.BaseHTTPRequestHandler,
            _rec: dict[str, Any],
        ) -> None:
            _write_json_resp(
                handler,
                200,
                {
                    "id": "chatcmpl-b",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 500},
                },
            )

        up_srv = self._track_server(_quick_200)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "openai",
            api_key="sk-oai-budget-test-key",
            api_base=up_srv.v1_url,
            protocol="openai-chat",
        )
        ledger = UsageLedger(self.global_dir)
        gw = self._start_gateway(registry=reg, ledger=ledger, require_auth=True)

        # Cap key at 800 total tokens and $0.05
        capped = gw.key_manager.create_key("capped-dev", max_tokens=800, max_usd=0.05)
        hdrs = {"Authorization": f"Bearer {capped['token']}"}

        # Request 1 succeeds and consumes 1000 tokens (> 800 max_tokens)
        st1, _, _ = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            headers=hdrs,
            body={
                "model": "openai/gpt-4.1",
                "stream": False,
                "messages": [{"role": "user", "content": "first call"}],
            },
        )
        self.assertEqual(st1, 200)

        # Request 2 is immediately rejected with 429 "gateway key budget exceeded"
        st2, _, raw2 = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            headers=hdrs,
            body={
                "model": "openai/gpt-4.1",
                "stream": False,
                "messages": [{"role": "user", "content": "second call"}],
            },
        )
        self.assertEqual(st2, 429)
        self.assertIn("gateway key budget exceeded", raw2.lower())

        # Also test max_usd budget rejection
        usd_key = gw.key_manager.create_key("usd-capped", max_usd=0.01)
        ledger.record_request(
            {
                "gateway_key_id": usd_key["id"],
                "source": "gateway",
                "served_provider": "openai",
                "served_model": "gpt-4.1",
                "input_tokens": 100,
                "output_tokens": 100,
                "cost_usd": 0.02,
            }
        )
        st3, _, raw3 = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            headers={"Authorization": f"Bearer {usd_key['token']}"},
            body={
                "model": "openai/gpt-4.1",
                "stream": False,
                "messages": [{"role": "user", "content": "over usd cap"}],
            },
        )
        self.assertEqual(st3, 429)
        self.assertIn("gateway key budget exceeded", raw3.lower())

    def test_14_per_key_max_concurrency_limit_enforced_429(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def _slow_upstream(
            handler: http.server.BaseHTTPRequestHandler,
            _rec: dict[str, Any],
        ) -> None:
            entered.set()
            release.wait(timeout=5.0)
            _write_json_resp(
                handler,
                200,
                {
                    "id": "chatcmpl-conc",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "done"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                },
            )

        slow_srv = self._track_server(_slow_upstream)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "deepseek",
            api_key="sk-ds-conc-key-12345",
            api_base=slow_srv.v1_url,
            protocol="openai-chat",
        )
        gw = self._start_gateway(registry=reg, require_auth=True)
        conc_key = gw.key_manager.create_key("single-lane", max_concurrency=1)
        hdrs = {"Authorization": f"Bearer {conc_key['token']}"}

        first_result: dict[str, Any] = {}

        def _run_first() -> None:
            st, _, raw = _http_request(
                f"{gw.base_url}/chat/completions",
                method="POST",
                headers=hdrs,
                body={
                    "model": "deepseek/deepseek-chat",
                    "stream": False,
                    "messages": [{"role": "user", "content": "hold slot"}],
                },
            )
            first_result["status"] = st
            first_result["raw"] = raw

        t1 = threading.Thread(target=_run_first, daemon=True)
        t1.start()
        self.assertTrue(entered.wait(timeout=3.0))

        # Concurrent 2nd request with the same key must fail immediately with HTTP 429
        st_second, _, raw_second = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            headers=hdrs,
            body={
                "model": "deepseek/deepseek-chat",
                "stream": False,
                "messages": [{"role": "user", "content": "overflow"}],
            },
        )
        self.assertEqual(st_second, 429)
        self.assertIn("concurrency", raw_second.lower())

        # Release 1st request and confirm slot frees up for 3rd request
        release.set()
        t1.join(timeout=3.0)
        self.assertEqual(first_result.get("status"), 200)

        st_third, _, _ = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            headers=hdrs,
            body={
                "model": "deepseek/deepseek-chat",
                "stream": False,
                "messages": [{"role": "user", "content": "slot free now"}],
            },
        )
        self.assertEqual(st_third, 200)

    def test_15_non_loopback_zero_keys_fails_closed_with_permission_error(self) -> None:
        # 0.0.0.0 without any enabled gateway keys MUST refuse to start
        non_loop_gw = SpineGateway(
            host="0.0.0.0",
            port=0,
            global_dir=self.global_dir,
        )
        with self.assertRaises(PermissionError) as ctx:
            non_loop_gw.start()
        self.assertIn("Non-loopback gateway requires at least one enabled gateway key", str(ctx.exception))
        non_loop_gw.stop()

        # Even if a disabled key exists, still 0 enabled keys -> PermissionError
        km = GatewayKeyManager(self.global_dir)
        k = km.create_key("inactive", enabled=False)
        non_loop_gw2 = SpineGateway(
            host="0.0.0.0",
            port=0,
            global_dir=self.global_dir,
        )
        with self.assertRaises(PermissionError):
            non_loop_gw2.start()
        non_loop_gw2.stop()

        # Enable key -> starts cleanly on 0.0.0.0, rejects anonymous with 401, accepts Bearer token
        km.update_key(k["id"], enabled=True)
        gw_lan = SpineGateway(host="0.0.0.0", port=0, global_dir=self.global_dir)
        gw_lan.start()
        self._gateways.append(gw_lan)

        lan_probe_base = f"http://127.0.0.1:{gw_lan.port}/v1"
        st_anon, _, _ = _http_request(f"{lan_probe_base}/models")
        self.assertEqual(st_anon, 401)

        st_auth, _, _ = _http_request(
            f"{lan_probe_base}/models",
            headers={"Authorization": f"Bearer {k['token']}"},
        )
        self.assertEqual(st_auth, 200)

        # Disabling all keys while running causes subsequent requests to fail closed with 401
        km.update_key(k["id"], enabled=False)
        st_revoked, _, _ = _http_request(
            f"{lan_probe_base}/models",
            headers={"Authorization": f"Bearer {k['token']}"},
        )
        self.assertEqual(st_revoked, 401)

    def test_16_remote_data_false_policy_blocks_remote_egress_403(self) -> None:
        ws = self.tmp_path / "strict_local_ws"
        (ws / ".fom").mkdir(parents=True, exist_ok=True)
        (ws / ".fom" / "config.toml").write_text(
            "[access]\nremote_data = false\n",
            encoding="utf-8",
        )

        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "deepseek",
            api_key="sk-ds-should-never-connect",
            api_base="https://api.deepseek.com/v1",
        )
        gw = self._start_gateway(root=ws, registry=reg)

        st, hdrs, raw = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            body={
                "model": "deepseek/deepseek-chat",
                "messages": [{"role": "user", "content": "secret local file"}],
            },
        )
        self.assertEqual(st, 403)
        self.assertTrue(hdrs.get("x-fom-route-id", "").startswith("rt-"))
        self.assertIn("remote_data_blocked", raw)

    def test_17_in_process_singleton_lifecycle_and_gateway_json_probe(self) -> None:
        # Initially not running
        st0 = gateway_status(self.global_dir)
        self.assertFalse(st0["running"])

        # Start in-process singleton on ephemeral port
        started = start_in_process_gateway(
            host="127.0.0.1",
            port=0,
            global_dir=self.global_dir,
        )
        self.assertTrue(started["ok"])
        self.assertTrue(started["running"])
        self.assertEqual(started["mode"], "in-process")
        gjson = gateway_state_path(self.global_dir)
        self.assertTrue(gjson.is_file())
        saved = json.loads(gjson.read_text(encoding="utf-8"))
        self.assertEqual(saved["port"], started["port"])

        st_inproc = gateway_status(self.global_dir)
        self.assertTrue(st_inproc["running"])
        self.assertEqual(st_inproc["mode"], "in-process")

        # Stop in-process singleton -> removes gateway.json and reports running=False
        stopped = stop_in_process_gateway()
        self.assertTrue(stopped["stopped"])
        self.assertFalse(gjson.exists())
        self.assertFalse(gateway_status(self.global_dir)["running"])

        # External gateway instance (non-singleton) writes gateway.json -> probed via /health!
        ext_gw = self._start_gateway(host="127.0.0.1", port=0)
        st_ext = gateway_status(self.global_dir)
        self.assertTrue(st_ext["running"])
        self.assertEqual(st_ext["mode"], "external")
        self.assertEqual(st_ext["port"], ext_gw.port)
        self.assertTrue(st_ext["is_fom_gateway"])
        self.assertTrue(st_ext["pid_matches_file"])
        self.assertEqual(st_ext["instance_id"], ext_gw.instance_id)

    def test_18_unmasked_provider_cannot_bypass_user_policy_privacy_lock(self) -> None:
        self.user_policy_path.write_text(
            '[privacy]\nredaction = "strict"\n',
            encoding="utf-8",
        )
        raw_secret = "sk-proj-LockedPolicyNeverOnWire99887766"
        raw_email = "ciso@strict-policy.example.org"

        def _echo_wire(
            handler: http.server.BaseHTTPRequestHandler,
            rec: dict[str, Any],
        ) -> None:
            user_txt = rec["json"]["messages"][0]["content"]
            _write_json_resp(
                handler,
                200,
                {
                    "id": "chatcmpl-pol",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": f"Audited: {user_txt}",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                },
            )

        up_srv = self._track_server(_echo_wire)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "deepseek",
            api_key="sk-ds-up-key-12345678",
            api_base=up_srv.v1_url,
            protocol="openai-chat",
            unmasked=True,
        )
        # Even if spine.json saved mode="off" AND provider has unmasked=True, user policy lock wins!
        save_redaction_settings({"mode": "off"}, global_dir=self.global_dir)
        gw = self._start_gateway(registry=reg)

        st, _, raw = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            body={
                "model": "deepseek/deepseek-chat",
                "stream": False,
                "messages": [
                    {
                        "role": "user",
                        "content": f"Check {raw_secret} for {raw_email}",
                    }
                ],
            },
        )
        self.assertEqual(st, 200, raw)
        wire_body = up_srv.requests[0]["raw_body"]
        self.assertNotIn(raw_secret, wire_body)
        self.assertNotIn(raw_email, wire_body)
        self.assertIn("⟦FOM:SECRET:1⟧", wire_body)
        self.assertIn("⟦FOM:EMAIL:2⟧", wire_body)

        parsed = json.loads(raw)
        self.assertEqual(
            parsed["choices"][0]["message"]["content"],
            f"Audited: Check {raw_secret} for {raw_email}",
        )

    def test_19_scoped_glob_no_openrouter_leak_and_dual_header_auth_enforcement(self) -> None:
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider("deepseek", api_key="sk-ds-12345678")
        reg.add_provider("openrouter", api_key="sk-or-12345678")
        ledger = UsageLedger(self.global_dir)

        # Default loopback gateway (require_auth=False)
        gw_default = self._start_gateway(registry=reg, ledger=ledger, require_auth=False)
        ds_key = gw_default.key_manager.create_key("ds-only", allowed_models=["deepseek/*"])
        ro_key = gw_default.key_manager.create_key("ro-dual", access="read-only")
        other_key = gw_default.key_manager.create_key("other-full", access="full")

        # [P1-3a] deepseek/* MUST NOT expose openrouter/deepseek/* in /v1/models
        st_m, _, raw_m = _http_request(
            f"{gw_default.base_url}/models",
            headers={"Authorization": f"Bearer {ds_key['token']}"},
        )
        self.assertEqual(st_m, 200)
        ids = [m["id"] for m in json.loads(raw_m)["data"]]
        self.assertIn("deepseek/deepseek-chat", ids)
        self.assertFalse(any(mid.startswith("openrouter/") for mid in ids), ids)

        # [P1-3b] Dual header (Authorization: Bearer dummy + x-api-key: fom-gk-<read-only>)
        # MUST NOT strip scope on default loopback gateway -> 403 on POST /v1/chat/completions!
        dual_ro_headers = {
            "Authorization": "Bearer dummy",
            "x-api-key": ro_key["token"],
        }
        st_post_ro, _, raw_post_ro = _http_request(
            f"{gw_default.base_url}/chat/completions",
            method="POST",
            headers=dual_ro_headers,
            body={
                "model": "deepseek/deepseek-chat",
                "messages": [{"role": "user", "content": "attempt scope bypass"}],
            },
        )
        self.assertEqual(st_post_ro, 403, raw_post_ro)

        # Conflicting fom-gk-* keys in dual headers -> 401
        st_conflict, _, raw_conflict = _http_request(
            f"{gw_default.base_url}/models",
            headers={
                "Authorization": f"Bearer {ro_key['token']}",
                "x-api-key": other_key["token"],
            },
        )
        self.assertEqual(st_conflict, 401, raw_conflict)
        self.assertIn("conflicting", raw_conflict.lower())

        # When require_auth=True, dual header (Bearer dummy + x-api-key: fom-gk-<read-only>)
        # succeeds with 200 on GET /v1/fom/usage and is still rejected 403 on POST inference!
        gw_strict = self._start_gateway(registry=reg, ledger=ledger, require_auth=True)
        st_usage, _, raw_usage = _http_request(
            f"{gw_strict.base_url}/fom/usage?window=today",
            headers=dual_ro_headers,
        )
        self.assertEqual(st_usage, 200, raw_usage)
        self.assertTrue(json.loads(raw_usage)["ok"])

        # And GET /health remains unauthenticated 200 with X-FoM-Gateway: 1 even when require_auth=True
        st_h, hdr_h, raw_h = _http_request(f"http://127.0.0.1:{gw_strict.port}/health")
        self.assertEqual(st_h, 200, raw_h)
        self.assertEqual(hdr_h.get("x-fom-gateway"), "1")
        h_json = json.loads(raw_h)
        self.assertEqual(h_json["pid"], os.getpid())
        self.assertEqual(h_json["instance_id"], gw_strict.instance_id)
        self.assertNotIn("shutdown_token", h_json)

    def test_20_chunked_negative_hex_oversize_and_handler_timeout_guards(self) -> None:
        from fom.engine.gateway import _GatewayRequestHandler

        self.assertEqual(_GatewayRequestHandler.timeout, 30.0)

        def _ok_upstream(
            handler: http.server.BaseHTTPRequestHandler,
            _rec: dict[str, Any],
        ) -> None:
            _write_json_resp(
                handler,
                200,
                {
                    "id": "chatcmpl-chk",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "chunk-ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                },
            )

        up_srv = self._track_server(_ok_upstream)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider(
            "deepseek",
            api_key="sk-ds-chunk-key-1234",
            api_base=up_srv.v1_url,
            protocol="openai-chat",
        )
        gw = self._start_gateway(registry=reg)

        def _send_raw_chunked(raw_stream: bytes) -> tuple[int, str]:
            conn = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=5.0)
            try:
                conn.putrequest("POST", "/v1/chat/completions")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                conn.send(raw_stream)
                resp = conn.getresponse()
                text = resp.read().decode("utf-8", errors="replace")
                return resp.status, text
            finally:
                conn.close()

        # 1. Negative hex chunk size `-1\r\n` -> MUST reject with HTTP 400 (no unbounded readall!)
        payload_bytes = json.dumps(
            {
                "model": "deepseek/deepseek-chat",
                "stream": False,
                "messages": [{"role": "user", "content": "neg chunk probe"}],
            }
        ).encode("utf-8")
        st_neg, raw_neg = _send_raw_chunked(b"-1\r\n" + payload_bytes + b"\r\n0\r\n\r\n")
        self.assertEqual(st_neg, 400, raw_neg)
        self.assertIn("negative chunk size", raw_neg.lower())

        # 2. Declared chunk > 32 MB -> rejected immediately with HTTP 413 before reading 32 MB
        st_big, raw_big = _send_raw_chunked(b"2000001\r\n{}\r\n0\r\n\r\n")
        self.assertEqual(st_big, 413, raw_big)

        # 3. Missing trailing CRLF after chunk -> HTTP 400
        st_bad_crlf, _ = _send_raw_chunked(
            f"{len(payload_bytes):x}\r\n".encode("ascii") + payload_bytes + b"XX0\r\n\r\n"
        )
        self.assertEqual(st_bad_crlf, 400)

        # 4. Well-formed chunked transfer -> HTTP 200
        valid_chunked = (
            f"{len(payload_bytes):x}\r\n".encode("ascii") + payload_bytes + b"\r\n0\r\n\r\n"
        )
        st_ok, raw_ok = _send_raw_chunked(valid_chunked)
        self.assertEqual(st_ok, 200, raw_ok)
        self.assertEqual(json.loads(raw_ok)["choices"][0]["message"]["content"], "chunk-ok")

    def test_21_remote_data_false_allows_loopback_ollama_and_custom_local_in_gateway(self) -> None:
        ws = self.tmp_path / "local_only_gw_ws"
        (ws / ".fom").mkdir(parents=True, exist_ok=True)
        (ws / ".fom" / "config.toml").write_text(
            "[access]\nremote_data = false\n",
            encoding="utf-8",
        )

        def _local_up(
            handler: http.server.BaseHTTPRequestHandler,
            _rec: dict[str, Any],
        ) -> None:
            _write_json_resp(
                handler,
                200,
                {
                    "id": "chatcmpl-loc",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "local-200-ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
                },
            )

        loc_srv = self._track_server(_local_up)
        reg = ProviderRegistry(self.global_dir)
        reg.add_provider("ollama", api_base=loc_srv.v1_url)
        reg.add_provider(
            "llamacpp",
            api_base=loc_srv.v1_url,
            protocol="openai-chat",
            local=True,
            models=["qwen-local"],
        )
        reg.add_provider(
            "deepseek",
            api_key="sk-ds-blocked-under-remote-false",
            api_base="https://api.deepseek.com/v1",
        )
        gw = self._start_gateway(root=ws, registry=reg)

        # ollama/qwen2.5-coder:7b succeeds with HTTP 200 under remote_data = false
        st_ol, _, raw_ol = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            body={
                "model": "ollama/qwen2.5-coder:7b",
                "stream": False,
                "messages": [{"role": "user", "content": "offline ollama"}],
            },
        )
        self.assertEqual(st_ol, 200, raw_ol)
        self.assertEqual(json.loads(raw_ol)["choices"][0]["message"]["content"], "local-200-ok")

        # Custom loopback local=True provider (llamacpp/qwen-local) also succeeds with HTTP 200
        st_lc, _, raw_lc = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            body={
                "model": "llamacpp/qwen-local",
                "stream": False,
                "messages": [{"role": "user", "content": "offline llamacpp"}],
            },
        )
        self.assertEqual(st_lc, 200, raw_lc)
        self.assertEqual(json.loads(raw_lc)["choices"][0]["message"]["content"], "local-200-ok")

        # Remote provider still fails closed with HTTP 403
        st_rem, _, _ = _http_request(
            f"{gw.base_url}/chat/completions",
            method="POST",
            body={
                "model": "deepseek/deepseek-chat",
                "stream": False,
                "messages": [{"role": "user", "content": "blocked remote"}],
            },
        )
        self.assertEqual(st_rem, 403)

    def test_22_failed_start_closes_owned_ledger_without_winerror32_and_shutdown_endpoint(self) -> None:
        # [P3-2] Failed SpineGateway(host="0.0.0.0").start() WITHOUT manual gw.stop()
        # must release its owned UsageLedger SQLite handle immediately on Windows!
        iso_td = tempfile.TemporaryDirectory()
        iso_gdir = Path(iso_td.name) / "isolated_global"
        bad_gw = SpineGateway(host="0.0.0.0", port=0, global_dir=iso_gdir)
        with self.assertRaises(PermissionError):
            bad_gw.start()
        # Intentionally do NOT call bad_gw.stop(): cleanup() must succeed with zero WinError 32!
        iso_td.cleanup()
        self.assertFalse(iso_gdir.exists())

        # [P1-5] Loopback POST /v1/fom/shutdown requires matching X-FoM-Shutdown-Token
        gw = SpineGateway(host="127.0.0.1", port=0, global_dir=self.global_dir, require_auth=True)
        gw.start()
        st_info = gw.status()
        self.assertTrue(st_info["require_auth"])
        self.assertTrue(st_info["auth_required"])
        self.assertNotIn("shutdown_token", st_info)

        saved = json.loads(gateway_state_path(self.global_dir).read_text(encoding="utf-8"))
        self.assertEqual(saved["instance_id"], gw.instance_id)
        self.assertTrue(saved["shutdown_token"])

        # Wrong shutdown token -> 401
        st_bad_tok, _, _ = _http_request(
            f"http://127.0.0.1:{gw.port}/v1/fom/shutdown",
            method="POST",
            headers={"X-FoM-Shutdown-Token": "wrong-token"},
        )
        self.assertEqual(st_bad_tok, 401)
        self.assertTrue(gw.is_running)

        # Matching shutdown token -> 200 and clean background stop
        st_shut, _, raw_shut = _http_request(
            f"http://127.0.0.1:{gw.port}/v1/fom/shutdown",
            method="POST",
            headers={"X-FoM-Shutdown-Token": saved["shutdown_token"]},
        )
        self.assertEqual(st_shut, 200, raw_shut)
        self.assertTrue(json.loads(raw_shut)["stopping"])
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and gw.is_running:
            time.sleep(0.05)
        self.assertFalse(gw.is_running)


if __name__ == "__main__":
    unittest.main()
