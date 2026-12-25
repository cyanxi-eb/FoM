"""Pure-stdlib multi-protocol streaming SSE provider client with VCR record/replay."""

from __future__ import annotations

import base64
import http.client
import json
import re
import ssl
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from fom.runtime.budget import compute_cost_usd
from fom.runtime.guard import is_local_model
from fom.runtime.redact import redact_text

SUPPORTED_PROVIDERS = ("openai-chat", "openai-responses", "anthropic")
_DATA_URI_RE = re.compile(r"^data:([^;,]+)?(?:;base64)?,(.*)$", re.DOTALL | re.IGNORECASE)


@dataclass
class ModelResponse:
    """Normalized response returned by :meth:`ProviderClient.chat_stream`."""

    text: str = ""
    tool_calls: list[dict[str, str]] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, Any] = field(
        default_factory=lambda: {
            "model_calls": 1,
            "tool_calls": 0,
            "input_tokens": None,
            "cached_tokens": None,
            "cache_write_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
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
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


_ALLOWED_IMAGE_MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}


def _parse_image_item(item: Any, path_guard: Any = None) -> tuple[str, str, str]:
    """Return ``(media_type, base64_data, data_url)`` for a variety of image representations."""
    media_type = "image/png"
    raw = ""
    if isinstance(item, str):
        raw = item.strip()
    elif isinstance(item, dict):
        media_type = str(item.get("media_type") or item.get("mime_type") or media_type)
        if item.get("url"):
            raw = str(item["url"]).strip()
        elif isinstance(item.get("image_url"), dict) and item["image_url"].get("url"):
            raw = str(item["image_url"]["url"]).strip()
        elif isinstance(item.get("image_url"), str):
            raw = item["image_url"].strip()
        elif isinstance(item.get("source"), dict) and item["source"].get("data"):
            src = item["source"]
            media_type = str(src.get("media_type") or media_type)
            b64 = str(src["data"]).strip()
            return media_type, b64, f"data:{media_type};base64,{b64}"
        elif item.get("data"):
            b64 = str(item["data"]).strip()
            if b64.startswith("data:"):
                raw = b64
            else:
                return media_type, b64, f"data:{media_type};base64,{b64}"
        elif item.get("path"):
            if path_guard is None:
                raise PermissionError("image path requires PathGuard")
            safe_path = path_guard.assert_read(str(item["path"]))
            ext = safe_path.suffix.lower().lstrip(".")
            if ext not in _ALLOWED_IMAGE_MEDIA_TYPES:
                raise ValueError(f"Unsupported image extension: .{ext}")
            media_type = _ALLOWED_IMAGE_MEDIA_TYPES[ext]
            data = safe_path.read_bytes()
            b64 = base64.b64encode(data).decode("ascii")
            return media_type, b64, f"data:{media_type};base64,{b64}"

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
    if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
        fn = tool["function"]
        return (
            str(fn.get("name") or ""),
            str(fn.get("description") or ""),
            dict(fn.get("parameters") or {"type": "object", "properties": {}}),
        )
    return (
        str(tool.get("name") or ""),
        str(tool.get("description") or ""),
        dict(
            tool.get("parameters")
            or tool.get("input_schema")
            or {"type": "object", "properties": {}}
        ),
    )


def _split_content_and_images(
    msg: dict[str, Any],
    path_guard: Any = None,
) -> tuple[str, list[tuple[str, str, str]]]:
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

    extra_imgs = msg.get("images") or []
    if isinstance(extra_imgs, list):
        for img in extra_imgs:
            images.append(_parse_image_item(img, path_guard=path_guard))

    return "".join(text_parts), images


def _resolve_endpoint_url(api_base: str, provider: str) -> str:
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        raise ValueError("api_base is required")
    suffix_map = {
        "openai-chat": "/chat/completions",
        "openai-responses": "/responses",
        "anthropic": "/messages",
    }
    suffix = suffix_map[provider]
    if base.endswith(suffix):
        return base
    if base.endswith("/v1"):
        return base + suffix
    if provider == "anthropic" and base.endswith("/v1/messages"):
        return base
    return base + "/v1" + suffix


def _build_openai_chat_payload(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    model: str,
    reasoning_effort: str | None,
    path_guard: Any = None,
) -> dict[str, Any]:
    out_msgs: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "user")
        text, images = _split_content_and_images(msg, path_guard=path_guard)
        if role == "tool":
            out_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": str(msg.get("tool_call_id") or ""),
                    "content": text,
                }
            )
            continue
        if role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": text if text else None}
            tcs = msg.get("tool_calls") or []
            if tcs:
                entry["tool_calls"] = [
                    {
                        "id": str(tc.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": str(tc.get("name") or ""),
                            "arguments": str(tc.get("arguments_json") or tc.get("arguments") or "{}"),
                        },
                    }
                    for tc in tcs
                ]
            if entry["content"] is None and not tcs:
                entry["content"] = ""
            out_msgs.append(entry)
            continue
        if images:
            blocks: list[dict[str, Any]] = []
            if text:
                blocks.append({"type": "text", "text": text})
            for _mt, _b64, url in images:
                blocks.append({"type": "image_url", "image_url": {"url": url}})
            out_msgs.append({"role": role, "content": blocks})
        else:
            out_msgs.append({"role": role, "content": text})

    payload: dict[str, Any] = {
        "model": model,
        "messages": out_msgs,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {"name": name, "description": desc, "parameters": params},
            }
            for name, desc, params in (_extract_tool_schema(t) for t in tools)
        ]
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    return payload


