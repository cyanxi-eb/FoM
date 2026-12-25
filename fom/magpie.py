"""Read the Agent plugin preference and the loopback gateway model catalog."""

import json, re, urllib.request
from pathlib import Path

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


def discover():
    chosen = config().get("model")
    data = []
    error = None
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect
        )
        with opener.open(base() + "/models", timeout=3) as r:
            for m in json.load(r)["data"]:
                name = m.get("id", "")
                if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./:+-]{0,180}", name):
                    continue
                modes = (m.get("modalities") or {}).get("input")
                endpoints = m.get("native_endpoints") or []
                data.append(
                    dict(
                        id=name,
                        label=m.get("display_name") or m.get("name") or name,
                        image=None if not modes else "image" in modes,
                        provider="openai-responses"
                        if "/v1/responses" in endpoints
                        and "/v1/chat/completions" not in endpoints
                        else "openai-chat",
                    )
                )
    except Exception as exc:
        error = str(exc)
    return dict(selected=chosen, models=data, error=error)
