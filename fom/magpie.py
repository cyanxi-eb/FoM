"""Read the Agent plugin preference and the loopback gateway model catalog."""

import json
import re
import urllib.request
from pathlib import Path

from fom.runtime.guard import is_local_model

DEFAULT = "http://127.0.0.1:3425/v1"


def config():
    p = Path.home() / ".fom" / "magpie.json"
    try:
        v = json.loads(p.read_text(encoding="utf-8-sig"))
        if isinstance(v, dict) and v.get("enabled") is True:
            return v
    except (ValueError, OSError):
        pass
    return {}


def base():
    url = str(config().get("api_base", DEFAULT)).rstrip("/")
    if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):\d{1,5}/v1", url):
        raise ValueError("FoM 仅连接本机 Magpie 网关")
    return url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _opt_int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    return None


def _extract_pricing(model_obj):
    raw = model_obj.get("pricing")
    if not isinstance(raw, dict):
        return None
    out = {}
    for key in ("prompt", "completion", "input_cache_read", "input_cache_write"):
        if key in raw:
            out[key] = raw[key]
    return out if out else None


def _extract_reasoning(model_obj):
    raw_reasoning = model_obj.get("reasoning")
    raw_levels = model_obj.get("reasoning_levels") or model_obj.get("reasoning_efforts")
    levels = []
    if isinstance(raw_levels, list):
        levels = [str(x) for x in raw_levels if x is not None and str(x)]
    elif isinstance(raw_reasoning, dict):
        cand = raw_reasoning.get("levels") or raw_reasoning.get("efforts") or []
        if isinstance(cand, list):
            levels = [str(x) for x in cand if x is not None and str(x)]
    if isinstance(raw_reasoning, bool):
        has_reasoning = raw_reasoning or bool(levels)
    elif isinstance(raw_reasoning, dict):
        has_reasoning = bool(raw_reasoning.get("enabled", True)) or bool(levels)
    else:
        has_reasoning = bool(levels)
    return has_reasoning, levels


def _pick_provider(endpoints):
    eps = set(endpoints)
    if "/v1/responses" in eps and "/v1/chat/completions" not in eps:
        return "openai-responses"
    if "/v1/messages" in eps and "/v1/chat/completions" not in eps:
        return "anthropic"
    return "openai-chat"


def discover():
    chosen = config().get("model")
    data = []
    error = None
    try:
        api_base = base()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect
        )
        with opener.open(api_base + "/models", timeout=3) as r:
            for m in json.load(r)["data"]:
                name = m.get("id", "")
                if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./:+-]{0,180}", name):
                    continue
                modes = (m.get("modalities") or {}).get("input")
                raw_eps = m.get("native_endpoints") or []
                endpoints = [str(e) for e in raw_eps if isinstance(e, str)]
                context_window = _opt_int(
                    m.get("context_window")
                    if m.get("context_window") is not None
                    else (
                        m.get("context_length")
                        if m.get("context_length") is not None
                        else m.get("max_context_tokens")
                    )
                )
                max_output_tokens = _opt_int(
                    m.get("max_output_tokens")
                    if m.get("max_output_tokens") is not None
                    else (
                        m.get("max_tokens")
                        if m.get("max_tokens") is not None
                        else m.get("output_token_limit")
                    )
                )
                pricing = _extract_pricing(m)
                reasoning, reasoning_levels = _extract_reasoning(m)
                data.append(
                    dict(
                        id=name,
                        label=m.get("display_name") or m.get("name") or name,
                        image=None if not modes else "image" in modes,
                        provider=_pick_provider(endpoints),
                        context_window=context_window,
                        max_output_tokens=max_output_tokens,
                        pricing=pricing,
                        reasoning=reasoning,
                        reasoning_levels=reasoning_levels,
                        native_endpoints=endpoints,
                        local=is_local_model(name, api_base),
                    )
                )
    except Exception as exc:
        error = str(exc)
    return dict(selected=chosen, models=data, error=error)