def _build_openai_responses_payload(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    model: str,
    reasoning_effort: str | None,
    path_guard: Any = None,
) -> dict[str, Any]:
    instructions_parts: list[str] = []
    input_items: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "user")
        text, images = _split_content_and_images(msg, path_guard=path_guard)
        if role == "system":
            if text:
                instructions_parts.append(text)
            continue
        if role == "tool":
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or ""),
                    "output": text,
                }
            )
            continue
        if role == "assistant":
            if text:
                input_items.append(
                    {
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                )
            for tc in msg.get("tool_calls") or []:
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": str(tc.get("id") or ""),
                        "name": str(tc.get("name") or ""),
                        "arguments": str(tc.get("arguments_json") or tc.get("arguments") or "{}"),
                    }
                )
            continue
        blocks: list[dict[str, Any]] = []
        if text:
            blocks.append({"type": "input_text", "text": text})
        for _mt, _b64, url in images:
            blocks.append({"type": "input_image", "image_url": url})
        if not blocks:
            blocks.append({"type": "input_text", "text": ""})
        input_items.append({"role": role, "content": blocks})

    payload: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "stream": True,
    }
    if instructions_parts:
        payload["instructions"] = "\n\n".join(instructions_parts)
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": name,
                "description": desc,
                "parameters": params,
            }
            for name, desc, params in (_extract_tool_schema(t) for t in tools)
        ]
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    return payload


def _build_anthropic_payload(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    model: str,
    reasoning_effort: str | None,
    max_tokens: int = 4096,
    path_guard: Any = None,
) -> dict[str, Any]:
    system_blocks: list[dict[str, Any]] = []
    out_msgs: list[dict[str, Any]] = []

    def _append_msg(role: str, blocks: list[dict[str, Any]]) -> None:
        if out_msgs and out_msgs[-1]["role"] == role:
            out_msgs[-1]["content"].extend(blocks)
        else:
            out_msgs.append({"role": role, "content": blocks})

    for msg in messages:
        role = str(msg.get("role") or "user")
        text, images = _split_content_and_images(msg, path_guard=path_guard)
        if role == "system":
            if text:
                system_blocks.append({"type": "text", "text": text})
            continue
        if role == "tool":
            _append_msg(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": str(msg.get("tool_call_id") or ""),
                        "content": text,
                    }
                ],
            )
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in msg.get("tool_calls") or []:
                raw_args = tc.get("arguments_json") or tc.get("arguments") or "{}"
                if isinstance(raw_args, dict):
                    parsed_input = raw_args
                else:
                    try:
                        parsed_input = json.loads(str(raw_args))
                        if not isinstance(parsed_input, dict):
                            parsed_input = {"value": parsed_input}
                    except (TypeError, ValueError):
                        parsed_input = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or ""),
                        "name": str(tc.get("name") or ""),
                        "input": parsed_input,
                    }
                )
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            _append_msg("assistant", blocks)
            continue
        blocks = []
        for mt, b64, url in images:
            if b64:
                blocks.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": mt, "data": b64},
                    }
                )
            else:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
        if text or not blocks:
            blocks.append({"type": "text", "text": text})
        _append_msg("user", blocks)

    if system_blocks:
        system_blocks[-1]["cache_control"] = {"type": "ephemeral"}

    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens),
        "messages": out_msgs,
        "stream": True,
    }
    if system_blocks:
        payload["system"] = system_blocks
    if tools:
        tool_defs = [
            {"name": name, "description": desc, "input_schema": params}
            for name, desc, params in (_extract_tool_schema(t) for t in tools)
        ]
        tool_defs[-1]["cache_control"] = {"type": "ephemeral"}
        payload["tools"] = tool_defs
    if reasoning_effort:
        budget_map = {"low": 1024, "medium": 4096, "high": 8192}
        if reasoning_effort in budget_map:
            payload["thinking"] = {
                "type": "enabled",
                "budget_tokens": budget_map[reasoning_effort],
            }
    return payload


