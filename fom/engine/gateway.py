"""Embedded multi-protocol loopback/LAN model gateway and scoped key manager.

Pure Python 3.11+ standard library implementation for FoM v0.9 Native Model Spine.
Provides:
- Scoped gateway access keys (:class:`GatewayKeyManager`) persisted as SHA-256 hashes
  and masked prefixes in ``<global_home>/spine.json['gateway_keys']`` (zero plaintext
  tokens on disk).
- Any-to-any protocol translation across OpenAI Chat (``/v1/chat/completions``),
  OpenAI Responses (``/v1/responses``), Anthropic Messages (``/v1/messages``), and
  upstream Google Gemini (``/v1beta``) in both ``stream=False`` JSON and real-time
  ``stream=True`` SSE modes.
- Pre-first-token failover via :class:`ModelRouter`, per-request reversible outbound
  redaction via :class:`RedactionSession`, per-key concurrency/budget/model/TTL
  enforcement, and loopback/LAN fail-closed authentication.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import hmac
import http.server
import json
import math
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fom import policy
from fom.engine.providers import ModelResponse, ProviderClient
from fom.engine.registry import (
    NoRedirectHandler,
    ProviderRegistry,
    get_global_home,
    read_spine_config,
    update_spine_config,
)
from fom.engine.router import ModelRouter, RouteTarget, _extract_http_status
from fom.engine.translator import TranslationError, TranslationRouter, load_translation_config
from fom.engine.usage_ledger import UsageLedger
from fom.runtime.db import atomic_write_json, now_iso, read_json
from fom.runtime.guard import DEFAULT_LOCAL_PREFIXES
from fom.runtime.redact import (
    RedactionSession,
    load_redaction_settings,
    mask_secret,
    redact_text,
)

DEFAULT_GATEWAY_HOST = "127.0.0.1"
DEFAULT_GATEWAY_PORT = 3426
GATEWAY_KEY_ACCESS_MODES = ("full", "read-only")
MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024
_NATIVE_ENDPOINTS = ["/v1/chat/completions", "/v1/responses", "/v1/messages"]
_THINK_BUDGET_LOW = 1024
_THINK_BUDGET_MED = 4096


class GatewayHTTPError(Exception):
    """Structured HTTP error raised during gateway auth, routing, or payload parsing."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = str(message)
        self.error_type = str(error_type)
        self.headers = dict(headers or {})


def _is_loopback_host(host: str) -> bool:
    """Return ``True`` strictly for local loopback bind addresses."""
    cleaned = str(host or "").strip().strip("[]").lower()
    return cleaned in ("127.0.0.1", "localhost", "::1")


def gateway_state_path(global_dir: Path | str | None = None) -> Path:
    """Return ``<global_home>/gateway.json``."""
    return get_global_home(global_dir) / "gateway.json"


def _validate_positive_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a positive number or None")
    f = float(value)
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError(f"{field_name} must be > 0")
    return f


def _validate_positive_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer or None")
    return int(value)


def _normalize_allowed_models(allowed_models: list[str] | None) -> list[str]:
    if allowed_models is None:
        return ["all"]
    if not isinstance(allowed_models, list):
        raise ValueError("allowed_models must be a list of model/glob strings")
    cleaned = [str(item).strip() for item in allowed_models if str(item).strip()]
    return cleaned or ["all"]


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Scoped Gateway Key Manager
# ---------------------------------------------------------------------------


class GatewayKeyManager:
    """Manage scoped ``fom-gk-*`` access keys in ``<global_home>/spine.json['gateway_keys']``.

    Plaintext tokens are never persisted to disk; only ``token_sha256`` and
    ``masked`` are stored.
    """

    def __init__(self, global_dir: Path | str | None = None) -> None:
        self.global_dir = get_global_home(global_dir)

    @staticmethod
    def _extract_records(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
        raw = cfg.get("gateway_keys")
        out: dict[str, dict[str, Any]] = {}
        if isinstance(raw, dict):
            for kid, rec in raw.items():
                if isinstance(rec, dict):
                    eff_id = str(rec.get("id") or kid).strip()
                    if eff_id:
                        cp = copy.deepcopy(rec)
                        cp["id"] = eff_id
                        out[eff_id] = cp
        elif isinstance(raw, list):
            for rec in raw:
                if isinstance(rec, dict) and rec.get("id"):
                    eff_id = str(rec["id"]).strip()
                    if eff_id:
                        out[eff_id] = copy.deepcopy(rec)
        return out

    @staticmethod
    def _to_public_key(rec: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(rec["id"]),
            "name": str(rec.get("name") or rec["id"]),
            "masked": str(rec.get("masked") or ""),
            "access": str(rec.get("access") or "full"),
            "allowed_models": list(rec.get("allowed_models") or ["all"]),
            "max_usd": rec.get("max_usd"),
            "max_tokens": rec.get("max_tokens"),
            "max_concurrency": rec.get("max_concurrency"),
            "expires_at": rec.get("expires_at"),
            "enabled": bool(rec.get("enabled", True)),
            "created_at": str(rec.get("created_at") or ""),
        }

    def list_keys(self) -> list[dict[str, Any]]:
        """Return public views of all configured gateway keys (never hashes or raw tokens)."""
        cfg = read_spine_config(self.global_dir)
        records = self._extract_records(cfg)
        return [self._to_public_key(rec) for rec in records.values()]

    def get_key(self, key_id: str) -> dict[str, Any] | None:
        kid = str(key_id or "").strip()
        if not kid:
            return None
        cfg = read_spine_config(self.global_dir)
        rec = self._extract_records(cfg).get(kid)
        return self._to_public_key(rec) if rec is not None else None

    def has_enabled_keys(self) -> bool:
        return any(k["enabled"] for k in self.list_keys())

    def create_key(
        self,
        name: str,
        *,
        access: str = "full",
        allowed_models: list[str] | None = None,
        max_usd: float | None = None,
        max_tokens: int | None = None,
        max_concurrency: int | None = None,
        ttl_seconds: float | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Issue a new ``fom-gk-*`` key, returning ``token`` once and storing only SHA-256."""
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Gateway key name is required")
        if access not in GATEWAY_KEY_ACCESS_MODES:
            raise ValueError(
                f"Invalid access mode {access!r}; expected one of {GATEWAY_KEY_ACCESS_MODES}"
            )
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")

        clean_models = _normalize_allowed_models(allowed_models)
        clean_usd = _validate_positive_float(max_usd, "max_usd")
        clean_tokens = _validate_positive_int(max_tokens, "max_tokens")
        clean_conc = _validate_positive_int(max_concurrency, "max_concurrency")
        clean_ttl = _validate_positive_float(ttl_seconds, "ttl_seconds")
        expires_at = round(time.time() + clean_ttl, 3) if clean_ttl is not None else None

        raw_token = "fom-gk-" + secrets.token_urlsafe(24)
        token_sha256 = _hash_token(raw_token)
        masked = mask_secret(raw_token)
        created_at = now_iso()

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            records = self._extract_records(cfg)
            key_id = f"gk-{uuid.uuid4().hex[:8]}"
            while key_id in records:
                key_id = f"gk-{uuid.uuid4().hex[:8]}"
            rec: dict[str, Any] = {
                "id": key_id,
                "name": clean_name,
                "masked": masked,
                "token_sha256": token_sha256,
                "access": access,
                "allowed_models": clean_models,
                "max_usd": clean_usd,
                "max_tokens": clean_tokens,
                "max_concurrency": clean_conc,
                "expires_at": expires_at,
                "enabled": enabled,
                "created_at": created_at,
            }
            records[key_id] = rec
            cfg["gateway_keys"] = records
            return self._to_public_key(rec)

        pub = update_spine_config(_mutate, self.global_dir)
        return {**pub, "token": raw_token}

    def rotate_key(self, key_id: str) -> dict[str, Any]:
        """Generate a new secret token for *key_id*, returning ``token`` once."""
        kid = str(key_id or "").strip()
        if not kid:
            raise KeyError("key_id is required")
        raw_token = "fom-gk-" + secrets.token_urlsafe(24)
        token_sha256 = _hash_token(raw_token)
        masked = mask_secret(raw_token)

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            records = self._extract_records(cfg)
            if kid not in records:
                raise KeyError(f"Unknown gateway key: {kid!r}")
            rec = records[kid]
            rec["token_sha256"] = token_sha256
            rec["masked"] = masked
            cfg["gateway_keys"] = records
            return self._to_public_key(rec)

        pub = update_spine_config(_mutate, self.global_dir)
        return {**pub, "token": raw_token}

    def update_key(self, key_id: str, **patch: Any) -> dict[str, Any]:
        """Update metadata or limits on *key_id* and return its public view."""
        kid = str(key_id or "").strip()
        if not kid:
            raise KeyError("key_id is required")
        allowed_fields = {
            "name",
            "access",
            "allowed_models",
            "max_usd",
            "max_tokens",
            "max_concurrency",
            "ttl_seconds",
            "expires_at",
            "enabled",
        }
        unknown = set(patch.keys()) - allowed_fields
        if unknown:
            raise ValueError(f"Unsupported gateway key update fields: {sorted(unknown)}")

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            records = self._extract_records(cfg)
            if kid not in records:
                raise KeyError(f"Unknown gateway key: {kid!r}")
            rec = records[kid]
            if "name" in patch:
                nm = str(patch["name"] or "").strip()
                if not nm:
                    raise ValueError("Gateway key name cannot be empty")
                rec["name"] = nm
            if "access" in patch:
                acc = str(patch["access"] or "")
                if acc not in GATEWAY_KEY_ACCESS_MODES:
                    raise ValueError(
                        f"Invalid access mode {acc!r}; expected one of {GATEWAY_KEY_ACCESS_MODES}"
                    )
                rec["access"] = acc
            if "allowed_models" in patch:
                rec["allowed_models"] = _normalize_allowed_models(patch["allowed_models"])
            if "max_usd" in patch:
                rec["max_usd"] = _validate_positive_float(patch["max_usd"], "max_usd")
            if "max_tokens" in patch:
                rec["max_tokens"] = _validate_positive_int(patch["max_tokens"], "max_tokens")
            if "max_concurrency" in patch:
                rec["max_concurrency"] = _validate_positive_int(
                    patch["max_concurrency"], "max_concurrency"
                )
            if "ttl_seconds" in patch:
                ttl = _validate_positive_float(patch["ttl_seconds"], "ttl_seconds")
                rec["expires_at"] = round(time.time() + ttl, 3) if ttl is not None else None
            if "expires_at" in patch:
                exp = patch["expires_at"]
                if exp is not None:
                    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(float(exp)):
                        raise ValueError("expires_at must be finite epoch seconds or None")
                    rec["expires_at"] = float(exp)
                else:
                    rec["expires_at"] = None
            if "enabled" in patch:
                if type(patch["enabled"]) is not bool:
                    raise ValueError("enabled must be a boolean")
                rec["enabled"] = patch["enabled"]
            cfg["gateway_keys"] = records
            return self._to_public_key(rec)

        return update_spine_config(_mutate, self.global_dir)

    def remove_key(self, key_id: str) -> bool:
        """Delete *key_id* from ``spine.json['gateway_keys']``."""
        kid = str(key_id or "").strip()
        if not kid:
            return False

        def _mutate(cfg: dict[str, Any]) -> bool:
            records = self._extract_records(cfg)
            if kid not in records:
                return False
            records.pop(kid, None)
            cfg["gateway_keys"] = records
            return True

        return bool(update_spine_config(_mutate, self.global_dir))

    def authenticate(
        self,
        raw_token: str | None,
        *,
        ledger: UsageLedger | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Verify *raw_token* in constant time and enforce enabled, TTL, and budget caps."""
        token = str(raw_token or "").strip()
        if not token:
            raise GatewayHTTPError(
                401,
                "Missing gateway API key",
                error_type="authentication_error",
            )
        cand_sha = _hash_token(token)
        cfg = read_spine_config(self.global_dir)
        records = self._extract_records(cfg)

        matched: dict[str, Any] | None = None
        for rec in records.values():
            stored_sha = str(rec.get("token_sha256") or "")
            if stored_sha and hmac.compare_digest(stored_sha, cand_sha):
                matched = rec

        if matched is None:
            raise GatewayHTTPError(
                401,
                "Invalid gateway API key",
                error_type="authentication_error",
            )
        if not bool(matched.get("enabled", True)):
            raise GatewayHTTPError(
                401,
                "Gateway API key is disabled",
                error_type="authentication_error",
            )

        ts = time.time() if now is None else float(now)
        expires_at = matched.get("expires_at")
        if expires_at is not None and ts >= float(expires_at):
            raise GatewayHTTPError(
                401,
                "Gateway API key has expired",
                error_type="authentication_error",
            )

        max_usd = matched.get("max_usd")
        max_tokens = matched.get("max_tokens")
        if ledger is not None and (max_usd is not None or max_tokens is not None):
            spend = ledger.spend_in_window(
                gateway_key_id=str(matched["id"]),
                window="all",
                now=ts,
            )
            if max_usd is not None and float(spend["cost_usd"]) >= float(max_usd):
                raise GatewayHTTPError(
                    429,
                    "gateway key budget exceeded",
                    error_type="rate_limit_error",
                )
            if max_tokens is not None and int(spend["tokens"]) >= int(max_tokens):
                raise GatewayHTTPError(
                    429,
                    "gateway key budget exceeded",
                    error_type="rate_limit_error",
                )

        return self._to_public_key(matched)


# ---------------------------------------------------------------------------
# 2. Inbound Protocol Normalization (OpenAI Chat / Responses / Anthropic)
# ---------------------------------------------------------------------------


def _normalize_http_image_block(block: dict[str, Any]) -> dict[str, Any]:
    """Convert any inbound HTTP image block into safe ``image_url`` form (forbidding local paths)."""
    if block.get("path"):
        raise GatewayHTTPError(400, "Local filesystem image paths are not permitted over HTTP")
    btype = str(block.get("type") or "")
    if btype == "image":
        src = block.get("source") if isinstance(block.get("source"), dict) else {}
        stype = str(src.get("type") or "")
        if stype == "base64" or src.get("data"):
            mt = str(src.get("media_type") or block.get("media_type") or "image/png").strip()
            data = str(src.get("data") or "").strip()
            return {"type": "image_url", "image_url": {"url": f"data:{mt};base64,{data}"}}
        if stype == "url" or src.get("url"):
            return {"type": "image_url", "image_url": {"url": str(src.get("url") or "").strip()}}
    if isinstance(block.get("image_url"), dict):
        url = str(block["image_url"].get("url") or "").strip()
        return {"type": "image_url", "image_url": {"url": url}}
    if isinstance(block.get("image_url"), str):
        return {"type": "image_url", "image_url": {"url": block["image_url"].strip()}}
    if block.get("url"):
        return {"type": "image_url", "image_url": {"url": str(block["url"]).strip()}}
    if block.get("data"):
        mt = str(block.get("media_type") or block.get("mime_type") or "image/png").strip()
        raw = str(block["data"]).strip()
        url = raw if raw.startswith("data:") else f"data:{mt};base64,{raw}"
        return {"type": "image_url", "image_url": {"url": url}}
    raise GatewayHTTPError(400, "Unsupported image block in request")


def _normalize_content(content: Any) -> tuple[str | list[dict[str, Any]], bool]:
    """Normalize string or content-block array into internal message content + ``has_image``."""
    if content is None:
        return "", False
    if isinstance(content, str):
        return content, False
    if not isinstance(content, list):
        return str(content), False

    blocks: list[dict[str, Any]] = []
    has_img = False
    for item in content:
        if isinstance(item, str):
            if item:
                blocks.append({"type": "text", "text": item})
        elif isinstance(item, dict):
            if item.get("path"):
                raise GatewayHTTPError(
                    400, "Local filesystem image paths are not permitted over HTTP"
                )
            btype = str(item.get("type") or "")
            if btype in ("text", "input_text", "output_text"):
                blocks.append({"type": "text", "text": str(item.get("text") or "")})
            elif btype in ("image", "image_url", "input_image"):
                blocks.append(_normalize_http_image_block(item))
                has_img = True
            elif "text" in item and btype not in ("thinking", "redacted_thinking"):
                blocks.append({"type": "text", "text": str(item.get("text") or "")})
    if not has_img:
        return "".join(b.get("text", "") for b in blocks if b.get("type") == "text"), False
    return blocks, True


def _normalize_tools(raw_tools: Any) -> list[dict[str, Any]] | None:
    if not raw_tools:
        return None
    if not isinstance(raw_tools, list):
        raise GatewayHTTPError(400, "'tools' must be a list")
    out: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, dict):
            continue
        fn = (
            item["function"]
            if item.get("type") == "function" and isinstance(item.get("function"), dict)
            else item
        )
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        desc = str(fn.get("description") or "")
        params = fn.get("parameters") or fn.get("input_schema") or {
            "type": "object",
            "properties": {},
        }
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": dict(params) if isinstance(params, dict) else {"type": "object", "properties": {}},
                },
            }
        )
    return out or None


