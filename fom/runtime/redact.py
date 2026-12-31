"""Configurable, reversible outbound/storage privacy redaction and secret masking.

Pure Python 3.11+ standard library implementation for FoM v0.9 Native Model Spine.
Maintains 100% backward compatibility with ``REDACTED``, ``redact_text``, and ``redact_obj``.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fom import policy

REDACTED = "[REDACTED]"
REDACTION_MODES = ("off", "secrets", "strict")
REDACTION_KINDS = ("SECRET", "EMAIL", "PHONE", "IP", "PATH", "WORD")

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
    r"|gsk_[A-Za-z0-9_-]{16,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|fom-gk-[A-Za-z0-9_-]{8,}"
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

# Session-aware key/value secret matcher (also handles JSON-escaped quotes and ignores literals).
_SESSION_KV_SECRET_RE = re.compile(
    r"(?i)"
    r"((?<![A-Za-z0-9_-])(?:\\?[\"'])?(?:password|passwd|pwd|secret|token|api[_-]?key|"
    r"access[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"private[_-]?key|auth[_-]?token|authorization)(?:\\?[\"'])?\s*[:=]\s*)"
    r"(?:"
    r"\\\"([^\"\\]*)\\\""
    r"|\"([^\"\\]*(?:\\.[^\"\\]*)*)\""
    r"|'([^'\\]*(?:\\.[^'\\]*)*)'"
    r"|(Bearer\s+)([^\s,;}\]\"'\\]+)"
    r"|([^\s,;}\]\"'\\]+)"
    r")"
)

_SENSITIVE_DICT_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:password|passwd|pwd|secret|token|api[_-]?key|"
    r"access[_-]?key|private[_-]?key|authorization|credential)(?:$|[_-])"
)

# Inline or standalone base64 image data URI: data:image/<subtype>;base64,<payload>
_DATA_IMAGE_URI_RE = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+",
    re.IGNORECASE,
)

# Personal data (PII): email, phone, and candidate IPv4.
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24})(?![A-Za-z0-9._%+-])"
)

_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9._])"
    r"(?:"
    r"\+86[ -]?1[3-9]\d(?:-\d{4}-\d{4}| \d{4} \d{4}|\d{8})"
    r"|\+[1-9]\d{0,2}(?:[ -]?\(\d{1,4}\)|[ -]\d{1,4})(?:[ -]?\d{2,4}){1,3}"
    r"|\+[1-9]\d{7,14}"
    r"|1[3-9]\d(?:-\d{4}-\d{4}| \d{4} \d{4}|\d{8})"
    r"|\(\d{3}\)[ -]?\d{3}-\d{4}"
    r"|[2-9]\d{2}-\d{3}-\d{4}"
    r")"
    r"(?![A-Za-z0-9_]|\.\d)"
)

_IPV4_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![0-9]|\.[0-9])"
)

# OS user home path patterns (Windows & POSIX).
_EXCLUDED_PATH_USERS = frozenset(
    {
        "public",
        "default",
        "default user",
        "all users",
        "root",
        "shared",
    }
)

_WIN_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z]:(?:\\+|/)Users(?:\\+|/))([^\\/\"'\r\n:*?<>|]+)((?:\\+|/))",
    re.IGNORECASE,
)

_POSIX_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9._-])(/(?:Users|home)/)([^/\\\"'\s:*?<>|]+)(/)"
)

# Placeholder grammar: ⟦FOM:<KIND>:<N>⟧ (and JSON Unicode-escaped \u27e6...\u27e7)
_PLACEHOLDER_RE = re.compile(r"⟦FOM:(SECRET|EMAIL|PHONE|IP|PATH|WORD):(\d+)⟧")
_ESCAPED_PLACEHOLDER_RE = re.compile(
    r"(?P<bs>\\+)u27[eE]6FOM:(?P<kind>SECRET|EMAIL|PHONE|IP|PATH|WORD):(?P<num>\d+)(?P=bs)u27[eE]7"
)
_COMPLETE_PLACEHOLDER_PREFIX_RE = re.compile(
    r"^⟦FOM:(SECRET|EMAIL|PHONE|IP|PATH|WORD):(\d+)⟧"
)


def _has_placeholder_marker(text: str) -> bool:
    if "⟦FOM:" in text:
        return True
    return "FOM:" in text and "27e6" in text.lower()
_PARTIAL_PLACEHOLDER_RE = re.compile(
    r"^⟦(?:F(?:O(?:M(?::(?:[A-Z]+(?::\d*)?)?)?)?)?)?$"
)
_MAX_STREAM_PLACEHOLDER_BUF = 64

_CONFIG_FIELDS = frozenset(
    {
        "mode",
        "redact_personal",
        "redact_paths",
        "redact_words",
        "words_any_case",
        "words_whole",
        "reversible",
        "redact_storage",
    }
)
_BOOL_CONFIG_FIELDS = frozenset(
    {
        "redact_personal",
        "redact_paths",
        "words_any_case",
        "words_whole",
        "reversible",
        "redact_storage",
    }
)
_KV_SKIP_UNQUOTED = frozenset({"null", "none", "true", "false", REDACTED.lower()})

_TYPE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\[\], |?()]*$")
_SHORT_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PURE_ALPHA_RE = re.compile(r"^[A-Za-z]+$")
_HEX_SECRET_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_B64_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/=_-]{16,}$")
_PLACEHOLDER_VAL_RE = re.compile(
    r"^(?:"
    r"<[^>\s]+>"
    r"|\$\{[^}\s]+\}"
    r"|\{[^}\s]+\}"
    r"|\.{2,}"
    r"|\*{2,}"
    r"|•{2,}"
    r"|\[REDACTED(?:_[A-Z]+)?\]"
    r"|\[masked #\d+: [A-Z]+\]"
    r"|⟦FOM:(?:SECRET|EMAIL|PHONE|IP|PATH|WORD):\d+⟧"
    r"|(?:your|my|replace|insert|enter|put|example|sample|dummy|fake|test|placeholder)[_-]?(?:api[_-]?key|token|secret|password|passwd|pwd|key|value)?"
    r"|changeme|todo|tbd|none|null|nil|undefined|n/a|empty|redacted|xxx+"
    r")$",
    re.IGNORECASE,
)


def _is_high_entropy_secret(val: str) -> bool:
    if not val:
        return False
    if _API_KEY_RE.search(val):
        return True
    if len(val) < 16:
        return False
    if _HEX_SECRET_RE.fullmatch(val):
        has_digit = any(c.isdigit() for c in val)
        has_hex_alpha = any(c.isalpha() for c in val)
        if (has_digit and has_hex_alpha and len(set(val.lower())) >= 6) or (
            len(val) >= 24 and len(set(val.lower())) >= 8
        ):
            return True
    if _B64_TOKEN_RE.fullmatch(val):
        has_lower = any("a" <= c <= "z" for c in val)
        has_upper = any("A" <= c <= "Z" for c in val)
        has_digit = any("0" <= c <= "9" for c in val)
        has_sym = any(c in "+/=_-." for c in val)
        classes = int(has_lower) + int(has_upper) + int(has_digit) + int(has_sym)
        if classes >= 3 and len(set(val)) >= 8:
            return True
        if len(val) >= 24 and classes >= 2 and (has_digit or has_sym) and len(set(val)) >= 10:
            return True
    return False


def _is_plausible_secret_value(raw_val: str, quoted: bool, sep: str) -> bool:
    """Return True iff *raw_val* looks like a real secret rather than code/type/placeholder."""
    if not isinstance(raw_val, str):
        return False
    val = raw_val.strip()
    if not val:
        return False
    low = val.lower()
    if low in _KV_SKIP_UNQUOTED:
        return False
    if _PLACEHOLDER_VAL_RE.fullmatch(val):
        return False
    if _is_high_entropy_secret(val):
        return True

    if quoted:
        # Short identifier-like quoted values (<6 chars) are not secrets,
        # except 5-char non-pure-alpha tokens like "my_pw" kept for backward compatibility.
        if len(val) < 5 and _SHORT_IDENT_RE.fullmatch(val):
            return False
        if len(val) < 6 and _PURE_ALPHA_RE.fullmatch(val):
            return False
        return True

    # Unquoted values:
    if sep == ":":
        if _TYPE_IDENT_RE.fullmatch(val):
            return False
    if len(val) < 6 and _SHORT_IDENT_RE.fullmatch(val):
        return False
    return True


def _extract_kv_sep(prefix: str) -> str:
    stripped = prefix.rstrip()
    return ":" if stripped.endswith(":") else "="

_SPINE_LOCK = threading.RLock()


@contextmanager
def _acquire_spine_locks() -> Iterator[None]:
    reg_mod = sys.modules.get("fom.engine.registry")
    ext_lock = getattr(reg_mod, "SPINE_CONFIG_LOCK", None) if reg_mod is not None else None
    if ext_lock is not None:
        with ext_lock, _SPINE_LOCK:
            yield
    else:
        with _SPINE_LOCK:
            yield


def _replace_kv(match: re.Match[str]) -> str:
    prefix = match.group(1)
    sep = _extract_kv_sep(prefix)
    if match.group(2) is not None:
        if not _is_plausible_secret_value(match.group(2), quoted=True, sep=sep):
            return match.group(0)
        return f'{prefix}"{REDACTED}"'
    if match.group(3) is not None:
        if not _is_plausible_secret_value(match.group(3), quoted=True, sep=sep):
            return match.group(0)
        return f"{prefix}'{REDACTED}'"
    if match.group(4) is not None:
        bearer_raw = match.group(4)
        parts = bearer_raw.split(None, 1)
        tok = parts[1] if len(parts) == 2 else ""
        if not _is_plausible_secret_value(tok, quoted=False, sep="="):
            return match.group(0)
        return f"{prefix}Bearer {REDACTED}"
    raw_val = match.group(5) or ""
    if raw_val == REDACTED or not _is_plausible_secret_value(raw_val, quoted=False, sep=sep):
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


def mask_secret(secret: str) -> str:
    """Mask raw credentials for UI/CLI display without ever returning the full raw secret."""
    if secret is None:
        return ""
    s = secret if isinstance(secret, str) else str(secret)
    if not s:
        return ""
    n = len(s)
    if n <= 6:
        return "••••"
    if s.startswith("fom-gk-") and n >= 15:
        return f"fom-gk-••••{s[-4:]}"
    if n >= 10:
        return f"{s[:3]}••••{s[-4:]}"
    return f"••••{s[-2:]}"


def _normalize_words(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError("redact_words expects a list or tuple of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("redact_words items must be strings")
        cleaned = item.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return tuple(out)


@dataclass
class RedactionConfig:
    """Runtime and workspace privacy redaction configuration."""

    mode: str = "secrets"
    redact_personal: bool = False
    redact_paths: bool = False
    redact_words: tuple[str, ...] = ()
    words_any_case: bool = True
    words_whole: bool = False
    reversible: bool = True
    redact_storage: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str) or self.mode not in REDACTION_MODES:
            raise ValueError(f"mode must be one of {REDACTION_MODES}, got {self.mode!r}")
        for fname in _BOOL_CONFIG_FIELDS:
            val = getattr(self, fname)
            if type(val) is not bool:
                raise ValueError(f"{fname} expects boolean, got {val!r}")
        self.redact_words = _normalize_words(self.redact_words)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | RedactionConfig | None) -> RedactionConfig:
        if data is None:
            return cls()
        if isinstance(data, cls):
            return cls(**data.to_dict())
        if not isinstance(data, dict):
            raise ValueError("RedactionConfig.from_dict expects a dict")
        unknown = set(data.keys()) - _CONFIG_FIELDS
        if unknown:
            raise ValueError(f"Unknown redaction config fields: {sorted(unknown)}")
        kwargs: dict[str, Any] = {}
        for key in _CONFIG_FIELDS:
            if key in data and data[key] is not None:
                kwargs[key] = data[key]
        return cls(**kwargs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "redact_personal": self.redact_personal,
            "redact_paths": self.redact_paths,
            "redact_words": list(self.redact_words),
            "words_any_case": self.words_any_case,
            "words_whole": self.words_whole,
            "reversible": self.reversible,
            "redact_storage": self.redact_storage,
        }

    def effective_flags(self) -> dict[str, bool]:
        if self.mode == "off":
            return {
                "enabled": False,
                "secrets": False,
                "personal": False,
                "paths": False,
                "words": False,
                "reversible": self.reversible,
                "redact_storage": False,
            }
        if self.mode == "strict":
            return {
                "enabled": True,
                "secrets": True,
                "personal": True,
                "paths": True,
                "words": True,
                "reversible": self.reversible,
                "redact_storage": self.redact_storage,
            }
        return {
            "enabled": True,
            "secrets": True,
            "personal": self.redact_personal,
            "paths": self.redact_paths,
            "words": bool(self.redact_words),
            "reversible": self.reversible,
            "redact_storage": self.redact_storage,
        }


class _ProtectedSegment:
    """Inert string wrapper representing an emitted placeholder or protected data URI."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text


