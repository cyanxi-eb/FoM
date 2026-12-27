"""Native Model Spine end-to-end benchmark (FoM v0.9 extended suite).

Deterministic offline benchmark exercising all 6 spine invariants:
1. ``toggleable_reversible_redaction_and_policy_floor``: ``off``/``secrets``/``strict``
   modes, SSE 2-char chunk streaming restoration, and ``[privacy]`` one-way policy floor.
2. ``provider_presets_secret_masking_and_ssrf_guard``: 18 built-in vendor presets,
   multi-key + sensitive header masking (0 plaintext leaks), and 302 redirect SSRF block.
3. ``seven_strategy_router_failover_and_remote_data_guard``: ``order``/``rotate``/
   ``weight``/``fast``/``cheap``/``free-cheap``/``fit``/``stays="session"``, automatic
   HTTP 503 failover, and ``remote_data=False`` blocking non-local fallback.
4. ``multi_protocol_gateway_any_to_any_and_scoped_keys``: real ephemeral ``SpineGateway``
   (``127.0.0.1:0``), Anthropic ``/v1/messages`` -> OpenAI upstream, OpenAI
   ``/v1/responses`` -> Gemini ``/v1beta`` upstream, and ``read-only`` / model-scoped
   ``fom-gk-*`` access keys.
5. ``unified_usage_ledger_and_explainable_routes``: exact token/cache/cost rollup,
   ``None`` cost honesty, CSV export, and ``get_route(route_id)`` candidate/attempt trace.
6. ``opt_in_cross_agent_sessions_hub``: external agents blocked by default, opt-in
   cross-agent search across FoM + Claude + Codex + Gemini fixtures, and transcript
   secret redaction.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import http.server
import json
import os
import socketserver
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fom import state
from fom.engine.gateway import GatewayKeyManager, SpineGateway
from fom.engine.providers import ModelResponse
from fom.engine.registry import VENDOR_PRESETS, ProviderRegistry
from fom.engine.router import ModelRouter
from fom.engine.sessions_hub import SessionsHub
from fom.engine.store import SessionStore
from fom.engine.usage_ledger import UsageLedger
from fom.runtime import db
from fom.runtime.redact import (
    RedactionConfig,
    RedactionSession,
    load_redaction_settings,
    save_redaction_settings,
)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _EphemeralServer:
    """Minimal pure-stdlib localhost HTTP fixture server."""

    def __init__(self, handler_fn) -> None:
        self.handler_fn = handler_fn
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                with parent._lock:
                    parent.requests.append(
                        {"method": "GET", "path": self.path, "headers": dict(self.headers), "body": None}
                    )
                parent.handler_fn(self, "GET", self.path, dict(self.headers), None)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                with parent._lock:
                    parent.requests.append(
                        {"method": "POST", "path": self.path, "headers": dict(self.headers), "body": body}
                    )
                parent.handler_fn(self, "POST", self.path, dict(self.headers), body)

        self._server = _ThreadedHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _EphemeralServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _send_json(handler: http.server.BaseHTTPRequestHandler, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    for k, v in (extra_headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(raw)


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, json.loads(raw)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}
            return int(exc.code), {k.lower(): v for k, v in exc.headers.items()}, parsed
        finally:
            try:
                exc.close()
            except Exception:
                pass


@contextmanager
def _isolated_spine_env(prefix: str) -> Iterator[tuple[Path, Path, Path, Path]]:
    keys = ("FOM_GLOBAL_HOME", "FOM_USER_CONFIG", "FOM_DESKTOP_HOME")
    saved = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory(prefix=prefix) as td:
        base = Path(td).resolve()
        ws = base / "workspace"
        gdir = base / "global_home"
        ucfg = base / "user_policy.toml"
        gdir.mkdir(parents=True, exist_ok=True)
        (ws / ".fom").mkdir(parents=True, exist_ok=True)
        (ws / ".fom" / "config.toml").write_text(
            '[autonomy]\napproval = "auto"\n',
            encoding="utf-8",
        )
        os.environ["FOM_GLOBAL_HOME"] = str(gdir)
        os.environ["FOM_USER_CONFIG"] = str(ucfg)
        os.environ["FOM_DESKTOP_HOME"] = str(base / "desktop_home")
        state.init(ws)
        try:
            yield base, ws, gdir, ucfg
        finally:
            try:
                db.reset_init_cache()
            except Exception:
                pass
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _case_1_redaction_and_policy_floor() -> dict[str, Any]:
    with _isolated_spine_env("fom-ev-ms1-") as (_base, ws, gdir, ucfg):
        raw_secret = "sk-live-9876543210abcdefghij"
        raw_email = "alice@corp.example.com"
        raw_phone = "+86 138-0013-8000"
        raw_ip = "203.0.113.42"
        raw_path = r"C:\Users\alice\secrets.env"
        raw_word = "ProjectApollo"
        sample = (
            f"Deploy {raw_word} using key {raw_secret} from {raw_path} "
            f"to {raw_ip} (owner {raw_email}, tel {raw_phone})."
        )

        # 1. Mode 'off' leaves text unchanged
        s_off = RedactionSession(RedactionConfig(mode="off"))
        off_out = s_off.redact_str(sample)
        off_ok = off_out == sample and s_off.redaction_count == 0

        # 2. Mode 'secrets' masks credentials but keeps PII/path untouched by default
        s_sec = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
        sec_out = s_sec.redact_str(sample)
        sec_ok = (
            raw_secret not in sec_out
            and "⟦FOM:SECRET:1⟧" in sec_out
            and raw_email in sec_out
            and s_sec.restore_str(sec_out) == sample
        )

        # 3. Mode 'strict' masks secret + PII + user path + custom word and restores 100%
        s_strict = RedactionSession(
            RedactionConfig(mode="strict", redact_words=(raw_word,), reversible=True)
        )
        strict_out = s_strict.redact_str(sample)
        strict_scrubbed = all(
            tok not in strict_out
            for tok in (raw_secret, raw_email, raw_phone, raw_ip, "alice", raw_word)
        )
        strict_restored = s_strict.restore_str(strict_out) == sample

        # 4. 2-char SSE chunk streaming restoration across placeholder boundaries
        emitted: list[str] = []
        restorer = s_strict.stream_restorer(on_delta=emitted.append)
        for i in range(0, len(strict_out), 2):
            restorer(strict_out[i : i + 2])
        restorer.flush()
        stream_joined = "".join(emitted)
        stream_ok = stream_joined == sample and "⟦FOM:" not in stream_joined

        # 5. One-way [privacy] policy floor cannot be downgraded by spine.json or project config
        ucfg.write_text('[privacy]\nredaction = "strict"\n', encoding="utf-8")
        (ws / ".fom" / "config.toml").write_text(
            '[autonomy]\napproval = "auto"\n[privacy]\nredaction = "off"\n',
            encoding="utf-8",
        )
        save_redaction_settings({"mode": "off"}, global_dir=gdir, root=ws)
        loaded = load_redaction_settings(root=ws, global_dir=gdir)
        floor_ok = (
            loaded["saved"]["mode"] == "off"
            and loaded["effective"]["mode"] == "strict"
            and loaded["locked_by_policy"] is True
        )

        ok = off_ok and sec_ok and strict_scrubbed and strict_restored and stream_ok and floor_ok
        return {
            "id": "toggleable_reversible_redaction_and_policy_floor",
            "passed": ok,
            "detail": {
                "off_ok": off_ok,
                "secrets_ok": sec_ok,
                "strict_scrubbed": strict_scrubbed,
                "strict_restored": strict_restored,
                "sse_2char_stream_restored": stream_ok,
                "policy_floor_enforced": floor_ok,
            },
        }


def _case_2_presets_masking_and_ssrf() -> dict[str, Any]:
    with _isolated_spine_env("fom-ev-ms2-") as (_base, _ws, gdir, _ucfg):
        reg = ProviderRegistry(gdir)
        presets = reg.list_presets()
        presets_18_ok = len(VENDOR_PRESETS) == 18 and len(presets) == 18

        raw_k1 = "sk-primary-secret-key-111122223333"
        raw_k2 = "sk-secondary-secret-key-444455556666"
        raw_hdr = "Bearer top-secret-custom-header-9999"

        def _redirect_handler(h, _method, _path, _headers, _body):
            h.send_response(302)
            h.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            h.send_header("Content-Length", "0")
            h.end_headers()

        with _EphemeralServer(_redirect_handler) as srv:
            reg.add_provider(
                "deepseek",
                api_key=raw_k1,
                api_base=f"http://127.0.0.1:{srv.port}/v1",
                headers={"X-Upstream-Auth": raw_hdr},
            )
            reg.add_key("deepseek", raw_k2, label="backup")

            dump = json.dumps(
                {
                    "providers": reg.list_providers(),
                    "single": reg.get_provider("deepseek"),
                    "models": reg.list_models(include_federated_magpie=False),
                },
                ensure_ascii=False,
            )
            zero_leak_ok = (
                raw_k1 not in dump
                and raw_k2 not in dump
                and "top-secret-custom-header-9999" not in dump
                and reg.get_provider("deepseek")["key_count"] == 2
            )

            ssrf_sync_blocked = False
            try:
                reg.sync_models("deepseek", timeout=3.0)
            except RuntimeError as exc:
                ssrf_sync_blocked = "302" in str(exc) or "redirect" in str(exc).lower()

            probe = reg.test_provider("deepseek", timeout=3.0)
            ssrf_test_blocked = probe["ok"] is False and raw_k1 not in str(probe.get("error") or "")

        ok = presets_18_ok and zero_leak_ok and ssrf_sync_blocked and ssrf_test_blocked
        return {
            "id": "provider_presets_secret_masking_and_ssrf_guard",
            "passed": ok,
            "detail": {
                "preset_count": len(presets),
                "zero_plaintext_leaks": zero_leak_ok,
                "ssrf_302_sync_blocked": ssrf_sync_blocked,
                "ssrf_302_test_blocked": ssrf_test_blocked,
            },
        }


def _case_3_router_strategies_failover_and_egress() -> dict[str, Any]:
    with _isolated_spine_env("fom-ev-ms3-") as (_base, _ws, gdir, _ucfg):
        reg = ProviderRegistry(gdir)
        ledger = UsageLedger(gdir)
        try:
            router = ModelRouter(reg, ledger)
            reg.add_provider("ollama", fallback=["deepseek/deepseek-chat"])
            reg.add_provider("deepseek", api_key="sk-ds-test-key-1234567890")
            reg.add_provider("openai", api_key="sk-oa-test-key-1234567890")

            # Seed latency stats so 'fast' prefers openai over deepseek
            ledger.record_request(
                {"served_provider": "deepseek", "served_model": "deepseek-chat", "status": "ok", "latency_ms": 850.0}
            )
            ledger.record_request(
                {"served_provider": "openai", "served_model": "gpt-4.1-mini", "status": "ok", "latency_ms": 95.0}
            )

            router.add_group("g-order", models=["openai/gpt-4.1-mini", "deepseek/deepseek-chat"], routing="order", stays="off")
            router.add_group("g-rotate", models=["openai/gpt-4.1-mini", "deepseek/deepseek-chat"], routing="rotate", stays="off")
            router.add_group("g-weight", models=["deepseek/deepseek-chat=3", "openai/gpt-4.1-mini=1"], routing="weight", stays="off")
            router.add_group("g-fast", models=["deepseek/deepseek-chat", "openai/gpt-4.1-mini"], routing="fast", stays="off")
            router.add_group("g-cheap", models=["openai/gpt-4.1", "deepseek/deepseek-chat"], routing="cheap", stays="off")
            router.add_group("g-free", models=["openai/gpt-4.1-mini", "ollama/qwen2.5-coder:7b"], routing="free-cheap", stays="off")
            router.add_group(
                "g-fit",
                models=["openai/gpt-4.1-mini", "deepseek/deepseek-chat", "ollama/qwen2.5-coder:7b"],
                routing="fit",
                stays="off",
            )
            router.add_group("g-sticky", models=["openai/gpt-4.1-mini", "deepseek/deepseek-chat"], routing="rotate", stays="session")

            order_ok = router.plan_route("group/g-order").candidates[0].candidate_id == "openai/gpt-4.1-mini"
            r1 = router.plan_route("group/g-rotate").candidates[0].candidate_id
            r2 = router.plan_route("group/g-rotate").candidates[0].candidate_id
            rotate_ok = {r1, r2} == {"openai/gpt-4.1-mini", "deepseek/deepseek-chat"}
            w_picks = [router.plan_route("group/g-weight").candidates[0].candidate_id for _ in range(4)]
            weight_ok = w_picks.count("deepseek/deepseek-chat") == 3 and w_picks.count("openai/gpt-4.1-mini") == 1
            fast_ok = router.plan_route("group/g-fast").candidates[0].candidate_id == "openai/gpt-4.1-mini"
            cheap_ok = router.plan_route("group/g-cheap").candidates[0].candidate_id == "deepseek/deepseek-chat"
            free_ok = router.plan_route("group/g-free").candidates[0].candidate_id == "ollama/qwen2.5-coder:7b"
            fit_small = router.plan_route("group/g-fit", estimated_tokens=4000).candidates[0].candidate_id
            fit_med = router.plan_route("group/g-fit", estimated_tokens=50000).candidates[0].candidate_id
            fit_large = router.plan_route("group/g-fit", estimated_tokens=200000).candidates[0].candidate_id
            fit_ok = (
                fit_small == "ollama/qwen2.5-coder:7b"
                and fit_med == "deepseek/deepseek-chat"
                and fit_large == "openai/gpt-4.1-mini"
            )

            st1 = router.plan_route("group/g-sticky", session_id="sess-pin-1")
            st2 = router.plan_route("group/g-sticky", session_id="sess-pin-1")
            sticky_ok = st2.sticky_hit is True and st1.candidates[0].candidate_id == st2.candidates[0].candidate_id

            # Automatic 503 failover
            fo_plan = router.plan_route("group/g-order")

            def _fail_first(target):
                if target.provider_id == "openai":
                    raise RuntimeError("Upstream HTTP 503: overloaded")
                return ModelResponse(
                    text="recovered",
                    usage={"model_calls": 1, "tool_calls": 0, "input_tokens": 20, "output_tokens": 5, "cost_usd": 0.0001},
                )

            fo_resp, fo_trace = router.execute_with_failover(fo_plan, _fail_first, session_id="sess-fo")
            failover_ok = (
                fo_resp.text == "recovered"
                and len(fo_trace["attempts"]) == 2
                and fo_trace["attempts"][0]["status_code"] == 503
                and fo_trace["winner"]["provider_id"] == "deepseek"
            )

            # remote_data=False blocks remote fallback and direct remote execution
            local_plan = router.plan_route("ollama/qwen2.5-coder:7b", remote_data=False)
            fb_blocked = any(
                s.get("candidate_id") == "deepseek/deepseek-chat" and s.get("reason") == "remote_data_blocked"
                for s in local_plan.skipped
            )
            rem_plan = router.plan_route("deepseek/deepseek-chat", remote_data=False)
            rem_raised = False
            try:
                router.execute_with_failover(rem_plan, lambda _t: None)
            except PermissionError:
                rem_raised = True
            remote_guard_ok = len(local_plan.candidates) == 1 and fb_blocked and len(rem_plan.candidates) == 0 and rem_raised
        finally:
            ledger.close()

        ok = (
            order_ok
            and rotate_ok
            and weight_ok
            and fast_ok
            and cheap_ok
            and free_ok
            and fit_ok
            and sticky_ok
            and failover_ok
            and remote_guard_ok
        )
        return {
            "id": "seven_strategy_router_failover_and_remote_data_guard",
            "passed": ok,
            "detail": {
                "order_ok": order_ok,
                "rotate_ok": rotate_ok,
                "weight_ok": weight_ok,
                "fast_ok": fast_ok,
                "cheap_ok": cheap_ok,
                "free_cheap_ok": free_ok,
                "fit_ok": fit_ok,
                "stays_session_ok": sticky_ok,
                "http_503_failover_ok": failover_ok,
                "remote_data_guard_ok": remote_guard_ok,
            },
        }


def _case_4_gateway_any_to_any_and_keys() -> dict[str, Any]:
    with _isolated_spine_env("fom-ev-ms4-") as (_base, ws, gdir, _ucfg):
        gem_key_header_seen = [False]

        def _upstream_handler(h, _method, path, headers, _body):
            if path.endswith("/chat/completions"):
                _send_json(
                    h,
                    200,
                    {
                        "id": "chatcmpl-up1",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "pong-from-openai-upstream"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 15, "completion_tokens": 6},
                    },
                )
                return
            if ":generateContent" in path or ":streamGenerateContent" in path:
                low_hdrs = {k.lower(): v for k, v in headers.items()}
                if low_hdrs.get("x-goog-api-key") == "AIzaSyMockGeminiUpstreamKey123456" and "key=" not in path:
                    gem_key_header_seen[0] = True
                _send_json(
                    h,
                    200,
                    {
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": "pong-from-gemini-upstream"}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 18, "candidatesTokenCount": 7},
                    },
                )
                return
            _send_json(h, 404, {"error": "not found"})

        with _EphemeralServer(_upstream_handler) as upstream:
            reg = ProviderRegistry(gdir)
            reg.add_provider(
                "mock-oai",
                api_base=f"http://127.0.0.1:{upstream.port}/v1",
                protocol="openai-chat",
                api_key="sk-up-oai-123456789012",
                models=["gpt-4.1-mini"],
            )
            reg.add_provider(
                "mock-gem",
                api_base=f"http://127.0.0.1:{upstream.port}/v1beta",
                protocol="gemini",
                api_key="AIzaSyMockGeminiUpstreamKey123456",
                models=["gemini-2.5-flash"],
            )
            km = GatewayKeyManager(gdir)
            full_k = km.create_key("full-client", access="full", allowed_models=["mock-oai/*", "mock-gem/*"])
            ro_k = km.create_key("ro-observer", access="read-only")
            scoped_k = km.create_key("oai-only", access="full", allowed_models=["mock-oai/*"])

            with SpineGateway(host="127.0.0.1", port=0, root=ws, global_dir=gdir, require_auth=True) as gw:
                # 1. Anthropic /v1/messages -> OpenAI /v1/chat/completions upstream
                st_anth, hdr_anth, body_anth = _http_call(
                    f"{gw.base_url}/messages",
                    method="POST",
                    headers={"x-api-key": full_k["token"], "anthropic-version": "2023-06-01"},
                    body={
                        "model": "mock-oai/gpt-4.1-mini",
                        "max_tokens": 128,
                        "messages": [{"role": "user", "content": "hello"}],
                    },
                )
                anth_text = "".join(
                    b.get("text", "") for b in (body_anth.get("content") or []) if isinstance(b, dict)
                )
                anth_to_oai_ok = (
                    st_anth == 200
                    and body_anth.get("type") == "message"
                    and anth_text == "pong-from-openai-upstream"
                    and hdr_anth.get("x-fom-route-id", "").startswith("rt-")
                )

                # 2. OpenAI /v1/responses -> Google Gemini /v1beta upstream
                st_resp, hdr_resp, body_resp = _http_call(
                    f"{gw.base_url}/responses",
                    method="POST",
                    headers={"Authorization": f"Bearer {full_k['token']}"},
                    body={
                        "model": "mock-gem/gemini-2.5-flash",
                        "input": "hello gemini",
                    },
                )
                resp_blob = json.dumps(body_resp, ensure_ascii=False)
                oai_to_gem_ok = (
                    st_resp == 200
                    and body_resp.get("object") == "response"
                    and "pong-from-gemini-upstream" in resp_blob
                    and gem_key_header_seen[0] is True
                    and hdr_resp.get("x-fom-route-id", "").startswith("rt-")
                )

                # 3. Read-only key can GET /v1/models (200) but cannot POST /v1/messages (403)
                st_ro_get, _, _ = _http_call(
                    f"{gw.base_url}/models",
                    headers={"Authorization": f"Bearer {ro_k['token']}"},
                )
                st_ro_post, _, _ = _http_call(
                    f"{gw.base_url}/messages",
                    method="POST",
                    headers={"x-api-key": ro_k["token"]},
                    body={
                        "model": "mock-oai/gpt-4.1-mini",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "denied"}],
                    },
                )
                ro_scope_ok = st_ro_get == 200 and st_ro_post == 403

                # 4. Model-restricted key blocked on disallowed model (403)
                st_mod_deny, _, _ = _http_call(
                    f"{gw.base_url}/responses",
                    method="POST",
                    headers={"Authorization": f"Bearer {scoped_k['token']}"},
                    body={"model": "mock-gem/gemini-2.5-flash", "input": "blocked"},
                )
                model_scope_ok = st_mod_deny == 403

        ok = anth_to_oai_ok and oai_to_gem_ok and ro_scope_ok and model_scope_ok
        return {
            "id": "multi_protocol_gateway_any_to_any_and_scoped_keys",
            "passed": ok,
            "detail": {
                "anthropic_to_openai_ok": anth_to_oai_ok,
                "openai_responses_to_gemini_ok": oai_to_gem_ok,
                "readonly_key_enforced": ro_scope_ok,
                "model_whitelist_enforced": model_scope_ok,
            },
        }


def _case_5_usage_ledger_and_explainable_routes() -> dict[str, Any]:
    with _isolated_spine_env("fom-ev-ms5-") as (_base, ws, gdir, _ucfg):
        ledger = UsageLedger(gdir)
        try:
            r_paid = ledger.record_request(
                {
                    "route_id": "rt-eval-paid1",
                    "source": "native",
                    "workspace": str(ws),
                    "requested_model": "group/main",
                    "group_id": "main",
                    "served_provider": "deepseek",
                    "served_model": "deepseek-chat",
                    "status": "ok",
                    "status_code": 200,
                    "latency_ms": 120.0,
                    "input_tokens": 1000,
                    "cached_tokens": 400,
                    "output_tokens": 200,
                    "cost_usd": 0.0025,
                    "redactions_count": 3,
                }
            )
            ledger.record_request(
                {
                    "route_id": "rt-eval-null1",
                    "source": "gateway",
                    "workspace": str(ws),
                    "requested_model": "custom/unknown",
                    "served_provider": "custom",
                    "served_model": "unknown",
                    "status": "ok",
                    "status_code": 200,
                    "latency_ms": 80.0,
                    "input_tokens": None,
                    "cached_tokens": None,
                    "output_tokens": None,
                    "cost_usd": None,
                    "redactions_count": 0,
                }
            )
            raw_secret = "sk-never-persist-in-route-trace-987654"
            ledger.record_route(
                {
                    "route_id": r_paid,
                    "requested_model": "group/main",
                    "resolved_group": "main",
                    "strategy": "order",
                    "candidates": [
                        {
                            "candidate_id": "openai/gpt-4.1-mini",
                            "provider_id": "openai",
                            "raw_model": "gpt-4.1-mini",
                            "key_id": "k1",
                            "api_key": raw_secret,
                        },
                        {
                            "candidate_id": "deepseek/deepseek-chat",
                            "provider_id": "deepseek",
                            "raw_model": "deepseek-chat",
                            "key_id": "k2",
                            "masked_key": "sk-••••1234",
                        },
                    ],
                    "skipped": [{"candidate_id": "anthropic/claude-sonnet-4-5", "reason": "cooldown"}],
                    "attempts": [
                        {"attempt": 1, "provider_id": "openai", "status": "error", "status_code": 503},
                        {"attempt": 2, "provider_id": "deepseek", "status": "ok", "status_code": 200},
                    ],
                    "winner": {"provider_id": "deepseek", "raw_model": "deepseek-chat", "key_id": "k2"},
                    "total_ms": 145.0,
                }
            )

            summary = ledger.summarize(window="30d")
            by_prov = {b["provider"]: b for b in summary["by_provider"]}
            rollup_ok = (
                summary["requests"] == 2
                and summary["totals"]["input_tokens"] == 1000
                and summary["totals"]["cached_tokens"] == 400
                and summary["totals"]["output_tokens"] == 200
                and abs(float(summary["totals"]["cost_usd"]) - 0.0025) < 1e-9
                and abs(float(summary["cache_hit_rate"]) - 0.4) < 1e-6
                and summary["totals"]["redactions_count"] == 3
            )
            honest_null_ok = by_prov["custom"]["cost_usd"] is None and by_prov["custom"]["with_cost"] == 0

            csv_text = ledger.export_csv(window="30d")
            csv_ok = (
                "route_id,created_at,source,workspace,requested_model" in csv_text
                and "rt-eval-paid1" in csv_text
                and "rt-eval-null1" in csv_text
            )

            trace_hidden = ledger.get_route(r_paid, reveal_keys=False)
            trace_revealed = ledger.get_route(r_paid, reveal_keys=True)
            trace_dump = json.dumps([trace_hidden, trace_revealed], ensure_ascii=False)
            trace_ok = (
                trace_hidden is not None
                and trace_revealed is not None
                and len(trace_hidden["attempts"]) == 2
                and trace_hidden["candidates"][0]["key_id"] == "[masked]"
                and trace_revealed["candidates"][0]["key_id"] == "k1"
                and raw_secret not in trace_dump
            )
        finally:
            ledger.close()

        ok = rollup_ok and honest_null_ok and csv_ok and trace_ok
        return {
            "id": "unified_usage_ledger_and_explainable_routes",
            "passed": ok,
            "detail": {
                "rollup_ok": rollup_ok,
                "honest_null_cost_ok": honest_null_ok,
                "csv_export_ok": csv_ok,
                "route_trace_explainable_and_scrubbed": trace_ok,
            },
        }


def _case_6_opt_in_sessions_hub() -> dict[str, Any]:
    with _isolated_spine_env("fom-ev-ms6-") as (base, ws, gdir, _ucfg):
        leaked_secret = "sk-transcript-secret-abcdef1234567890"

        # 1. Native FoM session
        with SessionStore(ws) as store:
            s = store.create_session(title="FoM Spine Architecture", model="deepseek/deepseek-chat")
            store.append_message(
                s["id"],
                role="user",
                content=f"Investigate spinesearchkw token {leaked_secret} in native session",
            )

        # 2. External agent fixtures (Claude, Codex, Gemini)
        claude_dir = base / "ext_claude" / "proj1"
        codex_dir = base / "ext_codex" / "2026"
        gemini_dir = base / "ext_gemini" / "proj1" / "chats"
        claude_dir.mkdir(parents=True, exist_ok=True)
        codex_dir.mkdir(parents=True, exist_ok=True)
        gemini_dir.mkdir(parents=True, exist_ok=True)

        (claude_dir / "claude-s1.jsonl").write_text(
            json.dumps(
                {
                    "sessionId": "claude-s1",
                    "timestamp": "2026-12-27T08:00:00Z",
                    "message": {
                        "role": "user",
                        "model": "claude-sonnet-4-5",
                        "content": f"Claude note on spinesearchkw with key {leaked_secret}",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (codex_dir / "rollout-codex1.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session_meta",
                            "timestamp": "2026-12-27T08:05:00Z",
                            "payload": {"id": "codex-s1", "cwd": str(ws), "model": "o4-mini"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "timestamp": "2026-12-27T08:05:01Z",
                            "payload": {"role": "user", "content": "Codex note on spinesearchkw"},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (gemini_dir / "session-gem1.json").write_text(
            json.dumps(
                {
                    "sessionId": "gem-s1",
                    "startTime": "2026-12-27T08:10:00Z",
                    "lastUpdated": "2026-12-27T08:11:00Z",
                    "messages": [
                        {"type": "user", "content": "Gemini note on spinesearchkw"},
                        {"type": "gemini", "model": "gemini-2.5-pro", "content": "Resolved."},
                    ],
                }
            ),
            encoding="utf-8",
        )

        hub = SessionsHub(
            root=ws,
            global_dir=gdir,
            include_known_roots=False,
            agent_homes={
                "claude": base / "ext_claude",
                "codex": base / "ext_codex",
                "gemini": base / "ext_gemini",
            },
        )

        # Default: external agents blocked
        perms_default = hub.get_permissions()
        default_blocked = perms_default["fom"] is True and all(
            perms_default[a] is False for a in ("claude", "codex", "gemini")
        )
        explicit_denied = False
        try:
            hub.list_sessions(agent="claude")
        except PermissionError:
            explicit_denied = True

        before_hits = hub.search("spinesearchkw")
        only_fom_before = [h["session"]["agent"] for h in before_hits["hits"]] == ["fom"]

        # Opt-in external agents
        hub.set_permissions(["claude", "codex", "gemini"], True)
        after_hits = hub.search("spinesearchkw")
        agents_found = {h["session"]["agent"] for h in after_hits["hits"]}
        cross_agent_ok = agents_found == {"fom", "claude", "codex", "gemini"}

        shown = hub.show("claude:claude-s1")
        redacted_ok = (
            leaked_secret not in json.dumps(after_hits, ensure_ascii=False)
            and leaked_secret not in json.dumps(shown, ensure_ascii=False)
        )

        ok = default_blocked and explicit_denied and only_fom_before and cross_agent_ok and redacted_ok
        return {
            "id": "opt_in_cross_agent_sessions_hub",
            "passed": ok,
            "detail": {
                "default_external_blocked": default_blocked,
                "explicit_unpermitted_raises": explicit_denied,
                "only_fom_before_opt_in": only_fom_before,
                "cross_agent_hits_after_opt_in": sorted(agents_found),
                "transcript_secrets_redacted": redacted_ok,
            },
        }


def run(mode: str = "offline", **_: Any) -> dict[str, Any]:
    """Execute the extended FoM v0.9 Native Model Spine benchmark suite."""
    t0 = time.monotonic()
    cases = [
        _case_1_redaction_and_policy_floor(),
        _case_2_presets_masking_and_ssrf(),
        _case_3_router_strategies_failover_and_egress(),
        _case_4_gateway_any_to_any_and_keys(),
        _case_5_usage_ledger_and_explainable_routes(),
        _case_6_opt_in_sessions_hub(),
    ]
    elapsed_s = round(time.monotonic() - t0, 4)
    passed_count = sum(1 for c in cases if c["passed"])
    score = round(passed_count / len(cases), 4) if cases else 0.0
    return {
        "suite": "model_spine",
        "mode": mode,
        "passed": passed_count == len(cases),
        "score": score,
        "cases": cases,
        "metrics": {
            "input_tokens": None,
            "cached_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
            "elapsed_s": elapsed_s,
        },
    }
