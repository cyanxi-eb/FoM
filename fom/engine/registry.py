"""Native Model Spine provider registry, vendor presets, key pool, and health probes.

Pure Python 3.11+ standard library. Persists provider configuration atomically in
``<global_home>/spine.json`` while preserving sibling top-level keys (``groups``,
``redaction``, ``gateway_keys``) and guaranteeing that all public APIs return
strictly masked credentials.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fom.runtime import redact as redact_mod
from fom.runtime.db import atomic_write_json, now_iso, read_json
from fom.runtime.guard import is_local_model
from fom.runtime.redact import redact_text

SUPPORTED_PROTOCOLS = ("openai-chat", "openai-responses", "anthropic", "gemini")
PROVIDER_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
_MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_./:@+-]{0,180}$")
_SAFE_HEADER_ALLOWLIST = frozenset(
    {
        "accept",
        "content-type",
        "user-agent",
        "http-referer",
        "x-title",
        "anthropic-version",
        "openai-beta",
        "openai-organization",
    }
)
_KEY_PREFIX_RE = re.compile(r"^([A-Za-z0-9]{2,6}[-_])")

SPINE_CONFIG_LOCK = threading.RLock()

COOLDOWN_BASE_SECONDS = 60.0
COOLDOWN_MAX_SECONDS = 1800.0


def _fallback_mask(secret: str | None) -> str:
    """Mask *secret* without ever exposing the full value."""
    if not secret:
        return ""
    s = str(secret).strip()
    if not s:
        return ""
    n = len(s)
    if n <= 8:
        return "••••"
    if n < 12:
        return f"{s[:2]}••••{s[-2:]}"
    m = _KEY_PREFIX_RE.match(s)
    if m and n >= len(m.group(1)) + 8:
        prefix = m.group(1)
    else:
        prefix = s[:3]
    return f"{prefix}••••{s[-4:]}"


def _mask_secret(secret: str | None) -> str:
    """Delegate secret masking to ``fom.runtime.redact.mask_secret`` if available."""
    if not secret:
        return ""
    s = str(secret).strip()
    if not s:
        return ""
    fn = getattr(redact_mod, "mask_secret", None)
    if callable(fn):
        try:
            masked = str(fn(s))
            if s not in masked and masked:
                return masked
        except Exception:
            pass
    return _fallback_mask(s)


mask_secret = _mask_secret


def mask_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    """Return a copy of *headers* masking all values except safe non-secret metadata headers."""
    if not isinstance(headers, dict):
        return {}
    out: dict[str, str] = {}
    for raw_k, raw_v in headers.items():
        k = str(raw_k).strip()
        if not k:
            continue
        v = "" if raw_v is None else str(raw_v)
        if not v:
            out[k] = ""
        elif k.lower() in _SAFE_HEADER_ALLOWLIST and redact_text(v) == v:
            out[k] = v
        else:
            out[k] = _mask_secret(v)
    return out


def _scrub_error(msg: str, secrets_to_hide: list[str] | None = None) -> str:
    """Redact credentials and any explicit *secrets_to_hide* from *msg*."""
    cleaned = redact_text(str(msg or ""), limit=600)
    for sec in secrets_to_hide or ():
        if sec and sec in cleaned:
            cleaned = cleaned.replace(sec, _mask_secret(sec))
    return cleaned


def get_global_home(global_dir: Path | str | None = None) -> Path:
    """Resolve and ensure the FoM global configuration home directory."""
    raw: Path | str | None = global_dir
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        env_home = (os.environ.get("FOM_GLOBAL_HOME") or "").strip()
        raw = Path(env_home) if env_home else (Path.home() / ".config" / "fom")
    home = Path(raw).expanduser().resolve()
    home.mkdir(parents=True, exist_ok=True)
    return home


def spine_config_path(global_dir: Path | str | None = None) -> Path:
    """Return ``<global_home>/spine.json``."""
    return get_global_home(global_dir) / "spine.json"


def _write_spine_file(path: Path, data: dict[str, Any]) -> None:
    atomic_write_json(path, data, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_spine_config(global_dir: Path | str | None = None) -> dict[str, Any]:
    """Thread-safely read ``spine.json``, returning a dict."""
    path = spine_config_path(global_dir)
    with SPINE_CONFIG_LOCK:
        raw = read_json(path, default={})
        return copy.deepcopy(raw) if isinstance(raw, dict) else {}


def update_spine_config(
    mutator: Callable[[dict[str, Any]], Any],
    global_dir: Path | str | None = None,
) -> Any:
    """Atomically read-modify-write ``spine.json`` while preserving sibling top-level keys."""
    path = spine_config_path(global_dir)
    with SPINE_CONFIG_LOCK:
        raw = read_json(path, default={})
        cfg: dict[str, Any] = copy.deepcopy(raw) if isinstance(raw, dict) else {}
        result = mutator(cfg)
        _write_spine_file(path, cfg)
        return result


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strict SSRF-prevention redirect handler that refuses all 3xx redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _m(
    model_id: str,
    label: str = "",
    *,
    context_window: int | None = 128000,
    max_output_tokens: int | None = 8192,
    prompt: float | None = None,
    completion: float | None = None,
    cache_read: float | None = None,
    cache_write: float | None = None,
    image: bool | None = False,
    reasoning: bool = False,
    reasoning_levels: list[str] | None = None,
    protocol: str | None = None,
    free: bool | None = None,
) -> dict[str, Any]:
    pricing: dict[str, float] | None = None
    if prompt is not None and completion is not None:
        pricing = {"prompt": float(prompt), "completion": float(completion)}
        if cache_read is not None:
            pricing["input_cache_read"] = float(cache_read)
        if cache_write is not None:
            pricing["input_cache_write"] = float(cache_write)
    out: dict[str, Any] = {
        "id": model_id,
        "label": label or model_id,
        "context_window": context_window,
        "max_output_tokens": max_output_tokens,
        "pricing": pricing,
        "image": image,
        "reasoning": bool(reasoning),
        "reasoning_levels": list(reasoning_levels or []),
    }
    if protocol:
        out["protocol"] = protocol
    if free is not None:
        out["free"] = bool(free)
    return out


VENDOR_PRESETS: dict[str, dict[str, Any]] = {
    "openai": {
        "id": "openai",
        "label": "OpenAI",
        "api_base": "https://api.openai.com/v1",
        "protocol": "openai-chat",
        "api_key_env": "OPENAI_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "gpt-4.1",
                "GPT-4.1",
                context_window=1047576,
                max_output_tokens=32768,
                prompt=2.0e-6,
                completion=8.0e-6,
                cache_read=0.5e-6,
                image=True,
            ),
            _m(
                "gpt-4.1-mini",
                "GPT-4.1 Mini",
                context_window=1047576,
                max_output_tokens=32768,
                prompt=0.4e-6,
                completion=1.6e-6,
                cache_read=0.1e-6,
                image=True,
            ),
            _m(
                "o4-mini",
                "o4-mini",
                context_window=200000,
                max_output_tokens=100000,
                prompt=1.1e-6,
                completion=4.4e-6,
                cache_read=0.275e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
                protocol="openai-responses",
            ),
        ],
    },
    "anthropic": {
        "id": "anthropic",
        "label": "Anthropic",
        "api_base": "https://api.anthropic.com/v1",
        "protocol": "anthropic",
        "api_key_env": "ANTHROPIC_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "claude-sonnet-4-5",
                "Claude Sonnet 4.5",
                context_window=200000,
                max_output_tokens=64000,
                prompt=3.0e-6,
                completion=15.0e-6,
                cache_read=0.3e-6,
                cache_write=3.75e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "claude-opus-4-5",
                "Claude Opus 4.5",
                context_window=200000,
                max_output_tokens=32000,
                prompt=15.0e-6,
                completion=75.0e-6,
                cache_read=1.5e-6,
                cache_write=18.75e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "claude-haiku-4-5",
                "Claude Haiku 4.5",
                context_window=200000,
                max_output_tokens=64000,
                prompt=1.0e-6,
                completion=5.0e-6,
                cache_read=0.1e-6,
                cache_write=1.25e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
        ],
    },
    "google": {
        "id": "google",
        "label": "Google Gemini",
        "api_base": "https://generativelanguage.googleapis.com/v1beta",
        "protocol": "gemini",
        "api_key_env": "GEMINI_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "gemini-2.5-pro",
                "Gemini 2.5 Pro",
                context_window=1048576,
                max_output_tokens=65536,
                prompt=1.25e-6,
                completion=10.0e-6,
                cache_read=0.31e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "gemini-2.5-flash",
                "Gemini 2.5 Flash",
                context_window=1048576,
                max_output_tokens=65536,
                prompt=0.30e-6,
                completion=2.50e-6,
                cache_read=0.075e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
        ],
    },
    "deepseek": {
        "id": "deepseek",
        "label": "DeepSeek",
        "api_base": "https://api.deepseek.com/v1",
        "protocol": "openai-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "deepseek-chat",
                "DeepSeek V3 Chat",
                context_window=128000,
                max_output_tokens=8192,
                prompt=0.27e-6,
                completion=1.10e-6,
                cache_read=0.07e-6,
                image=False,
            ),
            _m(
                "deepseek-reasoner",
                "DeepSeek R1 Reasoner",
                context_window=128000,
                max_output_tokens=64000,
                prompt=0.55e-6,
                completion=2.19e-6,
                cache_read=0.14e-6,
                image=False,
                reasoning=True,
                reasoning_levels=["medium", "high"],
            ),
        ],
    },
    "moonshot": {
        "id": "moonshot",
        "label": "Moonshot AI (Global)",
        "api_base": "https://api.moonshot.ai/v1",
        "protocol": "openai-chat",
        "api_key_env": "MOONSHOT_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "kimi-k2-0905-preview",
                "Kimi K2",
                context_window=262144,
                max_output_tokens=32768,
                prompt=0.60e-6,
                completion=2.50e-6,
                cache_read=0.15e-6,
                image=False,
            ),
            _m(
                "moonshot-v1-128k",
                "Moonshot v1 128k",
                context_window=131072,
                max_output_tokens=8192,
                prompt=0.80e-6,
                completion=2.00e-6,
                image=False,
            ),
        ],
    },
    "moonshot-cn": {
        "id": "moonshot-cn",
        "label": "Moonshot AI (CN)",
        "api_base": "https://api.moonshot.cn/v1",
        "protocol": "openai-chat",
        "api_key_env": "MOONSHOT_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "kimi-k2-0905-preview",
                "Kimi K2 (CN)",
                context_window=262144,
                max_output_tokens=32768,
                prompt=0.55e-6,
                completion=2.20e-6,
                cache_read=0.14e-6,
                image=False,
            ),
            _m(
                "moonshot-v1-128k",
                "Moonshot v1 128k (CN)",
                context_window=131072,
                max_output_tokens=8192,
                prompt=0.80e-6,
                completion=2.00e-6,
                image=False,
            ),
        ],
    },
    "zhipu": {
        "id": "zhipu",
        "label": "Zhipu GLM",
        "api_base": "https://open.bigmodel.cn/api/paas/v4",
        "protocol": "openai-chat",
        "api_key_env": "ZHIPUAI_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "glm-4.6",
                "GLM-4.6",
                context_window=200000,
                max_output_tokens=16384,
                prompt=0.50e-6,
                completion=2.00e-6,
                image=False,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "glm-4.5-air",
                "GLM-4.5 Air",
                context_window=128000,
                max_output_tokens=16384,
                prompt=0.15e-6,
                completion=0.60e-6,
                image=False,
            ),
        ],
    },
    "minimax": {
        "id": "minimax",
        "label": "MiniMax",
        "api_base": "https://api.minimax.io/v1",
        "protocol": "openai-chat",
        "api_key_env": "MINIMAX_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "MiniMax-M2",
                "MiniMax M2",
                context_window=204800,
                max_output_tokens=16384,
                prompt=0.30e-6,
                completion=1.20e-6,
                image=False,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "MiniMax-Text-01",
                "MiniMax Text 01",
                context_window=1000000,
                max_output_tokens=16384,
                prompt=0.20e-6,
                completion=1.10e-6,
                image=True,
            ),
        ],
    },
    "qwen": {
        "id": "qwen",
        "label": "Alibaba Qwen (DashScope)",
        "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "protocol": "openai-chat",
        "api_key_env": "DASHSCOPE_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "qwen3-max",
                "Qwen3 Max",
                context_window=262144,
                max_output_tokens=32768,
                prompt=0.80e-6,
                completion=3.20e-6,
                image=False,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "qwen-plus",
                "Qwen Plus",
                context_window=131072,
                max_output_tokens=16384,
                prompt=0.20e-6,
                completion=0.80e-6,
                image=False,
            ),
            _m(
                "qwen-vl-max",
                "Qwen VL Max",
                context_window=131072,
                max_output_tokens=8192,
                prompt=0.80e-6,
                completion=2.40e-6,
                image=True,
            ),
        ],
    },
    "volcengine": {
        "id": "volcengine",
        "label": "Volcengine Ark",
        "api_base": "https://ark.cn-beijing.volces.com/api/v3",
        "protocol": "openai-chat",
        "api_key_env": "ARK_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "doubao-seed-1-6-250615",
                "Doubao Seed 1.6",
                context_window=256000,
                max_output_tokens=32768,
                prompt=0.25e-6,
                completion=1.00e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "deepseek-v3-250324",
                "Ark DeepSeek V3",
                context_window=128000,
                max_output_tokens=16384,
                prompt=0.27e-6,
                completion=1.10e-6,
                image=False,
            ),
        ],
    },
    "mistral": {
        "id": "mistral",
        "label": "Mistral AI",
        "api_base": "https://api.mistral.ai/v1",
        "protocol": "openai-chat",
        "api_key_env": "MISTRAL_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "mistral-large-latest",
                "Mistral Large",
                context_window=128000,
                max_output_tokens=16384,
                prompt=2.0e-6,
                completion=6.0e-6,
                image=True,
            ),
            _m(
                "codestral-latest",
                "Codestral",
                context_window=256000,
                max_output_tokens=16384,
                prompt=0.30e-6,
                completion=0.90e-6,
                image=False,
            ),
        ],
    },
    "groq": {
        "id": "groq",
        "label": "Groq",
        "api_base": "https://api.groq.com/openai/v1",
        "protocol": "openai-chat",
        "api_key_env": "GROQ_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "llama-3.3-70b-versatile",
                "Llama 3.3 70B Versatile",
                context_window=128000,
                max_output_tokens=32768,
                prompt=0.59e-6,
                completion=0.79e-6,
                image=False,
            ),
            _m(
                "qwen-qwq-32b",
                "Qwen QwQ 32B",
                context_window=128000,
                max_output_tokens=16384,
                prompt=0.29e-6,
                completion=0.39e-6,
                image=False,
                reasoning=True,
                reasoning_levels=["medium", "high"],
            ),
        ],
    },
    "xai": {
        "id": "xai",
        "label": "xAI Grok",
        "api_base": "https://api.x.ai/v1",
        "protocol": "openai-chat",
        "api_key_env": "XAI_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "grok-4",
                "Grok 4",
                context_window=256000,
                max_output_tokens=32768,
                prompt=3.0e-6,
                completion=15.0e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "grok-3-mini",
                "Grok 3 Mini",
                context_window=131072,
                max_output_tokens=16384,
                prompt=0.30e-6,
                completion=0.50e-6,
                image=False,
                reasoning=True,
                reasoning_levels=["low", "high"],
            ),
        ],
    },
    "openrouter": {
        "id": "openrouter",
        "label": "OpenRouter",
        "api_base": "https://openrouter.ai/api/v1",
        "protocol": "openai-chat",
        "api_key_env": "OPENROUTER_API_KEY",
        "local": False,
        "free": False,
        "default_models": [
            _m(
                "openai/gpt-4.1-mini",
                "OpenRouter · GPT-4.1 Mini",
                context_window=1047576,
                max_output_tokens=32768,
                prompt=0.40e-6,
                completion=1.60e-6,
                image=True,
            ),
            _m(
                "anthropic/claude-sonnet-4.5",
                "OpenRouter · Claude Sonnet 4.5",
                context_window=200000,
                max_output_tokens=64000,
                prompt=3.0e-6,
                completion=15.0e-6,
                image=True,
                reasoning=True,
                reasoning_levels=["low", "medium", "high"],
            ),
            _m(
                "deepseek/deepseek-chat",
                "OpenRouter · DeepSeek V3",
                context_window=128000,
                max_output_tokens=8192,
                prompt=0.27e-6,
                completion=1.10e-6,
                image=False,
            ),
        ],
    },
    "ollama": {
        "id": "ollama",
        "label": "Ollama (Local)",
        "api_base": "http://127.0.0.1:11434/v1",
        "protocol": "openai-chat",
        "api_key_env": "",
        "local": True,
        "free": True,
        "default_models": [
            _m(
                "qwen2.5-coder:7b",
                "Qwen 2.5 Coder 7B (Ollama)",
                context_window=32768,
                max_output_tokens=8192,
                prompt=0.0,
                completion=0.0,
                image=False,
                free=True,
            ),
            _m(
                "llama3.2:latest",
                "Llama 3.2 (Ollama)",
                context_window=131072,
                max_output_tokens=8192,
                prompt=0.0,
                completion=0.0,
                image=False,
                free=True,
            ),
        ],
    },
    "lmstudio": {
        "id": "lmstudio",
        "label": "LM Studio (Local)",
        "api_base": "http://127.0.0.1:1234/v1",
        "protocol": "openai-chat",
        "api_key_env": "",
        "local": True,
        "free": True,
        "default_models": [
            _m(
                "local-model",
                "LM Studio Local Model",
                context_window=32768,
                max_output_tokens=8192,
                prompt=0.0,
                completion=0.0,
                image=False,
                free=True,
            ),
        ],
    },
    "vllm": {
        "id": "vllm",
        "label": "vLLM (Local)",
        "api_base": "http://127.0.0.1:8000/v1",
        "protocol": "openai-chat",
        "api_key_env": "",
        "local": True,
        "free": True,
        "default_models": [
            _m(
                "qwen2.5-72b-instruct",
                "Qwen 2.5 72B Instruct (vLLM)",
                context_window=32768,
                max_output_tokens=8192,
                prompt=0.0,
                completion=0.0,
                image=False,
                free=True,
            ),
        ],
    },
    "magpie": {
        "id": "magpie",
        "label": "Magpie Local Gateway",
        "api_base": "http://127.0.0.1:3425/v1",
        "protocol": "openai-chat",
        "api_key_env": "",
        "local": False,
        "free": False,
        "federated": True,
        "default_models": [],
    },
}


def _validate_provider_id(provider_id: str) -> str:
    pid = str(provider_id or "").strip()
    if not PROVIDER_ID_RE.fullmatch(pid):
        raise ValueError(f"Invalid provider_id: {provider_id!r}")
    return pid


def _validate_url(url: str, field_name: str = "api_base") -> str:
    clean = str(url or "").strip().rstrip("/")
    if not clean.startswith(("http://", "https://")):
        raise ValueError(f"{field_name} must start with http:// or https://: {url!r}")
    parsed = urlparse(clean)
    if not parsed.hostname:
        raise ValueError(f"{field_name} missing valid hostname: {url!r}")
    return clean


def _validate_protocol(protocol: str) -> str:
    proto = str(protocol or "").strip()
    if proto not in SUPPORTED_PROTOCOLS:
        raise ValueError(
            f"Unsupported protocol {protocol!r}; expected one of {SUPPORTED_PROTOCOLS}"
        )
    return proto


def _opt_pos_float(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number or None")
    f = float(value)
    if not math.isfinite(f) or f <= 0:
        raise ValueError(f"{name} must be > 0")
    return f


def _opt_pos_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer or None")
    return int(value)


def _preset_model_lookup(preset_id: str) -> dict[str, dict[str, Any]]:
    preset = VENDOR_PRESETS.get(preset_id) or {}
    return {
        str(m["id"]): copy.deepcopy(m)
        for m in (preset.get("default_models") or [])
        if isinstance(m, dict) and m.get("id")
    }


def _global_preset_model_lookup() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for preset in VENDOR_PRESETS.values():
        for m in preset.get("default_models") or []:
            if isinstance(m, dict) and m.get("id") and m["id"] not in out:
                out[str(m["id"])] = copy.deepcopy(m)
    return out


def _normalize_model_entry(
    raw: Any,
    *,
    provider_id: str,
    known_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if isinstance(raw, str):
        mid = raw.strip()
        if mid.startswith(f"{provider_id}/") and len(mid) > len(provider_id) + 1:
            mid = mid[len(provider_id) + 1 :]
        if not mid:
            return None
        base = copy.deepcopy(known_by_id.get(mid) or {})
        return {
            "id": mid,
            "label": base.get("label") or mid,
            "context_window": base.get("context_window"),
            "max_output_tokens": base.get("max_output_tokens"),
            "pricing": copy.deepcopy(base.get("pricing")),
            "image": base.get("image"),
            "reasoning": bool(base.get("reasoning", False)),
            "reasoning_levels": list(base.get("reasoning_levels") or []),
            **(
                {"protocol": base["protocol"]}
                if base.get("protocol") in SUPPORTED_PROTOCOLS
                else {}
            ),
            **({"free": bool(base["free"])} if "free" in base and base["free"] is not None else {}),
        }

    if not isinstance(raw, dict):
        return None
    mid = str(raw.get("id") or raw.get("name") or "").strip()
    if mid.startswith("models/") and provider_id == "google":
        mid = mid[len("models/") :]
    elif mid.startswith("models/") and "/" not in mid[len("models/") :]:
        mid = mid[len("models/") :]
    if mid.startswith(f"{provider_id}/") and len(mid) > len(provider_id) + 1:
        mid = mid[len(provider_id) + 1 :]
    if not mid or not _MODEL_ID_RE.fullmatch(mid):
        return None

    base = copy.deepcopy(known_by_id.get(mid) or {})

    ctx = raw.get("context_window")
    if ctx is None:
        ctx = raw.get("context_length")
    if ctx is None:
        ctx = raw.get("inputTokenLimit")
    if ctx is None:
        ctx = base.get("context_window")
    ctx_int = int(ctx) if isinstance(ctx, (int, float)) and not isinstance(ctx, bool) and ctx > 0 else None

    max_out = raw.get("max_output_tokens")
    if max_out is None:
        max_out = raw.get("max_tokens")
    if max_out is None:
        max_out = raw.get("outputTokenLimit")
    if max_out is None:
        max_out = base.get("max_output_tokens")
    max_out_int = (
        int(max_out)
        if isinstance(max_out, (int, float)) and not isinstance(max_out, bool) and max_out > 0
        else None
    )

    pricing_raw = raw.get("pricing") if "pricing" in raw else base.get("pricing")
    pricing: dict[str, float] | None = None
    if isinstance(pricing_raw, dict):
        p_clean: dict[str, float] = {}
        for k in ("prompt", "completion", "input_cache_read", "input_cache_write"):
            val = pricing_raw.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0:
                p_clean[k] = float(val)
        if "prompt" in p_clean and "completion" in p_clean:
            pricing = p_clean

    if "image" in raw and raw["image"] is not None:
        image: bool | None = bool(raw["image"])
    elif isinstance(raw.get("modalities"), dict) and isinstance(raw["modalities"].get("input"), list):
        image = "image" in raw["modalities"]["input"]
    else:
        image = base.get("image")

    levels_raw = raw.get("reasoning_levels") if "reasoning_levels" in raw else base.get("reasoning_levels")
    levels = [str(x) for x in (levels_raw or []) if x is not None and str(x).strip()]
    reasoning = bool(raw["reasoning"]) if "reasoning" in raw else (bool(base.get("reasoning", False)) or bool(levels))

    entry: dict[str, Any] = {
        "id": mid,
        "label": str(raw.get("label") or raw.get("displayName") or raw.get("display_name") or base.get("label") or mid),
        "context_window": ctx_int,
        "max_output_tokens": max_out_int,
        "pricing": pricing,
        "image": image,
        "reasoning": reasoning,
        "reasoning_levels": levels,
    }
    proto = raw.get("protocol") or base.get("protocol")
    if proto in SUPPORTED_PROTOCOLS:
        entry["protocol"] = proto
    free_val = raw.get("free") if "free" in raw else base.get("free")
    if free_val is not None:
        entry["free"] = bool(free_val)
    return entry


def _effective_enabled_state(rec: dict[str, Any], ts: float) -> tuple[bool, float | None, bool]:
    """Return ``(is_enabled, active_disabled_until, expired_was_cleared)``."""
    du = rec.get("disabled_until")
    du_val = float(du) if isinstance(du, (int, float)) and not isinstance(du, bool) else None
    cfg_enabled = bool(rec.get("enabled", True))
    if du_val is not None:
        if du_val > ts:
            return False, du_val, False
        # Temporary off_for_seconds pause has expired -> auto-re-enable!
        return True, None, True
    return cfg_enabled, None, False


class ProviderRegistry:
    """Thread-safe provider registry backed by ``<global_home>/spine.json``."""

    def __init__(self, global_dir: Path | str | None = None) -> None:
        self.global_dir = get_global_home(global_dir)
        self.config_path = spine_config_path(self.global_dir)

    def list_presets(self) -> list[dict[str, Any]]:
        """Return all built-in vendor presets (offline, zero network)."""
        return [copy.deepcopy(v) for v in VENDOR_PRESETS.values()]

    def get_preset(self, preset_id: str) -> dict[str, Any] | None:
        preset = VENDOR_PRESETS.get(str(preset_id or "").strip())
        return copy.deepcopy(preset) if preset is not None else None

    def _to_public_provider(self, pid: str, rec: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        eff_enabled, active_du, _ = _effective_enabled_state(rec, ts)
        key_cds = rec.get("key_cooldowns") if isinstance(rec.get("key_cooldowns"), dict) else {}
        masked_keys: list[dict[str, Any]] = []
        for k in rec.get("keys") or []:
            if not isinstance(k, dict):
                continue
            kid = str(k.get("id") or "")
            raw_key = str(k.get("key") or "")
            if not kid or not raw_key:
                continue
            kcd = key_cds.get(kid) if isinstance(key_cds.get(kid), dict) else {}
            k_until = kcd.get("until")
            active_k_until = float(k_until) if isinstance(k_until, (int, float)) and k_until > ts else None
            masked_keys.append(
                {
                    "id": kid,
                    "label": str(k.get("label") or ""),
                    "masked": _mask_secret(raw_key),
                    "weight": max(1, int(k.get("weight", 1) or 1)),
                    "daily_usd_cap": k.get("daily_usd_cap"),
                    "resting_until": active_k_until,
                }
            )

        api_key_env = str(rec.get("api_key_env") or "")
        env_present = bool(api_key_env and (os.environ.get(api_key_env) or "").strip())
        is_loc = bool(rec.get("local", False))
        is_fed = bool(rec.get("federated", False)) or pid == "magpie"
        has_creds = bool(masked_keys) or env_present or is_loc or is_fed

        pcd = rec.get("cooldown") if isinstance(rec.get("cooldown"), dict) else {}
        p_until = pcd.get("until")
        resting_until = float(p_until) if isinstance(p_until, (int, float)) and p_until > ts else None
        cd_reason = str(pcd.get("reason") or "") if resting_until is not None else None

        b_daily_usd = rec.get("budget_daily_usd")
        b_monthly_usd = rec.get("budget_monthly_usd")
        b_daily_tok = rec.get("budget_daily_tokens")

        return {
            "id": pid,
            "preset": str(rec.get("preset") or ""),
            "label": str(rec.get("label") or pid),
            "api_base": str(rec.get("api_base") or ""),
            "addresses": list(rec.get("addresses") or []),
            "protocol": str(rec.get("protocol") or "openai-chat"),
            "enabled": eff_enabled,
            "configured_enabled": bool(rec.get("enabled", True)),
            "disabled_until": active_du,
            "local": is_loc,
            "free": bool(rec.get("free", False)),
            "federated": is_fed,
            "unmasked": bool(rec.get("unmasked", False)),
            "api_key_env": api_key_env,
            "env_has_value": env_present,
            "key_count": len(masked_keys),
            "masked_keys": masked_keys,
            "has_credentials": has_creds,
            "headers": mask_headers(rec.get("headers")),
            "models": copy.deepcopy(rec.get("models") or []),
            "fallback": list(rec.get("fallback") or []),
            "budget": {
                "daily_usd": b_daily_usd,
                "monthly_usd": b_monthly_usd,
                "daily_tokens": b_daily_tok,
            },
            "budget_daily_usd": b_daily_usd,
            "budget_monthly_usd": b_monthly_usd,
            "budget_daily_tokens": b_daily_tok,
            "resting_until": resting_until,
            "cooldown_reason": cd_reason,
            "updated_at": str(rec.get("updated_at") or ""),
        }

    def _read_providers_map(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        with SPINE_CONFIG_LOCK:
            cfg = read_spine_config(self.global_dir)
            providers = cfg.get("providers")
            if not isinstance(providers, dict):
                return {}
            dirty = False
            for rec in providers.values():
                if isinstance(rec, dict):
                    _, _, expired = _effective_enabled_state(rec, ts)
                    if expired:
                        rec["enabled"] = True
                        rec["disabled_until"] = None
                        dirty = True
            if dirty:
                _write_spine_file(self.config_path, cfg)
            return copy.deepcopy(providers)

    def _get_internal_provider(self, provider_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        providers = self._read_providers_map(now=now)
        rec = providers.get(str(provider_id or "").strip())
        return rec if isinstance(rec, dict) else None

    def _list_internal_providers(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        return {
            k: v
            for k, v in self._read_providers_map(now=now).items()
            if isinstance(v, dict)
        }

    def is_provider_enabled(self, provider_id: str, *, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        rec = self._get_internal_provider(provider_id, now=ts)
        if rec is None:
            return False
        enabled, _, _ = _effective_enabled_state(rec, ts)
        return enabled

    def get_provider(self, provider_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        pid = str(provider_id or "").strip()
        rec = self._get_internal_provider(pid, now=now)
        if rec is None:
            return None
        return self._to_public_provider(pid, rec, now=now)

    def list_providers(
        self,
        *,
        include_disabled: bool = True,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        providers = self._list_internal_providers(now=ts)
        out: list[dict[str, Any]] = []
        for pid, rec in providers.items():
            pub = self._to_public_provider(pid, rec, now=ts)
            if not include_disabled and not pub["enabled"]:
                continue
            out.append(pub)
        return out

    def add_provider(
        self,
        provider_id_or_preset: str,
        *,
        provider_id: str | None = None,
        api_key: str = "",
        api_key_env: str = "",
        api_base: str = "",
        protocol: str = "",
        label: str = "",
        headers: dict[str, str] | None = None,
        addresses: list[str] | None = None,
        models: list[Any] | None = None,
        fallback: list[str] | None = None,
        unmasked: bool = False,
        free: bool | None = None,
        local: bool | None = None,
        budget_daily_usd: float | None = None,
        budget_monthly_usd: float | None = None,
        budget_daily_tokens: int | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        target_key = str(provider_id_or_preset or "").strip()
        preset = VENDOR_PRESETS.get(target_key)
        preset_id = target_key if preset is not None else ""
        pid = _validate_provider_id(provider_id if provider_id is not None else target_key)
        if not preset and pid in VENDOR_PRESETS:
            preset = VENDOR_PRESETS[pid]
            preset_id = pid
        preset_data = preset or {}

        eff_base = _validate_url(api_base or str(preset_data.get("api_base") or ""), "api_base")
        eff_proto = _validate_protocol(protocol or str(preset_data.get("protocol") or "openai-chat"))
        eff_label = str(label or preset_data.get("label") or pid).strip()
        eff_local = bool(preset_data.get("local", False)) if local is None else bool(local)
        eff_free = bool(preset_data.get("free", eff_local)) if free is None else bool(free)
        eff_fed = bool(preset_data.get("federated", False)) or pid == "magpie"

        clean_env = str(api_key_env or "").strip()
        if clean_env == "auto":
            clean_env = str(preset_data.get("api_key_env") or "")

        clean_addresses: list[str] = []
        for addr in addresses or []:
            u = _validate_url(addr, "address")
            if u != eff_base and u not in clean_addresses:
                clean_addresses.append(u)

        clean_headers: dict[str, str] = {}
        for hk, hv in (headers or {}).items():
            ks = str(hk).strip()
            if ks and hv is not None:
                clean_headers[ks] = str(hv)

        known_models = {**_global_preset_model_lookup(), **_preset_model_lookup(preset_id)}
        source_models = models if models is not None else (preset_data.get("default_models") or [])
        norm_models: list[dict[str, Any]] = []
        seen_mids: set[str] = set()
        for item in source_models:
            nm = _normalize_model_entry(item, provider_id=pid, known_by_id=known_models)
            if nm is not None and nm["id"] not in seen_mids:
                seen_mids.add(nm["id"])
                norm_models.append(nm)

        clean_fallback = [str(f).strip() for f in (fallback or []) if str(f).strip()]
        b_daily = _opt_pos_float(budget_daily_usd, "budget_daily_usd")
        b_monthly = _opt_pos_float(budget_monthly_usd, "budget_monthly_usd")
        b_tokens = _opt_pos_int(budget_daily_tokens, "budget_daily_tokens")

        keys_list: list[dict[str, Any]] = []
        clean_key = str(api_key or "").strip()
        if clean_key:
            keys_list.append(
                {
                    "id": "k1",
                    "key": clean_key,
                    "label": "default",
                    "weight": 1,
                    "daily_usd_cap": None,
                }
            )

        record: dict[str, Any] = {
            "id": pid,
            "preset": preset_id,
            "label": eff_label,
            "api_base": eff_base,
            "addresses": clean_addresses,
            "protocol": eff_proto,
            "enabled": bool(enabled),
            "disabled_until": None,
            "local": eff_local,
            "free": eff_free,
            "federated": eff_fed,
            "unmasked": bool(unmasked),
            "api_key_env": clean_env,
            "keys": keys_list,
            "headers": clean_headers,
            "models": norm_models,
            "fallback": clean_fallback,
            "budget_daily_usd": b_daily,
            "budget_monthly_usd": b_monthly,
            "budget_daily_tokens": b_tokens,
            "cooldown": {},
            "key_cooldowns": {},
            "updated_at": now_iso(),
        }

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            provs = cfg.setdefault("providers", {})
            if not isinstance(provs, dict):
                provs = {}
                cfg["providers"] = provs
            provs[pid] = record
            return self._to_public_provider(pid, record)

        return update_spine_config(_mutate, self.global_dir)

    def update_provider(self, provider_id: str, **patch: Any) -> dict[str, Any]:
        pid = _validate_provider_id(provider_id)

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            provs = cfg.get("providers")
            if not isinstance(provs, dict) or pid not in provs or not isinstance(provs[pid], dict):
                raise KeyError(f"Unknown provider: {pid!r}")
            rec = provs[pid]

            if "api_base" in patch and patch["api_base"] is not None:
                rec["api_base"] = _validate_url(str(patch["api_base"]), "api_base")
            if "protocol" in patch and patch["protocol"] is not None:
                rec["protocol"] = _validate_protocol(str(patch["protocol"]))
            if "label" in patch and patch["label"] is not None:
                rec["label"] = str(patch["label"]).strip() or pid
            if "api_key_env" in patch and patch["api_key_env"] is not None:
                rec["api_key_env"] = str(patch["api_key_env"]).strip()
            if "api_key" in patch and patch["api_key"] is not None:
                new_k = str(patch["api_key"]).strip()
                if new_k:
                    rec["keys"] = [
                        {"id": "k1", "key": new_k, "label": "default", "weight": 1, "daily_usd_cap": None}
                    ]
                else:
                    rec["keys"] = []
            if "headers" in patch and patch["headers"] is not None:
                if not isinstance(patch["headers"], dict):
                    raise ValueError("headers must be a dict")
                rec["headers"] = {
                    str(k).strip(): str(v)
                    for k, v in patch["headers"].items()
                    if str(k).strip() and v is not None
                }
            if "addresses" in patch and patch["addresses"] is not None:
                addrs: list[str] = []
                for a in patch["addresses"]:
                    u = _validate_url(a, "address")
                    if u != rec["api_base"] and u not in addrs:
                        addrs.append(u)
                rec["addresses"] = addrs
            if "models" in patch and patch["models"] is not None:
                known = {
                    **_global_preset_model_lookup(),
                    **_preset_model_lookup(str(rec.get("preset") or "")),
                    **{str(m["id"]): m for m in (rec.get("models") or []) if isinstance(m, dict) and m.get("id")},
                }
                nm_list: list[dict[str, Any]] = []
                seen: set[str] = set()
                for item in patch["models"]:
                    nm = _normalize_model_entry(item, provider_id=pid, known_by_id=known)
                    if nm is not None and nm["id"] not in seen:
                        seen.add(nm["id"])
                        nm_list.append(nm)
                rec["models"] = nm_list
            if "fallback" in patch and patch["fallback"] is not None:
                rec["fallback"] = [str(f).strip() for f in patch["fallback"] if str(f).strip()]
            for bool_field in ("unmasked", "free", "local", "enabled"):
                if bool_field in patch and patch[bool_field] is not None:
                    rec[bool_field] = bool(patch[bool_field])
                    if bool_field == "enabled" and bool(patch["enabled"]):
                        rec["disabled_until"] = None
            if "budget_daily_usd" in patch:
                rec["budget_daily_usd"] = _opt_pos_float(patch["budget_daily_usd"], "budget_daily_usd")
            if "budget_monthly_usd" in patch:
                rec["budget_monthly_usd"] = _opt_pos_float(patch["budget_monthly_usd"], "budget_monthly_usd")
            if "budget_daily_tokens" in patch:
                rec["budget_daily_tokens"] = _opt_pos_int(patch["budget_daily_tokens"], "budget_daily_tokens")

            rec["updated_at"] = now_iso()
            return self._to_public_provider(pid, rec)

        return update_spine_config(_mutate, self.global_dir)

    def set_enabled(
        self,
        provider_id: str,
        enabled: bool,
        *,
        off_for_seconds: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        pid = _validate_provider_id(provider_id)
        ts = time.time() if now is None else float(now)
        if off_for_seconds is not None:
            if isinstance(off_for_seconds, bool) or not isinstance(off_for_seconds, (int, float)) or off_for_seconds <= 0:
                raise ValueError("off_for_seconds must be a positive number")

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            provs = cfg.get("providers")
            if not isinstance(provs, dict) or pid not in provs or not isinstance(provs[pid], dict):
                raise KeyError(f"Unknown provider: {pid!r}")
            rec = provs[pid]
            if enabled:
                rec["enabled"] = True
                rec["disabled_until"] = None
            else:
                rec["enabled"] = False
                rec["disabled_until"] = (ts + float(off_for_seconds)) if off_for_seconds is not None else None
            rec["updated_at"] = now_iso()
            return self._to_public_provider(pid, rec, now=ts)

        return update_spine_config(_mutate, self.global_dir)

    def remove_provider(self, provider_id: str) -> bool:
        pid = str(provider_id or "").strip()

        def _mutate(cfg: dict[str, Any]) -> bool:
            provs = cfg.get("providers")
            if not isinstance(provs, dict) or pid not in provs:
                return False
            provs.pop(pid, None)
            return True

        return bool(update_spine_config(_mutate, self.global_dir))

    def add_key(
        self,
        provider_id: str,
        api_key: str,
        *,
        label: str = "",
        weight: int = 1,
        daily_usd_cap: float | None = None,
        key_id: str | None = None,
    ) -> dict[str, Any]:
        pid = _validate_provider_id(provider_id)
        clean_key = str(api_key or "").strip()
        if not clean_key:
            raise ValueError("api_key must not be empty")
        if isinstance(weight, bool) or not isinstance(weight, int) or weight < 1:
            raise ValueError("weight must be a positive integer")
        cap = _opt_pos_float(daily_usd_cap, "daily_usd_cap")

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            provs = cfg.get("providers")
            if not isinstance(provs, dict) or pid not in provs or not isinstance(provs[pid], dict):
                raise KeyError(f"Unknown provider: {pid!r}")
            rec = provs[pid]
            keys: list[dict[str, Any]] = rec.setdefault("keys", [])
            existing_ids = {str(k.get("id")) for k in keys if isinstance(k, dict)}
            if key_id:
                kid = _validate_provider_id(key_id)
            else:
                idx = 1
                while f"k{idx}" in existing_ids:
                    idx += 1
                kid = f"k{idx}"
            entry = {
                "id": kid,
                "key": clean_key,
                "label": str(label or kid).strip(),
                "weight": int(weight),
                "daily_usd_cap": cap,
            }
            keys = [k for k in keys if isinstance(k, dict) and k.get("id") != kid]
            keys.append(entry)
            rec["keys"] = keys
            rec["updated_at"] = now_iso()
            return self._to_public_provider(pid, rec)

        return update_spine_config(_mutate, self.global_dir)

    def remove_key(self, provider_id: str, key_id: str) -> dict[str, Any]:
        pid = _validate_provider_id(provider_id)
        kid = str(key_id or "").strip()
        if not kid:
            raise ValueError("key_id must not be empty")

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            provs = cfg.get("providers")
            if not isinstance(provs, dict) or pid not in provs or not isinstance(provs[pid], dict):
                raise KeyError(f"Unknown provider: {pid!r}")
            rec = provs[pid]
            old_keys = rec.get("keys") or []
            new_keys = [k for k in old_keys if isinstance(k, dict) and str(k.get("id")) != kid]
            if len(new_keys) == len(old_keys):
                raise KeyError(f"Unknown key_id {kid!r} on provider {pid!r}")
            rec["keys"] = new_keys
            if isinstance(rec.get("key_cooldowns"), dict):
                rec["key_cooldowns"].pop(kid, None)
            rec["updated_at"] = now_iso()
            return self._to_public_provider(pid, rec)

        return update_spine_config(_mutate, self.global_dir)

    def mark_cooldown(
        self,
        provider_id: str,
        key_id: str | None = None,
        *,
        reason: str = "error",
        status_code: int | None = None,
        seconds: float | None = None,
        now: float | None = None,
    ) -> None:
        pid = str(provider_id or "").strip()
        ts = time.time() if now is None else float(now)
        safe_reason = redact_text(str(reason or "error"), limit=300)

        def _mutate(cfg: dict[str, Any]) -> None:
            provs = cfg.get("providers")
            if not isinstance(provs, dict) or pid not in provs or not isinstance(provs[pid], dict):
                return
            rec = provs[pid]
            if key_id:
                kcds = rec.setdefault("key_cooldowns", {})
                if not isinstance(kcds, dict):
                    kcds = {}
                    rec["key_cooldowns"] = kcds
                prev = kcds.get(key_id) if isinstance(kcds.get(key_id), dict) else {}
                strikes = int(prev.get("strikes", 0) or 0) + 1
                dur = (
                    float(seconds)
                    if seconds is not None
                    else min(COOLDOWN_MAX_SECONDS, COOLDOWN_BASE_SECONDS * (2 ** (strikes - 1)))
                )
                kcds[key_id] = {
                    "until": ts + max(0.0, dur),
                    "strikes": strikes,
                    "reason": safe_reason,
                    "status_code": status_code,
                }
            else:
                prev = rec.get("cooldown") if isinstance(rec.get("cooldown"), dict) else {}
                strikes = int(prev.get("strikes", 0) or 0) + 1
                dur = (
                    float(seconds)
                    if seconds is not None
                    else min(COOLDOWN_MAX_SECONDS, COOLDOWN_BASE_SECONDS * (2 ** (strikes - 1)))
                )
                rec["cooldown"] = {
                    "until": ts + max(0.0, dur),
                    "strikes": strikes,
                    "reason": safe_reason,
                    "status_code": status_code,
                }

        update_spine_config(_mutate, self.global_dir)

    def clear_cooldown(self, provider_id: str, key_id: str | None = None) -> None:
        pid = str(provider_id or "").strip()

        def _mutate(cfg: dict[str, Any]) -> None:
            provs = cfg.get("providers")
            if not isinstance(provs, dict) or pid not in provs or not isinstance(provs[pid], dict):
                return
            rec = provs[pid]
            if key_id is None:
                rec["cooldown"] = {}
                rec["key_cooldowns"] = {}
            elif isinstance(rec.get("key_cooldowns"), dict):
                rec["key_cooldowns"].pop(key_id, None)

        update_spine_config(_mutate, self.global_dir)

    def credential_state(
        self,
        provider_id: str,
        *,
        now: float | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Return ``(active_slots, empty_reason)`` for internal routing decisions."""
        ts = time.time() if now is None else float(now)
        rec = self._get_internal_provider(provider_id, now=ts)
        if rec is None:
            return [], "unknown_provider"
        enabled, _, _ = _effective_enabled_state(rec, ts)
        if not enabled:
            return [], "provider_disabled"

        all_slots: list[dict[str, Any]] = []
        for k in rec.get("keys") or []:
            if not isinstance(k, dict):
                continue
            kid = str(k.get("id") or "").strip()
            raw_key = str(k.get("key") or "").strip()
            if kid and raw_key:
                all_slots.append(
                    {
                        "key_id": kid,
                        "api_key": raw_key,
                        "masked": _mask_secret(raw_key),
                        "weight": max(1, int(k.get("weight", 1) or 1)),
                        "daily_usd_cap": k.get("daily_usd_cap"),
                        "label": str(k.get("label") or kid),
                    }
                )

        env_name = str(rec.get("api_key_env") or "").strip()
        if env_name:
            env_val = (os.environ.get(env_name) or "").strip()
            if env_val and not any(s["api_key"] == env_val for s in all_slots):
                all_slots.append(
                    {
                        "key_id": f"env:{env_name}",
                        "api_key": env_val,
                        "masked": _mask_secret(env_val),
                        "weight": 1,
                        "daily_usd_cap": None,
                        "label": env_name,
                    }
                )

        pid = str(rec.get("id") or provider_id)
        if not all_slots and (bool(rec.get("local")) or bool(rec.get("federated")) or pid == "magpie"):
            all_slots.append(
                {
                    "key_id": "local",
                    "api_key": "",
                    "masked": "(keyless)",
                    "weight": 1,
                    "daily_usd_cap": None,
                    "label": "local",
                }
            )

        if not all_slots:
            return [], "missing_credentials"

        pcd = rec.get("cooldown") if isinstance(rec.get("cooldown"), dict) else {}
        p_until = pcd.get("until")
        if isinstance(p_until, (int, float)) and p_until > ts:
            return [], "cooldown"

        kcds = rec.get("key_cooldowns") if isinstance(rec.get("key_cooldowns"), dict) else {}
        active: list[dict[str, Any]] = []
        for slot in all_slots:
            kcd = kcds.get(slot["key_id"]) if isinstance(kcds.get(slot["key_id"]), dict) else {}
            k_until = kcd.get("until")
            if isinstance(k_until, (int, float)) and k_until > ts:
                continue
            active.append(slot)

        if not active:
            return [], "cooldown"
        return active, ""

    def resolve_credentials(
        self,
        provider_id: str,
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Internal method for router returning active non-resting credential slots."""
        slots, _ = self.credential_state(provider_id, now=now)
        return slots

    def _build_models_probe_request(
        self,
        rec: dict[str, Any],
        api_key: str,
    ) -> tuple[str, dict[str, str]]:
        base = str(rec.get("api_base") or "").rstrip("/")
        proto = str(rec.get("protocol") or "openai-chat")
        headers: dict[str, str] = {"Accept": "application/json"}
        for hk, hv in (rec.get("headers") or {}).items():
            if hk and hv is not None:
                headers[str(hk)] = str(hv)

        if proto == "gemini":
            url = f"{base}/models" if base.endswith("/v1beta") else f"{base}/v1beta/models"
            if api_key:
                headers["x-goog-api-key"] = api_key
            return url, headers

        if proto == "anthropic":
            url = f"{base}/models"
            headers.setdefault("anthropic-version", "2023-06-01")
            if api_key:
                headers["x-api-key"] = api_key
            return url, headers

        url = f"{base}/models"
        if api_key and "Authorization" not in headers:
            headers["Authorization"] = f"Bearer {api_key}"
        return url, headers

    def _fetch_remote_models(
        self,
        provider_id: str,
        *,
        timeout: float,
    ) -> tuple[list[dict[str, Any]], float, int]:
        rec = self._get_internal_provider(provider_id)
        if rec is None:
            raise KeyError(f"Unknown provider: {provider_id!r}")

        slots, _ = self.credential_state(provider_id)
        api_key = slots[0]["api_key"] if slots else ""
        if not api_key:
            # Fallback to first configured key even if resting when explicitly testing/syncing.
            for k in rec.get("keys") or []:
                if isinstance(k, dict) and str(k.get("key") or "").strip():
                    api_key = str(k["key"]).strip()
                    break
            if not api_key and rec.get("api_key_env"):
                api_key = (os.environ.get(str(rec["api_key_env"])) or "").strip()

        secrets_list = [api_key] if api_key else []
        for hv in (rec.get("headers") or {}).values():
            if isinstance(hv, str) and hv.strip():
                secrets_list.append(hv.strip())

        url, headers = self._build_models_probe_request(rec, api_key)
        req = urllib.request.Request(url, headers=headers, method="GET")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirectHandler,
        )

        t0 = time.perf_counter()
        try:
            with opener.open(req, timeout=float(timeout)) as resp:
                status_code = int(getattr(resp, "status", 200) or 200)
                if 300 <= status_code < 400:
                    raise RuntimeError(f"HTTP redirect {status_code} blocked (SSRF protection)")
                raw_body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                code = int(getattr(exc, "code", 0) or 0)
                if 300 <= code < 400:
                    raise RuntimeError(f"HTTP redirect {code} blocked (SSRF protection)") from None
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    err_body = str(exc)
                raise RuntimeError(
                    f"HTTP {code}: {_scrub_error(err_body, secrets_list)}"
                ) from None
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except Exception as exc:
            raise RuntimeError(_scrub_error(str(exc), secrets_list)) from None

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        try:
            payload = json.loads(raw_body)
        except ValueError as exc:
            raise RuntimeError(f"Invalid JSON from /models: {_scrub_error(str(exc), secrets_list)}") from None

        raw_items: list[Any] = []
        if isinstance(payload, dict):
            if isinstance(payload.get("data"), list):
                raw_items = payload["data"]
            elif isinstance(payload.get("models"), list):
                raw_items = payload["models"]
        elif isinstance(payload, list):
            raw_items = payload

        known = {
            **_global_preset_model_lookup(),
            **_preset_model_lookup(str(rec.get("preset") or "")),
            **{str(m["id"]): m for m in (rec.get("models") or []) if isinstance(m, dict) and m.get("id")},
        }
        parsed_models: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_items:
            nm = _normalize_model_entry(item, provider_id=provider_id, known_by_id=known)
            if nm is not None and nm["id"] not in seen:
                seen.add(nm["id"])
                parsed_models.append(nm)
        return parsed_models, latency_ms, status_code

    def sync_models(self, provider_id: str, *, timeout: float = 4.0) -> dict[str, Any]:
        """Probe upstream ``/models`` (no redirects), merge metadata, and persist."""
        pid = _validate_provider_id(provider_id)
        parsed_models, latency_ms, _ = self._fetch_remote_models(pid, timeout=timeout)

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            provs = cfg.get("providers")
            if not isinstance(provs, dict) or pid not in provs or not isinstance(provs[pid], dict):
                raise KeyError(f"Unknown provider: {pid!r}")
            rec = provs[pid]
            if parsed_models:
                rec["models"] = parsed_models
            rec["updated_at"] = now_iso()
            return self._to_public_provider(pid, rec)

        pub = update_spine_config(_mutate, self.global_dir)
        return {
            "ok": True,
            "provider_id": pid,
            "latency_ms": latency_ms,
            "models_found": len(parsed_models),
            "models": copy.deepcopy(pub["models"]),
            "provider": pub,
        }

    def test_provider(
        self,
        provider_id: str,
        *,
        model: str | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        """Probe provider connectivity without redirects and return redacted status."""
        pid = _validate_provider_id(provider_id)
        rec = self._get_internal_provider(pid)
        if rec is None:
            raise KeyError(f"Unknown provider: {pid!r}")
        t0 = time.perf_counter()
        try:
            parsed_models, latency_ms, _ = self._fetch_remote_models(pid, timeout=timeout)
            found_ids = {m["id"] for m in parsed_models}
            target_model = str(model or "").strip()
            if target_model.startswith(f"{pid}/"):
                target_model = target_model[len(pid) + 1 :]
            if target_model and found_ids and target_model not in found_ids:
                return {
                    "ok": False,
                    "provider_id": pid,
                    "latency_ms": latency_ms,
                    "models_found": len(parsed_models),
                    "error": f"Model {target_model!r} not advertised by provider",
                }
            return {
                "ok": True,
                "provider_id": pid,
                "latency_ms": latency_ms,
                "models_found": len(parsed_models),
                "error": None,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "ok": False,
                "provider_id": pid,
                "latency_ms": elapsed_ms,
                "models_found": 0,
                "error": redact_text(str(exc), limit=500),
            }

    def get_selected_model(self) -> str | None:
        """Return explicit ``selected_model`` persisted in ``spine.json``, or ``None``."""
        cfg = read_spine_config(self.global_dir)
        raw = cfg.get("selected_model")
        if not isinstance(raw, str):
            return None
        clean = raw.strip()
        return clean or None

    def set_selected_model(self, model_id: str | None) -> dict[str, Any]:
        """Persist ``selected_model`` in ``spine.json`` (or clear when *model_id* is ``None``/empty)."""
        if model_id is None:
            clean: str | None = None
        else:
            if not isinstance(model_id, str):
                raise ValueError("model_id must be a string or None")
            stripped = model_id.strip()
            if any(ch in stripped for ch in ("\x00", "\r", "\n")) or len(stripped) > 256:
                raise ValueError(f"Invalid model_id: {model_id!r}")
            clean = stripped or None

        def _mutate(cfg: dict[str, Any]) -> str | None:
            cfg["selected_model"] = clean
            return clean

        stored = update_spine_config(_mutate, self.global_dir)
        cat = self.list_models(include_federated_magpie=False)
        return {
            "ok": True,
            "selected_model": stored,
            "explicit_selected": stored,
            "selected": cat["selected"],
        }

    def list_models(self, *, include_federated_magpie: bool = False) -> dict[str, Any]:
        """Return all enabled models and public provider summaries."""
        ts = time.time()
        cfg = read_spine_config(self.global_dir)
        raw_sel = cfg.get("selected_model")
        explicit_selected = (
            raw_sel.strip() if isinstance(raw_sel, str) and raw_sel.strip() else None
        )
        providers = self._list_internal_providers(now=ts)

        models_out: list[dict[str, Any]] = []
        public_providers: list[dict[str, Any]] = []
        prov_has_creds: dict[str, bool] = {}
        seen_ids: set[str] = set()

        for pid, rec in providers.items():
            pub = self._to_public_provider(pid, rec, now=ts)
            if not pub["enabled"]:
                continue
            public_providers.append(pub)
            prov_has_creds[pid] = bool(pub.get("has_credentials"))
            api_base = pub["api_base"]
            prov_proto = pub["protocol"]
            prov_local = pub["local"]
            prov_free = pub["free"]
            prov_unmasked = pub["unmasked"]

            for m in pub["models"]:
                if not isinstance(m, dict) or not m.get("id"):
                    continue
                raw_mid = str(m["id"])
                full_id = f"{pid}/{raw_mid}"
                if full_id in seen_ids:
                    continue
                seen_ids.add(full_id)
                wire_proto = m.get("protocol") if m.get("protocol") in SUPPORTED_PROTOCOLS else prov_proto
                m_free = bool(m["free"]) if m.get("free") is not None else prov_free
                m_local = (
                    (prov_local and _is_local_base(api_base))
                    or is_local_model(full_id, api_base)
                )
                models_out.append(
                    {
                        "id": full_id,
                        "raw_model": raw_mid,
                        "provider_id": pid,
                        "provider": wire_proto,
                        "label": str(m.get("label") or f"{pub['label']} · {raw_mid}"),
                        "api_base": api_base,
                        "context_window": m.get("context_window"),
                        "max_output_tokens": m.get("max_output_tokens"),
                        "pricing": copy.deepcopy(m.get("pricing")),
                        "image": m.get("image"),
                        "reasoning": bool(m.get("reasoning", False)),
                        "reasoning_levels": list(m.get("reasoning_levels") or []),
                        "local": m_local,
                        "free": m_free,
                        "unmasked": prov_unmasked,
                    }
                )

        if include_federated_magpie:
            try:
                from fom import magpie as magpie_mod

                disc = magpie_mod.discover()
                for m in disc.get("models") or []:
                    if not isinstance(m, dict) or not m.get("id"):
                        continue
                    raw_mid = str(m["id"])
                    full_id = raw_mid if raw_mid.startswith("magpie/") else f"magpie/{raw_mid}"
                    if full_id in seen_ids:
                        continue
                    seen_ids.add(full_id)
                    prov_has_creds.setdefault("magpie", True)
                    models_out.append(
                        {
                            "id": full_id,
                            "raw_model": raw_mid,
                            "provider_id": "magpie",
                            "provider": str(m.get("provider") or "openai-chat"),
                            "label": str(m.get("label") or raw_mid),
                            "api_base": magpie_mod.DEFAULT,
                            "context_window": m.get("context_window"),
                            "max_output_tokens": m.get("max_output_tokens"),
                            "pricing": copy.deepcopy(m.get("pricing")),
                            "image": m.get("image"),
                            "reasoning": bool(m.get("reasoning", False)),
                            "reasoning_levels": list(m.get("reasoning_levels") or []),
                            "local": bool(m.get("local", False)),
                            "free": False,
                            "unmasked": False,
                        }
                    )
            except Exception:
                pass

        if explicit_selected is not None:
            selected: str | None = explicit_selected
        else:
            selected = next(
                (
                    str(m["id"])
                    for m in models_out
                    if prov_has_creds.get(str(m.get("provider_id") or ""), False)
                ),
                None,
            )
            if selected is None and models_out:
                selected = str(models_out[0]["id"])

        return {
            "selected": selected,
            "explicit_selected": explicit_selected,
            "models": models_out,
            "providers": public_providers,
        }


def _is_local_base(api_base: str) -> bool:
    parsed = urlparse(str(api_base or "").strip())
    host = (parsed.hostname or "").strip("[]").lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    return is_local_model("local/probe", api_base)


__all__ = [
    "COOLDOWN_BASE_SECONDS",
    "COOLDOWN_MAX_SECONDS",
    "NoRedirectHandler",
    "PROVIDER_ID_RE",
    "ProviderRegistry",
    "SPINE_CONFIG_LOCK",
    "SUPPORTED_PROTOCOLS",
    "VENDOR_PRESETS",
    "get_global_home",
    "mask_headers",
    "mask_secret",
    "read_spine_config",
    "spine_config_path",
    "update_spine_config",
]