def _is_public_ipv4_match(match: re.Match[str]) -> bool:
    parts = (match.group(1), match.group(2), match.group(3), match.group(4))
    octets: list[int] = []
    for p in parts:
        if len(p) > 1 and p.startswith("0"):
            return False
        val = int(p)
        if val < 0 or val > 255:
            return False
        octets.append(val)
    a, b, _c, _d = octets
    if a in (0, 10, 127) or a >= 224:
        return False
    if a == 169 and b == 254:
        return False
    if a == 172 and 16 <= b <= 31:
        return False
    if a == 192 and b == 168:
        return False
    return True


def _is_image_base64_dict(d: dict[Any, Any]) -> bool:
    mime = str(d.get("mime_type") or d.get("media_type") or d.get("mimeType") or "").lower()
    if mime.startswith("image/"):
        return True
    if str(d.get("type") or "").lower() == "base64" and mime.startswith("image/"):
        return True
    return False


class StreamPlaceholderRestorer:
    """Incremental SSE chunk filter that reassembles split ``⟦FOM:<KIND>:<N>⟧`` tokens."""

    def __init__(
        self,
        session: RedactionSession,
        on_delta: Callable[[str], Any] | None = None,
    ) -> None:
        self._session = session
        self._on_delta = on_delta
        self._buf = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        if not isinstance(chunk, str):
            chunk = str(chunk)
        if not self._session.config.reversible:
            return chunk

        combined = self._buf + chunk
        self._buf = ""
        out: list[str] = []
        pos = 0
        n = len(combined)

        while pos < n:
            idx = combined.find("⟦", pos)
            if idx == -1:
                out.append(combined[pos:])
                break
            if idx > pos:
                out.append(combined[pos:idx])
                pos = idx

            tail = combined[pos:]
            complete = _COMPLETE_PLACEHOLDER_PREFIX_RE.match(tail)
            if complete is not None:
                token = complete.group(0)
                out.append(self._session.restore_str(token))
                pos += len(token)
                continue

            if len(tail) <= _MAX_STREAM_PLACEHOLDER_BUF and _PARTIAL_PLACEHOLDER_RE.match(tail):
                self._buf = tail
                break

            # Not a valid placeholder prefix (or exceeded 64-char cap): emit '⟦' and continue.
            out.append("⟦")
            pos += 1

        return "".join(out)

    def flush(self) -> str:
        if not self._buf:
            return ""
        rem = self._buf
        self._buf = ""
        restored = self._session.restore_str(rem)
        if restored and self._on_delta is not None:
            self._on_delta(restored)
        return restored

    def __call__(self, chunk: str) -> str:
        emitted = self.feed(chunk)
        if emitted and self._on_delta is not None:
            self._on_delta(emitted)
        return emitted


