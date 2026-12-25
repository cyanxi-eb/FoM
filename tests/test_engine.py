"""Comprehensive offline tests for FoM v0.5 Track A (Native Core Agent Engine)."""

from __future__ import annotations

import http.server
import json
import os
import queue
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fom import magpie, state
from fom.engine import (
    STATIC_SYSTEM_PROMPT,
    STATIC_TOOLS,
    AgentLoop,
    ContextManager,
    HookManager,
    ProviderClient,
    SessionStore,
    StaticToolRouter,
    execute,
    resolve_approval,
    submit_steering,
)
from fom.engine.context import SPILL_THRESHOLD_BYTES
from fom.protocol import LayeredMemory
from fom.protocol.trust import TrustLevel
from fom.runtime.budget import BudgetTracker, DoomLoopDetector
from fom.runtime.checkpoint import CheckpointManager
from fom.runtime.guard import PathGuard


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _sse_block(data: dict | str, event: str | None = None) -> bytes:
    lines = []
    if event:
        lines.append(f"event: {event}")
    if isinstance(data, str):
        lines.append(f"data: {data}")
    else:
        lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


class _MockGateway:
    """Localhost HTTP server simulating SSE endpoints and /v1/models."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_GET(self):
                resp = parent.handler_fn("GET", self.path, dict(self.headers), None, self)
                if resp is not None:
                    self._send_simple(*resp)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                with parent.lock:
                    parent.requests.append(
                        {"path": self.path, "headers": dict(self.headers), "body": body}
                    )
                resp = parent.handler_fn("POST", self.path, dict(self.headers), body, self)
                if resp is not None:
                    self._send_simple(*resp)

            def _send_simple(self, status, ctype, payload):
                if isinstance(payload, (dict, list)):
                    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                elif isinstance(payload, str):
                    data = payload.encode("utf-8")
                else:
                    data = payload
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.api_base = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


def _stream_sse(handler, chunks: list[bytes], delay: float = 0.0) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "close")
    handler.end_headers()
    for ch in chunks:
        handler.wfile.write(ch)
        handler.wfile.flush()
        if delay:
            time.sleep(delay)
    handler.close_connection = True


class TestEngineCore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fom-engine-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)
        (self.root / ".fom" / "config.toml").write_text(
            '[autonomy]\napproval = "manual"\n', encoding="utf-8"
        )
        self.user_cfg = self.root / "user_policy.toml"
        self.global_dir = self.root / "global_home"
        self.global_dir.mkdir(parents=True, exist_ok=True)
        env_patch = patch.dict(
            os.environ,
            {
                "FOM_USER_CONFIG": str(self.user_cfg),
                "FOM_GLOBAL_HOME": str(self.global_dir),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        state.init(self.root)

    def test_magpie_discover_rich_metadata(self):
        def handle(method, path, headers, body, h):
            self.assertEqual(method, "GET")
            self.assertEqual(path, "/v1/models")
            return (
                200,
                "application/json",
                {
                    "data": [
                        {
                            "id": "200/qwen3.8",
                            "display_name": "Qwen 3.8 Local",
                            "modalities": {"input": ["text", "image"]},
                            "native_endpoints": ["/v1/chat/completions"],
                            "context_window": 131072,
                            "max_output_tokens": 8192,
                            "pricing": {
                                "prompt": 0.0,
                                "completion": 0.0,
                                "input_cache_read": 0.0,
                                "input_cache_write": 0.0,
                            },
                            "reasoning": True,
                            "reasoning_levels": ["low", "medium", "high"],
                        },
                        {
                            "id": "gs-ds/deepseek-flash",
                            "display_name": "DeepSeek Flash",
                            "modalities": {"input": ["text"]},
                            "native_endpoints": ["/v1/responses"],
                            "context_length": 64000,
                            "max_tokens": 4096,
                            "pricing": {"prompt": 0.000001, "completion": 0.000002},
                        },
                    ]
                },
            )

        with _MockGateway(handle) as gw:
            with patch("fom.magpie.base", return_value=gw.api_base):
                res = magpie.discover()
        self.assertIsNone(res["error"])
        by_id = {m["id"]: m for m in res["models"]}
        qwen = by_id["200/qwen3.8"]
        self.assertTrue(qwen["local"])
        self.assertTrue(qwen["image"])
        self.assertEqual(qwen["provider"], "openai-chat")
        self.assertEqual(qwen["context_window"], 131072)
        self.assertEqual(qwen["max_output_tokens"], 8192)
        self.assertEqual(qwen["reasoning"], True)
        self.assertEqual(qwen["reasoning_levels"], ["low", "medium", "high"])
        self.assertEqual(qwen["native_endpoints"], ["/v1/chat/completions"])
        self.assertIn("input_cache_read", qwen["pricing"])

        ds = by_id["gs-ds/deepseek-flash"]
        self.assertFalse(ds["local"])
        self.assertEqual(ds["provider"], "openai-responses")
        self.assertEqual(ds["context_window"], 64000)
        self.assertEqual(ds["max_output_tokens"], 4096)

    def test_openai_chat_sse_tool_calls_pricing_and_images(self):
        pricing = {
            "prompt": 0.000002,
            "completion": 0.000008,
            "input_cache_read": 0.0000005,
        }

        def handle(method, path, headers, body, h):
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(body.get("stream_options"), {"include_usage": True})
            user_content = body["messages"][1]["content"]
            self.assertIsInstance(user_content, list)
            self.assertTrue(any(b.get("type") == "image_url" for b in user_content))
            chunks = [
                _sse_block({"choices": [{"delta": {"content": "Hel"}}]}),
                _sse_block({"choices": [{"delta": {"content": "lo!"}}]}),
                _sse_block(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_abc",
                                            "type": "function",
                                            "function": {"name": "fom_di", "arguments": '{"que'},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ),
                _sse_block(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "function": {"name": "scover", "arguments": 'ry":"sql"}'},
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ),
                _sse_block(
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 1000,
                            "completion_tokens": 100,
                            "prompt_tokens_details": {"cached_tokens": 600},
                        },
                    }
                ),
                _sse_block("[DONE]"),
            ]
            _stream_sse(h, chunks)
            return None

        deltas = []
        with _MockGateway(handle) as gw:
            client = ProviderClient()
            resp = client.chat_stream(
                messages=[
                    {"role": "system", "content": STATIC_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": "look",
                        "images": ["data:image/png;base64,iVBORw0KGgo="],
                    },
                ],
                tools=list(STATIC_TOOLS),
                model="200/qwen3.8",
                api_base=gw.api_base,
                provider="openai-chat",
                pricing=pricing,
                on_delta=deltas.append,
            )
        self.assertEqual(resp.text, "Hello!")
        self.assertEqual("".join(deltas), "Hello!")
        self.assertEqual(len(resp.tool_calls), 1)
        self.assertEqual(resp.tool_calls[0]["id"], "call_abc")
        self.assertEqual(resp.tool_calls[0]["name"], "fom_discover")
        self.assertEqual(json.loads(resp.tool_calls[0]["arguments_json"]), {"query": "sql"})
        self.assertEqual(resp.finish_reason, "tool_calls")
        # uncached = 400 * 2e-6 + cached = 600 * 0.5e-6 + output = 100 * 8e-6 = 0.0019
        self.assertAlmostEqual(resp.usage["cost_usd"], 0.0019, places=9)
        self.assertEqual(resp.usage["input_tokens"], 1000)
        self.assertEqual(resp.usage["cached_tokens"], 600)
        self.assertEqual(resp.usage["output_tokens"], 100)

    def test_openai_responses_sse_and_function_call(self):
        pricing = {
            "prompt": 0.000001,
            "completion": 0.000004,
            "input_cache_read": 0.00000025,
        }

        def handle(method, path, headers, body, h):
            self.assertEqual(path, "/v1/responses")
            self.assertIn("instructions", body)
            first_item = body["input"][0]
            self.assertTrue(any(b.get("type") == "input_image" for b in first_item["content"]))
            chunks = [
                _sse_block(
                    {"type": "response.output_text.delta", "delta": "Checking "},
                    event="response.output_text.delta",
                ),
                _sse_block(
                    {"type": "response.output_text.delta", "delta": "now."},
                    event="response.output_text.delta",
                ),
                _sse_block(
                    {
                        "type": "response.output_item.added",
                        "item": {"type": "function_call", "id": "fc_1", "call_id": "call_r1", "name": "shell"},
                    },
                    event="response.output_item.added",
                ),
                _sse_block(
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": "fc_1",
                        "delta": '{"command":',
                    },
                    event="response.function_call_arguments.delta",
                ),
                _sse_block(
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": "fc_1",
                        "delta": '"echo ok"}',
                    },
                    event="response.function_call_arguments.delta",
                ),
                _sse_block(
                    {
                        "type": "response.completed",
                        "response": {
                            "status": "completed",
                            "usage": {
                                "input_tokens": 500,
                                "output_tokens": 50,
                                "input_tokens_details": {"cached_tokens": 200},
                            },
                        },
                    },
                    event="response.completed",
                ),
            ]
            _stream_sse(h, chunks)
            return None

        with _MockGateway(handle) as gw:
            resp = ProviderClient().chat_stream(
                messages=[
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "hi", "images": ["data:image/png;base64,AAAA"]},
                ],
                tools=list(STATIC_TOOLS),
                model="200/qwen3.8",
                api_base=gw.api_base,
                provider="openai-responses",
                pricing=pricing,
            )
        self.assertEqual(resp.text, "Checking now.")
        self.assertEqual(resp.tool_calls[0]["id"], "call_r1")
        self.assertEqual(resp.tool_calls[0]["name"], "shell")
        self.assertEqual(json.loads(resp.tool_calls[0]["arguments_json"]), {"command": "echo ok"})
        # 300*1e-6 + 200*0.25e-6 + 50*4e-6 = 0.00055
        self.assertAlmostEqual(resp.usage["cost_usd"], 0.00055, places=9)

    def test_anthropic_sse_tool_use_and_cache_control(self):
        pricing = {
            "prompt": 0.000003,
            "completion": 0.000015,
            "input_cache_read": 0.0000003,
            "input_cache_write": 0.00000375,
        }

        def handle(method, path, headers, body, h):
            self.assertEqual(path, "/v1/messages")
            self.assertEqual(body["system"][-1].get("cache_control"), {"type": "ephemeral"})
            self.assertEqual(body["tools"][-1].get("cache_control"), {"type": "ephemeral"})
            u_blocks = body["messages"][0]["content"]
            self.assertTrue(any(b.get("type") == "image" for b in u_blocks))
            chunks = [
                _sse_block(
                    {
                        "type": "message_start",
                        "message": {
                            "usage": {
                                "input_tokens": 100,
                                "cache_read_input_tokens": 400,
                                "cache_creation_input_tokens": 200,
                                "output_tokens": 1,
                            }
                        },
                    },
                    event="message_start",
                ),
                _sse_block(
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    event="content_block_start",
                ),
                _sse_block(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "Anthropic ok"},
                    },
                    event="content_block_delta",
                ),
                _sse_block(
                    {
                        "type": "content_block_start",
                        "index": 1,
                        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "fom_context", "input": {}},
                    },
                    event="content_block_start",
                ),
                _sse_block(
                    {
                        "type": "content_block_delta",
                        "index": 1,
                        "delta": {"type": "input_json_delta", "partial_json": '{"action":"meter"}'},
                    },
                    event="content_block_delta",
                ),
                _sse_block(
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "tool_use"},
                        "usage": {"output_tokens": 40},
                    },
                    event="message_delta",
                ),
            ]
            _stream_sse(h, chunks)
            return None

        with _MockGateway(handle) as gw:
            resp = ProviderClient().chat_stream(
                messages=[
                    {"role": "system", "content": "static"},
                    {"role": "user", "content": "inspect", "images": ["data:image/jpeg;base64,/9j/"]},
                ],
                tools=list(STATIC_TOOLS),
                model="200/qwen3.8",
                api_base=gw.api_base,
                api_key="test-key",
                provider="anthropic",
                pricing=pricing,
            )
        self.assertEqual(resp.text, "Anthropic ok")
        self.assertEqual(resp.finish_reason, "tool_use")
        self.assertEqual(resp.tool_calls[0]["id"], "toolu_1")
        self.assertEqual(resp.tool_calls[0]["name"], "fom_context")
        self.assertEqual(json.loads(resp.tool_calls[0]["arguments_json"]), {"action": "meter"})
        # input normalized = 100+400+200 = 700
        self.assertEqual(resp.usage["input_tokens"], 700)
        self.assertEqual(resp.usage["cached_tokens"], 400)
        self.assertEqual(resp.usage["cache_write_tokens"], 200)
        self.assertEqual(resp.usage["output_tokens"], 40)
        expected = 100 * 3e-6 + 400 * 0.3e-6 + 200 * 3.75e-6 + 40 * 15e-6
        self.assertAlmostEqual(resp.usage["cost_usd"], expected, places=9)

    def test_remote_data_false_blocks_cloud_allows_local(self):
        def handle(method, path, headers, body, h):
            chunks = [
                _sse_block({"choices": [{"delta": {"content": "local-ok"}, "finish_reason": "stop"}]}),
                _sse_block({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}),
                _sse_block("[DONE]"),
            ]
            _stream_sse(h, chunks)
            return None

        with _MockGateway(handle) as gw:
            client = ProviderClient()
            with self.assertRaises(PermissionError):
                client.chat_stream(
                    messages=[{"role": "user", "content": "secret"}],
                    model="gs-ds/deepseek-flash",
                    api_base=gw.api_base,
                    provider="openai-chat",
                    remote_data=False,
                )
            # Zero network requests hit the gateway for blocked cloud model.
            self.assertEqual(len(gw.requests), 0)

            ok_resp = client.chat_stream(
                messages=[{"role": "user", "content": "secret"}],
                model="200/qwen3.8",
                api_base=gw.api_base,
                provider="openai-chat",
                remote_data=False,
            )
            self.assertEqual(ok_resp.text, "local-ok")
            self.assertEqual(len(gw.requests), 1)

    def test_vcr_record_and_zero_network_replay(self):
        def handle(method, path, headers, body, h):
            chunks = [
                _sse_block({"choices": [{"delta": {"content": "VCR "}}]}),
                _sse_block({"choices": [{"delta": {"content": "replay"}, "finish_reason": "stop"}]}),
                _sse_block({"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 30}}),
                _sse_block("[DONE]"),
            ]
            _stream_sse(h, chunks)
            return None

        vcr_file = self.root / "vcr.jsonl"
        pricing = {"prompt": 0.000001, "completion": 0.000002}
        with _MockGateway(handle) as gw:
            live = ProviderClient().chat_stream(
                messages=[{"role": "user", "content": "record me"}],
                model="200/qwen3.8",
                api_base=gw.api_base,
                provider="openai-chat",
                pricing=pricing,
                record_path=vcr_file,
            )
        self.assertTrue(vcr_file.is_file())
        # Replay with unreachable URL to prove zero network access.
        replayed = ProviderClient().chat_stream(
            messages=[{"role": "user", "content": "record me"}],
            model="200/qwen3.8",
            api_base="http://127.0.0.1:1/v1",
            provider="openai-chat",
            pricing=pricing,
            replay_path=vcr_file,
        )
        self.assertEqual(live.to_dict(), replayed.to_dict())

    def test_output_spilling_and_compaction_preserve_history_and_trust(self):
        store = SessionStore(self.root)
        ctx = ContextManager(self.root, store)
        sess = store.create_session(title="spill-test", system_prompt=STATIC_SYSTEM_PROMPT)
        sid = sess["id"]

        big = "LINE-" + ("A" * (SPILL_THRESHOLD_BYTES + 2000)) + "-TAIL"
        preview, spill_path = ctx.spill_if_large("shell", big)
        self.assertIsNotNone(spill_path)
        self.assertLess(len(preview.encode("utf-8")), len(big.encode("utf-8")))
        self.assertIn(spill_path, preview)

        router = StaticToolRouter(self.root, store, ctx, session_id=sid)
        read_res = router.execute(
            "fom_context",
            {"action": "read_spill", "spill_path": spill_path, "offset": 0, "limit": 50},
        )
        self.assertTrue(read_res["ok"])
        parsed = json.loads(read_res["output"])
        self.assertTrue(parsed["content"].startswith("LINE-AAAA"))

        # Check meter_note only appends to tail without touching prefix.
        store.append_message(sid, "user", "first user message", origin="user", trust_level=int(TrustLevel.USER_EXPLICIT))
        base_msgs = ctx.build_request_messages(sid)
        with_meter = ctx.build_request_messages(sid, meter_note="80% full")
        self.assertEqual(base_msgs, with_meter[:-1])
        self.assertIn("[context_meter] 80% full", with_meter[-1]["content"])

        # Add more messages including untrusted tool output, then compact.
        store.append_message(sid, "assistant", "calling tool", origin="model", trust_level=int(TrustLevel.MODEL_INFERRED))
        store.append_message(sid, "tool", "external untrusted data", tool_name="shell", origin="tool", trust_level=int(TrustLevel.EXTERNAL_DATA))
        store.append_message(sid, "assistant", "recent 1", origin="model", trust_level=int(TrustLevel.MODEL_INFERRED))
        store.append_message(sid, "user", "recent 2", origin="user", trust_level=int(TrustLevel.USER_EXPLICIT))
        before_count = len(store.get_all_messages(sid))
        comp = ctx.compact(sid, keep_recent=2)
        self.assertEqual(comp["compacted"], 3)
        self.assertEqual(comp["trust_level"], int(TrustLevel.EXTERNAL_DATA))
        # Original rows retained (never deleted), plus 1 new summary row.
        all_rows = store.get_all_messages(sid)
        self.assertEqual(len(all_rows), before_count + 1)
        self.assertEqual(sum(1 for r in all_rows if r["compacted"]), 3)
        # Active messages contain summary followed by 2 recent messages.
        built = ctx.build_request_messages(sid)
        self.assertEqual(built[0]["content"], STATIC_SYSTEM_PROMPT)
        self.assertIn("EXTERNAL_DATA", built[1]["content"])
        self.assertEqual(built[-1]["content"], "recent 2")

    def test_mid_turn_steering(self):
        sq = queue.Queue()
        call_idx = [0]
        seen_prompts: list[list[dict]] = []

        def handle(method, path, headers, body, h):
            seen_prompts.append(body["messages"])
            call_idx[0] += 1
            if call_idx[0] == 1:
                # Inject steering mid-turn while tool runs / after first call.
                sq.put("SWITCH_TO_BLUE")
                chunks = [
                    _sse_block(
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "tc1",
                                                "type": "function",
                                                "function": {"name": "fom_context", "arguments": '{"action":"meter"}'},
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        }
                    ),
                    _sse_block({"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 10}}),
                    _sse_block("[DONE]"),
                ]
            else:
                has_steer = any("SWITCH_TO_BLUE" in str(m.get("content", "")) for m in body["messages"])
                txt = "Steered to blue!" if has_steer else "Missed steering"
                chunks = [
                    _sse_block({"choices": [{"delta": {"content": txt}, "finish_reason": "stop"}]}),
                    _sse_block({"choices": [], "usage": {"prompt_tokens": 80, "completion_tokens": 12}}),
                    _sse_block("[DONE]"),
                ]
            _stream_sse(h, chunks)
            return None

        with _MockGateway(handle) as gw:
            res = execute(
                self.root,
                "start red",
                model="200/qwen3.8",
                api_base=gw.api_base,
                provider="openai-chat",
                magpie=False,
                steering_queue=sq,
            )
        self.assertEqual(res["returncode"], 0)
        self.assertEqual(res["text"], "Steered to blue!")
        events = SessionStore(self.root).events_since(0, session_id=res["session_id"])
        self.assertTrue(any(e["type"] == "steering_injected" for e in events))

    def test_in_flight_tool_approval_allow_and_deny(self):
        for decision, expected_substr in (("deny", "denied by approval gate"), ("approve", "hi")):
            with self.subTest(decision=decision):
                call_idx = [0]
                tool_outputs: list[str] = []

                def handle(method, path, headers, body, h):
                    call_idx[0] += 1
                    if call_idx[0] == 1:
                        if os.name == "nt":
                            cmd = (
                                "del /Q nonexistent_fom_test_file"
                                if decision == "deny"
                                else "del /Q nonexistent_fom_test_file 2>nul & echo hi"
                            )
                        else:
                            cmd = (
                                "rm -f nonexistent_fom_test_file"
                                if decision == "deny"
                                else "rm -f nonexistent_fom_test_file && echo hi"
                            )
                        chunks = [
                            _sse_block(
                                {
                                    "choices": [
                                        {
                                            "delta": {
                                                "tool_calls": [
                                                    {
                                                        "index": 0,
                                                        "id": "tc_rm",
                                                        "type": "function",
                                                        "function": {
                                                            "name": "shell",
                                                            "arguments": json.dumps({"command": cmd}),
                                                        },
                                                    }
                                                ]
                                            },
                                            "finish_reason": "tool_calls",
                                        }
                                    ]
                                }
                            ),
                            _sse_block({"choices": [], "usage": {"prompt_tokens": 40, "completion_tokens": 10}}),
                            _sse_block("[DONE]"),
                        ]
                    else:
                        for m in body["messages"]:
                            if m.get("role") == "tool":
                                tool_outputs.append(str(m.get("content", "")))
                        chunks = [
                            _sse_block({"choices": [{"delta": {"content": f"done:{decision}"}, "finish_reason": "stop"}]}),
                            _sse_block({"choices": [], "usage": {"prompt_tokens": 60, "completion_tokens": 10}}),
                            _sse_block("[DONE]"),
                        ]
                    _stream_sse(h, chunks)
                    return None

                def on_ev(ev):
                    if ev.get("type") == "approval_requested":
                        aid = ev["approval_id"]
                        threading.Thread(
                            target=lambda: (time.sleep(0.05), resolve_approval(self.root, aid, decision)),
                            daemon=True,
                        ).start()

                with _MockGateway(handle) as gw:
                    res = execute(
                        self.root,
                        "run risky command",
                        model="200/qwen3.8",
                        api_base=gw.api_base,
                        provider="openai-chat",
                        magpie=False,
                        approval_mode="manual",
                        on_event=on_ev,
                    )
                self.assertEqual(res["returncode"], 0)
                self.assertEqual(res["text"], f"done:{decision}")
                self.assertTrue(any(expected_substr in out for out in tool_outputs), tool_outputs)

    def test_budget_exceeded_and_doom_loop_breakers(self):
        # 1. Budget exceeded (tokens)
        def handle_budget(method, path, headers, body, h):
            chunks = [
                _sse_block({"choices": [{"delta": {"content": "expensive"}, "finish_reason": "stop"}]}),
                _sse_block({"choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 200}}),
                _sse_block("[DONE]"),
            ]
            _stream_sse(h, chunks)
            return None

        with _MockGateway(handle_budget) as gw:
            res = execute(
                self.root,
                "hi",
                model="200/qwen3.8",
                api_base=gw.api_base,
                provider="openai-chat",
                magpie=False,
                max_tokens=500,
            )
        self.assertEqual(res["status"], "budget_exceeded")
        self.assertEqual(res["returncode"], 1)

        # 2. Doom loop (identical failing tool call repeated)
        def handle_doom(method, path, headers, body, h):
            chunks = [
                _sse_block(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_loop",
                                            "type": "function",
                                            "function": {
                                                "name": "fom_invoke",
                                                "arguments": '{"target":"db_sql","name":"bad","arguments":{"sql":"SELECT * FROM missing_tbl"}}',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ),
                _sse_block({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 10}}),
                _sse_block("[DONE]"),
            ]
            _stream_sse(h, chunks)
            return None

        with _MockGateway(handle_doom) as gw:
            res_doom = execute(
                self.root,
                "loop forever",
                model="200/qwen3.8",
                api_base=gw.api_base,
                provider="openai-chat",
                magpie=False,
                doom_loop_window=3,
                max_turns=10,
            )
        self.assertEqual(res_doom["status"], "doom_loop")
        self.assertEqual(res_doom["returncode"], 1)

    def test_discover_why_this_db_sql_and_handoff_loop(self):
        mem = LayeredMemory(self.root, global_dir=self.global_dir)
        mem.remember("Prefer SQLite WAL mode for local state", scope="project", key="wal_pref", origin="user")
        step = [0]

        def handle(method, path, headers, body, h):
            step[0] += 1
            if step[0] == 1:
                tc = ("tc1", "fom_discover", {"query": "SQLite WAL", "kind": "memory"})
            elif step[0] == 2:
                tc = (
                    "tc2",
                    "fom_invoke",
                    {
                        "target": "db_sql",
                        "name": "create",
                        "arguments": {"sql": "CREATE TABLE notes(v TEXT); INSERT INTO notes VALUES('ok'); SELECT v FROM notes;"},
                    },
                )
            elif step[0] == 3:
                tc = (
                    "tc3",
                    "fom_delegate",
                    {
                        "action": "handoff_publish",
                        "object_name": "notes_table",
                        "read_hint": "SELECT v FROM notes",
                        "source_refs": ["db:private.notes"],
                    },
                )
            elif step[0] == 4:
                tc = ("tc4", "fom_delegate", {"action": "handoff_list"})
            else:
                chunks = [
                    _sse_block({"choices": [{"delta": {"content": "all-done"}, "finish_reason": "stop"}]}),
                    _sse_block({"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 10}}),
                    _sse_block("[DONE]"),
                ]
                _stream_sse(h, chunks)
                return None
            chunks = [
                _sse_block(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": tc[0],
                                            "type": "function",
                                            "function": {"name": tc[1], "arguments": json.dumps(tc[2])},
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ),
                _sse_block({"choices": [], "usage": {"prompt_tokens": 30, "completion_tokens": 10}}),
                _sse_block("[DONE]"),
            ]
            _stream_sse(h, chunks)
            return None

        with _MockGateway(handle) as gw:
            res = execute(
                self.root,
                "run full tool loop",
                model="200/qwen3.8",
                api_base=gw.api_base,
                provider="openai-chat",
                magpie=False,
            )
        self.assertEqual(res["returncode"], 0)
        self.assertEqual(res["text"], "all-done")
        self.assertTrue(len(res["why_this"]) >= 1)
        events = SessionStore(self.root).events_since(0, session_id=res["session_id"])
        self.assertTrue(any(e["type"] == "why_this" for e in events))
        handoffs = state.list_handoff_refs(self.root)
        self.assertEqual(len(handoffs), 1)
        self.assertEqual(handoffs[0]["object_name"], "notes_table")

    def test_cli_v05_subcommands_and_native_approve_gate(self):
        def run_cli(*args, ok=True):
            p = subprocess.run(
                [sys.executable, "-m", "fom", "--root", str(self.root), *args],
                text=True,
                capture_output=True,
                encoding="utf-8",
            )
            self.assertEqual(p.returncode, 0 if ok else 1, (p.stderr, p.stdout))
            return json.loads(p.stdout if ok else p.stderr)

        # Native run still enforces --approve gate.
        denied = run_cli("run", "hello", "--host", "native", ok=False)
        self.assertIn("approve", denied["error"].lower())

        # checkpoint
        (self.root / "sample.txt").write_text("hello", encoding="utf-8")
        snap = run_cli("checkpoint", "snapshot", "--label", "init")
        self.assertIn("id", snap)
        cps = run_cli("checkpoint", "list")
        self.assertGreaterEqual(len(cps["checkpoints"]), 1)

        # mcp
        servers = run_cli("mcp", "list")
        self.assertEqual(servers["servers"], [])

        # skills
        sk_list = run_cli("skills", "list")
        self.assertIsInstance(sk_list["skills"], list)

        # memory
        mem_res = run_cli("memory", "remember", "Use compact JSON logs", "--scope", "project", "--origin", "user")
        self.assertIn("id", mem_res)
        mem_hits = run_cli("memory", "search", "compact JSON")
        self.assertGreaterEqual(len(mem_hits["items"]), 1)

        # epoch-gc
        gc_status = run_cli("epoch-gc", "status")
        self.assertIn("retired_patch_ids", gc_status)


if __name__ == "__main__":
    unittest.main()
