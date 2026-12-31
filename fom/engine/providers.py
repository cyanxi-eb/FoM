"""Pure-stdlib multi-protocol streaming SSE provider client with VCR record/replay."""

from __future__ import annotations

import base64
import http.client
import json
import re
import ssl
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from fom.runtime.budget import compute_cost_usd
from fom.runtime.guard import is_local_model
from fom.runtime.redact import RedactionConfig, RedactionSession, mask_secret, redact_text

SUPPORTED_PROVIDERS = ("openai-chat", "openai-responses", "anthropic", "gemini")
_DATA_URI_RE = re.compile(r"^data:([^;,]+)?(?:;base64)?,(.*)$", re.DOTALL | re.IGNORECASE)
_ALLOWED_IMAGE_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
_ENDPOINT_SUFFIX = {"openai-chat": "/chat/completions", "openai-responses": "/responses", "anthropic": "/messages"}
_THINK_BUDGET = {"low": 1024, "medium": 4096, "high": 8192}


@dataclass
class ModelResponse:
    """Normalized response returned by :meth:`ProviderClient.chat_stream`."""

    text: str = ""
    reasoning_text: str = ""
    tool_calls: list[dict[str, str]] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, Any] = field(
        default_factory=lambda: {
            "model_calls": 1, "tool_calls": 0, "input_tokens": None,
            "cached_tokens": None, "cache_write_tokens": None,
            "output_tokens": None, "cost_usd": None,
        }
    )
    raw_events_count: int = 0
    redactions_count: int = 0
    ttft_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "text": self.text,
            "tool_calls": list(self.tool_calls),
            "finish_reason": self.finish_reason,
            "usage": dict(self.usage),
            "raw_events_count": self.raw_events_count,
        }
        if self.reasoning_text:
            out["reasoning_text"] = self.reasoning_text
        return out


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


def _parse_image_item(item: Any, path_guard: Any = None) -> tuple[str, str, str]:
    """Return ``(media_type, base64_data, data_url)`` with PathGuard enforcement for local paths."""
    media_type, raw = "image/png", ""
    if isinstance(item, str):
        raw = item.strip()
    elif isinstance(item, dict):
        media_type = str(item.get("media_type") or item.get("mime_type") or media_type)
        src = item.get("source") if isinstance(item.get("source"), dict) else None
        if item.get("url"):
            raw = str(item["url"]).strip()
        elif isinstance(item.get("image_url"), dict) and item["image_url"].get("url"):
            raw = str(item["image_url"]["url"]).strip()
        elif isinstance(item.get("image_url"), str):
            raw = item["image_url"].strip()
        elif src and src.get("data"):
            mt = str(src.get("media_type") or media_type)
            b64 = str(src["data"]).strip()
            return mt, b64, f"data:{mt};base64,{b64}"
        elif item.get("data"):
            b64 = str(item["data"]).strip()
            if not b64.startswith("data:"):
                return media_type, b64, f"data:{media_type};base64,{b64}"
            raw = b64
        elif item.get("path"):
            if path_guard is None:
                raise PermissionError("image path requires PathGuard")
            safe_path = path_guard.assert_read(str(item["path"]))
            ext = safe_path.suffix.lower().lstrip(".")
            if ext not in _ALLOWED_IMAGE_EXT:
                raise ValueError(f"Unsupported image extension: .{ext}")
            mt = _ALLOWED_IMAGE_EXT[ext]
            b64 = base64.b64encode(safe_path.read_bytes()).decode("ascii")
            return mt, b64, f"data:{mt};base64,{b64}"

    if raw.startswith("data:"):
        m = _DATA_URI_RE.match(raw)
        if m:
            mt = (m.group(1) or media_type).strip() or media_type
            b64 = re.sub(r"\s+", "", m.group(2))
            return mt, b64, f"data:{mt};base64,{b64}"
    if raw.startswith(("http://", "https://")):
        return media_type, "", raw
    b64 = re.sub(r"\s+", "", raw)
    return media_type, b64, f"data:{media_type};base64,{b64}"