class RedactionSession:
    """Thread-safe per-session/request redaction & reversible restoration vault."""

    def __init__(self, config: RedactionConfig | dict[str, Any] | None = None) -> None:
        self.config: RedactionConfig = RedactionConfig.from_dict(config)
        self._lock = threading.Lock()
        self._forward: dict[tuple[str, str], str] = {}
        self._reverse: dict[str, str] = {}
        self._next_id = 0
        self.redaction_count: int = 0
        self.by_kind: dict[str, int] = {}
        self._words_re: re.Pattern[str] | None = self._compile_words_re()

    def _compile_words_re(self) -> re.Pattern[str] | None:
        if not self.config.redact_words:
            return None
        ordered = sorted(self.config.redact_words, key=len, reverse=True)
        parts = [re.escape(w) for w in ordered]
        body = "|".join(parts)
        if self.config.words_whole:
            pattern = rf"(?<![A-Za-z0-9_])(?:{body})(?![A-Za-z0-9_])"
        else:
            pattern = rf"(?:{body})"
        flags = re.IGNORECASE if self.config.words_any_case else 0
        return re.compile(pattern, flags)

    def _emit(self, kind: str, raw_value: str) -> str:
        with self._lock:
            self.redaction_count += 1
            self.by_kind[kind] = self.by_kind.get(kind, 0) + 1
            if not self.config.reversible:
                return f"[REDACTED_{kind}]"
            key = (kind, raw_value)
            existing = self._forward.get(key)
            if existing is not None:
                return existing
            self._next_id += 1
            placeholder = f"⟦FOM:{kind}:{self._next_id}⟧"
            self._forward[key] = placeholder
            self._reverse[placeholder] = raw_value
            return placeholder

    def _protect_initial_segments(self, text: str) -> list[str | _ProtectedSegment]:
        segments: list[str | _ProtectedSegment] = []
        pos = 0
        for m in _DATA_IMAGE_URI_RE.finditer(text):
            if m.start() > pos:
                segments.append(text[pos : m.start()])
            segments.append(_ProtectedSegment(m.group(0)))
            pos = m.end()
        if pos < len(text):
            segments.append(text[pos:])
        elif not segments:
            segments.append("")

        # Protect any already-emitted placeholders from this session against re-redaction.
        with self._lock:
            has_known = bool(self._reverse)
        if not has_known or "⟦FOM:" not in text:
            return segments

        refined: list[str | _ProtectedSegment] = []
        for seg in segments:
            if isinstance(seg, _ProtectedSegment):
                refined.append(seg)
                continue
            p = 0
            for pm in _PLACEHOLDER_RE.finditer(seg):
                tok = pm.group(0)
                with self._lock:
                    known = tok in self._reverse
                if not known:
                    continue
                if pm.start() > p:
                    refined.append(seg[p : pm.start()])
                refined.append(_ProtectedSegment(tok))
                p = pm.end()
            if p < len(seg):
                refined.append(seg[p:])
        return refined

    def _apply_span_rule(
        self,
        segments: list[str | _ProtectedSegment],
        regex: re.Pattern[str],
        kind: str,
        span_extractor: Callable[[re.Match[str]], tuple[int, int] | None],
    ) -> list[str | _ProtectedSegment]:
        out: list[str | _ProtectedSegment] = []
        for seg in segments:
            if isinstance(seg, _ProtectedSegment) or not seg:
                out.append(seg)
                continue
            pos = 0
            for m in regex.finditer(seg):
                span = span_extractor(m)
                if span is None:
                    continue
                start, end = span
                if start >= end:
                    continue
                if start > pos:
                    out.append(seg[pos:start])
                out.append(_ProtectedSegment(self._emit(kind, seg[start:end])))
                pos = end
            if pos < len(seg):
                out.append(seg[pos:])
        return out

    def redact_str(self, text: str) -> str:
        """Redact sensitive spans in *text* according to :attr:`config`."""
        if not isinstance(text, str):
            text = str(text)
        if not text:
            return text
        flags = self.config.effective_flags()
        if not flags["enabled"]:
            return text

        segments = self._protect_initial_segments(text)

        if flags["secrets"]:
            segments = self._apply_span_rule(
                segments,
                _PRIVATE_KEY_RE,
                "SECRET",
                lambda m: (m.start(), m.end()),
            )
            segments = self._apply_span_rule(
                segments,
                _URL_USERINFO_RE,
                "SECRET",
                lambda m: (m.start(2), m.end(3)),
            )
            segments = self._apply_span_rule(
                segments,
                _BEARER_RE,
                "SECRET",
                lambda m: (m.start(2), m.end(2)),
            )
            segments = self._apply_span_rule(
                segments,
                _API_KEY_RE,
                "SECRET",
                lambda m: (m.start(), m.end()),
            )

            def _kv_span(m: re.Match[str]) -> tuple[int, int] | None:
                sep = _extract_kv_sep(m.group(1))
                for grp in (2, 3, 4):
                    if m.group(grp) is not None:
                        val = m.group(grp)
                        if not val or not _is_plausible_secret_value(val, quoted=True, sep=sep):
                            return None
                        return (m.start(grp), m.end(grp))
                if m.group(6) is not None:
                    val = m.group(6)
                    if not val or not _is_plausible_secret_value(val, quoted=False, sep="="):
                        return None
                    return (m.start(6), m.end(6))
                if m.group(7) is not None:
                    raw_val = m.group(7)
                    if not raw_val or raw_val.lower() in _KV_SKIP_UNQUOTED:
                        return None
                    if not _is_plausible_secret_value(raw_val, quoted=False, sep=sep):
                        return None
                    return (m.start(7), m.end(7))
                return None

            segments = self._apply_span_rule(segments, _SESSION_KV_SECRET_RE, "SECRET", _kv_span)

        if flags["paths"]:
            def _path_user_span(m: re.Match[str]) -> tuple[int, int] | None:
                user = m.group(2).strip()
                if not user or user.lower() in _EXCLUDED_PATH_USERS:
                    return None
                return (m.start(2), m.end(2))

            segments = self._apply_span_rule(segments, _WIN_USER_PATH_RE, "PATH", _path_user_span)
            segments = self._apply_span_rule(segments, _POSIX_USER_PATH_RE, "PATH", _path_user_span)

        if flags["personal"]:
            segments = self._apply_span_rule(
                segments,
                _EMAIL_RE,
                "EMAIL",
                lambda m: (m.start(1), m.end(1)),
            )
            segments = self._apply_span_rule(
                segments,
                _IPV4_CANDIDATE_RE,
                "IP",
                lambda m: (m.start(), m.end()) if _is_public_ipv4_match(m) else None,
            )
            segments = self._apply_span_rule(
                segments,
                _PHONE_RE,
                "PHONE",
                lambda m: (m.start(), m.end()),
            )

        if flags["words"] and self._words_re is not None:
            segments = self._apply_span_rule(
                segments,
                self._words_re,
                "WORD",
                lambda m: (m.start(), m.end()),
            )

        return "".join(s.text if isinstance(s, _ProtectedSegment) else s for s in segments)

    def redact_payload(self, obj: Any) -> Any:
        """Recursively redact nested JSON-like payloads while preserving base64 image data."""
        flags = self.config.effective_flags()
        if not flags["enabled"]:
            return obj
        if isinstance(obj, str):
            return self.redact_str(obj)
        if isinstance(obj, dict):
            is_img_dict = _is_image_base64_dict(obj)
            result: dict[Any, Any] = {}
            for key, value in obj.items():
                if is_img_dict and key == "data" and isinstance(value, str):
                    result[key] = value
                    continue
                if (
                    flags["secrets"]
                    and isinstance(key, str)
                    and _SENSITIVE_DICT_KEY_RE.search(key)
                    and isinstance(value, str)
                    and value
                ):
                    with self._lock:
                        already_placeholder = value in self._reverse
                    if already_placeholder or _PLACEHOLDER_RE.fullmatch(value):
                        result[key] = value
                    else:
                        result[key] = self._emit("SECRET", value)
                else:
                    result[key] = self.redact_payload(value)
            return result
        if isinstance(obj, list):
            return [self.redact_payload(item) for item in obj]
        if isinstance(obj, tuple):
            return tuple(self.redact_payload(item) for item in obj)
        return obj

    def restore_str(self, text: str) -> str:
        """Restore ``⟦FOM:<KIND>:<N>⟧`` (and JSON-escaped ``\\u27e6...\\u27e7``) placeholders."""
        if not isinstance(text, str) or not text or not self.config.reversible:
            return text
        if not _has_placeholder_marker(text):
            return text
        with self._lock:
            if not self._reverse:
                return text
            rev_snapshot = dict(self._reverse)
        out = text
        if "⟦FOM:" in out:
            out = _PLACEHOLDER_RE.sub(
                lambda m: rev_snapshot.get(m.group(0), m.group(0)),
                out,
            )
        if "FOM:" in out and "27e6" in out.lower():
            out = _ESCAPED_PLACEHOLDER_RE.sub(
                lambda m: rev_snapshot.get(
                    f"⟦FOM:{m.group('kind')}:{m.group('num')}⟧",
                    m.group(0),
                ),
                out,
            )
        return out

    def _restore_json_safe_str(self, text: str) -> str:
        if not isinstance(text, str) or not text or not self.config.reversible:
            return text
        if not _has_placeholder_marker(text):
            return text
        stripped = text.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(text)
            except ValueError:
                return self.restore_str(text)
            restored = self.restore_payload(parsed)
            if restored == parsed:
                return text
            direct = self.restore_str(text)
            try:
                if json.loads(direct) == restored:
                    return direct
            except ValueError:
                pass
            return json.dumps(restored, ensure_ascii=False)
        return self.restore_str(text)

    def restore_payload(self, obj: Any) -> Any:
        """Recursively restore placeholders across strings, messages, and tool call JSON."""
        if not self.config.reversible:
            return obj
        with self._lock:
            if not self._reverse:
                return obj
        if isinstance(obj, str):
            return self._restore_json_safe_str(obj)
        if isinstance(obj, dict):
            return {key: self.restore_payload(value) for key, value in obj.items()}
        if isinstance(obj, list):
            return [self.restore_payload(item) for item in obj]
        if isinstance(obj, tuple):
            return tuple(self.restore_payload(item) for item in obj)
        return obj

    def stream_restorer(
        self,
        on_delta: Callable[[str], Any] | None = None,
    ) -> StreamPlaceholderRestorer:
        """Create a streaming placeholder restorer for incremental SSE deltas."""
        return StreamPlaceholderRestorer(self, on_delta=on_delta)


