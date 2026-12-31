"""Comprehensive offline tests for FoM v1.0 Translation Router & CoT Reasoning Capture."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
import urllib.error
import urllib.request
from unittest.mock import patch

from fom.engine.gateway import GatewayKeyManager, SpineGateway
from fom.engine.providers import ModelResponse, ProviderClient
from fom.engine.registry import (
    ProviderRegistry,
    get_global_home,
    read_spine_config,
    update_spine_config,
)
from fom.engine.router import ModelRouter
from fom.engine.translator import (
    TranslationConfig,
    TranslationError,
    TranslationRouter,
    list_translation_models,
    load_translation_config,
    needs_translation,
    protect_code_blocks,
    resolve_target_lang,
    restore_code_blocks,
    save_translation_config,
)
from fom.engine.usage_ledger import UsageLedger
from fom.runtime.redact import RedactionConfig, RedactionSession


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _sse_block(data: dict | str, event: str | None = None) -> bytes:
    lines: list[str] = []
    if event:
        lines.append(f"event: {event}")
    if isinstance(data, str):
        lines.append(f"data: {data}")
    else:
        lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _stream_sse(handler: http.server.BaseHTTPRequestHandler, chunks: list[bytes]) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "close")
    handler.end_headers()
    for ch in chunks:
        handler.wfile.write(ch)
        handler.wfile.flush()
    handler.close_connection = True


class _LocalMockServer:
    """Ephemeral localhost HTTP server for deterministic offline tests."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                with parent.lock:
                    parent.requests.append(
                        {
                            "method": method,
                            "path": self.path,
                            "headers": dict(self.headers),
                            "raw_body": raw,
                        }
                    )
                resp = parent.handler_fn(method, self.path, dict(self.headers), raw, self)
                if resp is not None:
                    status, ctype, payload, *extra = resp
                    extra_headers = extra[0] if extra else {}
                    if isinstance(payload, (dict, list)):
                        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    elif isinstance(payload, str):
                        body = payload.encode("utf-8")
                    else:
                        body = payload
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                    self.end_headers()
                    self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

        self.server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _LocalMockServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3.0)


class TestCodeProtectionAndLanguageHelpers(unittest.TestCase):
    def test_code_block_and_inline_protection_roundtrip(self) -> None:
        src = (
            "Check `foo_bar(x)` and ``a `b` c`` then run:\n"
            "```python\n"
            "def hello():\n"
            "    return 'keep me verbatim'\n"
            "```\n"
            "And tilde fence:\n"
            "~~~js\n"
            "const x = `template`;\n"
            "~~~\n"
            "Done."
        )
        protected, blocks = protect_code_blocks(src)
        self.assertEqual(len(blocks), 4)
        self.assertNotIn("def hello():", protected)
        self.assertNotIn("foo_bar(x)", protected)
        self.assertNotIn("const x = `template`;", protected)
        # Simulate translator adding spaces/lowercasing around one placeholder.
        mangled = protected.replace(blocks[0][0], "[ [ fom_code_0 ] ]").replace("Check", "检查").replace("Done.", "完成。")
        restored = restore_code_blocks(mangled, blocks)
        self.assertIn("`foo_bar(x)`", restored)
        self.assertIn("``a `b` c``", restored)
        self.assertIn("```python\ndef hello():\n    return 'keep me verbatim'\n```", restored)
        self.assertIn("~~~js\nconst x = `template`;\n~~~", restored)
        self.assertIn("检查", restored)
        self.assertIn("完成。", restored)

    def test_code_protection_avoids_literal_placeholder_collision(self) -> None:
        src = "Literal [[FOM_CODE_0]] plus `real_code()`."
        protected, blocks = protect_code_blocks(src)
        self.assertEqual(len(blocks), 1)
        self.assertIn("[[FOM_CODE_0]]", protected)
        self.assertNotEqual(blocks[0][0], "[[FOM_CODE_0]]")
        restored = restore_code_blocks(protected, blocks)
        self.assertEqual(restored, src)

    def test_resolve_target_lang_and_needs_translation(self) -> None:
        self.assertEqual(resolve_target_lang("Hello world!", "auto"), "zh-CN")
        self.assertEqual(resolve_target_lang("你好，世界！", "auto"), "en")
        self.assertEqual(resolve_target_lang("请用 Python 实现 `quicksort()` 算法", "auto"), "en")
        self.assertEqual(resolve_target_lang("こんにちは世界", "auto"), "zh-CN")
        self.assertEqual(resolve_target_lang("Hello world", "ja"), "ja")
        self.assertEqual(resolve_target_lang("你好", "ko"), "ko")
        self.assertEqual(resolve_target_lang("Hello", "zh-CN"), "zh-CN")

        self.assertTrue(needs_translation("Hello world", "auto", ui_lang="zh-CN"))
        self.assertFalse(needs_translation("你好世界", "auto", ui_lang="zh-CN"))
        self.assertTrue(needs_translation("你好世界", "en"))
        self.assertFalse(needs_translation("Hello world", "en"))
        self.assertTrue(needs_translation("Hello world", "ja"))
        self.assertFalse(needs_translation("こんにちは世界", "ja"))
        self.assertFalse(needs_translation("```python\nprint('hello')\n```", "auto"))
        self.assertFalse(needs_translation("12345 !@#", "auto"))