def _finalize_usage(
    input_tokens: int | None,
    cached_tokens: int | None,
    cache_write_tokens: int | None,
    output_tokens: int | None,
    tool_calls_count: int,
    pricing: dict[str, Any] | None,
) -> dict[str, Any]:
    usage: dict[str, Any] = {
        "model_calls": 1,
        "tool_calls": tool_calls_count,
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "cost_usd": None,
    }
    usage["cost_usd"] = compute_cost_usd(usage, pricing) if pricing else None
    return usage


class _StreamAccumulator:
    """Fold SSE or non-streaming JSON events for any supported provider."""

    def __init__(
        self,
        provider: str,
        pricing: dict[str, Any] | None = None,
        on_delta: Callable[[str], Any] | None = None,
    ) -> None:
        self.provider = provider
        self.pricing = pricing
        self.on_delta = on_delta
        self.text_parts: list[str] = []
        self.finish_reason: str | None = None
        self.raw_events_count = 0
        # OpenAI chat tool calls indexed by `index`
        self._oai_tc: dict[int, dict[str, str]] = {}
        # OpenAI responses tool calls keyed by item_id or call_id
        self._resp_tc_order: list[str] = []
        self._resp_tc: dict[str, dict[str, str]] = {}
        # Anthropic content blocks indexed by `index`
        self._anth_blocks: dict[int, dict[str, Any]] = {}
        self._anth_input: int | None = None
        self._anth_cache_read: int | None = None
        self._anth_cache_write: int | None = None
        self._anth_output: int | None = None
        # Usage buckets
        self.input_tokens: int | None = None
        self.cached_tokens: int | None = None
        self.cache_write_tokens: int | None = None
        self.output_tokens: int | None = None

    def _emit_text(self, chunk: str) -> None:
        if not chunk:
            return
        self.text_parts.append(chunk)
        if self.on_delta is not None:
            self.on_delta(chunk)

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
            self._handle_openai_chat(data)
        elif self.provider == "openai-responses":
            self._handle_openai_responses(event_name, data)
        elif self.provider == "anthropic":
            self._handle_anthropic(event_name, data)

    def _handle_openai_chat(self, data: dict[str, Any]) -> None:
        usage = data.get("usage")
        if isinstance(usage, dict):
            inp = _to_int(usage.get("prompt_tokens") if "prompt_tokens" in usage else usage.get("input_tokens"))
            out = _to_int(usage.get("completion_tokens") if "completion_tokens" in usage else usage.get("output_tokens"))
            if inp is not None:
                self.input_tokens = inp
            if out is not None:
                self.output_tokens = out
            details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
            if isinstance(details, dict) and "cached_tokens" in details:
                self.cached_tokens = _to_int(details.get("cached_tokens"))
            elif "prompt_cache_hit_tokens" in usage:
                self.cached_tokens = _to_int(usage.get("prompt_cache_hit_tokens"))
            if isinstance(details, dict) and "cache_write_tokens" in details:
                self.cache_write_tokens = _to_int(details.get("cache_write_tokens"))

        for choice in data.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            fr = choice.get("finish_reason")
            if isinstance(fr, str) and fr:
                self.finish_reason = fr
            delta = choice.get("delta") or choice.get("message") or {}
            if not isinstance(delta, dict):
                continue
            content = delta.get("content")
            if isinstance(content, str) and content:
                self._emit_text(content)
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                idx = int(tc.get("index", len(self._oai_tc)))
                slot = self._oai_tc.setdefault(idx, {"id": "", "name": "", "arguments_json": ""})
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if isinstance(fn, dict):
                    if fn.get("name"):
                        slot["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["arguments_json"] += str(fn["arguments"])

    def _handle_openai_responses(self, event_name: str | None, data: dict[str, Any]) -> None:
        etype = str(event_name or data.get("type") or "")
        if etype == "response.output_text.delta":
            delta = data.get("delta")
            if isinstance(delta, str):
                self._emit_text(delta)
            return
        if etype == "response.output_item.added":
            item = data.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "function_call":
                key = str(item.get("id") or item.get("call_id") or len(self._resp_tc_order))
                if key not in self._resp_tc:
                    self._resp_tc_order.append(key)
                    self._resp_tc[key] = {
                        "id": str(item.get("call_id") or item.get("id") or key),
                        "name": str(item.get("name") or ""),
                        "arguments_json": str(item.get("arguments") or ""),
                    }
            return
        if etype == "response.function_call_arguments.delta":
            key = str(data.get("item_id") or data.get("call_id") or "")
            if key not in self._resp_tc:
                self._resp_tc_order.append(key)
                self._resp_tc[key] = {"id": key, "name": "", "arguments_json": ""}
            delta = data.get("delta")
            if isinstance(delta, str):
                self._resp_tc[key]["arguments_json"] += delta
            return
        if etype == "response.function_call_arguments.done":
            key = str(data.get("item_id") or data.get("call_id") or "")
            slot = self._resp_tc.setdefault(key, {"id": key, "name": "", "arguments_json": ""})
            if key not in self._resp_tc_order:
                self._resp_tc_order.append(key)
            if isinstance(data.get("arguments"), str):
                slot["arguments_json"] = data["arguments"]
            if data.get("name"):
                slot["name"] = str(data["name"])
            return
        if etype == "response.output_item.done":
            item = data.get("item") or {}
            if not isinstance(item, dict):
                return
            if item.get("type") == "function_call":
                key = str(item.get("id") or item.get("call_id") or "")
                slot = self._resp_tc.setdefault(
                    key,
                    {
                        "id": str(item.get("call_id") or item.get("id") or key),
                        "name": "",
                        "arguments_json": "",
                    },
                )
                if key not in self._resp_tc_order:
                    self._resp_tc_order.append(key)
                if item.get("call_id"):
                    slot["id"] = str(item["call_id"])
                if item.get("name"):
                    slot["name"] = str(item["name"])
                if isinstance(item.get("arguments"), str) and item["arguments"]:
                    slot["arguments_json"] = item["arguments"]
            elif item.get("type") == "message" and not self.text_parts:
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                        self._emit_text(str(part.get("text") or ""))
            return
        if etype in ("response.completed", "response.done"):
            resp = data.get("response") or data
            if isinstance(resp, dict):
                self._apply_responses_usage(resp.get("usage"))
                if resp.get("status") == "completed" and not self.finish_reason:
                    self.finish_reason = "tool_calls" if self._resp_tc else "stop"
                elif resp.get("status"):
                    self.finish_reason = str(resp["status"])
            return
        if etype == "error":
            self.finish_reason = "error"

    def _apply_responses_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        inp = _to_int(usage.get("input_tokens"))
        out = _to_int(usage.get("output_tokens"))
        if inp is not None:
            self.input_tokens = inp
        if out is not None:
            self.output_tokens = out
        details = usage.get("input_tokens_details")
        if isinstance(details, dict):
            if "cached_tokens" in details:
                self.cached_tokens = _to_int(details.get("cached_tokens"))
            if "cache_write_tokens" in details:
                self.cache_write_tokens = _to_int(details.get("cache_write_tokens"))

    def _handle_anthropic(self, event_name: str | None, data: dict[str, Any]) -> None:
        etype = str(event_name or data.get("type") or "")
        if etype == "message_start":
            msg = data.get("message") or {}
            usage = msg.get("usage") if isinstance(msg, dict) else None
            if isinstance(usage, dict):
                self._anth_input = _to_int(usage.get("input_tokens"))
                self._anth_cache_read = _to_int(usage.get("cache_read_input_tokens"))
                self._anth_cache_write = _to_int(usage.get("cache_creation_input_tokens"))
                out = _to_int(usage.get("output_tokens"))
                if out is not None:
                    self._anth_output = out
            return
        if etype == "content_block_start":
            idx = int(data.get("index", len(self._anth_blocks)))
            cb = data.get("content_block") or {}
            if isinstance(cb, dict):
                btype = cb.get("type")
                if btype == "tool_use":
                    init_input = cb.get("input")
                    args_str = (
                        json.dumps(init_input, ensure_ascii=False)
                        if isinstance(init_input, dict) and init_input
                        else ""
                    )
                    self._anth_blocks[idx] = {
                        "type": "tool_use",
                        "id": str(cb.get("id") or ""),
                        "name": str(cb.get("name") or ""),
                        "arguments_json": args_str,
                    }
                elif btype == "text":
                    self._anth_blocks[idx] = {"type": "text"}
                    if cb.get("text"):
                        self._emit_text(str(cb["text"]))
            return
        if etype == "content_block_delta":
            idx = int(data.get("index", 0))
            delta = data.get("delta") or {}
            if not isinstance(delta, dict):
                return
            dtype = delta.get("type")
            if dtype == "text_delta":
                txt = delta.get("text")
                if isinstance(txt, str):
                    self._emit_text(txt)
            elif dtype == "input_json_delta":
                partial = delta.get("partial_json")
                if isinstance(partial, str):
                    slot = self._anth_blocks.setdefault(
                        idx, {"type": "tool_use", "id": "", "name": "", "arguments_json": ""}
                    )
                    slot["arguments_json"] = slot.get("arguments_json", "") + partial
            return
        if etype == "message_delta":
            delta = data.get("delta") or {}
            if isinstance(delta, dict) and delta.get("stop_reason"):
                self.finish_reason = str(delta["stop_reason"])
            usage = data.get("usage")
            if isinstance(usage, dict):
                out = _to_int(usage.get("output_tokens"))
                if out is not None:
                    self._anth_output = out
                if "cache_read_input_tokens" in usage:
                    self._anth_cache_read = _to_int(usage.get("cache_read_input_tokens"))
                if "cache_creation_input_tokens" in usage:
                    self._anth_cache_write = _to_int(usage.get("cache_creation_input_tokens"))
                if "input_tokens" in usage and usage.get("input_tokens") is not None:
                    self._anth_input = _to_int(usage.get("input_tokens"))

    def handle_json_body(self, data: dict[str, Any]) -> None:
        self.raw_events_count += 1
        if self.provider == "openai-chat":
            self._handle_openai_chat(data)
            return
        if self.provider == "openai-responses":
            self._apply_responses_usage(data.get("usage"))
            for item in data.get("output") or []:
                if not isinstance(item, dict):
                    continue
                self._handle_openai_responses("response.output_item.done", {"item": item})
            if not self.finish_reason:
                self.finish_reason = str(data.get("status") or ("tool_calls" if self._resp_tc else "stop"))
            return
        if self.provider == "anthropic":
            usage = data.get("usage")
            if isinstance(usage, dict):
                self._anth_input = _to_int(usage.get("input_tokens"))
                self._anth_cache_read = _to_int(usage.get("cache_read_input_tokens"))
                self._anth_cache_write = _to_int(usage.get("cache_creation_input_tokens"))
                self._anth_output = _to_int(usage.get("output_tokens"))
            for idx, cb in enumerate(data.get("content") or []):
                if not isinstance(cb, dict):
                    continue
                if cb.get("type") == "text":
                    self._emit_text(str(cb.get("text") or ""))
                elif cb.get("type") == "tool_use":
                    self._anth_blocks[idx] = {
                        "type": "tool_use",
                        "id": str(cb.get("id") or ""),
                        "name": str(cb.get("name") or ""),
                        "arguments_json": json.dumps(cb.get("input") or {}, ensure_ascii=False),
                    }
            if data.get("stop_reason"):
                self.finish_reason = str(data["stop_reason"])

    def build(self) -> ModelResponse:
        tool_calls: list[dict[str, str]] = []
        if self.provider == "openai-chat":
            for idx in sorted(self._oai_tc):
                tc = self._oai_tc[idx]
                tool_calls.append(
                    {
                        "id": tc["id"] or f"call_{idx}",
                        "name": tc["name"],
                        "arguments_json": tc["arguments_json"] or "{}",
                    }
                )
            inp, cached, cwrite, out = (
                self.input_tokens,
                self.cached_tokens,
                self.cache_write_tokens,
                self.output_tokens,
            )
        elif self.provider == "openai-responses":
            for i, key in enumerate(self._resp_tc_order):
                tc = self._resp_tc[key]
                tool_calls.append(
                    {
                        "id": tc["id"] or f"call_{i}",
                        "name": tc["name"],
                        "arguments_json": tc["arguments_json"] or "{}",
                    }
                )
            inp, cached, cwrite, out = (
                self.input_tokens,
                self.cached_tokens,
                self.cache_write_tokens,
                self.output_tokens,
            )
        else:
            for idx in sorted(self._anth_blocks):
                blk = self._anth_blocks[idx]
                if blk.get("type") == "tool_use":
                    tool_calls.append(
                        {
                            "id": blk["id"] or f"toolu_{idx}",
                            "name": blk["name"],
                            "arguments_json": blk["arguments_json"] or "{}",
                        }
                    )
            # Normalize Anthropic usage so input_tokens includes cache read + write
            # (matches compute_cost_usd's OpenAI/DeepSeek convention).
            cached = self._anth_cache_read
            cwrite = self._anth_cache_write
            if self._anth_input is not None:
                inp = self._anth_input + (cached or 0) + (cwrite or 0)
            else:
                inp = None
            out = self._anth_output

        finish = self.finish_reason
        if finish is None:
            finish = "tool_calls" if tool_calls else "stop"

        usage = _finalize_usage(inp, cached, cwrite, out, len(tool_calls), self.pricing)
        return ModelResponse(
            text="".join(self.text_parts),
            tool_calls=tool_calls,
            finish_reason=finish,
            usage=usage,
            raw_events_count=self.raw_events_count,
        )


def _open_http(url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError(f"Invalid URL host: {url!r}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if parsed.scheme == "https":
        ctx = ssl.create_default_context()
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ctx
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    return conn, path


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
            raise ValueError(
                f"Unsupported provider {provider!r}; expected one of {SUPPORTED_PROVIDERS}"
            )

        # Hard outbound egress guard — executes BEFORE any network connection.
        if remote_data is False and not is_local_model(model, api_base, local_prefixes):
            raise PermissionError(
                f"remote_data=false blocks non-local model {model!r} (api_base={api_base!r})"
            )

        acc = _StreamAccumulator(provider=provider, pricing=pricing, on_delta=on_delta)

        # Offline deterministic VCR replay (zero network).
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
                kind = rec.get("kind")
                if kind == "sse":
                    acc.handle_sse_event(rec.get("event"), rec.get("data", ""))
                elif kind == "json":
                    body = rec.get("body")
                    if isinstance(body, dict):
                        acc.handle_json_body(body)
            return acc.build()

        url = _resolve_endpoint_url(api_base, provider)
        if provider == "openai-chat":
            payload = _build_openai_chat_payload(
                messages, tools, model, reasoning_effort, path_guard=path_guard
            )
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
            }
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        elif provider == "openai-responses":
            payload = _build_openai_responses_payload(
                messages, tools, model, reasoning_effort, path_guard=path_guard
            )
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
            }
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        else:
            payload = _build_anthropic_payload(
                messages, tools, model, reasoning_effort, path_guard=path_guard
            )
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
                "anthropic-version": "2023-06-01",
            }
            if api_key:
                headers["x-api-key"] = api_key

        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        record_fp = None
        if record_path is not None:
            rp = Path(record_path)
            rp.parent.mkdir(parents=True, exist_ok=True)
            record_fp = rp.open("w", encoding="utf-8", newline="\n")
            record_fp.write(
                json.dumps(
                    {
                        "kind": "meta",
                        "provider": provider,
                        "model": model,
                        "endpoint": url,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
            record_fp.flush()

        conn: http.client.HTTPConnection | None = None
        try:
            conn, path = _open_http(url, timeout=timeout)
            conn.request("POST", path, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                err_raw = resp.read().decode("utf-8", errors="replace")[:1000]
                raise RuntimeError(
                    f"Provider {provider} HTTP {resp.status}: {redact_text(err_raw)}"
                )

            ctype = (resp.getheader("Content-Type") or "").lower()
            if "text/event-stream" in ctype:
                event_name: str | None = None
                data_lines: list[str] = []

                def _flush_event() -> None:
                    nonlocal event_name, data_lines
                    if not data_lines:
                        event_name = None
                        return
                    data_str = "\n".join(data_lines)
                    ev = event_name
                    event_name = None
                    data_lines = []
                    if record_fp is not None:
                        record_fp.write(
                            json.dumps(
                                {"kind": "sse", "event": ev, "data": data_str},
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            + "\n"
                        )
                        record_fp.flush()
                    acc.handle_sse_event(ev, data_str)

                while True:
                    if cancel is not None and cancel.is_set():
                        acc.finish_reason = "cancelled"
                        break
                    raw_line = resp.readline()
                    if not raw_line:
                        _flush_event()
                        break
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line == "":
                        _flush_event()
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip(" "))
            else:
                raw_body = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict):
                    if record_fp is not None:
                        record_fp.write(
                            json.dumps(
                                {"kind": "json", "body": parsed},
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            + "\n"
                        )
                        record_fp.flush()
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
