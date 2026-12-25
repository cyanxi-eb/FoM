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
from fom.runtime.redact import redact_text

SUPPORTED_PROVIDERS = ("openai-chat", "openai-responses", "anthropic")
_DATA_URI_RE = re.compile(r"^data:([^;,]+)?(?:;base64)?,(.*)$", re.DOTALL | re.IGNORECASE)
_ALLOWED_IMAGE_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
_ENDPOINT_SUFFIX = {"openai-chat": "/chat/completions", "openai-responses": "/responses", "anthropic": "/messages"}
_THINK_BUDGET = {"low": 1024, "medium": 4096, "high": 8192}


@dataclass
class ModelResponse:
    """Normalized response returned by :meth:`ProviderClient.chat_stream`."""

    text: str = ""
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "tool_calls": list(self.tool_calls),
            "finish_reason": self.finish_reason,
            "usage": dict(self.usage),
            "raw_events_count": self.raw_events_count,
        }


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


def _resolve_endpoint_url(api_base: str, provider: str) -> str:
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        raise ValueError("api_base is required")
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
) -> tuple[dict[str, Any], dict[str, str]]:
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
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
        payload: dict[str, Any] = {"model": model, "messages": out_msgs, "stream": True, "stream_options": {"include_usage": True}}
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
        payload = {"model": model, "input": items, "stream": True}
        if instructions:
            payload["instructions"] = "\n\n".join(instructions)
        if schemas:
            payload["tools"] = [{"type": "function", "name": n, "description": d, "parameters": p} for n, d, p in schemas]
        if reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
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
    payload = {"model": model, "max_tokens": int(max_tokens), "messages": out_msgs, "stream": True}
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

    def __init__(self, provider: str, pricing: dict[str, Any] | None = None, on_delta: Callable[[str], Any] | None = None) -> None:
        self.provider = provider
        self.pricing = pricing
        self.on_delta = on_delta
        self.text_parts: list[str] = []
        self.finish_reason: str | None = None
        self.raw_events_count = 0
        self._oai_tc: dict[int, dict[str, str]] = {}
        self._resp_order: list[str] = []
        self._resp_tc: dict[str, dict[str, str]] = {}
        self._anth_blocks: dict[int, dict[str, Any]] = {}
        self.input_tokens: int | None = None
        self.cached_tokens: int | None = None
        self.cache_write_tokens: int | None = None
        self.output_tokens: int | None = None

    def _emit_text(self, chunk: str) -> None:
        if chunk:
            self.text_parts.append(chunk)
            if self.on_delta is not None:
                self.on_delta(chunk)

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
        else:
            self._handle_anthropic(event_name, data)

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
        elif etype == "content_block_delta":
            idx = int(data.get("index", 0))
            delta = data.get("delta") or {}
            if not isinstance(delta, dict):
                return
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                self._emit_text(delta["text"])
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
        return ModelResponse(text="".join(self.text_parts), tool_calls=tcs, finish_reason=finish, usage=usage, raw_events_count=self.raw_events_count)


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


class ProviderClient:
    """Streaming SSE client supporting openai-chat, openai-responses, and anthropic."""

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
    ) -> ModelResponse:
        if provider not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported provider {provider!r}; expected one of {SUPPORTED_PROVIDERS}")

        # Hard outbound egress guard — executes BEFORE any network connection.
        if remote_data is False and not is_local_model(model, api_base, local_prefixes):
            raise PermissionError(f"remote_data=false blocks non-local model {model!r} (api_base={api_base!r})")

        acc = _StreamAccumulator(provider=provider, pricing=pricing, on_delta=on_delta)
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
            return acc.build()

        url = _resolve_endpoint_url(api_base, provider)
        payload, headers = _build_request_spec(provider, messages, tools, model, api_key, reasoning_effort, path_guard=path_guard)
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        record_fp = None
        if record_path is not None:
            rp = Path(record_path)
            rp.parent.mkdir(parents=True, exist_ok=True)
            record_fp = rp.open("w", encoding="utf-8", newline="\n")
            _record(record_fp, {"kind": "meta", "provider": provider, "model": model, "endpoint": url})

        conn: http.client.HTTPConnection | None = None
        try:
            conn, path = _open_http(url, timeout=timeout)
            conn.request("POST", path, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                err_raw = resp.read().decode("utf-8", errors="replace")[:1000]
                raise RuntimeError(f"Provider {provider} HTTP {resp.status}: {redact_text(err_raw)}")

            if "text/event-stream" in (resp.getheader("Content-Type") or "").lower():
                for frame in _iter_sse_events(resp, cancel):
                    if frame is None:
                        acc.finish_reason = "cancelled"
                        break
                    ev, data_str = frame
                    _record(record_fp, {"kind": "sse", "event": ev, "data": data_str})
                    acc.handle_sse_event(ev, data_str)
            else:
                parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    _record(record_fp, {"kind": "json", "body": parsed})
                    acc.handle_json_body(parsed)
            return acc.build()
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