def _args_to_json_str(raw_args: Any) -> str:
    if raw_args is None:
        return "{}"
    if isinstance(raw_args, str):
        s = raw_args.strip()
        return s if s else "{}"
    try:
        return json.dumps(raw_args, ensure_ascii=False)
    except TypeError:
        return "{}"


def _coerce_max_tokens(raw_val: Any, default: int = 4096) -> int:
    if raw_val is None:
        return default
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
        raise GatewayHTTPError(400, "max_tokens must be a positive integer")
    val = int(raw_val)
    if val <= 0:
        raise GatewayHTTPError(400, "max_tokens must be > 0")
    return val


def normalize_inbound_request(
    dialect: str,
    body: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, str, bool, str | None, int, bool]:
    """Parse inbound payload into ``(messages, tools, model, stream, effort, max_tokens, has_images)``."""
    if not isinstance(body, dict):
        raise GatewayHTTPError(400, "JSON request body must be an object")

    requested_model = str(body.get("model") or "").strip()
    if not requested_model:
        raise GatewayHTTPError(400, "'model' is required")
    stream = bool(body.get("stream", False))
    tools = _normalize_tools(body.get("tools") or body.get("functions"))
    messages: list[dict[str, Any]] = []
    has_images = False
    call_name_by_id: dict[str, str] = {}

    if dialect == "openai-chat":
        raw_msgs = body.get("messages")
        if not isinstance(raw_msgs, list) or not raw_msgs:
            raise GatewayHTTPError(400, "'messages' must be a non-empty list")
        effort_raw = body.get("reasoning_effort")
        if not effort_raw and isinstance(body.get("reasoning"), dict):
            effort_raw = body["reasoning"].get("effort")
        reasoning_effort = str(effort_raw).strip() if effort_raw else None
        max_tokens = _coerce_max_tokens(
            body.get("max_completion_tokens")
            if body.get("max_completion_tokens") is not None
            else body.get("max_tokens"),
            default=4096,
        )

        for idx, msg in enumerate(raw_msgs):
            if not isinstance(msg, dict):
                raise GatewayHTTPError(400, f"messages[{idx}] must be an object")
            role = str(msg.get("role") or "user").strip().lower()
            if role == "developer":
                role = "system"
            if role in ("tool", "function"):
                content_val, _ = _normalize_content(msg.get("content"))
                text_str = content_val if isinstance(content_val, str) else ""
                tc_id = str(msg.get("tool_call_id") or msg.get("name") or "")
                entry: dict[str, Any] = {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": text_str,
                }
                fn_name = str(msg.get("name") or call_name_by_id.get(tc_id) or "")
                if fn_name:
                    entry["tool_name"] = fn_name
                messages.append(entry)
            elif role == "assistant":
                content_val, img = _normalize_content(msg.get("content"))
                has_images = has_images or img
                text_str = content_val if isinstance(content_val, str) else ""
                tcs: list[dict[str, str]] = []
                for tc_i, tc in enumerate(msg.get("tool_calls") or []):
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                    cid = str(tc.get("id") or f"call_{tc_i}")
                    cname = str(fn.get("name") or "")
                    if cid and cname:
                        call_name_by_id[cid] = cname
                    tcs.append(
                        {
                            "id": cid,
                            "name": cname,
                            "arguments_json": _args_to_json_str(
                                fn.get("arguments")
                                if "arguments" in fn
                                else fn.get("arguments_json")
                            ),
                        }
                    )
                if not tcs and isinstance(msg.get("function_call"), dict):
                    fc = msg["function_call"]
                    cname = str(fc.get("name") or "")
                    cid = f"call_{len(call_name_by_id)}"
                    if cname:
                        call_name_by_id[cid] = cname
                    tcs.append(
                        {
                            "id": cid,
                            "name": cname,
                            "arguments_json": _args_to_json_str(fc.get("arguments")),
                        }
                    )
                entry = {"role": "assistant", "content": text_str}
                if tcs:
                    entry["tool_calls"] = tcs
                messages.append(entry)
            else:
                norm_role = "system" if role == "system" else "user"
                content_val, img = _normalize_content(msg.get("content"))
                has_images = has_images or img
                messages.append({"role": norm_role, "content": content_val})

        return messages, tools, requested_model, stream, reasoning_effort, max_tokens, has_images

    if dialect == "openai-responses":
        effort_raw = None
        if isinstance(body.get("reasoning"), dict):
            effort_raw = body["reasoning"].get("effort")
        elif body.get("reasoning_effort"):
            effort_raw = body.get("reasoning_effort")
        reasoning_effort = str(effort_raw).strip() if effort_raw else None
        max_tokens = _coerce_max_tokens(
            body.get("max_output_tokens")
            if body.get("max_output_tokens") is not None
            else body.get("max_tokens"),
            default=4096,
        )

        instructions = body.get("instructions")
        if isinstance(instructions, str) and instructions.strip():
            messages.append({"role": "system", "content": instructions})

        raw_input = body.get("input")
        if isinstance(raw_input, str):
            messages.append({"role": "user", "content": raw_input})
        elif isinstance(raw_input, list):
            for idx, item in enumerate(raw_input):
                if isinstance(item, str):
                    messages.append({"role": "user", "content": item})
                    continue
                if not isinstance(item, dict):
                    raise GatewayHTTPError(400, f"input[{idx}] must be an object or string")
                itype = str(item.get("type") or "")
                if itype == "function_call":
                    cid = str(item.get("call_id") or item.get("id") or f"call_{idx}")
                    cname = str(item.get("name") or "")
                    if cid and cname:
                        call_name_by_id[cid] = cname
                    tc_obj = {
                        "id": cid,
                        "name": cname,
                        "arguments_json": _args_to_json_str(item.get("arguments")),
                    }
                    if messages and messages[-1]["role"] == "assistant":
                        messages[-1].setdefault("tool_calls", []).append(tc_obj)
                    else:
                        messages.append(
                            {"role": "assistant", "content": "", "tool_calls": [tc_obj]}
                        )
                elif itype == "function_call_output":
                    cid = str(item.get("call_id") or item.get("id") or "")
                    raw_out = item.get("output")
                    out_str = (
                        raw_out
                        if isinstance(raw_out, str)
                        else json.dumps(raw_out, ensure_ascii=False)
                        if raw_out is not None
                        else ""
                    )
                    entry = {"role": "tool", "tool_call_id": cid, "content": out_str}
                    if cid in call_name_by_id:
                        entry["tool_name"] = call_name_by_id[cid]
                    messages.append(entry)
                else:
                    role = str(item.get("role") or "user").strip().lower()
                    if role == "developer":
                        role = "system"
                    content_val, img = _normalize_content(item.get("content"))
                    has_images = has_images or img
                    if role == "assistant":
                        text_str = content_val if isinstance(content_val, str) else ""
                        messages.append({"role": "assistant", "content": text_str})
                    elif role == "system":
                        text_str = content_val if isinstance(content_val, str) else ""
                        messages.append({"role": "system", "content": text_str})
                    else:
                        messages.append({"role": "user", "content": content_val})
        elif raw_input is None and messages:
            pass
        else:
            raise GatewayHTTPError(400, "'input' must be a string or list")

        if not messages:
            raise GatewayHTTPError(400, "'input' produced no messages")
        return messages, tools, requested_model, stream, reasoning_effort, max_tokens, has_images

    if dialect == "anthropic":
        max_tokens = _coerce_max_tokens(body.get("max_tokens"), default=4096)
        reasoning_effort = None
        thinking = body.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            b_tok = int(thinking.get("budget_tokens") or 0)
            if b_tok <= _THINK_BUDGET_LOW:
                reasoning_effort = "low"
            elif b_tok <= _THINK_BUDGET_MED:
                reasoning_effort = "medium"
            else:
                reasoning_effort = "high"
        elif body.get("reasoning_effort"):
            reasoning_effort = str(body["reasoning_effort"]).strip()

        raw_sys = body.get("system")
        if isinstance(raw_sys, str) and raw_sys:
            messages.append({"role": "system", "content": raw_sys})
        elif isinstance(raw_sys, list):
            sys_texts = [
                str(b.get("text") or "")
                for b in raw_sys
                if isinstance(b, dict) and str(b.get("type") or "text") == "text" and b.get("text")
            ]
            if sys_texts:
                messages.append({"role": "system", "content": "\n\n".join(sys_texts)})

        raw_msgs = body.get("messages")
        if not isinstance(raw_msgs, list) or not raw_msgs:
            raise GatewayHTTPError(400, "'messages' must be a non-empty list")

        for idx, msg in enumerate(raw_msgs):
            if not isinstance(msg, dict):
                raise GatewayHTTPError(400, f"messages[{idx}] must be an object")
            role = str(msg.get("role") or "user").strip().lower()
            raw_content = msg.get("content")
            if role == "assistant":
                if isinstance(raw_content, str):
                    messages.append({"role": "assistant", "content": raw_content})
                elif isinstance(raw_content, list):
                    texts: list[str] = []
                    tcs = []
                    for blk in raw_content:
                        if not isinstance(blk, dict):
                            continue
                        btype = str(blk.get("type") or "")
                        if btype == "text":
                            texts.append(str(blk.get("text") or ""))
                        elif btype == "tool_use":
                            cid = str(blk.get("id") or f"toolu_{len(tcs)}")
                            cname = str(blk.get("name") or "")
                            if cid and cname:
                                call_name_by_id[cid] = cname
                            tcs.append(
                                {
                                    "id": cid,
                                    "name": cname,
                                    "arguments_json": _args_to_json_str(blk.get("input")),
                                }
                            )
                    entry = {"role": "assistant", "content": "".join(texts)}
                    if tcs:
                        entry["tool_calls"] = tcs
                    messages.append(entry)
                else:
                    messages.append({"role": "assistant", "content": ""})
            else:
                if isinstance(raw_content, str):
                    messages.append({"role": "user", "content": raw_content})
                elif isinstance(raw_content, list):
                    pending_user_blocks: list[dict[str, Any]] = []

                    def _flush_user_blocks() -> None:
                        nonlocal has_images
                        if not pending_user_blocks:
                            return
                        c_val, img = _normalize_content(list(pending_user_blocks))
                        has_images = has_images or img
                        messages.append({"role": "user", "content": c_val})
                        pending_user_blocks.clear()

                    for blk in raw_content:
                        if isinstance(blk, str):
                            pending_user_blocks.append({"type": "text", "text": blk})
                            continue
                        if not isinstance(blk, dict):
                            continue
                        if str(blk.get("type") or "") == "tool_result":
                            _flush_user_blocks()
                            cid = str(blk.get("tool_use_id") or "")
                            tr_content = blk.get("content")
                            if isinstance(tr_content, str):
                                tr_str = tr_content
                            elif isinstance(tr_content, list):
                                tr_str = "".join(
                                    str(sub.get("text") or "")
                                    for sub in tr_content
                                    if isinstance(sub, dict) and sub.get("type") == "text"
                                )
                            elif tr_content is None:
                                tr_str = ""
                            else:
                                tr_str = json.dumps(tr_content, ensure_ascii=False)
                            t_entry: dict[str, Any] = {
                                "role": "tool",
                                "tool_call_id": cid,
                                "content": tr_str,
                            }
                            if cid in call_name_by_id:
                                t_entry["tool_name"] = call_name_by_id[cid]
                            messages.append(t_entry)
                        else:
                            pending_user_blocks.append(blk)
                    _flush_user_blocks()
                else:
                    messages.append({"role": "user", "content": ""})

        return messages, tools, requested_model, stream, reasoning_effort, max_tokens, has_images

    raise GatewayHTTPError(400, f"Unsupported dialect: {dialect!r}")