class _HonestMaskSession(RedactionSession):
    """Non-reversible redaction session emitting sequential ``[masked #N: KIND]`` markers."""

    def _emit(self, kind: str, raw_value: str) -> str:
        with self._lock:
            self.redaction_count += 1
            self.by_kind[kind] = self.by_kind.get(kind, 0) + 1
            self._next_id += 1
            return f"[masked #{self._next_id}: {kind}]"


def redact_tool_output(
    text: str,
    session: RedactionSession | None = None,
    config: RedactionConfig | dict[str, Any] | None = None,
) -> tuple[str, int]:
    """Redact tool output honoring *config* and *session*.

    - When config disables redaction (``mode == "off"`` or ``enabled is False``),
      returns ``(text, 0)`` unchanged.
    - When an active reversible *session* is provided (and not disabled by *config*),
      redacts through *session* and returns ``(redacted, count_replaced)``.
    - When enabled without a reversible session, replaces each secret/sensitive span
      with an honest sequential marker ``[masked #N: KIND]`` and returns ``(redacted, count)``.
    """
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text, 0

    eff_cfg: RedactionConfig
    if config is not None:
        if isinstance(config, dict):
            if config.get("enabled") is False or config.get("mode") == "off":
                return text, 0
            cleaned = {k: v for k, v in config.items() if k != "enabled"}
            eff_cfg = RedactionConfig.from_dict(cleaned)
        else:
            if getattr(config, "enabled", True) is False or getattr(config, "mode", "secrets") == "off":
                return text, 0
            eff_cfg = config if isinstance(config, RedactionConfig) else RedactionConfig.from_dict(config)
    elif session is not None:
        eff_cfg = session.config
        if eff_cfg.mode == "off":
            return text, 0
    else:
        eff_cfg = RedactionConfig(mode="secrets", reversible=False)

    if not eff_cfg.effective_flags().get("enabled", False):
        return text, 0

    if (
        session is not None
        and session.config.effective_flags().get("enabled", False)
        and session.config.reversible
        and (config is None or eff_cfg.reversible)
    ):
        before = session.redaction_count
        redacted = session.redact_str(text)
        return redacted, session.redaction_count - before

    non_rev_cfg = RedactionConfig(
        mode=eff_cfg.mode,
        redact_personal=eff_cfg.redact_personal,
        redact_paths=eff_cfg.redact_paths,
        redact_words=eff_cfg.redact_words,
        words_any_case=eff_cfg.words_any_case,
        words_whole=eff_cfg.words_whole,
        reversible=False,
        redact_storage=eff_cfg.redact_storage,
    )
    mask_sess = _HonestMaskSession(non_rev_cfg)
    redacted = mask_sess.redact_str(text)
    return redacted, mask_sess.redaction_count