def _extract_tool_schema(tool: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    fn = tool["function"] if tool.get("type") == "function" and isinstance(tool.get("function"), dict) else tool
    params = fn.get("parameters") or fn.get("input_schema") or {"type": "object", "properties": {}}
    return str(fn.get("name") or ""), str(fn.get("description") or ""), dict(params)


def _split_content_and_images(msg: dict[str, Any], path_guard: Any = None) -> tuple[str, list[tuple[str, str, str]]]:
    content = msg.get("content")
    text_parts: list[str] = []
    images: list[tuple[str, str, str]] = []
    if isinstance(content, str):
        text_parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                text_parts.append(block)
            elif isinstance(block, dict):
                btype = str(block.get("type") or "")
                if btype in ("text", "input_text", "output_text"):
                    text_parts.append(str(block.get("text") or ""))
                elif btype in ("image", "image_url", "input_image"):
                    images.append(_parse_image_item(block, path_guard=path_guard))
                elif "text" in block:
                    text_parts.append(str(block["text"]))
    elif content is not None:
        text_parts.append(str(content))
    extra = msg.get("images")
    if isinstance(extra, list):
        images.extend(_parse_image_item(img, path_guard=path_guard) for img in extra)
    return "".join(text_parts), images


def _tc_args_str(tc: dict[str, Any]) -> str:
    return str(tc.get("arguments_json") or tc.get("arguments") or "{}")


def _clean_gemini_schema(schema: Any) -> Any:
    """Strip JSON Schema fields rejected by Gemini's OpenAPI 3.0 subset."""
    if isinstance(schema, dict):
        return {
            k: _clean_gemini_schema(v)
            for k, v in schema.items()
            if k not in ("additionalProperties", "$schema", "default")
        }
    if isinstance(schema, list):
        return [_clean_gemini_schema(x) for x in schema]
    return schema


def _resolve_endpoint_url(api_base: str, provider: str, model: str = "", *, stream: bool = True) -> str:
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        raise ValueError("api_base is required")
    if provider == "gemini":
        if ":streamGenerateContent" in base or ":generateContent" in base:
            return base
        clean_model = str(model or "gemini-2.5-flash").strip()
        if clean_model.startswith("google/"):
            clean_model = clean_model.split("/", 1)[1]
        clean_model = clean_model.removeprefix("models/")
        action = ":streamGenerateContent?alt=sse" if stream else ":generateContent"
        if base.endswith(("/v1beta", "/v1")):
            return f"{base}/models/{clean_model}{action}"
        return f"{base}/v1beta/models/{clean_model}{action}"
    suffix = _ENDPOINT_SUFFIX[provider]
    if base.endswith(suffix):
        return base
    return base + (suffix if base.endswith("/v1") else "/v1" + suffix)


def _build_request_spec(
    provider: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    model: str,
    api_key: str,
    reasoning_effort: str | None,
    path_guard: Any = None,
    max_tokens: int = 4096,
    *,
    stream: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json" if stream else "application/json",
    }
    schemas = [_extract_tool_schema(t) for t in tools] if tools else []

    if provider == "openai-chat":
        out_msgs: list[dict[str, Any]] = []
        for msg in messages:
            role = str(msg.get("role") or "user")
            text, images = _split_content_and_images(msg, path_guard=path_guard)
            if role == "tool":
                out_msgs.append({"role": "tool", "tool_call_id": str(msg.get("tool_call_id") or ""), "content": text})
            elif role == "assistant":
                tcs = msg.get("tool_calls") or []
                entry: dict[str, Any] = {"role": "assistant", "content": text if text else (None if tcs else "")}
                if tcs:
                    entry["tool_calls"] = [
                        {"id": str(tc.get("id") or ""), "type": "function", "function": {"name": str(tc.get("name") or ""), "arguments": _tc_args_str(tc)}}
                        for tc in tcs
                    ]
                out_msgs.append(entry)
            elif images:
                blocks = ([{"type": "text", "text": text}] if text else []) + [{"type": "image_url", "image_url": {"url": u}} for _, _, u in images]
                out_msgs.append({"role": role, "content": blocks})
            else:
                out_msgs.append({"role": role, "content": text})
        payload: dict[str, Any] = {"model": model, "messages": out_msgs, "stream": bool(stream)}
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if schemas:
            payload["tools"] = [{"type": "function", "function": {"name": n, "description": d, "parameters": p}} for n, d, p in schemas]
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return payload, headers

    if provider == "openai-responses":
        instructions: list[str] = []
        items: list[dict[str, Any]] = []
        for msg in messages:
            role = str(msg.get("role") or "user")
            text, images = _split_content_and_images(msg, path_guard=path_guard)
            if role == "system":
                if text:
                    instructions.append(text)
            elif role == "tool":
                items.append({"type": "function_call_output", "call_id": str(msg.get("tool_call_id") or ""), "output": text})
            elif role == "assistant":
                if text:
                    items.append({"role": "assistant", "content": [{"type": "output_text", "text": text}]})
                for tc in msg.get("tool_calls") or []:
                    items.append({"type": "function_call", "call_id": str(tc.get("id") or ""), "name": str(tc.get("name") or ""), "arguments": _tc_args_str(tc)})
            else:
                blocks = ([{"type": "input_text", "text": text}] if text else []) + [{"type": "input_image", "image_url": u} for _, _, u in images]
                items.append({"role": role, "content": blocks or [{"type": "input_text", "text": ""}]})
        payload = {"model": model, "input": items, "stream": bool(stream)}
        if instructions:
            payload["instructions"] = "\n\n".join(instructions)
        if schemas:
            payload["tools"] = [{"type": "function", "name": n, "description": d, "parameters": p} for n, d, p in schemas]
        if reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return payload, headers

    if provider == "gemini":
        sys_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        call_name_by_id: dict[str, str] = {}

        def _push_gem(g_role: str, parts: list[dict[str, Any]]) -> None:
            if not parts:
                return
            if contents and contents[-1]["role"] == g_role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": g_role, "parts": list(parts)})

        for msg in messages:
            role = str(msg.get("role") or "user")
            text, images = _split_content_and_images(msg, path_guard=path_guard)
            if role == "system":
                if text:
                    sys_parts.append({"text": text})
            elif role == "assistant":
                parts: list[dict[str, Any]] = []
                if text:
                    parts.append({"text": text})
                for tc in msg.get("tool_calls") or []:
                    tc_id = str(tc.get("id") or "")
                    tc_name = str(tc.get("name") or "")
                    if tc_id and tc_name:
                        call_name_by_id[tc_id] = tc_name
                    raw_args = tc.get("arguments_json") or tc.get("arguments") or "{}"
                    if isinstance(raw_args, dict):
                        parsed_args = raw_args
                    else:
                        try:
                            parsed_args = json.loads(str(raw_args))
                            if not isinstance(parsed_args, dict):
                                parsed_args = {"value": parsed_args}
                        except (TypeError, ValueError):
                            parsed_args = {}
                    parts.append({"functionCall": {"name": tc_name, "args": parsed_args}})
                _push_gem("model", parts or [{"text": ""}])
            elif role == "tool":
                tc_id = str(msg.get("tool_call_id") or "")
                fn_name = str(msg.get("tool_name") or call_name_by_id.get(tc_id) or tc_id or "tool")
                try:
                    resp_obj = json.loads(text) if text.strip().startswith("{") else {"result": text}
                    if not isinstance(resp_obj, dict):
                        resp_obj = {"result": resp_obj}
                except ValueError:
                    resp_obj = {"result": text}
                _push_gem("user", [{"functionResponse": {"name": fn_name, "response": resp_obj}}])
            else:
                parts = []
                for mt, b64, u in images:
                    if b64:
                        parts.append({"inlineData": {"mimeType": mt, "data": b64}})
                    elif u:
                        parts.append({"fileData": {"mimeType": mt, "fileUri": u}})
                if text or not parts:
                    parts.append({"text": text})
                _push_gem("user", parts)

        gen_cfg: dict[str, Any] = {"maxOutputTokens": int(max_tokens)}
        if reasoning_effort in _THINK_BUDGET:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": _THINK_BUDGET[reasoning_effort]}
        payload = {"contents": contents or [{"role": "user", "parts": [{"text": ""}]}], "generationConfig": gen_cfg}
        if sys_parts:
            payload["systemInstruction"] = {"parts": sys_parts}
        if schemas:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {"name": n, "description": d, "parameters": _clean_gemini_schema(p)}
                        for n, d, p in schemas
                    ]
                }
            ]
        if api_key:
            headers["x-goog-api-key"] = api_key
        return payload, headers

    # anthropic
    system_blocks: list[dict[str, Any]] = []
    out_msgs = []

    def _push(role: str, blks: list[dict[str, Any]]) -> None:
        if out_msgs and out_msgs[-1]["role"] == role:
            out_msgs[-1]["content"].extend(blks)
        else:
            out_msgs.append({"role": role, "content": blks})

    for msg in messages:
        role = str(msg.get("role") or "user")
        text, images = _split_content_and_images(msg, path_guard=path_guard)
        if role == "system":
            if text:
                system_blocks.append({"type": "text", "text": text})
        elif role == "tool":
            _push("user", [{"type": "tool_result", "tool_use_id": str(msg.get("tool_call_id") or ""), "content": text}])
        elif role == "assistant":
            blocks = [{"type": "text", "text": text}] if text else []
            for tc in msg.get("tool_calls") or []:
                raw_args = tc.get("arguments_json") or tc.get("arguments") or "{}"
                if isinstance(raw_args, dict):
                    parsed_in = raw_args
                else:
                    try:
                        parsed_in = json.loads(str(raw_args))
                        if not isinstance(parsed_in, dict):
                            parsed_in = {"value": parsed_in}
                    except (TypeError, ValueError):
                        parsed_in = {}
                blocks.append({"type": "tool_use", "id": str(tc.get("id") or ""), "name": str(tc.get("name") or ""), "input": parsed_in})
            _push("assistant", blocks or [{"type": "text", "text": ""}])
        else:
            blocks = [
                {"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}} if b64
                else {"type": "image", "source": {"type": "url", "url": u}}
                for mt, b64, u in images
            ]
            if text or not blocks:
                blocks.append({"type": "text", "text": text})
            _push("user", blocks)

    if system_blocks:
        system_blocks[-1]["cache_control"] = {"type": "ephemeral"}
    payload = {"model": model, "max_tokens": int(max_tokens), "messages": out_msgs, "stream": bool(stream)}
    if system_blocks:
        payload["system"] = system_blocks
    if schemas:
        tool_defs = [{"name": n, "description": d, "input_schema": p} for n, d, p in schemas]
        tool_defs[-1]["cache_control"] = {"type": "ephemeral"}
        payload["tools"] = tool_defs
    if reasoning_effort in _THINK_BUDGET:
        payload["thinking"] = {"type": "enabled", "budget_tokens": _THINK_BUDGET[reasoning_effort]}
    headers["anthropic-version"] = "2023-06-01"
    if api_key:
        headers["x-api-key"] = api_key
    return payload, headers


def _finalize_usage(
    inp: int | None,
    cached: int | None,
    cwrite: int | None,
    out: int | None,
    tc_count: int,
    pricing: dict[str, Any] | None,
) -> dict[str, Any]:
    usage: dict[str, Any] = {
        "model_calls": 1, "tool_calls": tc_count, "input_tokens": inp,
        "cached_tokens": cached, "cache_write_tokens": cwrite,
        "output_tokens": out, "cost_usd": None,
    }
    usage["cost_usd"] = compute_cost_usd(usage, pricing) if pricing else None
    return usage


class _StreamAccumulator:
    """Fold SSE or non-streaming JSON events for all supported providers."""

    def __init__(
        self,
        provider: str,
        pricing: dict[str, Any] | None = None,
        on_delta: Callable[[str], Any] | None = None,
        on_reasoning_delta: Callable[[str], Any] | None = None,
    ) -> None:
        self.provider = provider
        self.pricing = pricing
        self.on_delta = on_delta
        self.on_reasoning_delta = on_reasoning_delta
        self.text_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.finish_reason: str | None = None
        self.raw_events_count = 0
        self._oai_tc: dict[int, dict[str, str]] = {}
        self._resp_order: list[str] = []
        self._resp_tc: dict[str, dict[str, str]] = {}
        self._anth_blocks: dict[int, dict[str, Any]] = {}
        self._gem_tc: list[dict[str, str]] = []
        self.input_tokens: int | None = None
        self.cached_tokens: int | None = None
        self.cache_write_tokens: int | None = None
        self.output_tokens: int | None = None

    def _emit_text(self, chunk: str) -> None:
        if chunk:
            self.text_parts.append(chunk)
            if self.on_delta is not None:
                self.on_delta(chunk)

    def _emit_reasoning(self, chunk: str) -> None:
        if chunk:
            self.reasoning_parts.append(chunk)
            if self.on_reasoning_delta is not None:
                self.on_reasoning_delta(chunk)

    def _apply_usage(self, usage: Any, *, anthropic: bool = False) -> None:
        if not isinstance(usage, dict):
            return
        inp = _to_int(usage.get("prompt_tokens") if "prompt_tokens" in usage else usage.get("input_tokens"))
        out = _to_int(usage.get("completion_tokens") if "completion_tokens" in usage else usage.get("output_tokens"))
        if inp is not None:
            self.input_tokens = inp
        if out is not None:
            self.output_tokens = out
        if anthropic:
            if "cache_read_input_tokens" in usage:
                self.cached_tokens = _to_int(usage.get("cache_read_input_tokens"))
            if "cache_creation_input_tokens" in usage:
                self.cache_write_tokens = _to_int(usage.get("cache_creation_input_tokens"))
            return
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
        if isinstance(details, dict):
            if "cached_tokens" in details:
                self.cached_tokens = _to_int(details.get("cached_tokens"))
            if "cache_write_tokens" in details:
                self.cache_write_tokens = _to_int(details.get("cache_write_tokens"))
        elif "prompt_cache_hit_tokens" in usage:
            self.cached_tokens = _to_int(usage.get("prompt_cache_hit_tokens"))

    def _resp_slot(self, key: str, call_id: str | None = None) -> dict[str, str]:
        if key not in self._resp_tc:
            self._resp_order.append(key)
            self._resp_tc[key] = {"id": call_id or key, "name": "", "arguments_json": ""}
        return self._resp_tc[key]

    def handle_sse_event(self, event_name: str | None, data_str: str) -> None:
        if data_str == "[DONE]":
            return
        try:
            data = json.loads(data_str)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return
        self.raw_events_count += 1
        if self.provider == "openai-chat":
            self._handle_chat(data)
        elif self.provider == "openai-responses":
            self._handle_responses(event_name, data)
        elif self.provider == "gemini":
            self._handle_gemini(data)
        else:
            self._handle_anthropic(event_name, data)

    def _handle_gemini(self, data: dict[str, Any]) -> None:
        um = data.get("usageMetadata")
        if isinstance(um, dict):
            inp = _to_int(um.get("promptTokenCount"))
            out = _to_int(um.get("candidatesTokenCount"))
            cac = _to_int(um.get("cachedContentTokenCount"))
            if inp is not None:
                self.input_tokens = inp
            if out is not None:
                self.output_tokens = out
            if cac is not None:
                self.cached_tokens = cac
        for cand in data.get("candidates") or []:
            if not isinstance(cand, dict):
                continue
            fr = cand.get("finishReason")
            if isinstance(fr, str) and fr:
                self.finish_reason = "stop" if fr.upper() == "STOP" else fr.lower()
            content = cand.get("content") or {}
            if not isinstance(content, dict):
                continue
            for part in content.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("thought") is True:
                    if isinstance(part.get("text"), str) and part["text"]:
                        self._emit_reasoning(part["text"])
                    continue
                if isinstance(part.get("text"), str) and part["text"]:
                    self._emit_text(part["text"])
                fc = part.get("functionCall")
                if isinstance(fc, dict) and fc.get("name"):
                    cid = str(fc.get("id") or f"call_gem_{len(self._gem_tc)}")
                    self._gem_tc.append(
                        {
                            "id": cid,
                            "name": str(fc["name"]),
                            "arguments_json": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                        }
                    )

    def _handle_chat(self, data: dict[str, Any]) -> None:
        self._apply_usage(data.get("usage"))
        for choice in data.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]:
                self.finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or choice.get("message") or {}
            if not isinstance(delta, dict):
                continue
            r_chunk = delta.get("reasoning_content")
            if not isinstance(r_chunk, str) or not r_chunk:
                r_chunk = delta.get("reasoning")
            if isinstance(r_chunk, str) and r_chunk:
                self._emit_reasoning(r_chunk)
            if isinstance(delta.get("content"), str) and delta["content"]:
                self._emit_text(delta["content"])
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                idx = int(tc.get("index", len(self._oai_tc)))
                slot = self._oai_tc.setdefault(idx, {"id": "", "name": "", "arguments_json": ""})
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if isinstance(fn, dict):
                    slot["name"] += str(fn.get("name") or "")
                    slot["arguments_json"] += str(fn.get("arguments") or "")

    def _handle_responses(self, event_name: str | None, data: dict[str, Any]) -> None:
        etype = str(event_name or data.get("type") or "")
        if etype == "response.output_text.delta":
            if isinstance(data.get("delta"), str):
                self._emit_text(data["delta"])
        elif etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta", "response.reasoning.delta"):
            if isinstance(data.get("delta"), str):
                self._emit_reasoning(data["delta"])
        elif etype in ("response.output_item.added", "response.output_item.done"):
            item = data.get("item") or {}
            if not isinstance(item, dict):
                return
            if item.get("type") == "function_call":
                key = str(item.get("id") or item.get("call_id") or len(self._resp_order))
                slot = self._resp_slot(key, str(item.get("call_id") or item.get("id") or key))
                if item.get("call_id"):
                    slot["id"] = str(item["call_id"])
                if item.get("name"):
                    slot["name"] = str(item["name"])
                if isinstance(item.get("arguments"), str) and item["arguments"]:
                    slot["arguments_json"] = item["arguments"]
            elif etype == "response.output_item.done" and item.get("type") == "message" and not self.text_parts:
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                        self._emit_text(str(part.get("text") or ""))
            elif etype == "response.output_item.done" and item.get("type") == "reasoning" and not self.reasoning_parts:
                for part in (item.get("summary") or item.get("content") or []):
                    if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]:
                        self._emit_reasoning(part["text"])
        elif etype == "response.function_call_arguments.delta":
            slot = self._resp_slot(str(data.get("item_id") or data.get("call_id") or ""))
            if isinstance(data.get("delta"), str):
                slot["arguments_json"] += data["delta"]
        elif etype == "response.function_call_arguments.done":
            slot = self._resp_slot(str(data.get("item_id") or data.get("call_id") or ""))
            if isinstance(data.get("arguments"), str):
                slot["arguments_json"] = data["arguments"]
            if data.get("name"):
                slot["name"] = str(data["name"])
        elif etype in ("response.completed", "response.done"):
            resp = data.get("response") or data
            if isinstance(resp, dict):
                self._apply_usage(resp.get("usage"))
                st = resp.get("status")
                if st == "completed" and not self.finish_reason:
                    self.finish_reason = "tool_calls" if self._resp_tc else "stop"
                elif st:
                    self.finish_reason = str(st)
        elif etype == "error":
            self.finish_reason = "error"

    def _handle_anthropic(self, event_name: str | None, data: dict[str, Any]) -> None:
        etype = str(event_name or data.get("type") or "")
        if etype == "message_start":
            msg = data.get("message") or {}
            self._apply_usage(msg.get("usage") if isinstance(msg, dict) else None, anthropic=True)
        elif etype == "content_block_start":
            idx = int(data.get("index", len(self._anth_blocks)))
            cb = data.get("content_block") or {}
            if not isinstance(cb, dict):
                return
            if cb.get("type") == "tool_use":
                init_in = cb.get("input")
                args_s = json.dumps(init_in, ensure_ascii=False) if isinstance(init_in, dict) and init_in else ""
                self._anth_blocks[idx] = {"type": "tool_use", "id": str(cb.get("id") or ""), "name": str(cb.get("name") or ""), "arguments_json": args_s}
            elif cb.get("type") == "text":
                self._anth_blocks[idx] = {"type": "text"}
                if cb.get("text"):
                    self._emit_text(str(cb["text"]))
            elif cb.get("type") == "thinking":
                self._anth_blocks[idx] = {"type": "thinking"}
                if isinstance(cb.get("thinking"), str) and cb["thinking"]:
                    self._emit_reasoning(cb["thinking"])
        elif etype == "content_block_delta":
            idx = int(data.get("index", 0))
            delta = data.get("delta") or {}
            if not isinstance(delta, dict):
                return
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                self._emit_text(delta["text"])
            elif delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
                self._emit_reasoning(delta["thinking"])
            elif delta.get("type") == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                slot = self._anth_blocks.setdefault(idx, {"type": "tool_use", "id": "", "name": "", "arguments_json": ""})
                slot["arguments_json"] = slot.get("arguments_json", "") + delta["partial_json"]
        elif etype == "message_delta":
            delta = data.get("delta") or {}
            if isinstance(delta, dict) and delta.get("stop_reason"):
                self.finish_reason = str(delta["stop_reason"])
            self._apply_usage(data.get("usage"), anthropic=True)

    def handle_json_body(self, data: dict[str, Any]) -> None:
        self.raw_events_count += 1
        if self.provider == "openai-chat":
            self._handle_chat(data)
        elif self.provider == "gemini":
            self._handle_gemini(data)
        elif self.provider == "openai-responses":
            self._apply_usage(data.get("usage"))
            for item in data.get("output") or []:
                if isinstance(item, dict):
                    self._handle_responses("response.output_item.done", {"item": item})
            if not self.finish_reason:
                self.finish_reason = str(data.get("status") or ("tool_calls" if self._resp_tc else "stop"))
        else:
            self._apply_usage(data.get("usage"), anthropic=True)
            for idx, cb in enumerate(data.get("content") or []):
                if not isinstance(cb, dict):
                    continue
                if cb.get("type") == "text":
                    self._emit_text(str(cb.get("text") or ""))
                elif cb.get("type") == "thinking":
                    if isinstance(cb.get("thinking"), str) and cb["thinking"]:
                        self._emit_reasoning(cb["thinking"])
                elif cb.get("type") == "tool_use":
                    self._anth_blocks[idx] = {
                        "type": "tool_use", "id": str(cb.get("id") or ""),
                        "name": str(cb.get("name") or ""),
                        "arguments_json": json.dumps(cb.get("input") or {}, ensure_ascii=False),
                    }
            if data.get("stop_reason"):
                self.finish_reason = str(data["stop_reason"])

    def build(self) -> ModelResponse:
        if self.provider == "openai-chat":
            tcs = [
                {"id": self._oai_tc[i]["id"] or f"call_{i}", "name": self._oai_tc[i]["name"], "arguments_json": self._oai_tc[i]["arguments_json"] or "{}"}
                for i in sorted(self._oai_tc)
            ]
            inp = self.input_tokens
        elif self.provider == "openai-responses":
            tcs = [
                {"id": self._resp_tc[k]["id"] or f"call_{i}", "name": self._resp_tc[k]["name"], "arguments_json": self._resp_tc[k]["arguments_json"] or "{}"}
                for i, k in enumerate(self._resp_order)
            ]
            inp = self.input_tokens
        elif self.provider == "gemini":
            tcs = list(self._gem_tc)
            if tcs:
                self.finish_reason = "tool_calls"
            inp = self.input_tokens
        else:
            tcs = [
                {"id": b["id"] or f"toolu_{i}", "name": b["name"], "arguments_json": b["arguments_json"] or "{}"}
                for i in sorted(self._anth_blocks)
                if (b := self._anth_blocks[i]).get("type") == "tool_use"
            ]
            # Normalize Anthropic input_tokens to include cache read + write (OpenAI convention).
            inp = (
                self.input_tokens + (self.cached_tokens or 0) + (self.cache_write_tokens or 0)
                if self.input_tokens is not None
                else None
            )
        finish = self.finish_reason or ("tool_calls" if tcs else "stop")
        usage = _finalize_usage(inp, self.cached_tokens, self.cache_write_tokens, self.output_tokens, len(tcs), self.pricing)
        return ModelResponse(
            text="".join(self.text_parts),
            reasoning_text="".join(self.reasoning_parts),
            tool_calls=tcs,
            finish_reason=finish,
            usage=usage,
            raw_events_count=self.raw_events_count,
        )