def _estimate_tokens(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
) -> int:
    chars = 0
    for msg in messages:
        c = msg.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for b in c:
                if isinstance(b, dict):
                    if b.get("type") == "text":
                        chars += len(str(b.get("text") or ""))
                    else:
                        chars += 1024
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict):
                chars += len(str(tc.get("name") or "")) + len(str(tc.get("arguments_json") or ""))
    if tools:
        chars += len(json.dumps(tools, ensure_ascii=False))
    return max(1, chars // 4)


# ---------------------------------------------------------------------------
# 3. Outbound Dialect Usage & Payload Builders
# ---------------------------------------------------------------------------


def _build_openai_chat_usage(usage: dict[str, Any]) -> dict[str, Any] | None:
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    cached = usage.get("cached_tokens")
    cwrite = usage.get("cache_write_tokens")
    if inp is None and out is None:
        return None
    p_tok = int(inp or 0)
    c_tok = int(out or 0)
    res: dict[str, Any] = {
        "prompt_tokens": p_tok,
        "completion_tokens": c_tok,
        "total_tokens": p_tok + c_tok,
    }
    if cached is not None or cwrite is not None:
        details: dict[str, int] = {}
        if cached is not None:
            details["cached_tokens"] = int(cached)
        if cwrite is not None:
            details["cache_write_tokens"] = int(cwrite)
        res["prompt_tokens_details"] = details
    return res


def _build_openai_responses_usage(usage: dict[str, Any]) -> dict[str, Any] | None:
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    cached = usage.get("cached_tokens")
    cwrite = usage.get("cache_write_tokens")
    if inp is None and out is None:
        return None
    in_tok = int(inp or 0)
    out_tok = int(out or 0)
    res: dict[str, Any] = {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
    }
    if cached is not None or cwrite is not None:
        details: dict[str, int] = {}
        if cached is not None:
            details["cached_tokens"] = int(cached)
        if cwrite is not None:
            details["cache_write_tokens"] = int(cwrite)
        res["input_tokens_details"] = details
    return res


def _build_anthropic_usage(usage: dict[str, Any]) -> dict[str, Any]:
    """Convert normalized usage back to Anthropic's uncached ``input_tokens`` convention."""
    total_inp = usage.get("input_tokens")
    cached = usage.get("cached_tokens")
    cwrite = usage.get("cache_write_tokens")
    out = usage.get("output_tokens")
    res: dict[str, Any] = {}
    if total_inp is not None:
        uncached = max(0, int(total_inp) - int(cached or 0) - int(cwrite or 0))
        res["input_tokens"] = uncached
    if cached is not None:
        res["cache_read_input_tokens"] = int(cached)
    if cwrite is not None:
        res["cache_creation_input_tokens"] = int(cwrite)
    if out is not None:
        res["output_tokens"] = int(out)
    return res


def _encode_non_stream_response(
    dialect: str,
    resp: ModelResponse,
    *,
    route_id: str,
    served_model: str,
) -> dict[str, Any]:
    suffix = route_id.removeprefix("rt-")
    created = int(time.time())

    if dialect == "openai-chat":
        oai_finish = (
            "tool_calls"
            if resp.tool_calls
            else (
                resp.finish_reason
                if resp.finish_reason in ("stop", "length", "content_filter", "tool_calls")
                else "stop"
            )
        )
        msg_obj: dict[str, Any] = {
            "role": "assistant",
            "content": resp.text if (resp.text or not resp.tool_calls) else None,
        }
        if resp.tool_calls:
            msg_obj["tool_calls"] = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": tc.get("arguments_json") or "{}",
                    },
                }
                for tc in resp.tool_calls
            ]
        return {
            "id": f"chatcmpl-{suffix}",
            "object": "chat.completion",
            "created": created,
            "model": served_model,
            "choices": [
                {
                    "index": 0,
                    "message": msg_obj,
                    "finish_reason": oai_finish,
                }
            ],
            "usage": _build_openai_chat_usage(resp.usage),
        }

    if dialect == "openai-responses":
        output_items: list[dict[str, Any]] = []
        if resp.text or not resp.tool_calls:
            output_items.append(
                {
                    "id": f"msg_{suffix}",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": resp.text,
                            "annotations": [],
                        }
                    ],
                }
            )
        for i, tc in enumerate(resp.tool_calls):
            output_items.append(
                {
                    "id": f"fc_{i}_{tc['id']}",
                    "type": "function_call",
                    "call_id": tc["id"],
                    "name": tc["name"],
                    "arguments": tc.get("arguments_json") or "{}",
                    "status": "completed",
                }
            )
        return {
            "id": f"resp_{suffix}",
            "object": "response",
            "created_at": created,
            "status": "completed",
            "model": served_model,
            "output": output_items,
            "usage": _build_openai_responses_usage(resp.usage),
        }

    # anthropic
    anth_stop = (
        "tool_use"
        if resp.tool_calls
        else ("max_tokens" if resp.finish_reason in ("length", "max_tokens") else "end_turn")
    )
    content_blocks: list[dict[str, Any]] = []
    if resp.text or not resp.tool_calls:
        content_blocks.append({"type": "text", "text": resp.text})
    for tc in resp.tool_calls:
        raw_args = tc.get("arguments_json") or "{}"
        try:
            parsed_in = json.loads(raw_args)
            if not isinstance(parsed_in, dict):
                parsed_in = {"value": parsed_in}
        except ValueError:
            parsed_in = {}
        content_blocks.append(
            {
                "type": "tool_use",
                "id": tc["id"],
                "name": tc["name"],
                "input": parsed_in,
            }
        )
    return {
        "id": f"msg_{suffix}",
        "type": "message",
        "role": "assistant",
        "model": served_model,
        "content": content_blocks,
        "stop_reason": anth_stop,
        "stop_sequence": None,
        "usage": _build_anthropic_usage(resp.usage),
    }