def _resolve_global_dir(global_dir: Path | str | None = None) -> Path:
    if global_dir is not None:
        return Path(global_dir).expanduser().resolve()
    env_home = os.environ.get("FOM_GLOBAL_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".config" / "fom").resolve()


def _read_spine_doc(spine_path: Path) -> dict[str, Any]:
    if not spine_path.exists():
        return {}
    try:
        data = json.loads(spine_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write_spine_doc(spine_path: Path, doc: dict[str, Any]) -> None:
    spine_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = spine_path.with_name(f".{spine_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(payload)
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, spine_path)
        if os.name != "nt":
            try:
                os.chmod(spine_path, 0o600)
            except OSError:
                pass
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _resolve_policy_privacy(root: Path | str | None) -> tuple[dict[str, Any], dict[str, str]]:
    if root is not None:
        root_path = Path(root)
        if root_path.exists() and root_path.is_dir():
            resolved = policy.resolve(root_path)
            return dict(resolved.get("privacy") or {}), dict(resolved.get("origins") or {})
        return {}, {}
    if os.environ.get("FOM_USER_CONFIG"):
        upath = policy.user_path()
        if upath.exists():
            # Resolve user layer against a synthetic non-existent workspace path.
            resolved = policy.resolve(upath.parent / "__fom_no_project__")
            return dict(resolved.get("privacy") or {}), dict(resolved.get("origins") or {})
    return {}, {}


def load_redaction_settings(
    root: Path | str | None = None,
    global_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Load saved ``spine.json['redaction']`` merged with one-way ``policy.toml`` floors."""
    gdir = _resolve_global_dir(global_dir)
    spine_path = gdir / "spine.json"
    with _acquire_spine_locks():
        doc = _read_spine_doc(spine_path)
    raw_saved = doc.get("redaction")
    raw_saved_dict = raw_saved if isinstance(raw_saved, dict) else {}
    saved_cfg = RedactionConfig.from_dict(raw_saved_dict)

    priv, origins = _resolve_policy_privacy(root)
    p_mode = priv.get("redaction")
    if p_mode not in REDACTION_MODES:
        p_mode = None
    p_personal = priv.get("redact_personal") is True
    p_paths = priv.get("redact_paths") is True
    p_words = list(priv.get("redact_words") or ())
    p_rev_locked_false = priv.get("reversible") is False
    p_storage_explicit = "privacy.redact_storage" in origins
    p_storage_floor = priv.get("redact_storage") is True and p_storage_explicit

    if p_mode is not None:
        eff_mode = REDACTION_MODES[
            max(REDACTION_MODES.index(saved_cfg.mode), REDACTION_MODES.index(p_mode))
        ]
    else:
        eff_mode = saved_cfg.mode

    eff_personal = saved_cfg.redact_personal or p_personal
    eff_paths = saved_cfg.redact_paths or p_paths
    eff_words = tuple(dict.fromkeys([*saved_cfg.redact_words, *p_words]))
    eff_reversible = False if p_rev_locked_false else saved_cfg.reversible
    if p_storage_floor:
        eff_storage = True
    elif "redact_storage" not in raw_saved_dict and p_storage_explicit:
        eff_storage = bool(priv.get("redact_storage"))
    else:
        eff_storage = saved_cfg.redact_storage

    eff_cfg = RedactionConfig(
        mode=eff_mode,
        redact_personal=eff_personal,
        redact_paths=eff_paths,
        redact_words=eff_words,
        words_any_case=saved_cfg.words_any_case,
        words_whole=saved_cfg.words_whole,
        reversible=eff_reversible,
        redact_storage=eff_storage,
    )

    locked_by_policy = bool(
        (p_mode in ("secrets", "strict"))
        or p_personal
        or p_paths
        or bool(p_words)
        or p_rev_locked_false
        or p_storage_floor
    )

    policy_floor = {
        "redaction": p_mode,
        "mode": p_mode,
        "redact_personal": p_personal,
        "redact_paths": p_paths,
        "redact_words": p_words,
        "reversible": False if p_rev_locked_false else None,
        "redact_storage": True if p_storage_floor else None,
    }
    saved_dict = saved_cfg.to_dict()
    effective_dict = eff_cfg.to_dict()
    return {
        "saved": saved_dict,
        "config": saved_dict,
        "effective": effective_dict,
        "policy_floor": policy_floor,
        "ceiling": policy_floor,
        "locked_by_policy": locked_by_policy,
    }


def save_redaction_settings(
    patch: dict[str, Any],
    global_dir: Path | str | None = None,
    *,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Validate and persist *patch* into ``<global_home>/spine.json['redaction']``."""
    if not isinstance(patch, dict):
        raise ValueError("patch must be a dict")
    unknown = set(patch.keys()) - _CONFIG_FIELDS
    if unknown:
        raise ValueError(f"Unknown redaction settings: {sorted(unknown)}")

    gdir = _resolve_global_dir(global_dir)
    spine_path = gdir / "spine.json"
    with _acquire_spine_locks():
        doc = _read_spine_doc(spine_path)
        existing_raw = doc.get("redaction")
        merged = RedactionConfig.from_dict(
            existing_raw if isinstance(existing_raw, dict) else {}
        ).to_dict()
        for key, value in patch.items():
            merged[key] = value
        validated = RedactionConfig.from_dict(merged)
        doc["redaction"] = validated.to_dict()
        _atomic_write_spine_doc(spine_path, doc)

    return load_redaction_settings(root=root, global_dir=gdir)


def preview_redaction(
    sample_text: str,
    config: RedactionConfig | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run :class:`RedactionSession` on *sample_text* and return diagnostic preview."""
    if not isinstance(sample_text, str):
        sample_text = str(sample_text)
    cfg = RedactionConfig.from_dict(config)
    sess = RedactionSession(cfg)
    redacted = sess.redact_str(sample_text)
    restored = sess.restore_str(redacted) if cfg.reversible else redacted
    return {
        "original_len": len(sample_text),
        "redacted": redacted,
        "restored": restored,
        "restored_matches_original": (restored == sample_text) if cfg.reversible else False,
        "count": sess.redaction_count,
        "by_kind": dict(sess.by_kind),
        "mode": cfg.mode,
        "reversible": cfg.reversible,
    }