class TestTranslationConfigAndDropdown(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fom-v10-tr-cfg-"))
        self.global_home = self._tmp / "global_home"
        self.global_home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp)

    def test_spine_json_persistence_preserves_sibling_keys_and_env_home(self) -> None:
        with patch.dict(os.environ, {"FOM_GLOBAL_HOME": str(self.global_home)}):
            self.assertEqual(get_global_home(), self.global_home.resolve())

            # Seed sibling keys in spine.json
            update_spine_config(
                lambda c: c.update(
                    {
                        "providers": {"demo": {"id": "demo", "enabled": True}},
                        "groups": {"fast": {"id": "fast", "models": ["demo/m1"]}},
                        "redaction": {"mode": "strict"},
                        "gateway_keys": [{"id": "gk-1"}],
                        "custom_sibling": {"keep": True},
                    }
                )
            )

            default_cfg = load_translation_config()
            self.assertEqual(default_cfg.service, "bing")
            self.assertEqual(default_cfg.target_lang, "auto")
            self.assertEqual(default_cfg.model_choice, "aux")
            self.assertEqual(default_cfg.aux_model, "")
            self.assertEqual(default_cfg.reasoning_effort, "default")
            self.assertTrue(default_cfg.translator_enabled)
            self.assertFalse(default_cfg.auto_translate_replies)
            self.assertTrue(default_cfg.cot_translation_enabled)

            saved = save_translation_config(
                TranslationConfig(
                    service="model",
                    target_lang="ja",
                    model_choice="aux",
                    aux_model="deepseek/deepseek-chat",
                    reasoning_effort="low",
                    translator_enabled=True,
                    auto_translate_replies=True,
                    cot_translation_enabled=False,
                )
            )
            self.assertEqual(saved.service, "model")
            self.assertEqual(saved.aux_model, "deepseek/deepseek-chat")

            # Partial dict update preserves other translation fields AND all sibling keys
            updated = save_translation_config({"service": "google", "target_lang": "en"})
            self.assertEqual(updated.service, "google")
            self.assertEqual(updated.target_lang, "en")
            self.assertEqual(updated.aux_model, "deepseek/deepseek-chat")
            self.assertTrue(updated.auto_translate_replies)

            reloaded = load_translation_config()
            self.assertEqual(reloaded, updated)

            raw_spine = read_spine_config()
            self.assertEqual(raw_spine["providers"]["demo"]["id"], "demo")
            self.assertEqual(raw_spine["groups"]["fast"]["id"], "fast")
            self.assertEqual(raw_spine["redaction"]["mode"], "strict")
            self.assertEqual(raw_spine["gateway_keys"], [{"id": "gk-1"}])
            self.assertEqual(raw_spine["custom_sibling"], {"keep": True})

            with self.assertRaises(ValueError):
                save_translation_config({"service": "deepl-unsupported"})
            with self.assertRaises(ValueError):
                save_translation_config({"reasoning_effort": "extreme"})

    def test_list_translation_models_grouped_ui_and_no_secret_leak(self) -> None:
        reg = ProviderRegistry(self.global_home)
        reg.add_provider(
            "deepseek",
            api_key="sk-secret-do-not-leak-99999999",
            models=["deepseek-chat", "deepseek-reasoner"],
        )
        reg.add_provider(
            "ollama",
            models=["qwen2.5-coder:7b"],
        )
        reg.add_provider(
            "openai",
            api_key="sk-disabled-provider-secret-8888",
            enabled=False,
            models=["gpt-4.1-mini"],
        )
        router = ModelRouter(reg)
        router.add_group("fast-translate", models=["deepseek/deepseek-chat", "ollama/qwen2.5-coder:7b"])
        save_translation_config({"aux_model": "ollama/qwen2.5-coder:7b"}, global_home=self.global_home)

        grouped = list_translation_models(self.global_home)
        serialized = json.dumps(grouped, ensure_ascii=False)
        self.assertNotIn("sk-secret-do-not-leak", serialized)
        self.assertNotIn("sk-disabled-provider-secret", serialized)

        by_gid = {g["group_id"]: g for g in grouped}
        self.assertIn("shortcuts", by_gid)
        shortcuts = {i["value"]: i["label"] for i in by_gid["shortcuts"]["items"]}
        self.assertEqual(shortcuts["aux"], "使用辅助模型")
        self.assertEqual(shortcuts["main"], "使用主模型")

        self.assertIn("groups", by_gid)
        grp_vals = [i["value"] for i in by_gid["groups"]["items"]]
        self.assertIn("group/fast-translate", grp_vals)

        self.assertIn("provider:deepseek", by_gid)
        self.assertIn("provider:ollama", by_gid)
        self.assertNotIn("provider:openai", by_gid)


class TestTranslationBackendsAndPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fom-v10-tr-run-"))
        self.global_home = self._tmp / "global_home"
        self.workspace = self._tmp / "workspace"
        self.global_home.mkdir(parents=True, exist_ok=True)
        (self.workspace / ".fom").mkdir(parents=True, exist_ok=True)
        self.user_policy = self._tmp / "user_policy.toml"
        self._env_patch = patch.dict(
            os.environ,
            {
                "FOM_GLOBAL_HOME": str(self.global_home),
                "FOM_USER_CONFIG": str(self.user_policy),
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        # Strict Windows handle hygiene: must succeed without ignore_errors!
        shutil.rmtree(self._tmp)

    def test_bing_backend_success_code_preservation_cache_and_honest_errors(self) -> None:
        mode = ["ok"]
        seen_to: list[str] = []

        def handle(method, path, headers, raw_body, _h):
            if path == "/auth":
                return (200, "text/plain", "mock-bing-jwt-token-123456")
            if path.startswith("/translate"):
                if mode[0] == "429":
                    return (429, "application/json", {"error": "rate limit"})
                if mode[0] == "403":
                    return (403, "text/plain", "Forbidden")
                if mode[0] == "captcha":
                    return (200, "text/html", "<html><body>Please verify you are human (CAPTCHA)</body></html>")
                if mode[0] == "redirect":
                    return (302, "text/plain", "redirect", {"Location": "http://127.0.0.1/evil"})
                self.assertEqual(headers.get("Authorization"), "Bearer mock-bing-jwt-token-123456")
                qs = parse_qs(urlparse(path).query)
                seen_to.append(qs.get("to", [""])[0])
                payload = json.loads(raw_body.decode("utf-8"))
                txt = payload[0]["Text"]
                return (
                    200,
                    "application/json",
                    [{"translations": [{"text": "译文: " + txt, "to": seen_to[-1]}]}],
                )
            return (404, "text/plain", "not found")

        with _LocalMockServer(handle) as srv:
            router = TranslationRouter(
                workspace_root=self.workspace,
                global_home=self.global_home,
                bing_auth_url=f"{srv.base_url}/auth",
                bing_translate_url=f"{srv.base_url}/translate",
            )
            src = "Run `pip list` and:\n```python\nprint('hi')\n```"
            res1 = router.translate(src, service="bing", target_lang="auto")
            self.assertEqual(res1["service"], "bing")
            self.assertEqual(res1["target_lang"], "zh-CN")
            self.assertEqual(seen_to[-1], "zh-Hans")
            self.assertFalse(res1["cached"])
            self.assertEqual(res1["protected_blocks"], 2)
            self.assertIsNone(res1["error"])
            self.assertIn("`pip list`", res1["translated_text"])
            self.assertIn("```python\nprint('hi')\n```", res1["translated_text"])
            self.assertTrue(res1["translated_text"].startswith("译文: "))

            # Second identical call hits LRU cache -> zero additional HTTP calls.
            req_count_before = len(srv.requests)
            res2 = router.translate(src, service="bing", target_lang="auto")
            self.assertTrue(res2["cached"])
            self.assertEqual(res2["translated_text"], res1["translated_text"])
            self.assertEqual(len(srv.requests), req_count_before)

            # Code-only input skips network completely.
            res_code = router.translate("```py\nx = 1\n```", service="bing")
            self.assertEqual(res_code["translated_text"], "```py\nx = 1\n```")
            self.assertEqual(res_code["protected_blocks"], 1)
            self.assertEqual(len(srv.requests), req_count_before)

            # Honest error cases (no CAPTCHA/anti-bot bypass!)
            for err_mode, expected_code in (
                ("429", "rate_limited"),
                ("403", "http_403"),
                ("captcha", "captcha_challenge"),
                ("redirect", "redirect_blocked"),
            ):
                mode[0] = err_mode
                with self.assertRaises(TranslationError) as ctx:
                    router.translate(f"Fresh text for {err_mode}", service="bing")
                self.assertEqual(ctx.exception.code, expected_code)

    def test_google_backend_success_cache_and_honest_errors(self) -> None:
        mode = ["ok"]

        def handle(method, path, headers, raw_body, _h):
            if mode[0] == "429":
                return (429, "text/plain", "Too Many Requests")
            if mode[0] == "captcha":
                return (403, "text/html", "<html><body>Unusual traffic detected, solve g-recaptcha</body></html>")
            if mode[0] == "redirect":
                return (302, "text/plain", "Found", {"Location": "http://127.0.0.1/other"})
            if method == "GET":
                q = parse_qs(urlparse(path).query).get("q", [""])[0]
            else:
                q = parse_qs(raw_body.decode("utf-8")).get("q", [""])[0]
            return (200, "application/json", [[[f"G[{q}]", q, None, None, 10]], None, "en"])

        with _LocalMockServer(handle) as srv:
            router = TranslationRouter(
                workspace_root=self.workspace,
                global_home=self.global_home,
                google_translate_url=f"{srv.base_url}/translate_a/single",
            )
            res = router.translate("Use `git status` now", service="google", target_lang="zh-CN")
            self.assertEqual(res["service"], "google")
            self.assertFalse(res["cached"])
            self.assertEqual(res["protected_blocks"], 1)
            self.assertIn("`git status`", res["translated_text"])

            count_after = len(srv.requests)
            cached_res = router.translate("Use `git status` now", service="google", target_lang="zh-CN")
            self.assertTrue(cached_res["cached"])
            self.assertEqual(len(srv.requests), count_after)

            # Long text exercises POST path
            long_text = "Hello world. " * 200
            long_res = router.translate(long_text, service="google", target_lang="zh-CN")
            self.assertTrue(long_res["translated_text"].startswith("G["))
            self.assertEqual(srv.requests[-1]["method"], "POST")

            for err_mode, expected_code in (
                ("429", "rate_limited"),
                ("captcha", "captcha_challenge"),
                ("redirect", "redirect_blocked"),
            ):
                mode[0] = err_mode
                with self.assertRaises(TranslationError) as ctx:
                    router.translate(f"Google fail {err_mode}", service="google")
                self.assertEqual(ctx.exception.code, expected_code)

    def test_model_backend_aux_main_explicit_ledger_and_redaction(self) -> None:
        captured_bodies: list[dict[str, Any]] = []

        def handle(method, path, headers, raw_body, _h):
            body = json.loads(raw_body.decode("utf-8"))
            captured_bodies.append(body)
            user_text = body["messages"][-1]["content"]
            model_name = body["model"]
            return (
                200,
                "application/json",
                {
                    "id": "chatcmpl-tr",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": f"TR({model_name}): {user_text}"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 25, "completion_tokens": 12},
                },
            )

        with _LocalMockServer(handle) as srv:
            reg = ProviderRegistry(self.global_home)
            reg.add_provider(
                "custom_tr",
                api_base=f"{srv.base_url}/v1",
                api_key="sk-test-translator-key-1234",
                protocol="openai-chat",
                models=["aux-fast", "main-pro", "explicit-mini"],
            )
            save_translation_config(
                {
                    "service": "model",
                    "model_choice": "aux",
                    "aux_model": "custom_tr/aux-fast",
                    "reasoning_effort": "low",
                },
                global_home=self.global_home,
            )

            router = TranslationRouter(workspace_root=self.workspace, global_home=self.global_home)

            # 1. aux model + reasoning_effort + code protection
            r_aux = router.translate("Check `x = 1`", service="model", model_choice="aux", kind="cot")
            self.assertEqual(r_aux["model"], "custom_tr/aux-fast")
            self.assertIn("`x = 1`", r_aux["translated_text"])
            self.assertEqual(captured_bodies[-1].get("reasoning_effort"), "low")
            self.assertIn("reasoning/thinking", captured_bodies[-1]["messages"][0]["content"])

            # 2. main model
            r_main = router.translate(
                "Main reply text",
                service="model",
                model_choice="main",
                main_model="custom_tr/main-pro",
                reasoning_effort="default",
            )
            self.assertEqual(r_main["model"], "custom_tr/main-pro")
            self.assertNotIn("reasoning_effort", captured_bodies[-1])

            # 3. explicit provider/model
            r_exp = router.translate("Explicit text", service="model", model_choice="custom_tr/explicit-mini")
            self.assertEqual(r_exp["model"], "custom_tr/explicit-mini")

            # 4. RedactionSession redacts outbound secret and restores on return
            red_sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
            secret_token = "sk-SuperSecretToken987654321"
            r_red = router.translate(
                f"My key is {secret_token}",
                service="model",
                model_choice="custom_tr/aux-fast",
                redaction_session=red_sess,
            )
            outbound_user = captured_bodies[-1]["messages"][-1]["content"]
            self.assertNotIn(secret_token, outbound_user)
            self.assertIn(secret_token, r_red["translated_text"])

            # 5. UsageLedger recorded translator calls cleanly
            with UsageLedger(self.global_home) as ledger:
                rows = ledger.recent_requests(source="translator", limit=10)
                self.assertEqual(len(rows), 4)
                self.assertTrue(any(int(r.get("redactions_count") or 0) > 0 for r in rows))

    def test_remote_data_false_fail_closed_blocks_bing_google_and_remote_models_allows_loopback(self) -> None:
        (self.workspace / ".fom" / "config.toml").write_text(
            "[access]\nremote_data = false\n",
            encoding="utf-8",
        )

        def handle(method, path, headers, raw_body, _h):
            body = json.loads(raw_body.decode("utf-8"))
            user_text = body["messages"][-1]["content"]
            return (
                200,
                "application/json",
                {
                    "choices": [{"message": {"role": "assistant", "content": f"LOCAL_TR: {user_text}"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )

        with _LocalMockServer(handle) as srv:
            reg = ProviderRegistry(self.global_home)
            # Remote cloud provider
            reg.add_provider(
                "openai",
                api_base="https://api.openai.com/v1",
                api_key="sk-remote-test-12345678",
                models=["gpt-4.1-mini"],
            )
            # Non-loopback LAN provider (must ALSO be blocked per loopback-only rule)
            reg.add_provider(
                "lan_ollama",
                api_base="http://192.168.1.99:11434/v1",
                local=True,
                models=["qwen2.5:7b"],
            )
            # Loopback local Ollama provider (MUST be allowed!)
            reg.add_provider(
                "ollama",
                api_base=f"{srv.base_url}/v1",
                local=True,
                models=["qwen2.5-coder:7b"],
            )

            router = TranslationRouter(
                workspace_root=self.workspace,
                global_home=self.global_home,
                bing_auth_url=f"{srv.base_url}/auth",
                bing_translate_url=f"{srv.base_url}/translate",
                google_translate_url=f"{srv.base_url}/google",
            )

            # Bing blocked with zero network requests
            with self.assertRaises(TranslationError) as ctx_b:
                router.translate("Hello", service="bing")
            self.assertEqual(ctx_b.exception.code, "remote_data_disabled")

            # Google blocked with zero network requests
            with self.assertRaises(TranslationError) as ctx_g:
                router.translate("Hello", service="google")
            self.assertEqual(ctx_g.exception.code, "remote_data_disabled")

            # Remote cloud model blocked
            with self.assertRaises(TranslationError) as ctx_m:
                router.translate("Hello", service="model", model_choice="openai/gpt-4.1-mini")
            self.assertEqual(ctx_m.exception.code, "remote_data_disabled")

            # Non-loopback LAN model blocked
            with self.assertRaises(TranslationError) as ctx_lan:
                router.translate("Hello", service="model", model_choice="lan_ollama/qwen2.5:7b")
            self.assertEqual(ctx_lan.exception.code, "remote_data_disabled")

            self.assertEqual(len(srv.requests), 0)

            # Loopback local model allowed!
            ok = router.translate("Hello local", service="model", model_choice="ollama/qwen2.5-coder:7b")
            self.assertEqual(ok["model"], "ollama/qwen2.5-coder:7b")
            self.assertEqual(ok["translated_text"], "LOCAL_TR: Hello local")
            self.assertEqual(len(srv.requests), 1)

    def test_bing_and_google_respect_redaction_session_reversible_and_irreversible(self) -> None:
        secret = "sk-realSecret12345678"
        seen_google_q: list[str] = []
        seen_bing_text: list[str] = []

        def handle(method, path, headers, raw_body, _h):
            if path == "/auth":
                return (200, "text/plain", "mock-bing-jwt-token-999")
            if path.startswith("/translate"):
                payload = json.loads(raw_body.decode("utf-8"))
                txt = payload[0]["Text"]
                seen_bing_text.append(txt)
                # Simulate Bing adding spaces/lowercasing around placeholder
                mangled = txt.replace("[[FOM_RED_0]]", "[ [ fom_red_0 ] ]")
                return (200, "application/json", [{"translations": [{"text": "请检查 " + mangled, "to": "zh-Hans"}]}])
            if path.startswith("/google"):
                q = parse_qs(urlparse(path).query).get("q", [""])[0]
                seen_google_q.append(q)
                mangled = q.replace("[[FOM_RED_0]]", "[ [ fom_red_0 ] ]")
                return (200, "application/json", [[["请检查 " + mangled, q, None, None, 10]], None, "en"])
            return (404, "text/plain", "not found")

        with _LocalMockServer(handle) as srv:
            router = TranslationRouter(
                workspace_root=self.workspace,
                global_home=self.global_home,
                bing_auth_url=f"{srv.base_url}/auth",
                bing_translate_url=f"{srv.base_url}/translate",
                google_translate_url=f"{srv.base_url}/google",
            )

            # 1. Google with reversible redaction
            rev_sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
            g_res = router.translate(
                f"Please check {secret} now",
                service="google",
                target_lang="zh-CN",
                redaction_session=rev_sess,
            )
            self.assertNotIn(secret, seen_google_q[-1])
            self.assertIn(secret, g_res["translated_text"])
            self.assertFalse(g_res["cached"])

            # 2. Bing with reversible redaction
            b_res = router.translate(
                f"Please check {secret} now",
                service="bing",
                target_lang="zh-CN",
                redaction_session=rev_sess,
            )
            self.assertNotIn(secret, seen_bing_text[-1])
            self.assertIn(secret, b_res["translated_text"])

            # 3. Google with non-reversible redaction -> stays redacted on wire AND in result
            irrev_sess = RedactionSession(RedactionConfig(mode="secrets", reversible=False))
            g_irrev = router.translate(
                f"Please check {secret} now",
                service="google",
                target_lang="zh-CN",
                redaction_session=irrev_sess,
            )
            self.assertNotIn(secret, seen_google_q[-1])
            self.assertNotIn(secret, g_irrev["translated_text"])
            self.assertIn("[REDACTED_SECRET]", g_irrev["translated_text"])


class TestProviderCoTReasoningCapture(unittest.TestCase):
    def test_model_response_to_dict_backward_compatibility(self) -> None:
        r_empty = ModelResponse(text="hi", finish_reason="stop")
        d_empty = r_empty.to_dict()
        self.assertNotIn("reasoning_text", d_empty)
        self.assertEqual(r_empty.reasoning_text, "")

        r_cot = ModelResponse(text="answer", reasoning_text="step 1 -> step 2", finish_reason="stop")
        d_cot = r_cot.to_dict()
        self.assertEqual(d_cot["reasoning_text"], "step 1 -> step 2")

    def test_openai_deepseek_streaming_and_non_streaming_reasoning(self) -> None:
        call_idx = [0]

        def handle(method, path, headers, raw_body, h):
            call_idx[0] += 1
            body = json.loads(raw_body.decode("utf-8"))
            if body.get("stream"):
                chunks = [
                    _sse_block({"choices": [{"delta": {"reasoning_content": "Think A. "}}]}),
                    _sse_block({"choices": [{"delta": {"reasoning": "Think B."}}]}),
                    _sse_block({"choices": [{"delta": {"content": "Final "}}]}),
                    _sse_block({"choices": [{"delta": {"content": "Answer"}, "finish_reason": "stop"}]}),
                    _sse_block({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 20}}),
                    _sse_block("[DONE]"),
                ]
                _stream_sse(h, chunks)
                return None
            # Non-streaming JSON
            if call_idx[0] == 2:
                msg = {"role": "assistant", "reasoning_content": "NonStream CoT", "content": "NonStream Answer"}
            else:
                msg = {"role": "assistant", "reasoning": "AltReasoning", "content": "Alt Answer"}
            return (
                200,
                "application/json",
                {
                    "choices": [{"message": msg, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 12},
                },
            )

        with _LocalMockServer(handle) as srv:
            client = ProviderClient()
            r_deltas: list[str] = []
            t_deltas: list[str] = []
            resp_stream = client.complete(
                messages=[{"role": "user", "content": "solve"}],
                model="deepseek-reasoner",
                api_base=f"{srv.base_url}/v1",
                provider="openai-chat",
                on_delta=t_deltas.append,
                on_reasoning_delta=r_deltas.append,
                stream=True,
            )
            self.assertEqual(resp_stream.reasoning_text, "Think A. Think B.")
            self.assertEqual("".join(r_deltas), "Think A. Think B.")
            self.assertEqual(resp_stream.text, "Final Answer")
            self.assertEqual("".join(t_deltas), "Final Answer")
            self.assertEqual(resp_stream.to_dict()["reasoning_text"], "Think A. Think B.")

            resp_ns1 = client.complete(
                messages=[{"role": "user", "content": "solve"}],
                model="deepseek-reasoner",
                api_base=f"{srv.base_url}/v1",
                provider="openai-chat",
                stream=False,
            )
            self.assertEqual(resp_ns1.reasoning_text, "NonStream CoT")
            self.assertEqual(resp_ns1.text, "NonStream Answer")

            resp_ns2 = client.complete(
                messages=[{"role": "user", "content": "solve"}],
                model="deepseek-reasoner",
                api_base=f"{srv.base_url}/v1",
                provider="openai-chat",
                stream=False,
            )
            self.assertEqual(resp_ns2.reasoning_text, "AltReasoning")
            self.assertEqual(resp_ns2.text, "Alt Answer")

    def test_anthropic_streaming_and_non_streaming_thinking(self) -> None:
        def handle(method, path, headers, raw_body, h):
            body = json.loads(raw_body.decode("utf-8"))
            if body.get("stream"):
                chunks = [
                    _sse_block({"type": "message_start", "message": {"usage": {"input_tokens": 20, "output_tokens": 1}}}, event="message_start"),
                    _sse_block({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}, event="content_block_start"),
                    _sse_block({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Claude thinks "}}, event="content_block_delta"),
                    _sse_block({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "deeply."}}, event="content_block_delta"),
                    _sse_block({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}, event="content_block_start"),
                    _sse_block({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Claude reply"}}, event="content_block_delta"),
                    _sse_block({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 15}}, event="message_delta"),
                ]
                _stream_sse(h, chunks)
                return None
            return (
                200,
                "application/json",
                {
                    "content": [
                        {"type": "thinking", "thinking": "Anthropic static thought"},
                        {"type": "text", "text": "Anthropic static reply"},
                    ],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 12, "output_tokens": 9},
                },
            )

        with _LocalMockServer(handle) as srv:
            client = ProviderClient()
            r_deltas: list[str] = []
            resp_s = client.complete(
                messages=[{"role": "user", "content": "think"}],
                model="claude-sonnet-4-5",
                api_base=f"{srv.base_url}/v1",
                provider="anthropic",
                on_reasoning_delta=r_deltas.append,
                stream=True,
            )
            self.assertEqual(resp_s.reasoning_text, "Claude thinks deeply.")
            self.assertEqual("".join(r_deltas), "Claude thinks deeply.")
            self.assertEqual(resp_s.text, "Claude reply")

            resp_ns = client.complete(
                messages=[{"role": "user", "content": "think"}],
                model="claude-sonnet-4-5",
                api_base=f"{srv.base_url}/v1",
                provider="anthropic",
                stream=False,
            )
            self.assertEqual(resp_ns.reasoning_text, "Anthropic static thought")
            self.assertEqual(resp_ns.text, "Anthropic static reply")

    def test_gemini_streaming_and_non_streaming_thought_parts(self) -> None:
        def handle(method, path, headers, raw_body, h):
            if ":streamGenerateContent" in path:
                chunks = [
                    _sse_block(
                        {
                            "candidates": [
                                {
                                    "content": {
                                        "role": "model",
                                        "parts": [{"thought": True, "text": "Gemini step 1. "}],
                                    }
                                }
                            ]
                        }
                    ),
                    _sse_block(
                        {
                            "candidates": [
                                {
                                    "content": {
                                        "role": "model",
                                        "parts": [
                                            {"thought": True, "text": "Gemini step 2."},
                                            {"text": "Gemini answer!"},
                                        ],
                                    },
                                    "finishReason": "STOP",
                                }
                            ],
                            "usageMetadata": {"promptTokenCount": 14, "candidatesTokenCount": 18},
                        }
                    ),
                ]
                _stream_sse(h, chunks)
                return None
            return (
                200,
                "application/json",
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"thought": True, "text": "Gemini non-stream thought"},
                                    {"text": "Gemini non-stream answer"},
                                ],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 11},
                },
            )

        with _LocalMockServer(handle) as srv:
            client = ProviderClient()
            r_deltas: list[str] = []
            resp_s = client.complete(
                messages=[{"role": "user", "content": "reason"}],
                model="gemini-2.5-pro",
                api_base=f"{srv.base_url}/v1beta",
                provider="gemini",
                on_reasoning_delta=r_deltas.append,
                stream=True,
            )
            self.assertEqual(resp_s.reasoning_text, "Gemini step 1. Gemini step 2.")
            self.assertEqual("".join(r_deltas), "Gemini step 1. Gemini step 2.")
            self.assertEqual(resp_s.text, "Gemini answer!")
            self.assertNotIn("Gemini step", resp_s.text)

            resp_ns = client.complete(
                messages=[{"role": "user", "content": "reason"}],
                model="gemini-2.5-pro",
                api_base=f"{srv.base_url}/v1beta",
                provider="gemini",
                stream=False,
            )
            self.assertEqual(resp_ns.reasoning_text, "Gemini non-stream thought")
            self.assertEqual(resp_ns.text, "Gemini non-stream answer")

    def test_reversible_redaction_restores_reasoning_stream(self) -> None:
        secret = "sk-ReasoningSecret1234567890"

        def handle(method, path, headers, raw_body, h):
            body = json.loads(raw_body.decode("utf-8"))
            redacted_user = body["messages"][-1]["content"]
            self.assertNotIn(secret, redacted_user)
            chunks = [
                _sse_block({"choices": [{"delta": {"reasoning_content": f"Inspecting {redacted_user}"}}]}),
                _sse_block({"choices": [{"delta": {"content": f"Done with {redacted_user}"}, "finish_reason": "stop"}]}),
                _sse_block("[DONE]"),
            ]
            _stream_sse(h, chunks)
            return None

        with _LocalMockServer(handle) as srv:
            red_sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
            r_deltas: list[str] = []
            resp = ProviderClient().complete(
                messages=[{"role": "user", "content": f"Key={secret}"}],
                model="deepseek-reasoner",
                api_base=f"{srv.base_url}/v1",
                provider="openai-chat",
                redaction=red_sess,
                on_reasoning_delta=r_deltas.append,
                stream=True,
            )
            self.assertIn(secret, resp.reasoning_text)
            self.assertIn(secret, "".join(r_deltas))
            self.assertIn(secret, resp.text)


class TestGatewayTranslateEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fom-v10-gw-tr-"))
        self.global_home = self._tmp / "global_home"
        self.workspace = self._tmp / "workspace"
        self.global_home.mkdir(parents=True, exist_ok=True)
        (self.workspace / ".fom").mkdir(parents=True, exist_ok=True)
        self.user_policy = self._tmp / "user_policy.toml"
        self._env_patch = patch.dict(
            os.environ,
            {
                "FOM_GLOBAL_HOME": str(self.global_home),
                "FOM_USER_CONFIG": str(self.user_policy),
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        shutil.rmtree(self._tmp)

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any] | str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(url, data=raw, headers=req_headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            finally:
                exc.close()
            return exc.code, body

    def test_gateway_translate_auth_success_bad_input_and_upstream_502(self) -> None:
        mode = ["ok"]

        def handle_google(method, path, headers, raw_body, _h):
            if mode[0] == "429":
                return (429, "text/plain", "rate limited")
            q = parse_qs(urlparse(path).query).get("q", [""])[0]
            return (200, "application/json", [[[f"GW_TR:{q}", q, None, None, 10]], None, "en"])

        km = GatewayKeyManager(self.global_home)
        full_key = km.create_key("tr-full", access="full")
        ro_key = km.create_key("tr-ro", access="read-only")

        with _LocalMockServer(handle_google) as mock_g:
            translator = TranslationRouter(
                workspace_root=self.workspace,
                global_home=self.global_home,
                google_translate_url=f"{mock_g.base_url}/translate_a/single",
            )
            with SpineGateway(
                host="127.0.0.1",
                port=0,
                root=self.workspace,
                global_dir=self.global_home,
                require_auth=True,
                translator=translator,
            ) as gw:
                url = f"{gw.base_url}/fom/translate"

                # 1. Missing bearer token -> 401
                code, _ = self._post_json(url, {"text": "Hello", "service": "google"})
                self.assertEqual(code, 401)

                # 2. Read-only key -> 403
                code, _ = self._post_json(
                    url,
                    {"text": "Hello", "service": "google"},
                    headers={"Authorization": f"Bearer {ro_key['token']}"},
                )
                self.assertEqual(code, 403)

                auth_hdr = {"Authorization": f"Bearer {full_key['token']}"}

                # 3. Bad inputs -> 400
                for bad in ({}, {"text": ""}, {"text": "   "}, {"text": 123}, "{not-json", {"text": "hi", "service": "badsvc"}):
                    code, _ = self._post_json(url, bad, headers=auth_hdr)
                    self.assertEqual(code, 400, f"Expected 400 for {bad!r}, got {code}")

                # 4. Success -> 200 with exact response schema & code protection
                code, body = self._post_json(
                    url,
                    {"text": "Run `pytest` now", "service": "google", "target_lang": "zh-CN"},
                    headers=auth_hdr,
                )
                self.assertEqual(code, 200)
                self.assertEqual(
                    set(body.keys()),
                    {"text", "translated_text", "service", "model", "target_lang", "cached", "protected_blocks"},
                )
                self.assertEqual(body["text"], "Run `pytest` now")
                self.assertIn("`pytest`", body["translated_text"])
                self.assertEqual(body["service"], "google")
                self.assertEqual(body["target_lang"], "zh-CN")
                self.assertFalse(body["cached"])
                self.assertEqual(body["protected_blocks"], 1)

                # Second identical call returns cached=True
                code2, body2 = self._post_json(
                    url,
                    {"text": "Run `pytest` now", "service": "google", "target_lang": "zh-CN"},
                    headers=auth_hdr,
                )
                self.assertEqual(code2, 200)
                self.assertTrue(body2["cached"])

                # 5. Upstream translation failure -> 502
                mode[0] = "429"
                code_err, err_body = self._post_json(
                    url,
                    {"text": "Uncached text", "service": "google", "target_lang": "zh-CN"},
                    headers=auth_hdr,
                )
                self.assertEqual(code_err, 502)
                self.assertIn("error", err_body)

    def test_gateway_translate_remote_data_false_returns_403(self) -> None:
        (self.workspace / ".fom" / "config.toml").write_text(
            "[access]\nremote_data = false\n",
            encoding="utf-8",
        )
        with SpineGateway(
            host="127.0.0.1",
            port=0,
            root=self.workspace,
            global_dir=self.global_home,
            require_auth=False,
        ) as gw:
            url = f"{gw.base_url}/fom/translate"
            for svc in ("bing", "google"):
                code, body = self._post_json(url, {"text": "Secret text", "service": svc})
                self.assertEqual(code, 403, f"Expected 403 for {svc}, got {code}: {body}")

    def test_gateway_translate_redacts_secrets_for_google_outbound(self) -> None:
        secret = "sk-GatewayGoogleSecret99887766"
        seen_queries: list[str] = []

        def handle_google(method, path, headers, raw_body, _h):
            q = parse_qs(urlparse(path).query).get("q", [""])[0]
            seen_queries.append(q)
            return (200, "application/json", [[["译: " + q, q, None, None, 10]], None, "en"])

        with _LocalMockServer(handle_google) as mock_g:
            translator = TranslationRouter(
                workspace_root=self.workspace,
                global_home=self.global_home,
                google_translate_url=f"{mock_g.base_url}/translate_a/single",
            )
            with SpineGateway(
                host="127.0.0.1",
                port=0,
                root=self.workspace,
                global_dir=self.global_home,
                require_auth=False,
                translator=translator,
            ) as gw:
                code, body = self._post_json(
                    f"{gw.base_url}/fom/translate",
                    {"text": f"Check {secret} immediately", "service": "google", "target_lang": "zh-CN"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(len(seen_queries), 1)
                self.assertNotIn(secret, seen_queries[0])
                self.assertIn(secret, body["translated_text"])


if __name__ == "__main__":
    unittest.main()