# ---------------------------------------------------------------------------
# 4. Real-Time SSE Stream Encoder (Commits Headers Strictly on First Token)
# ---------------------------------------------------------------------------


class _DialectSSEStreamer:
    """Stream real-time incremental SSE frames in the caller's requested dialect.

    Delays HTTP ``200 text/event-stream`` header commitment until the first
    upstream delta arrives (or upstream finishes), allowing seamless pre-first-token
    failover across :class:`ModelRouter` candidates.
    """

    def __init__(
        self,
        handler: _GatewayRequestHandler,
        *,
        dialect: str,
        route_id: str,
    ) -> None:
        self.handler = handler
        self.dialect = dialect
        self.route_id = route_id
        self.suffix = route_id.removeprefix("rt-")
        self.created = int(time.time())
        self.headers_committed = False
        self.client_disconnected = False
        self.served_model = ""
        self._preamble_sent = False
        self._emitted_text = False
        self._anth_text_open = False
        self._anth_next_idx = 0

    def bind_attempt(self, target: RouteTarget) -> None:
        """Reset per-attempt metadata before an uncommitted upstream attempt."""
        self.served_model = f"{target.provider_id}/{target.raw_model}"

    def _write_sse(self, data_obj: Any, *, event: str | None = None) -> None:
        if self.client_disconnected:
            return
        lines: list[str] = []
        if event:
            lines.append(f"event: {event}")
        if isinstance(data_obj, str):
            lines.append(f"data: {data_obj}")
        else:
            lines.append(f"data: {json.dumps(data_obj, ensure_ascii=False)}")
        frame = ("\n".join(lines) + "\n\n").encode("utf-8")
        try:
            self.handler.wfile.write(frame)
            self.handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.client_disconnected = True

    def _commit_headers_if_needed(self) -> None:
        if self.headers_committed:
            return
        self.headers_committed = True
        self.handler.send_response(200)
        self.handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.handler.send_header("Cache-Control", "no-cache")
        self.handler.send_header("Connection", "close")
        self.handler.send_header("X-FoM-Gateway", "1")
        self.handler.send_header("X-FoM-Route-Id", self.route_id)
        self.handler.send_header("X-FoM-Served-Model", self.served_model)
        self.handler.end_headers()
        self.handler.close_connection = True

    def _ensure_preamble(self, initial_anth_usage: dict[str, Any] | None = None) -> None:
        self._commit_headers_if_needed()
        if self._preamble_sent:
            return
        self._preamble_sent = True
        if self.dialect == "openai-chat":
            self._write_sse(
                {
                    "id": f"chatcmpl-{self.suffix}",
                    "object": "chat.completion.chunk",
                    "created": self.created,
                    "model": self.served_model,
                    "choices": [
                        {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}
                    ],
                }
            )
        elif self.dialect == "openai-responses":
            self._write_sse(
                {
                    "type": "response.created",
                    "response": {
                        "id": f"resp_{self.suffix}",
                        "object": "response",
                        "created_at": self.created,
                        "status": "in_progress",
                        "model": self.served_model,
                        "output": [],
                    },
                },
                event="response.created",
            )
        elif self.dialect == "anthropic":
            self._write_sse(
                {
                    "type": "message_start",
                    "message": {
                        "id": f"msg_{self.suffix}",
                        "type": "message",
                        "role": "assistant",
                        "model": self.served_model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": initial_anth_usage if initial_anth_usage is not None else {},
                    },
                },
                event="message_start",
            )

    def on_delta(self, text_chunk: str) -> None:
        if not text_chunk:
            return
        self._ensure_preamble()
        self._emitted_text = True
        if self.dialect == "openai-chat":
            self._write_sse(
                {
                    "id": f"chatcmpl-{self.suffix}",
                    "object": "chat.completion.chunk",
                    "created": self.created,
                    "model": self.served_model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": text_chunk},
                            "finish_reason": None,
                        }
                    ],
                }
            )
        elif self.dialect == "openai-responses":
            self._write_sse(
                {
                    "type": "response.output_text.delta",
                    "item_id": f"msg_{self.suffix}",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": text_chunk,
                },
                event="response.output_text.delta",
            )
        elif self.dialect == "anthropic":
            if not self._anth_text_open:
                self._anth_text_open = True
                self._anth_next_idx = 1
                self._write_sse(
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    },
                    event="content_block_start",
                )
            self._write_sse(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text_chunk},
                },
                event="content_block_delta",
            )

    def finish(self, resp: ModelResponse) -> None:
        if self.dialect == "openai-chat":
            self._ensure_preamble()
            if not self._emitted_text and resp.text:
                self.on_delta(resp.text)
            if resp.tool_calls:
                tc_deltas = [
                    {
                        "index": i,
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": tc.get("arguments_json") or "{}",
                        },
                    }
                    for i, tc in enumerate(resp.tool_calls)
                ]
                self._write_sse(
                    {
                        "id": f"chatcmpl-{self.suffix}",
                        "object": "chat.completion.chunk",
                        "created": self.created,
                        "model": self.served_model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"tool_calls": tc_deltas},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            oai_finish = (
                "tool_calls"
                if resp.tool_calls
                else (
                    resp.finish_reason
                    if resp.finish_reason in ("stop", "length", "content_filter", "tool_calls")
                    else "stop"
                )
            )
            self._write_sse(
                {
                    "id": f"chatcmpl-{self.suffix}",
                    "object": "chat.completion.chunk",
                    "created": self.created,
                    "model": self.served_model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": oai_finish}],
                }
            )
            oai_usage = _build_openai_chat_usage(resp.usage)
            if oai_usage is not None:
                self._write_sse(
                    {
                        "id": f"chatcmpl-{self.suffix}",
                        "object": "chat.completion.chunk",
                        "created": self.created,
                        "model": self.served_model,
                        "choices": [],
                        "usage": oai_usage,
                    }
                )
            self._write_sse("[DONE]")
            return

        if self.dialect == "openai-responses":
            self._ensure_preamble()
            if not self._emitted_text and resp.text:
                self.on_delta(resp.text)
            output_items: list[dict[str, Any]] = []
            out_idx = 0
            if resp.text or not resp.tool_calls:
                msg_item = {
                    "id": f"msg_{self.suffix}",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": resp.text,
                            "annotations": [],
                        }
                    ],
                }
                output_items.append(msg_item)
                self._write_sse(
                    {
                        "type": "response.output_item.done",
                        "output_index": out_idx,
                        "item": msg_item,
                    },
                    event="response.output_item.done",
                )
                out_idx += 1

            for i, tc in enumerate(resp.tool_calls):
                fc_id = f"fc_{i}_{tc['id']}"
                args_str = tc.get("arguments_json") or "{}"
                fc_item = {
                    "id": fc_id,
                    "type": "function_call",
                    "call_id": tc["id"],
                    "name": tc["name"],
                    "arguments": args_str,
                    "status": "completed",
                }
                output_items.append(fc_item)
                self._write_sse(
                    {
                        "type": "response.function_call_arguments.done",
                        "item_id": fc_id,
                        "call_id": tc["id"],
                        "output_index": out_idx,
                        "name": tc["name"],
                        "arguments": args_str,
                    },
                    event="response.function_call_arguments.done",
                )
                self._write_sse(
                    {
                        "type": "response.output_item.done",
                        "output_index": out_idx,
                        "item": fc_item,
                    },
                    event="response.output_item.done",
                )
                out_idx += 1

            self._write_sse(
                {
                    "type": "response.completed",
                    "response": {
                        "id": f"resp_{self.suffix}",
                        "object": "response",
                        "created_at": self.created,
                        "status": "completed",
                        "model": self.served_model,
                        "output": output_items,
                        "usage": _build_openai_responses_usage(resp.usage),
                    },
                },
                event="response.completed",
            )
            return

        # anthropic
        anth_usage = _build_anthropic_usage(resp.usage)
        self._ensure_preamble(initial_anth_usage=anth_usage)
        if not self._anth_text_open and (resp.text or not resp.tool_calls):
            self._anth_text_open = True
            self._anth_next_idx = 1
            self._write_sse(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                event="content_block_start",
            )
            if resp.text:
                self._write_sse(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": resp.text},
                    },
                    event="content_block_delta",
                )
        if self._anth_text_open:
            self._write_sse(
                {"type": "content_block_stop", "index": 0},
                event="content_block_stop",
            )

        for tc in resp.tool_calls:
            b_idx = self._anth_next_idx
            self._anth_next_idx += 1
            args_str = tc.get("arguments_json") or "{}"
            self._write_sse(
                {
                    "type": "content_block_start",
                    "index": b_idx,
                    "content_block": {
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": tc["name"],
                        "input": {},
                    },
                },
                event="content_block_start",
            )
            self._write_sse(
                {
                    "type": "content_block_delta",
                    "index": b_idx,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": args_str,
                    },
                },
                event="content_block_delta",
            )
            self._write_sse(
                {"type": "content_block_stop", "index": b_idx},
                event="content_block_stop",
            )

        anth_stop = (
            "tool_use"
            if resp.tool_calls
            else ("max_tokens" if resp.finish_reason in ("length", "max_tokens") else "end_turn")
        )
        self._write_sse(
            {
                "type": "message_delta",
                "delta": {"stop_reason": anth_stop, "stop_sequence": None},
                "usage": anth_usage,
            },
            event="message_delta",
        )
        self._write_sse({"type": "message_stop"}, event="message_stop")


# ---------------------------------------------------------------------------
# 5. Embedded Multi-Protocol HTTP Server (SpineGateway)
# ---------------------------------------------------------------------------


class _GatewayHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[http.server.BaseHTTPRequestHandler],
        gateway: SpineGateway,
    ) -> None:
        host = str(server_address[0] or "")
        if ":" in host:
            self.address_family = socket.AF_INET6
        self.gateway = gateway
        super().__init__(server_address, handler_cls)