def _iter_sse_events(resp: http.client.HTTPResponse, cancel: threading.Event | None) -> Iterator[tuple[str | None, str] | None]:
    """Yield ``(event_name, data_str)`` frames, or ``None`` if *cancel* fires."""
    event_name: str | None = None
    data_lines: list[str] = []
    while True:
        if cancel is not None and cancel.is_set():
            yield None
            return
        raw = resp.readline()
        if not raw:
            if data_lines:
                yield event_name, "\n".join(data_lines)
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                yield event_name, "\n".join(data_lines)
                data_lines = []
            event_name = None
        elif line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))


def _open_http(url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError(f"Invalid URL host: {url!r}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(parsed.hostname, port, timeout=timeout, context=ssl.create_default_context()), path
    return http.client.HTTPConnection(parsed.hostname, port, timeout=timeout), path


def _record(fp: Any, obj: dict[str, Any]) -> None:
    if fp is not None:
        fp.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
        fp.flush()


def _scrub_provider_error(
    msg: str,
    api_key: str,
    extra_headers: dict[str, str] | None,
) -> str:
    """Scrub standard credential patterns plus explicit *api_key* and *extra_headers* values."""
    cleaned = redact_text(str(msg or ""))
    secrets: list[str] = []
    if api_key:
        ak = str(api_key)
        if ak.strip():
            secrets.append(ak.strip())
            if ak != ak.strip():
                secrets.append(ak)
    if isinstance(extra_headers, dict):
        for hv in extra_headers.values():
            if hv is None:
                continue
            sv = str(hv)
            st = sv.strip()
            if not st:
                continue
            secrets.append(st)
            if sv != st:
                secrets.append(sv)
            if st.lower().startswith("bearer "):
                bare = st[7:].strip()
                if bare:
                    secrets.append(bare)
    for sec in sorted(set(secrets), key=len, reverse=True):
        if sec and sec in cleaned:
            cleaned = cleaned.replace(sec, mask_secret(sec))
    return cleaned[:1000]


class ProviderClient:
    """Streaming SSE client supporting openai-chat, openai-responses, anthropic, and gemini."""

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str = "",
        api_base: str = "http://127.0.0.1:3425/v1",
        api_key: str = "",
        provider: str = "openai-chat",
        on_delta: Callable[[str], Any] | None = None,
        cancel: threading.Event | None = None,
        reasoning_effort: str | None = None,
        pricing: dict[str, Any] | None = None,
        remote_data: bool = True,
        local_prefixes: list[str] | None = None,
        timeout: float = 180,
        record_path: str | Path | None = None,
        replay_path: str | Path | None = None,
        path_guard: Any = None,
        *,
        stream: bool = True,
        max_tokens: int = 4096,
        extra_headers: dict[str, str] | None = None,
        redaction: RedactionSession | RedactionConfig | dict[str, Any] | None = None,
        unmasked: bool = False,
        on_first_token: Callable[[], Any] | None = None,
        on_reasoning_delta: Callable[[str], Any] | None = None,
    ) -> ModelResponse:
        if provider not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported provider {provider!r}; expected one of {SUPPORTED_PROVIDERS}")

        # Hard outbound egress guard — executes BEFORE any network connection.
        if remote_data is False and not is_local_model(model, api_base, local_prefixes):
            raise PermissionError(f"remote_data=false blocks non-local model {model!r} (api_base={api_base!r})")

        import time as _time

        t_start = _time.perf_counter()
        ttft_ms: float | None = None
        first_seen = False

        red_sess: RedactionSession | None = None
        if redaction is not None and not unmasked:
            red_sess = redaction if isinstance(redaction, RedactionSession) else RedactionSession(redaction)
        red_active = bool(red_sess is not None and red_sess.config.effective_flags().get("enabled"))
        red_before = red_sess.redaction_count if red_sess is not None else 0
        eff_messages = red_sess.redact_payload(messages) if (red_active and red_sess is not None) else messages

        restorer = (
            red_sess.stream_restorer(on_delta)
            if (red_active and red_sess is not None and red_sess.config.reversible)
            else None
        )
        reasoning_restorer = (
            red_sess.stream_restorer(on_reasoning_delta)
            if (red_active and red_sess is not None and red_sess.config.reversible and on_reasoning_delta is not None)
            else None
        )

        def _wrapped_delta(chunk: str) -> None:
            nonlocal first_seen, ttft_ms
            if not first_seen:
                first_seen = True
                ttft_ms = round((_time.perf_counter() - t_start) * 1000.0, 2)
                if on_first_token is not None:
                    on_first_token()
            if restorer is not None:
                restorer(chunk)
            elif on_delta is not None:
                on_delta(chunk)

        def _wrapped_reasoning_delta(chunk: str) -> None:
            nonlocal first_seen, ttft_ms
            if not first_seen:
                first_seen = True
                ttft_ms = round((_time.perf_counter() - t_start) * 1000.0, 2)
                if on_first_token is not None:
                    on_first_token()
            if reasoning_restorer is not None:
                reasoning_restorer(chunk)
            elif on_reasoning_delta is not None:
                on_reasoning_delta(chunk)

        def _finalize_response(built: ModelResponse) -> ModelResponse:
            if restorer is not None:
                restorer.flush()
            if reasoning_restorer is not None:
                reasoning_restorer.flush()
            if red_active and red_sess is not None:
                built.redactions_count = max(0, red_sess.redaction_count - red_before)
                if red_sess.config.reversible:
                    built.text = red_sess.restore_str(built.text)
                    if built.reasoning_text:
                        built.reasoning_text = red_sess.restore_str(built.reasoning_text)
                    built.tool_calls = red_sess.restore_payload(built.tool_calls)
            built.ttft_ms = ttft_ms
            return built

        acc = _StreamAccumulator(
            provider=provider,
            pricing=pricing,
            on_delta=_wrapped_delta if (on_delta is not None or restorer is not None or on_first_token is not None) else None,
            on_reasoning_delta=_wrapped_reasoning_delta if (on_reasoning_delta is not None or reasoning_restorer is not None or on_first_token is not None) else None,
        )
        if replay_path is not None:
            rpath = Path(replay_path)
            if not rpath.is_file():
                raise FileNotFoundError(f"VCR replay file not found: {rpath}")
            for line in rpath.read_text(encoding="utf-8").splitlines():
                if cancel is not None and cancel.is_set():
                    acc.finish_reason = "cancelled"
                    break
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("kind") == "sse":
                    acc.handle_sse_event(rec.get("event"), rec.get("data", ""))
                elif rec.get("kind") == "json" and isinstance(rec.get("body"), dict):
                    acc.handle_json_body(rec["body"])
            return _finalize_response(acc.build())

        url = _resolve_endpoint_url(api_base, provider, model, stream=stream)
        payload, headers = _build_request_spec(
            provider,
            eff_messages,
            tools,
            model,
            api_key,
            reasoning_effort,
            path_guard=path_guard,
            max_tokens=max_tokens,
            stream=stream,
        )
        if extra_headers:
            for hk, hv in extra_headers.items():
                if hk and hv is not None:
                    headers[str(hk)] = str(hv)
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        record_fp = None
        if record_path is not None:
            rp = Path(record_path)
            rp.parent.mkdir(parents=True, exist_ok=True)
            record_fp = rp.open("w", encoding="utf-8", newline="\n")
            _record(record_fp, {"kind": "meta", "provider": provider, "model": model, "endpoint": url})

        conn: http.client.HTTPConnection | None = None
        try:
            try:
                conn, path = _open_http(url, timeout=timeout)
                conn.request("POST", path, body=body_bytes, headers=headers)
                resp = conn.getresponse()
            except TimeoutError as exc:
                raise TimeoutError(_scrub_provider_error(str(exc), api_key, extra_headers)) from None
            except ConnectionError as exc:
                raise ConnectionError(_scrub_provider_error(str(exc), api_key, extra_headers)) from None
            except OSError as exc:
                raise OSError(_scrub_provider_error(str(exc), api_key, extra_headers)) from None
            except ValueError as exc:
                raise ValueError(_scrub_provider_error(str(exc), api_key, extra_headers)) from None
            except Exception as exc:
                raise RuntimeError(
                    f"Provider {provider} request error: {_scrub_provider_error(str(exc), api_key, extra_headers)}"
                ) from None

            if 300 <= resp.status < 400:
                try:
                    resp.read(4096)
                except Exception:
                    pass
                raise RuntimeError(f"Provider {provider} HTTP {resp.status}: redirect blocked")
            if resp.status < 200 or resp.status >= 300:
                err_raw = resp.read().decode("utf-8", errors="replace")[:2000]
                raise RuntimeError(
                    f"Provider {provider} HTTP {resp.status}: {_scrub_provider_error(err_raw, api_key, extra_headers)}"
                )

            raw_body = ""
            try:
                if "text/event-stream" in (resp.getheader("Content-Type") or "").lower():
                    for frame in _iter_sse_events(resp, cancel):
                        if frame is None:
                            acc.finish_reason = "cancelled"
                            break
                        if not first_seen:
                            first_seen = True
                            ttft_ms = round((_time.perf_counter() - t_start) * 1000.0, 2)
                            if on_first_token is not None:
                                on_first_token()
                        ev, data_str = frame
                        _record(record_fp, {"kind": "sse", "event": ev, "data": data_str})
                        acc.handle_sse_event(ev, data_str)
                else:
                    raw_body = resp.read().decode("utf-8", errors="replace")
                    if not first_seen:
                        first_seen = True
                        ttft_ms = round((_time.perf_counter() - t_start) * 1000.0, 2)
                        if on_first_token is not None:
                            on_first_token()
                    parsed = json.loads(raw_body)
                    if isinstance(parsed, dict):
                        _record(record_fp, {"kind": "json", "body": parsed})
                        acc.handle_json_body(parsed)
            except TimeoutError as exc:
                raise TimeoutError(_scrub_provider_error(str(exc), api_key, extra_headers)) from None
            except ConnectionError as exc:
                raise ConnectionError(_scrub_provider_error(str(exc), api_key, extra_headers)) from None
            except OSError as exc:
                raise OSError(_scrub_provider_error(str(exc), api_key, extra_headers)) from None
            except ValueError as exc:
                detail = f"{exc}: {raw_body[:400]}" if raw_body else str(exc)
                raise RuntimeError(
                    f"Provider {provider} parse error: {_scrub_provider_error(detail, api_key, extra_headers)}"
                ) from None
            except Exception as exc:
                raise RuntimeError(
                    f"Provider {provider} stream error: {_scrub_provider_error(str(exc), api_key, extra_headers)}"
                ) from None

            return _finalize_response(acc.build())
        finally:
            if record_fp is not None:
                try:
                    record_fp.close()
                except OSError:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str = "",
        api_base: str = "http://127.0.0.1:3425/v1",
        api_key: str = "",
        provider: str = "openai-chat",
        on_delta: Callable[[str], Any] | None = None,
        cancel: threading.Event | None = None,
        reasoning_effort: str | None = None,
        pricing: dict[str, Any] | None = None,
        remote_data: bool = True,
        local_prefixes: list[str] | None = None,
        timeout: float = 180,
        record_path: str | Path | None = None,
        replay_path: str | Path | None = None,
        path_guard: Any = None,
        *,
        stream: bool = True,
        max_tokens: int = 4096,
        extra_headers: dict[str, str] | None = None,
        redaction: RedactionSession | RedactionConfig | dict[str, Any] | None = None,
        unmasked: bool = False,
        on_first_token: Callable[[], Any] | None = None,
        on_reasoning_delta: Callable[[str], Any] | None = None,
    ) -> ModelResponse:
        """Alias for :meth:`chat_stream` supporting streaming/non-streaming completion and CoT capture."""
        return self.chat_stream(
            messages=messages,
            tools=tools,
            model=model,
            api_base=api_base,
            api_key=api_key,
            provider=provider,
            on_delta=on_delta,
            cancel=cancel,
            reasoning_effort=reasoning_effort,
            pricing=pricing,
            remote_data=remote_data,
            local_prefixes=local_prefixes,
            timeout=timeout,
            record_path=record_path,
            replay_path=replay_path,
            path_guard=path_guard,
            stream=stream,
            max_tokens=max_tokens,
            extra_headers=extra_headers,
            redaction=redaction,
            unmasked=unmasked,
            on_first_token=on_first_token,
            on_reasoning_delta=on_reasoning_delta,
        )
