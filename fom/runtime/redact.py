"""Precision secret redaction for strings and nested JSON-like objects."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

# URL userinfo: scheme://user:password@host
_URL_USERINFO_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@:]+):([^\s/@]+)@"
)

# Authorization: Bearer <token> or standalone Bearer <token>
_BEARER_RE = re.compile(
    r"(?i)(\bBearer\s+)([A-Za-z0-9._~+/=-]{6,})"
)

# Common API key formats (targeted, preserves surrounding text).
_API_KEY_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{8,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r")\b"
)

# Key/value credentials in JSON, TOML, env, query-like, or log text.
_KV_SECRET_RE = re.compile(
    r"(?i)"
    r"(\b[\"']?(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|client[_-]?secret|private[_-]?key|"
    r"auth[_-]?token|authorization)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\\]*(?:\\.[^\"\\]*)*)\"|'([^'\\]*(?:\\.[^'\\]*)*)'|(Bearer\s+\S+)|([^\s,;}\]]+))"
)

_SENSITIVE_DICT_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:password|passwd|pwd|secret|token|api[_-]?key|"
    r"access[_-]?key|private[_-]?key|authorization|credential)(?:$|[_-])"
)


def _replace_kv(match: re.Match[str]) -> str:
    prefix = match.group(1)
    if match.group(2) is not None:
        return f'{prefix}"{REDACTED}"'
    if match.group(3) is not None:
        return f"{prefix}'{REDACTED}'"
    if match.group(4) is not None:
        return f"{prefix}Bearer {REDACTED}"
    raw_val = match.group(5) or ""
    if raw_val == REDACTED:
        return match.group(0)
    return f"{prefix}{REDACTED}"


def redact_text(text: str, limit: int | None = None) -> str:
    """Redact credentials in *text* without removing surrounding legitimate content."""
    if not isinstance(text, str):
        text = str(text)
    out = _PRIVATE_KEY_RE.sub(f"{REDACTED} PRIVATE KEY", text)
    out = _URL_USERINFO_RE.sub(r"\1***:***@", out)
    out = _BEARER_RE.sub(rf"\1{REDACTED}", out)
    out = _API_KEY_RE.sub(REDACTED, out)
    out = _KV_SECRET_RE.sub(_replace_kv, out)
    if limit is not None:
        if limit <= 0:
            return ""
        if len(out) > limit:
            return out[:limit]
    return out


def redact_obj(obj: Any, limit: int | None = None) -> Any:
    """Recursively redact sensitive values inside dict/list/tuple/str structures."""
    if isinstance(obj, str):
        return redact_text(obj, limit=limit)
    if isinstance(obj, dict):
        result: dict[Any, Any] = {}
        for key, value in obj.items():
            if (
                isinstance(key, str)
                and _SENSITIVE_DICT_KEY_RE.search(key)
                and isinstance(value, str)
                and value
            ):
                result[key] = REDACTED
            else:
                result[key] = redact_obj(value, limit=limit)
        return result
    if isinstance(obj, list):
        return [redact_obj(item, limit=limit) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(item, limit=limit) for item in obj)
    return obj