class _GatewayRequestHandler(http.server.BaseHTTPRequestHandler):
    """HTTP handler dispatching multi-protocol inference and diagnostic endpoints."""

    timeout = 30.0
    server: _GatewayHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(
        self,
        status_code: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(int(status_code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.send_header("X-FoM-Gateway", "1")
            for hk, hv in (extra_headers or {}).items():
                if hk and hv is not None:
                    self.send_header(str(hk), str(hv))
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        self.close_connection = True

    def _send_error_json(
        self,
        status_code: int,
        message: str,
        *,
        dialect: str | None = None,
        error_type: str = "invalid_request_error",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        safe_msg = redact_text(str(message or "Gateway error"), limit=600)
        if dialect == "anthropic":
            body: dict[str, Any] = {
                "type": "error",
                "error": {"type": error_type, "message": safe_msg},
            }
        else:
            body = {
                "ok": False,
                "error": {
                    "message": safe_msg,
                    "type": error_type,
                    "code": int(status_code),
                },
            }
        self._send_json(status_code, body, extra_headers=extra_headers)

    def _extract_auth_tokens(self) -> list[str]:
        tokens: list[str] = []
        for hdr in ("Authorization", "x-api-key", "x-goog-api-key"):
            get_all = getattr(self.headers, "get_all", None)
            if callable(get_all):
                raw_vals = list(get_all(hdr) or ())
            elif isinstance(self.headers, dict):
                raw_vals = [
                    v for k, v in self.headers.items() if str(k).lower() == hdr.lower()
                ]
            else:
                v = self.headers.get(hdr) if hasattr(self.headers, "get") else None
                raw_vals = [v] if v is not None else []
            for raw_val in raw_vals:
                val = str(raw_val or "").strip()
                if not val:
                    continue
                if hdr.lower() == "authorization" and val.lower().startswith("bearer "):
                    val = val[7:].strip()
                if val:
                    tokens.append(val)
        return tokens

    def _extract_raw_token(self) -> str:
        tokens = self._extract_auth_tokens()
        gk_tokens = list(dict.fromkeys(t for t in tokens if t.startswith("fom-gk-")))
        if len(gk_tokens) > 1:
            raise GatewayHTTPError(
                401,
                "Conflicting gateway keys in request headers",
                error_type="authentication_error",
            )
        if gk_tokens:
            return gk_tokens[0]
        return tokens[0] if tokens else ""

    def _read_request_body(self) -> bytes:
        try:
            te = str(self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                chunks: list[bytes] = []
                total = 0
                while True:
                    raw_line = self.rfile.readline(65536)
                    if not raw_line:
                        raise GatewayHTTPError(400, "Truncated chunked transfer encoding")
                    if len(raw_line) >= 65536 and not raw_line.endswith(b"\n"):
                        raise GatewayHTTPError(400, "Chunk header line too long")
                    size_str = raw_line.split(b";", 1)[0].strip()
                    if not size_str:
                        raise GatewayHTTPError(400, "Malformed chunked transfer encoding")
                    try:
                        chunk_len = int(size_str, 16)
                    except ValueError as exc:
                        raise GatewayHTTPError(400, "Malformed chunked transfer encoding") from exc
                    if chunk_len < 0:
                        raise GatewayHTTPError(400, "Negative chunk size is invalid")
                    if size_str.startswith(b"+"):
                        raise GatewayHTTPError(400, "Malformed chunked transfer encoding")
                    if chunk_len == 0:
                        while True:
                            trailer = self.rfile.readline(65536)
                            if not trailer or trailer in (b"\r\n", b"\n"):
                                break
                            if len(trailer) >= 65536 and not trailer.endswith(b"\n"):
                                raise GatewayHTTPError(400, "Chunk trailer line too long")
                        break
                    if total + chunk_len > MAX_REQUEST_BODY_BYTES:
                        raise GatewayHTTPError(413, "Request body exceeds maximum size limit")
                    chunk = self.rfile.read(chunk_len)
                    if len(chunk) != chunk_len:
                        raise GatewayHTTPError(400, "Truncated chunk data")
                    crlf = self.rfile.readline(8)
                    if crlf not in (b"\r\n", b"\n"):
                        raise GatewayHTTPError(400, "Missing CRLF after chunk data")
                    total += chunk_len
                    chunks.append(chunk)
                return b"".join(chunks)

            cl_raw = self.headers.get("Content-Length")
            if cl_raw is None:
                raise GatewayHTTPError(400, "Missing Content-Length header")
            try:
                length = int(str(cl_raw).strip())
            except ValueError as exc:
                raise GatewayHTTPError(400, "Invalid Content-Length header") from exc
            if length < 0:
                raise GatewayHTTPError(400, "Negative Content-Length header")
            if length > MAX_REQUEST_BODY_BYTES:
                raise GatewayHTTPError(413, "Request body exceeds maximum size limit")
            if length == 0:
                return b""
            data = self.rfile.read(length)
            if len(data) != length:
                raise GatewayHTTPError(400, "Truncated request body")
            return data
        except (TimeoutError, socket.timeout) as exc:
            raise GatewayHTTPError(408, "Request body read timed out") from exc

    def do_GET(self) -> None:  # noqa: N802
        gw = self.server.gateway
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            if path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "pid": os.getpid(),
                        "instance_id": gw.instance_id,
                    },
                )
                return
            auth_key = gw.authenticate_request(self._extract_auth_tokens(), write_required=False)
            with gw.acquire_slot(auth_key):
                if path == "/v1/fom/status":
                    self._send_json(200, gw.status())
                    return
                if path == "/v1/models":
                    self._send_json(200, gw.build_models_catalog(auth_key=auth_key))
                    return
                if path == "/v1/fom/usage":
                    qs = urllib.parse.parse_qs(parsed.query)
                    summary = gw.query_usage(qs)
                    self._send_json(200, {"ok": True, **summary})
                    return
                if path.startswith("/v1/fom/routes/"):
                    route_id = urllib.parse.unquote(path[len("/v1/fom/routes/") :]).strip()
                    trace = gw.ledger.get_route(route_id, reveal_keys=False)
                    if trace is None:
                        raise GatewayHTTPError(
                            404,
                            f"Route trace not found: {route_id}",
                            error_type="not_found_error",
                        )
                    self._send_json(200, {"ok": True, **trace})
                    return
                raise GatewayHTTPError(
                    404,
                    f"Unknown gateway endpoint: GET {path}",
                    error_type="not_found_error",
                )
        except GatewayHTTPError as exc:
            self._send_error_json(
                exc.status_code,
                exc.message,
                error_type=exc.error_type,
                extra_headers=exc.headers,
            )
        except Exception as exc:
            self._send_error_json(500, str(exc), error_type="api_error")

    def do_POST(self) -> None:  # noqa: N802
        gw = self.server.gateway
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        dialect_by_path = {
            "/v1/chat/completions": "openai-chat",
            "/v1/responses": "openai-responses",
            "/v1/messages": "anthropic",
        }
        dialect = dialect_by_path.get(path)
        try:
            if path == "/v1/fom/shutdown":
                client_ip = str(self.client_address[0] if self.client_address else "").strip()
                if client_ip.lower().startswith("::ffff:"):
                    client_ip = client_ip[7:]
                if client_ip not in ("127.0.0.1", "::1"):
                    raise GatewayHTTPError(
                        403,
                        "Gateway shutdown endpoint is restricted to local loopback",
                        error_type="permission_error",
                    )
                supplied_tok = str(self.headers.get("X-FoM-Shutdown-Token") or "").strip()
                if not supplied_tok or not hmac.compare_digest(supplied_tok, gw.shutdown_token):
                    raise GatewayHTTPError(
                        401,
                        "Invalid or missing X-FoM-Shutdown-Token",
                        error_type="authentication_error",
                    )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "stopping": True,
                        "pid": os.getpid(),
                        "instance_id": gw.instance_id,
                    },
                )
                threading.Thread(target=gw.stop, daemon=True).start()
                return

            auth_key = gw.authenticate_request(self._extract_auth_tokens(), write_required=True)
            if path == "/v1/fom/translate":
                with gw.acquire_slot(auth_key):
                    raw_bytes = self._read_request_body()
                    if not raw_bytes:
                        raise GatewayHTTPError(400, "Empty JSON request body")
                    try:
                        body = json.loads(raw_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise GatewayHTTPError(400, f"Malformed JSON body: {exc}") from exc
                    gw.handle_translate(self, body=body, auth_key=auth_key)
                return

            if dialect is None:
                raise GatewayHTTPError(
                    404,
                    f"Unknown gateway endpoint: POST {path}",
                    error_type="not_found_error",
                )
            with gw.acquire_slot(auth_key):
                raw_bytes = self._read_request_body()
                if not raw_bytes:
                    raise GatewayHTTPError(400, "Empty JSON request body")
                try:
                    body = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise GatewayHTTPError(400, f"Malformed JSON body: {exc}") from exc
                session_hdr = (
                    str(
                        self.headers.get("X-FoM-Session-Id")
                        or self.headers.get("x-session-id")
                        or ""
                    ).strip()
                    or None
                )
                gw.handle_inference(
                    self,
                    dialect=dialect,
                    body=body,
                    auth_key=auth_key,
                    session_id=session_hdr,
                )
        except GatewayHTTPError as exc:
            self._send_error_json(
                exc.status_code,
                exc.message,
                dialect=dialect,
                error_type=exc.error_type,
                extra_headers=exc.headers,
            )
        except Exception as exc:
            self._send_error_json(500, str(exc), dialect=dialect, error_type="api_error")


class SpineGateway:
    """Embedded multi-protocol HTTP gateway backed by FoM's Native Model Spine."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_GATEWAY_HOST,
        port: int = DEFAULT_GATEWAY_PORT,
        root: Path | str | None = None,
        global_dir: Path | str | None = None,
        require_auth: bool | str = False,
        registry: ProviderRegistry | None = None,
        ledger: UsageLedger | None = None,
        router: ModelRouter | None = None,
        key_manager: GatewayKeyManager | None = None,
        translator: TranslationRouter | None = None,
        upstream_timeout: float = 180.0,
    ) -> None:
        self.host = str(host or DEFAULT_GATEWAY_HOST).strip() or DEFAULT_GATEWAY_HOST
        self._requested_port = int(port)
        self.port = int(port)
        self.root = Path(root).resolve() if root is not None else None
        self.global_dir = (
            registry.global_dir if registry is not None else get_global_home(global_dir)
        )
        self.require_auth = require_auth
        self.is_loopback = _is_loopback_host(self.host)
        self._is_loopback = self.is_loopback
        self.upstream_timeout = float(upstream_timeout)
        self.instance_id = "gw-" + uuid.uuid4().hex[:12]
        self.shutdown_token = secrets.token_urlsafe(24)
        self._owns_ledger = ledger is None

        self.registry = registry if registry is not None else ProviderRegistry(self.global_dir)
        self.ledger = ledger if ledger is not None else UsageLedger(self.global_dir)
        self.router = (
            router if router is not None else ModelRouter(self.registry, self.ledger)
        )
        self.key_manager = (
            key_manager if key_manager is not None else GatewayKeyManager(self.global_dir)
        )
        self.client = ProviderClient()
        self.translator = (
            translator
            if translator is not None
            else TranslationRouter(
                workspace_root=self.root,
                global_home=self.global_dir,
                provider_client=self.client,
                registry=self.registry,
                ledger=self.ledger,
            )
        )

        self._lifecycle_lock = threading.RLock()
        self._server: _GatewayHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False
        self.started_at: str | None = None
        self._started_epoch: float = time.time()

        self._flight_lock = threading.Lock()
        self._in_flight_total = 0
        self._in_flight_by_key: dict[str, int] = {}

    @property
    def is_running(self) -> bool:
        with self._lifecycle_lock:
            return self._stopping or (
                self._server is not None and self._thread is not None and self._thread.is_alive()
            )

    @property
    def base_url(self) -> str:
        host_fmt = (
            f"[{self.host}]"
            if ":" in self.host and not self.host.startswith("[")
            else self.host
        )
        return f"http://{host_fmt}:{self.port}/v1"

    def _assert_non_loopback_keys(self) -> None:
        if not self.is_loopback and not self.key_manager.has_enabled_keys():
            raise PermissionError(
                "Non-loopback gateway requires at least one enabled gateway key"
            )

    def start(self) -> dict[str, Any]:
        """Start the background ``ThreadingHTTPServer`` and write ``gateway.json``."""
        with self._lifecycle_lock:
            if self.is_running:
                return self.status()
            srv: _GatewayHTTPServer | None = None
            try:
                self._assert_non_loopback_keys()
                srv = _GatewayHTTPServer(
                    (self.host, self._requested_port),
                    _GatewayRequestHandler,
                    self,
                )
                self.port = int(srv.server_address[1])
                self._started_epoch = time.time()
                self.started_at = now_iso()
                thread = threading.Thread(
                    target=srv.serve_forever,
                    kwargs={"poll_interval": 0.05},
                    name=f"fom-spine-gateway-{self.port}",
                    daemon=True,
                )
                self._server = srv
                self._thread = thread
                thread.start()
            except Exception:
                if srv is not None:
                    try:
                        srv.server_close()
                    except Exception:
                        pass
                self._server = None
                self._thread = None
                if self._owns_ledger:
                    try:
                        self.ledger.close()
                    except Exception:
                        pass
                raise

            auth_enforced = bool(
                (not self.is_loopback)
                or (self.require_auth is True)
                or (self.require_auth == "auto" and self.key_manager.has_enabled_keys())
            )
            state_payload = {
                "pid": os.getpid(),
                "instance_id": self.instance_id,
                "shutdown_token": self.shutdown_token,
                "host": self.host,
                "port": self.port,
                "api_base": self.base_url,
                "started_at": self.started_at,
                "require_auth": auth_enforced,
            }
            spath = gateway_state_path(self.global_dir)
            try:
                atomic_write_json(spath, state_payload, indent=2)
                try:
                    os.chmod(spath, 0o600)
                except OSError:
                    pass
            except OSError:
                pass
            return self.status()

    def stop(self) -> None:
        """Cleanly shut down HTTP server, close SQLite ledger handles, and remove owned state."""
        with self._lifecycle_lock:
            if self._server is None and self._thread is None:
                try:
                    self.ledger.close()
                except Exception:
                    pass
                return
            srv = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._stopping = True

        try:
            if srv is not None:
                try:
                    srv.shutdown()
                except Exception:
                    pass
                if (
                    thread is not None
                    and thread.is_alive()
                    and thread is not threading.current_thread()
                ):
                    thread.join(timeout=3.0)
                try:
                    srv.server_close()
                except Exception:
                    pass

            try:
                self.ledger.close()
            except Exception:
                pass

            spath = gateway_state_path(self.global_dir)
            try:
                saved = read_json(spath, default=None)
                if isinstance(saved, dict) and saved.get("pid") == os.getpid():
                    if saved.get("instance_id") in (None, self.instance_id) and saved.get(
                        "port"
                    ) in (None, self.port):
                        spath.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            with self._lifecycle_lock:
                self._stopping = False

    def __enter__(self) -> SpineGateway:
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    def _effective_redaction_config(self) -> dict[str, Any]:
        settings = load_redaction_settings(root=self.root, global_dir=self.global_dir)
        return dict(settings.get("effective") or {})

    def _resolve_access_policy(self) -> tuple[bool, list[str] | None]:
        if self.root is not None and self.root.is_dir():
            resolved = policy.resolve(self.root)
            return bool(resolved.get("remote_data", True)), resolved.get("local_models")
        if os.environ.get("FOM_USER_CONFIG"):
            upath = policy.user_path()
            if upath.exists():
                resolved = policy.resolve(upath.parent / "__fom_no_project__")
                return bool(resolved.get("remote_data", True)), resolved.get("local_models")
        return True, None

    def status(self) -> dict[str, Any]:
        with self._flight_lock:
            in_flight = self._in_flight_total
        red_mode = str(self._effective_redaction_config().get("mode") or "secrets")
        auth_enforced = bool(
            (not self.is_loopback)
            or (self.require_auth is True)
            or (self.require_auth == "auto" and self.key_manager.has_enabled_keys())
        )
        return {
            "ok": True,
            "running": self.is_running,
            "is_fom_gateway": True,
            "version": "0.9",
            "addr": f"{self.host}:{self.port}",
            "host": self.host,
            "port": self.port,
            "api_base": self.base_url,
            "pid": os.getpid(),
            "instance_id": self.instance_id,
            "pid_matches_file": True,
            "started_at": self.started_at,
            "in_flight": in_flight,
            "redaction_mode": red_mode,
            "require_auth": auth_enforced,
            "auth_required": auth_enforced,
        }

    # ------------------------------------------------------------------
    # Authentication, Scope & Concurrency Guards
    # ------------------------------------------------------------------

    def authenticate_request(
        self,
        raw_token: str | list[str] | tuple[str, ...] | None,
        *,
        write_required: bool,
    ) -> dict[str, Any] | None:
        """Enforce loopback/LAN fail-closed guard, ``fom-gk-*`` verification, and access scope."""
        if isinstance(raw_token, (list, tuple)):
            tokens = [str(t).strip() for t in raw_token if str(t or "").strip()]
        else:
            t = str(raw_token or "").strip()
            tokens = [t] if t else []

        gk_tokens = list(dict.fromkeys(tok for tok in tokens if tok.startswith("fom-gk-")))
        if len(gk_tokens) > 1:
            raise GatewayHTTPError(
                401,
                "Conflicting gateway keys in request headers",
                error_type="authentication_error",
            )

        if not self._is_loopback and not self.key_manager.has_enabled_keys():
            raise GatewayHTTPError(
                401,
                "Non-loopback gateway requires an enabled gateway key",
                error_type="authentication_error",
            )

        if gk_tokens:
            key_rec = self.key_manager.authenticate(gk_tokens[0], ledger=self.ledger)
        else:
            must_auth = (
                (self.require_auth is True)
                or (not self._is_loopback)
                or (self.require_auth == "auto" and self.key_manager.has_enabled_keys())
            )
            if must_auth:
                raise GatewayHTTPError(
                    401,
                    "Valid fom-gk-* gateway key required",
                    error_type="authentication_error",
                )
            key_rec = None

        if key_rec is not None and write_required and key_rec.get("access") == "read-only":
            raise GatewayHTTPError(
                403,
                "Read-only gateway key is not permitted to invoke model inference endpoints",
                error_type="permission_error",
            )
        return key_rec

    @contextmanager
    def acquire_slot(self, auth_key: dict[str, Any] | None) -> Iterator[None]:
        """Track total and per-key in-flight concurrency, rejecting overflow with HTTP 429."""
        kid = str(auth_key["id"]) if auth_key is not None else None
        max_conc = auth_key.get("max_concurrency") if auth_key is not None else None
        with self._flight_lock:
            if kid is not None and max_conc is not None:
                active = self._in_flight_by_key.get(kid, 0)
                if active >= int(max_conc):
                    raise GatewayHTTPError(
                        429,
                        f"gateway key concurrency limit exceeded ({max_conc})",
                        error_type="rate_limit_error",
                    )
            if kid is not None:
                self._in_flight_by_key[kid] = self._in_flight_by_key.get(kid, 0) + 1
            self._in_flight_total += 1
        try:
            yield
        finally:
            with self._flight_lock:
                self._in_flight_total = max(0, self._in_flight_total - 1)
                if kid is not None:
                    rem = self._in_flight_by_key.get(kid, 1) - 1
                    if rem <= 0:
                        self._in_flight_by_key.pop(kid, None)
                    else:
                        self._in_flight_by_key[kid] = rem

    # ------------------------------------------------------------------
    # Catalog & Usage Endpoints
    # ------------------------------------------------------------------

    @staticmethod
    def _model_allowed(
        full_id: str,
        raw_model: str | None,
        patterns: list[str] | None,
    ) -> bool:
        if patterns is None:
            return True
        pats = [str(p).strip() for p in patterns if str(p).strip()]
        if not pats or "all" in pats or "*" in pats:
            return True
        for pat in pats:
            if fnmatch.fnmatch(full_id, pat):
                return True
            if "/" not in pat and raw_model and fnmatch.fnmatch(str(raw_model), pat):
                return True
        return False

    def build_models_catalog(
        self,
        *,
        auth_key: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build an OpenAI & ``fom.magpie.discover()``-compatible ``/v1/models`` response."""
        patterns = auth_key.get("allowed_models") if auth_key is not None else None
        catalog = self.registry.list_models(include_federated_magpie=False)
        raw_models = catalog.get("models") or []
        created_ts = int(self._started_epoch)

        by_id: dict[str, dict[str, Any]] = {}
        data: list[dict[str, Any]] = []

        for m in raw_models:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            full_id = str(m["id"])
            raw_mid = str(m.get("raw_model") or "")
            by_id[full_id] = m
            if not self._model_allowed(full_id, raw_mid, patterns):
                continue

            img_flag = m.get("image")
            if img_flag is True:
                modalities: dict[str, Any] = {"input": ["text", "image"], "output": ["text"]}
            elif img_flag is False:
                modalities = {"input": ["text"], "output": ["text"]}
            else:
                modalities = {"output": ["text"]}

            data.append(
                {
                    "id": full_id,
                    "object": "model",
                    "created": created_ts,
                    "owned_by": str(m.get("provider_id") or "fom"),
                    "display_name": str(m.get("label") or full_id),
                    "context_window": m.get("context_window"),
                    "max_output_tokens": m.get("max_output_tokens"),
                    "pricing": copy.deepcopy(m.get("pricing")),
                    "reasoning": bool(m.get("reasoning", False)),
                    "reasoning_levels": list(m.get("reasoning_levels") or []),
                    "native_endpoints": list(_NATIVE_ENDPOINTS),
                    "modalities": modalities,
                    "local": bool(m.get("local", False)),
                    "free": bool(m.get("free", False)),
                }
            )

        for grp in self.router.list_groups():
            gref = str(grp["ref"])
            if not self._model_allowed(gref, None, patterns):
                continue
            member_metas = [by_id[mid] for mid in (grp.get("models") or []) if mid in by_id]
            cws = [
                int(mm["context_window"])
                for mm in member_metas
                if isinstance(mm.get("context_window"), int) and mm["context_window"] > 0
            ]
            mots = [
                int(mm["max_output_tokens"])
                for mm in member_metas
                if isinstance(mm.get("max_output_tokens"), int) and mm["max_output_tokens"] > 0
            ]
            any_img = any(mm.get("image") is True for mm in member_metas)
            all_no_img = bool(member_metas) and all(mm.get("image") is False for mm in member_metas)
            if any_img:
                g_mod = {"input": ["text", "image"], "output": ["text"]}
            elif all_no_img:
                g_mod = {"input": ["text"], "output": ["text"]}
            else:
                g_mod = {"output": ["text"]}

            g_reasoning = any(bool(mm.get("reasoning")) for mm in member_metas)
            g_levels: list[str] = []
            for mm in member_metas:
                for lv in mm.get("reasoning_levels") or []:
                    if lv not in g_levels:
                        g_levels.append(str(lv))
            g_pricing = next(
                (copy.deepcopy(mm["pricing"]) for mm in member_metas if mm.get("pricing")),
                None,
            )

            data.append(
                {
                    "id": gref,
                    "object": "model",
                    "created": created_ts,
                    "owned_by": "fom-group",
                    "display_name": f"Group · {grp['name']} ({grp['routing']})",
                    "context_window": min(cws) if cws else None,
                    "max_output_tokens": min(mots) if mots else None,
                    "pricing": g_pricing,
                    "reasoning": g_reasoning,
                    "reasoning_levels": g_levels,
                    "native_endpoints": list(_NATIVE_ENDPOINTS),
                    "modalities": g_mod,
                    "routing": grp["routing"],
                    "members": list(grp.get("models") or []),
                }
            )

        return {"object": "list", "data": data}

    def query_usage(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        def _first(key: str) -> str | None:
            vals = qs.get(key)
            return str(vals[0]).strip() if vals and str(vals[0]).strip() else None

        window = _first("window") or "30d"
        provider = _first("provider")
        model = _first("model")
        source = _first("source")
        workspace = _first("workspace")
        last = _first("last")
        days_raw = _first("days")
        days: float | None = None
        if days_raw is not None:
            try:
                days = float(days_raw)
            except ValueError as exc:
                raise GatewayHTTPError(400, f"Invalid 'days' query parameter: {days_raw!r}") from exc
        try:
            return self.ledger.summarize(
                window=window,
                days=days,
                last=last,
                provider=provider,
                model=model,
                source=source,
                workspace=workspace,
            )
        except ValueError as exc:
            raise GatewayHTTPError(400, str(exc)) from exc

    # ------------------------------------------------------------------
    # Multi-Protocol Inference Execution (Redaction + Failover + Streaming)
    # ------------------------------------------------------------------

    def handle_inference(
        self,
        handler: _GatewayRequestHandler,
        *,
        dialect: str,
        body: dict[str, Any],
        auth_key: dict[str, Any] | None,
        session_id: str | None = None,
    ) -> None:
        (
            messages,
            tools,
            requested_model,
            stream,
            reasoning_effort,
            max_tokens,
            has_images,
        ) = normalize_inbound_request(dialect, body)

        remote_data, local_prefixes = self._resolve_access_policy()
        red_settings = load_redaction_settings(root=self.root, global_dir=self.global_dir)
        eff_redaction_cfg = dict(red_settings.get("effective") or {})
        policy_locked = bool(red_settings.get("locked_by_policy"))
        allowed_patterns = (
            list(auth_key.get("allowed_models") or ["all"]) if auth_key is not None else None
        )
        gateway_key_id = str(auth_key["id"]) if auth_key is not None else ""
        est_tokens = _estimate_tokens(messages, tools)

        if session_id is None and isinstance(body.get("metadata"), dict):
            uid = body["metadata"].get("user_id") or body["metadata"].get("session_id")
            if uid:
                session_id = str(uid).strip()

        plan = self.router.plan_route(
            requested_model,
            session_id=session_id,
            estimated_tokens=est_tokens,
            require_vision=has_images,
            remote_data=remote_data,
            local_prefixes=local_prefixes,
            allowed_model_patterns=allowed_patterns,
            reasoning_effort=reasoning_effort,
        )

        # Pre-measure outbound redaction count for candidates that apply redaction.
        pre_red_sess = RedactionSession(eff_redaction_cfg)
        if pre_red_sess.config.effective_flags().get("enabled") and any(
            not (bool(c.unmasked) and not policy_locked) for c in plan.candidates
        ):
            pre_red_sess.redact_payload(messages)
            expected_redactions = pre_red_sess.redaction_count
        else:
            expected_redactions = 0

        streamer = (
            _DialectSSEStreamer(handler, dialect=dialect, route_id=plan.route_id)
            if stream
            else None
        )
        self_base = self.base_url.rstrip("/")

        def _is_retryable(exc: Exception) -> bool:
            if streamer is not None and streamer.headers_committed:
                return False
            if isinstance(exc, PermissionError):
                return False
            code = _extract_http_status(exc)
            if code in (400, 422):
                return False
            if code in (401, 403, 408, 409, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524):
                return True
            return isinstance(exc, (TimeoutError, ConnectionError, OSError))

        def _call_target(target: RouteTarget) -> ModelResponse:
            if target.api_base.rstrip("/") == self_base:
                raise RuntimeError("Gateway self-loop target blocked")
            if streamer is not None:
                streamer.bind_attempt(target)

            eff_unmasked = bool(target.unmasked) and not policy_locked
            attempt_redaction = RedactionSession(eff_redaction_cfg)
            eff_max_tok = max_tokens
            if target.max_output_tokens is not None and target.max_output_tokens > 0:
                eff_max_tok = min(eff_max_tok, int(target.max_output_tokens))

            target_prefixes = local_prefixes
            if remote_data is False and bool(target.local):
                base_p = (
                    list(local_prefixes)
                    if local_prefixes is not None
                    else list(DEFAULT_LOCAL_PREFIXES)
                )
                target_prefixes = list(
                    dict.fromkeys([*base_p, str(target.raw_model), str(target.candidate_id)])
                )

            resp = self.client.chat_stream(
                messages=messages,
                tools=tools,
                model=target.raw_model,
                api_base=target.api_base,
                api_key=target.api_key,
                provider=target.protocol,
                on_delta=streamer.on_delta if streamer is not None else None,
                reasoning_effort=target.reasoning_effort or reasoning_effort,
                pricing=target.pricing,
                remote_data=remote_data,
                local_prefixes=target_prefixes,
                timeout=self.upstream_timeout,
                path_guard=None,
                stream=stream,
                max_tokens=eff_max_tok,
                extra_headers=target.headers,
                redaction=None if eff_unmasked else attempt_redaction,
                unmasked=eff_unmasked,
            )
            if not eff_unmasked and attempt_redaction.config.reversible:
                for tc in resp.tool_calls:
                    raw_a = tc.get("arguments_json") or ""
                    if "\\u27e6FOM:" in raw_a or "\\u27E6FOM:" in raw_a:
                        try:
                            tc["arguments_json"] = json.dumps(
                                attempt_redaction.restore_payload(json.loads(raw_a)),
                                ensure_ascii=False,
                            )
                        except ValueError:
                            pass
            if resp.ttft_ms is not None and isinstance(resp.usage, dict):
                resp.usage["ttft_ms"] = resp.ttft_ms
            return resp

        route_headers = {"X-FoM-Route-Id": plan.route_id}
        workspace_str = str(self.root) if self.root is not None else ""

        try:
            resp, trace = self.router.execute_with_failover(
                plan,
                _call_target,
                session_id=session_id,
                source="gateway",
                workspace=workspace_str,
                gateway_key_id=gateway_key_id,
                redactions_count=expected_redactions,
                is_retryable_fn=_is_retryable,
            )
        except Exception as exc:
            if streamer is not None and streamer.headers_committed:
                return
            reasons = {str(s.get("reason") or "") for s in plan.skipped}
            if isinstance(exc, PermissionError) or (reasons and reasons == {"remote_data_blocked"}):
                raise GatewayHTTPError(
                    403,
                    str(exc),
                    error_type="permission_error",
                    headers=route_headers,
                ) from exc
            if not plan.candidates:
                if "key_disallowed" in reasons:
                    raise GatewayHTTPError(
                        403,
                        f"Model {requested_model!r} is not permitted for this gateway key",
                        error_type="permission_error",
                        headers=route_headers,
                    ) from exc
                if reasons & {"budget_exhausted", "key_budget_exhausted", "cooldown"}:
                    raise GatewayHTTPError(
                        429,
                        str(exc),
                        error_type="rate_limit_error",
                        headers=route_headers,
                    ) from exc
                if reasons <= {"unknown_model", "unknown_provider", "unknown_group"}:
                    raise GatewayHTTPError(
                        404,
                        str(exc),
                        error_type="not_found_error",
                        headers=route_headers,
                    ) from exc
            up_code = _extract_http_status(exc)
            if up_code == 429:
                raise GatewayHTTPError(
                    429,
                    str(exc),
                    error_type="rate_limit_error",
                    headers=route_headers,
                ) from exc
            if up_code in (400, 422):
                raise GatewayHTTPError(
                    400,
                    str(exc),
                    error_type="invalid_request_error",
                    headers=route_headers,
                ) from exc
            raise GatewayHTTPError(
                502,
                str(exc),
                error_type="api_error",
                headers=route_headers,
            ) from exc

        if isinstance(resp.usage, dict):
            resp.usage.pop("ttft_ms", None)

        winner = trace.get("winner") or {}
        served_provider = str(winner.get("provider_id") or "")
        served_raw_model = str(winner.get("raw_model") or "")
        served_full = (
            f"{served_provider}/{served_raw_model}"
            if served_provider and served_raw_model
            else requested_model
        )

        # Reconcile ledger redactions_count if winning candidate had unmasked=True in a mixed pool.
        if resp.redactions_count != expected_redactions:
            rows = self.ledger.recent_requests(window="all", limit=5)
            for row in rows:
                if row.get("route_id") == plan.route_id:
                    row["redactions_count"] = resp.redactions_count
                    self.ledger.record_request(row)
                    break

        if streamer is not None:
            streamer.served_model = served_full
            streamer.finish(resp)
            return

        payload = _encode_non_stream_response(
            dialect,
            resp,
            route_id=plan.route_id,
            served_model=served_full,
        )
        handler._send_json(
            200,
            payload,
            extra_headers={
                "X-FoM-Route-Id": plan.route_id,
                "X-FoM-Served-Model": served_full,
            },
        )

    def handle_translate(
        self,
        handler: _GatewayRequestHandler,
        *,
        body: Any,
        auth_key: dict[str, Any] | None,
    ) -> None:
        """Handle ``POST /v1/fom/translate`` via :class:`TranslationRouter`."""
        if not isinstance(body, dict):
            raise GatewayHTTPError(400, "JSON request body must be an object")

        raw_text = body.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise GatewayHTTPError(400, "'text' must be a non-empty string")

        def _opt_str(field_name: str) -> str | None:
            val = body.get(field_name)
            if val is None:
                return None
            if not isinstance(val, str):
                raise GatewayHTTPError(400, f"'{field_name}' must be a string")
            return val

        target_lang = _opt_str("target_lang")
        service = _opt_str("service")
        model_choice = _opt_str("model_choice")
        main_model = _opt_str("main_model")
        reasoning_effort = _opt_str("reasoning_effort")
        kind = _opt_str("kind") or "text"

        cfg = load_translation_config(self.global_dir)
        eff_service = str(service if service is not None else cfg.service or "bing").strip().lower()

        # Respect FOM_USER_CONFIG even when gateway has no workspace root.
        remote_data, _ = self._resolve_access_policy()
        if not remote_data and eff_service in ("bing", "google"):
            raise GatewayHTTPError(
                403,
                f"Translation service {eff_service!r} is blocked because remote_data=false in policy.",
                error_type="permission_error",
            )

        active_translator = self.translator
        if not remote_data and active_translator.workspace_root is None:
            active_translator = TranslationRouter(
                workspace_root=policy.user_path().parent / "__fom_no_project__",
                global_home=self.global_dir,
                timeout=self.translator.timeout,
                provider_client=self.client,
                registry=self.registry,
                ledger=self.ledger,
                bing_auth_url=self.translator.bing_auth_url,
                bing_translate_url=self.translator.bing_translate_url,
                google_translate_url=self.translator.google_translate_url,
            )

        red_sess: RedactionSession | None = None
        red_settings = load_redaction_settings(root=self.root, global_dir=self.global_dir)
        eff_red_cfg = dict(red_settings.get("effective") or {})
        if eff_red_cfg.get("mode") != "off":
            red_sess = RedactionSession(eff_red_cfg)

        try:
            result = active_translator.translate(
                raw_text,
                target_lang=target_lang,
                service=service,
                model_choice=model_choice,
                main_model=main_model,
                reasoning_effort=reasoning_effort,
                kind=kind,
                redaction_session=red_sess,
            )
        except TranslationError as exc:
            if exc.code == "remote_data_disabled":
                raise GatewayHTTPError(
                    403,
                    str(exc),
                    error_type="permission_error",
                ) from exc
            if exc.code == "invalid_service":
                raise GatewayHTTPError(
                    400,
                    str(exc),
                    error_type="invalid_request_error",
                ) from exc
            raise GatewayHTTPError(
                502,
                str(exc),
                error_type="api_error",
            ) from exc

        handler._send_json(
            200,
            {
                "text": result["text"],
                "translated_text": result["translated_text"],
                "service": result["service"],
                "model": result["model"],
                "target_lang": result["target_lang"],
                "cached": bool(result["cached"]),
                "protected_blocks": int(result["protected_blocks"]),
            },
        )


# ---------------------------------------------------------------------------
# 6. In-Process & Background Lifecycle Helpers
# ---------------------------------------------------------------------------

_SINGLETON_LOCK = threading.RLock()
_IN_PROCESS_GATEWAY: SpineGateway | None = None


def start_in_process_gateway(
    *,
    host: str = DEFAULT_GATEWAY_HOST,
    port: int = DEFAULT_GATEWAY_PORT,
    root: Path | str | None = None,
    global_dir: Path | str | None = None,
    require_auth: bool = False,
) -> dict[str, Any]:
    """Start (or reuse matching) singleton in-process :class:`SpineGateway`."""
    global _IN_PROCESS_GATEWAY
    target_home = get_global_home(global_dir)
    target_root = Path(root).resolve() if root is not None else None

    with _SINGLETON_LOCK:
        cur = _IN_PROCESS_GATEWAY
        if cur is not None and cur.is_running:
            same_cfg = (
                cur.host == host
                and (port == 0 or cur.port == int(port))
                and cur.global_dir == target_home
                and cur.root == target_root
                and bool(cur.require_auth) == bool(require_auth)
            )
            if same_cfg:
                return {**cur.status(), "mode": "in-process"}
            cur.stop()
            _IN_PROCESS_GATEWAY = None

        gw = SpineGateway(
            host=host,
            port=port,
            root=target_root,
            global_dir=target_home,
            require_auth=require_auth,
        )
        info = gw.start()
        _IN_PROCESS_GATEWAY = gw
        return {**info, "mode": "in-process"}


def stop_in_process_gateway() -> dict[str, Any]:
    """Stop the singleton in-process :class:`SpineGateway` if active."""
    global _IN_PROCESS_GATEWAY
    with _SINGLETON_LOCK:
        cur = _IN_PROCESS_GATEWAY
        _IN_PROCESS_GATEWAY = None
        if cur is None:
            return {"ok": True, "running": False, "stopped": False}
        prev_host, prev_port = cur.host, cur.port
        cur.stop()
        return {
            "ok": True,
            "running": False,
            "stopped": True,
            "host": prev_host,
            "port": prev_port,
        }


def in_process_gateway_status() -> dict[str, Any]:
    """Return status of the in-process gateway singleton without network probing."""
    with _SINGLETON_LOCK:
        cur = _IN_PROCESS_GATEWAY
        if cur is not None and cur.is_running:
            return {**cur.status(), "mode": "in-process"}
        return {
            "ok": True,
            "running": False,
            "mode": None,
            "api_base": None,
            "require_auth": False,
            "auth_required": False,
        }


def gateway_status(global_dir: Path | str | None = None) -> dict[str, Any]:
    """Inspect active in-process gateway first, else probe ``<global_home>/gateway.json``."""
    with _SINGLETON_LOCK:
        cur = _IN_PROCESS_GATEWAY
        if cur is not None and cur.is_running:
            if global_dir is None or get_global_home(global_dir) == cur.global_dir:
                return {**cur.status(), "mode": "in-process"}

    gdir = get_global_home(global_dir)
    saved = read_json(gateway_state_path(gdir), default=None)
    if not isinstance(saved, dict) or not saved.get("port"):
        return {
            "ok": True,
            "running": False,
            "mode": None,
            "api_base": None,
            "require_auth": False,
            "auth_required": False,
        }

    raw_host = str(saved.get("host") or DEFAULT_GATEWAY_HOST).strip()
    if raw_host in ("0.0.0.0", ""):
        probe_host = "127.0.0.1"
    elif raw_host in ("::", "[::]"):
        probe_host = "[::1]"
    elif ":" in raw_host and not raw_host.startswith("["):
        probe_host = f"[{raw_host}]"
    else:
        probe_host = raw_host

    port = int(saved["port"])
    raw_saved_pid = saved.get("pid")
    try:
        saved_pid: int | None = int(raw_saved_pid) if raw_saved_pid is not None else None
    except (TypeError, ValueError):
        saved_pid = None
    saved_inst = str(saved.get("instance_id") or "").strip() or None
    saved_auth = bool(saved.get("require_auth") or saved.get("auth_required") or False)

    health_url = f"http://{probe_host}:{port}/health"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirectHandler,
    )
    req = urllib.request.Request(health_url, method="GET")
    port_open = False
    try:
        with opener.open(req, timeout=1.0) as resp:
            port_open = True
            is_fom = resp.headers.get("X-FoM-Gateway") == "1"
            raw_text = resp.read().decode("utf-8", errors="replace")
            if not is_fom:
                return {
                    "ok": True,
                    "running": False,
                    "is_fom_gateway": False,
                    "port_open": True,
                    "stale_state": True,
                    "mode": None,
                    "host": raw_host,
                    "port": port,
                    "api_base": saved.get("api_base"),
                    "pid": None,
                    "instance_id": None,
                    "pid_matches_file": False,
                    "require_auth": saved_auth,
                    "auth_required": saved_auth,
                }
            payload = json.loads(raw_text)
            if isinstance(payload, dict) and payload.get("ok"):
                raw_live_pid = payload.get("pid")
                try:
                    live_pid: int | None = (
                        int(raw_live_pid) if raw_live_pid is not None else None
                    )
                except (TypeError, ValueError):
                    live_pid = None
                live_instance_id = str(payload.get("instance_id") or "").strip() or None
                pid_matches = bool(
                    saved_pid is not None
                    and live_pid is not None
                    and saved_pid == live_pid
                    and (not saved_inst or saved_inst == live_instance_id)
                )
                eff_auth = bool(
                    payload.get("require_auth")
                    if "require_auth" in payload
                    else payload.get("auth_required", saved_auth)
                )
                clean_payload = {
                    k: v for k, v in payload.items() if k != "shutdown_token"
                }
                return {
                    "host": raw_host,
                    "port": port,
                    "api_base": saved.get("api_base") or f"http://{probe_host}:{port}/v1",
                    "started_at": saved.get("started_at"),
                    **clean_payload,
                    "ok": True,
                    "running": True,
                    "is_fom_gateway": True,
                    "port_open": True,
                    "mode": "external",
                    "pid": live_pid,
                    "instance_id": live_instance_id,
                    "pid_matches_file": pid_matches,
                    "require_auth": eff_auth,
                    "auth_required": eff_auth,
                }
    except urllib.error.HTTPError as exc:
        port_open = True
        try:
            is_fom = exc.headers.get("X-FoM-Gateway") == "1"
        finally:
            try:
                exc.close()
            except Exception:
                pass
        if exc.code == 401 and is_fom:
            return {
                "ok": True,
                "running": True,
                "is_fom_gateway": True,
                "port_open": True,
                "mode": "external",
                "require_auth": True,
                "auth_required": True,
                "host": raw_host,
                "port": port,
                "api_base": saved.get("api_base") or f"http://{probe_host}:{port}/v1",
                "pid": None,
                "instance_id": None,
                "pid_matches_file": False,
                "started_at": saved.get("started_at"),
            }
        if not is_fom:
            return {
                "ok": True,
                "running": False,
                "is_fom_gateway": False,
                "port_open": True,
                "stale_state": True,
                "mode": None,
                "host": raw_host,
                "port": port,
                "api_base": saved.get("api_base"),
                "pid": None,
                "instance_id": None,
                "pid_matches_file": False,
                "require_auth": saved_auth,
                "auth_required": saved_auth,
            }
    except Exception:
        pass

    return {
        "ok": True,
        "running": False,
        "port_open": port_open,
        "stale_state": True,
        "mode": None,
        "host": raw_host,
        "port": port,
        "api_base": saved.get("api_base"),
        "pid": None,
        "instance_id": None,
        "pid_matches_file": False,
        "require_auth": saved_auth,
        "auth_required": saved_auth,
    }


__all__ = [
    "DEFAULT_GATEWAY_HOST",
    "DEFAULT_GATEWAY_PORT",
    "GATEWAY_KEY_ACCESS_MODES",
    "GatewayHTTPError",
    "GatewayKeyManager",
    "SpineGateway",
    "gateway_state_path",
    "gateway_status",
    "in_process_gateway_status",
    "normalize_inbound_request",
    "start_in_process_gateway",
    "stop_in_process_gateway",
]
