"""Multi-source auto-translation router with code-block protection and fail-closed egress policy.

Pure Python 3.11+ standard library implementation for FoM v1.0.
Supports three backends:
1. ``"bing"`` (default): public Edge/Bing Translate HTTP endpoint (no anti-bot bypass).
2. ``"google"``: public ``translate.googleapis.com/translate_a/single`` JSON endpoint (no anti-bot bypass).
3. ``"model"``: routes through FoM's :class:`ProviderRegistry`, :class:`ModelRouter`,
   and :class:`ProviderClient` with :class:`UsageLedger` accounting and optional
   :class:`RedactionSession` support.

Enforces fail-closed ``remote_data=false`` policy whenever ``workspace_root`` is
supplied: blocks ``"bing"``, ``"google"``, and any non-loopback or known-cloud LLM.
Persists settings atomically under ``<global_home>/spine.json["translation"]``.
"""

from __future__ import annotations

import ipaddress
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fom import policy
from fom.engine.providers import ProviderClient
from fom.engine.registry import (
    NoRedirectHandler,
    ProviderRegistry,
    get_global_home,
    read_spine_config,
    update_spine_config,
)
from fom.engine.router import ModelRouter
from fom.engine.usage_ledger import UsageLedger
from fom.runtime.guard import DEFAULT_LOCAL_PREFIXES, _matches_known_remote
from fom.runtime.redact import RedactionSession, redact_text

SUPPORTED_TRANSLATION_SERVICES = ("bing", "google", "model")
SUPPORTED_REASONING_EFFORTS = ("default", "low", "medium", "high")

BING_AUTH_URL = "https://edge.microsoft.com/translate/auth"
BING_TRANSLATE_URL = "https://api-edge.cognitive.microsofttranslator.com/translate"
GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_BING_LANG_MAP = {
    "zh": "zh-Hans",
    "zh-cn": "zh-Hans",
    "zh-hans": "zh-Hans",
    "zh-sg": "zh-Hans",
    "zh-tw": "zh-Hant",
    "zh-hk": "zh-Hant",
    "zh-hant": "zh-Hant",
}

_FENCED_CODE_RE = re.compile(
    r"(?P<fence>`{3,}|~{3,})[^\n]*\n[\s\S]*?(?P=fence)|```[^\n`]+```"
)
_INLINE_CODE_RE = re.compile(r"``(?:[^`\n]|`(?!`))+``|`[^`\n]+`")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_REDACT_PLACEHOLDER_RE = re.compile(r"⟦FOM:[^⟧]+⟧|\[REDACTED(?:_[A-Z]+)?\]")

_CHALLENGE_MARKERS = (
    "captcha",
    "verify you are human",
    "unusual traffic",
    "cf-challenge",
    "turnstile",
    "g-recaptcha",
    "hcaptcha",
    "are you a robot",
    "bot detection",
)

_BING_TOKEN_TTL_SECONDS = 300.0


class TranslationError(RuntimeError):
    """Structured translation failure with machine-readable ``code``."""

    def __init__(
        self,
        message: str = "",
        *,
        code: str = "translation_failed",
        status_code: int | None = None,
        service: str | None = None,
    ) -> None:
        eff_msg = str(message or "").strip() or f"Translation failed ({code})"
        super().__init__(eff_msg)
        self.code = str(code or "translation_failed")
        self.status_code = status_code
        self.service = service


@dataclass
class TranslationConfig:
    """User translation preferences persisted in ``<global_home>/spine.json["translation"]``."""

    service: str = "bing"
    target_lang: str = "auto"
    model_choice: str = "aux"
    aux_model: str = ""
    reasoning_effort: str = "default"
    translator_enabled: bool = True
    auto_translate_replies: bool = False
    cot_translation_enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "target_lang": self.target_lang,
            "model_choice": self.model_choice,
            "aux_model": self.aux_model,
            "reasoning_effort": self.reasoning_effort,
            "translator_enabled": bool(self.translator_enabled),
            "auto_translate_replies": bool(self.auto_translate_replies),
            "cot_translation_enabled": bool(self.cot_translation_enabled),
        }

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any] | None,
        *,
        strict: bool = False,
        base: TranslationConfig | None = None,
    ) -> TranslationConfig:
        ref = base if base is not None else cls()
        if not isinstance(data, dict):
            return cls(**ref.to_dict())

        raw_service = data.get("service", ref.service)
        service = str(raw_service or "bing").strip().lower()
        if service not in SUPPORTED_TRANSLATION_SERVICES:
            if strict:
                raise ValueError(
                    f"Unsupported translation service {raw_service!r}; "
                    f"expected one of {SUPPORTED_TRANSLATION_SERVICES}"
                )
            service = ref.service

        raw_target = data.get("target_lang", ref.target_lang)
        target_lang = str(raw_target or "auto").strip() or "auto"

        raw_choice = data.get("model_choice", ref.model_choice)
        model_choice = str(raw_choice or "aux").strip() or "aux"

        raw_aux = data.get("aux_model", ref.aux_model)
        aux_model = "" if raw_aux is None else str(raw_aux).strip()

        raw_effort = data.get("reasoning_effort", ref.reasoning_effort)
        reasoning_effort = str(raw_effort or "default").strip().lower() or "default"
        if reasoning_effort not in SUPPORTED_REASONING_EFFORTS:
            if strict:
                raise ValueError(
                    f"Unsupported reasoning_effort {raw_effort!r}; "
                    f"expected one of {SUPPORTED_REASONING_EFFORTS}"
                )
            reasoning_effort = ref.reasoning_effort

        return cls(
            service=service,
            target_lang=target_lang,
            model_choice=model_choice,
            aux_model=aux_model,
            reasoning_effort=reasoning_effort,
            translator_enabled=bool(data.get("translator_enabled", ref.translator_enabled)),
            auto_translate_replies=bool(data.get("auto_translate_replies", ref.auto_translate_replies)),
            cot_translation_enabled=bool(data.get("cot_translation_enabled", ref.cot_translation_enabled)),
        )


def load_translation_config(global_home: Path | str | None = None) -> TranslationConfig:
    """Load :class:`TranslationConfig` from ``<global_home>/spine.json["translation"]``."""
    cfg = read_spine_config(global_home)
    raw = cfg.get("translation")
    return TranslationConfig.from_dict(raw if isinstance(raw, dict) else None, strict=False)


def save_translation_config(
    cfg: TranslationConfig | dict[str, Any],
    global_home: Path | str | None = None,
) -> TranslationConfig:
    """Atomically save translation settings under ``spine.json["translation"]`` preserving sibling keys."""
    if isinstance(cfg, TranslationConfig):
        normalized = TranslationConfig.from_dict(cfg.to_dict(), strict=True)
    elif isinstance(cfg, dict):
        current = load_translation_config(global_home)
        normalized = TranslationConfig.from_dict(cfg, strict=True, base=current)
    else:
        raise TypeError("cfg must be a TranslationConfig or dict")

    def _mutate(spine_cfg: dict[str, Any]) -> TranslationConfig:
        spine_cfg["translation"] = normalized.to_dict()
        return normalized

    return update_spine_config(_mutate, global_home)


# ---------------------------------------------------------------------------
# Code-block & inline-code protection
# ---------------------------------------------------------------------------


def protect_code_blocks(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Extract fenced code blocks and inline code spans into verbatim placeholders.

    Returns ``(protected_text, [(placeholder, original_code), ...])``.
    """
    src = str(text or "")
    if not src:
        return "", []

    # Avoid colliding with any literal placeholder text already present in user input.
    prefix = "FOM_CODE"
    salt = 0
    while f"[[{prefix}_" in src:
        salt += 1
        prefix = f"FOM_CODE{salt}"

    blocks: list[tuple[str, str]] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(blocks)
        token = f"[[{prefix}_{idx}]]"
        blocks.append((token, match.group(0)))
        return token

    step1 = _FENCED_CODE_RE.sub(_stash, src)
    step2 = _INLINE_CODE_RE.sub(_stash, step1)
    return step2, blocks


def restore_code_blocks(text: str, blocks: list[tuple[str, str]]) -> str:
    """Restore placeholders produced by :func:`protect_code_blocks` verbatim."""
    out = str(text or "")
    if not blocks or not out:
        return out

    # Derive prefix from first placeholder token (e.g. "FOM_CODE" or "FOM_CODE1").
    first_token = blocks[0][0]
    m_prefix = re.match(r"^\[\[(FOM_CODE\d*)_\d+\]\]$", first_token)
    prefix = m_prefix.group(1) if m_prefix else "FOM_CODE"

    # First pass: exact token substitution (reverse order avoids any nested-index issues).
    missing_indices: list[int] = []
    for idx in range(len(blocks) - 1, -1, -1):
        token, original = blocks[idx]
        if token in out:
            out = out.replace(token, original)
        else:
            missing_indices.append(idx)

    # Second pass: tolerant match for translators that add spaces/alter casing around brackets.
    if missing_indices:
        # e.g. "[ [ fom_code_0 ] ]" or "[[FOM CODE 0]]"
        core = re.escape(prefix).replace(r"\_", r"[_\s-]*")
        for idx in missing_indices:
            _, original = blocks[idx]
            tol_re = re.compile(
                rf"\[\s*\[\s*{core}[_\s-]*{idx}\s*\]\s*\]",
                re.IGNORECASE,
            )
            out = tol_re.sub(lambda _m, orig=original: orig, out)

    return out


def _protect_redaction_tokens(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Wrap redaction placeholders so machine translators cannot translate or mangle them."""
    if not text:
        return "", []
    prefix = "FOM_RED"
    salt = 0
    while f"[[{prefix}_" in text:
        salt += 1
        prefix = f"FOM_RED{salt}"

    tokens: list[tuple[str, str]] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(tokens)
        tok = f"[[{prefix}_{idx}]]"
        tokens.append((tok, match.group(0)))
        return tok

    return _REDACT_PLACEHOLDER_RE.sub(_stash, text), tokens


def _restore_redaction_tokens(text: str, tokens: list[tuple[str, str]]) -> str:
    """Restore redaction placeholders wrapped by :func:`_protect_redaction_tokens`."""
    if not tokens or not text:
        return text
    first = tokens[0][0]
    m_prefix = re.match(r"^\[\[(FOM_RED\d*)_\d+\]\]$", first)
    prefix = m_prefix.group(1) if m_prefix else "FOM_RED"

    out = text
    missing: list[int] = []
    for idx in range(len(tokens) - 1, -1, -1):
        tok, original = tokens[idx]
        if tok in out:
            out = out.replace(tok, original)
        else:
            missing.append(idx)

    if missing:
        core = re.escape(prefix).replace(r"\_", r"[_\s-]*")
        for idx in missing:
            _, original = tokens[idx]
            tol_re = re.compile(
                rf"\[\s*\[\s*{core}[_\s-]*{idx}\s*\]\s*\]",
                re.IGNORECASE,
            )
            out = tol_re.sub(lambda _m, orig=original: orig, out)
    return out


# ---------------------------------------------------------------------------
# Language detection & target resolution
# ---------------------------------------------------------------------------


def _strip_non_prose(text: str) -> str:
    protected, blocks = protect_code_blocks(text)
    for token, _ in blocks:
        protected = protected.replace(token, " ")
    return _URL_RE.sub(" ", protected)


def _language_char_counts(text: str) -> dict[str, int]:
    prose = _strip_non_prose(text)
    cjk = 0
    kana = 0
    hangul = 0
    latin = 0
    other_alpha = 0
    for ch in prose:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0xF900 <= code <= 0xFAFF:
            cjk += 1
        elif 0x3040 <= code <= 0x30FF or 0x31F0 <= code <= 0x31FF:
            kana += 1
        elif 0xAC00 <= code <= 0xD7AF or 0x1100 <= code <= 0x11FF:
            hangul += 1
        elif ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
            latin += 1
        elif ch.isalpha():
            other_alpha += 1
    return {
        "cjk": cjk,
        "kana": kana,
        "hangul": hangul,
        "latin": latin,
        "other_alpha": other_alpha,
        "total": cjk + kana + hangul + latin + other_alpha,
    }


def _detect_language_bucket(text: str) -> str:
    counts = _language_char_counts(text)
    if counts["total"] == 0:
        return "none"
    cjk = counts["cjk"]
    kana = counts["kana"]
    hangul = counts["hangul"]
    latin = counts["latin"]
    other_alpha = counts["other_alpha"]

    if kana > 0 and (kana + cjk) * 2 >= latin + other_alpha:
        return "ja"
    if hangul > 0 and hangul * 2 >= latin + cjk + other_alpha:
        return "ko"
    # 1 CJK ideograph carries roughly 3 Latin characters of information weight.
    if cjk > 0 and cjk * 3 >= latin + other_alpha:
        return "zh"
    if latin > 0 and latin >= other_alpha:
        return "en"
    return "other"


def _lang_bucket(code: str) -> str:
    c = str(code or "").strip().lower()
    if c.startswith("zh"):
        return "zh"
    if c.startswith("en"):
        return "en"
    if c.startswith("ja") or c == "jp":
        return "ja"
    if c.startswith("ko") or c == "kr":
        return "ko"
    return c.split("-", 1)[0] if c else ""


def resolve_target_lang(
    text: str,
    configured_target: str = "auto",
    ui_lang: str = "zh-CN",
) -> str:
    """Resolve effective target language code.

    - Explicit targets (e.g. ``"zh-CN"``, ``"en"``, ``"ja"``, ``"ko"``) are preserved verbatim.
    - ``"auto"`` maps predominantly Chinese text -> ``"en"`` and non-Chinese text -> ``"zh-CN"``
      (or ``ui_lang`` when ``ui_lang`` is a Chinese locale like ``"zh-TW"``).
    """
    target = str(configured_target or "auto").strip()
    if target and target.lower() != "auto":
        return target

    detected = _detect_language_bucket(text)
    if detected == "zh":
        return "en"
    ui = str(ui_lang or "zh-CN").strip()
    if ui.lower().startswith("zh"):
        return ui
    return "zh-CN"


def needs_translation(
    text: str,
    target_lang: str = "auto",
    ui_lang: str = "zh-CN",
) -> bool:
    """Return True if *text* contains translatable prose not already in the desired language."""
    detected = _detect_language_bucket(text)
    if detected == "none":
        return False

    cfg_target = str(target_lang or "auto").strip()
    desired = str(ui_lang or "zh-CN").strip() if (not cfg_target or cfg_target.lower() == "auto") else cfg_target
    desired_bucket = _lang_bucket(desired)
    if not desired_bucket:
        return True
    return detected != desired_bucket


# ---------------------------------------------------------------------------
# Desktop Dropdown Model List
# ---------------------------------------------------------------------------


def list_translation_models(global_home: Path | str | None = None) -> list[dict[str, Any]]:
    """Return grouped model choices for the Desktop translation dropdown UI.

    Includes:
    - Shortcut group: ``使用辅助模型`` (``aux``), ``使用主模型`` (``main``)
    - Routing groups (``group/<id>``) if configured
    - All enabled providers and their models (``<provider>/<model>``)
    """
    cfg = load_translation_config(global_home)
    reg = ProviderRegistry(global_home)
    router = ModelRouter(reg)
    catalog = reg.list_models(include_federated_magpie=False)
    selected_model = str(catalog.get("selected") or "")

    groups_out: list[dict[str, Any]] = [
        {
            "group": "快捷选项",
            "group_id": "shortcuts",
            "items": [
                {
                    "value": "aux",
                    "label": "使用辅助模型",
                    "detail": cfg.aux_model,
                    "kind": "shortcut",
                },
                {
                    "value": "main",
                    "label": "使用主模型",
                    "detail": selected_model,
                    "kind": "shortcut",
                },
            ],
        }
    ]

    routing_groups = router.list_groups()
    if routing_groups:
        groups_out.append(
            {
                "group": "路由组",
                "group_id": "groups",
                "items": [
                    {
                        "value": f"group/{g['id']}",
                        "label": str(g.get("name") or g["id"]),
                        "detail": f"{g.get('routing', 'order')} · {len(g.get('models') or [])} models",
                        "kind": "group",
                        "routing": str(g.get("routing") or "order"),
                        "models": list(g.get("models") or []),
                    }
                    for g in routing_groups
                    if g.get("id")
                ],
            }
        )

    models_by_provider: dict[str, list[dict[str, Any]]] = {}
    for m in catalog.get("models") or []:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        pid = str(m.get("provider_id") or "")
        if not pid:
            continue
        models_by_provider.setdefault(pid, []).append(
            {
                "value": str(m["id"]),
                "label": str(m.get("label") or m.get("raw_model") or m["id"]),
                "raw_model": str(m.get("raw_model") or ""),
                "provider_id": pid,
                "local": bool(m.get("local", False)),
                "reasoning": bool(m.get("reasoning", False)),
                "reasoning_levels": list(m.get("reasoning_levels") or []),
                "kind": "model",
            }
        )

    for prov in catalog.get("providers") or []:
        if not isinstance(prov, dict) or not prov.get("id"):
            continue
        pid = str(prov["id"])
        items = models_by_provider.get(pid) or []
        if not items:
            continue
        groups_out.append(
            {
                "group": str(prov.get("label") or pid),
                "group_id": f"provider:{pid}",
                "provider_id": pid,
                "local": bool(prov.get("local", False)),
                "has_credentials": bool(prov.get("has_credentials", False)),
                "items": items,
            }
        )

    return groups_out


# ---------------------------------------------------------------------------
# Helpers for loopback enforcement & safe HTTP (no redirect, honest errors)
# ---------------------------------------------------------------------------


def _is_loopback_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    if _is_loopback_url(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler)
    return urllib.request.build_opener(NoRedirectHandler)


def _looks_like_challenge(content_type: str, body: str) -> bool:
    ct = (content_type or "").lower()
    low = (body or "")[:4096].lower()
    if any(marker in low for marker in _CHALLENGE_MARKERS):
        return True
    if "text/html" in ct and ("<html" in low or "<!doctype html" in low):
        return True
    return False


def _bing_lang_code(target_lang: str) -> str:
    clean = str(target_lang or "zh-CN").strip()
    mapped = _BING_LANG_MAP.get(clean.lower())
    return mapped or clean


def _http_request(
    url: str,
    *,
    service: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 12.0,
) -> tuple[int, str, str]:
    req_headers = {"User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    opener = _build_opener(url)
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            ct = str(resp.headers.get("Content-Type") or "")
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            code = int(getattr(exc, "code", 0) or 0)
            ct = str(exc.headers.get("Content-Type") or "") if getattr(exc, "headers", None) else ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                err_body = str(exc)
        finally:
            try:
                exc.close()
            except Exception:
                pass

        if 300 <= code < 400:
            raise TranslationError(
                f"{service.capitalize()} translate redirect HTTP {code} blocked",
                code="redirect_blocked",
                status_code=code,
                service=service,
            ) from None
        if code == 429:
            raise TranslationError(
                f"{service.capitalize()} translate rate-limited (HTTP 429). "
                "Try again later or switch translation service.",
                code="rate_limited",
                status_code=429,
                service=service,
            ) from None
        if code == 403:
            if _looks_like_challenge(ct, err_body):
                raise TranslationError(
                    f"{service.capitalize()} translate blocked by anti-bot/CAPTCHA challenge (HTTP 403). "
                    "Automatic bypass is disabled; switch to another service or model.",
                    code="captcha_challenge",
                    status_code=403,
                    service=service,
                ) from None
            raise TranslationError(
                f"{service.capitalize()} translate access denied (HTTP 403): {redact_text(err_body, limit=200)}",
                code="http_403",
                status_code=403,
                service=service,
            ) from None
        raise TranslationError(
            f"{service.capitalize()} translate HTTP {code}: {redact_text(err_body, limit=200)}",
            code=f"http_{code}",
            status_code=code,
            service=service,
        ) from None
    except urllib.error.URLError as exc:
        raise TranslationError(
            f"{service.capitalize()} translate network error: {redact_text(str(exc.reason or exc), limit=200)}",
            code="network_error",
            service=service,
        ) from None
    except TimeoutError:
        raise TranslationError(
            f"{service.capitalize()} translate timed out after {timeout:g}s",
            code="timeout",
            service=service,
        ) from None
    except OSError as exc:
        raise TranslationError(
            f"{service.capitalize()} translate I/O error: {redact_text(str(exc), limit=200)}",
            code="network_error",
            service=service,
        ) from None

    if 300 <= status < 400:
        raise TranslationError(
            f"{service.capitalize()} translate redirect HTTP {status} blocked",
            code="redirect_blocked",
            status_code=status,
            service=service,
        )
    if _looks_like_challenge(ct, raw):
        raise TranslationError(
            f"{service.capitalize()} translate returned an anti-bot/CAPTCHA challenge page. "
            "Automatic bypass is disabled; switch to another translation service or model.",
            code="captcha_challenge",
            status_code=status,
            service=service,
        )
    return status, ct, raw


# ---------------------------------------------------------------------------
# TranslationRouter
# ---------------------------------------------------------------------------


class TranslationRouter:
    """Multi-source translator supporting Bing, Google, and FoM Model Spine backends."""

    def __init__(
        self,
        workspace_root: Path | str | None = None,
        global_home: Path | str | None = None,
        *,
        timeout: float = 12.0,
        cache_size: int = 256,
        provider_client: ProviderClient | None = None,
        registry: ProviderRegistry | None = None,
        ledger: UsageLedger | None = None,
        bing_auth_url: str = BING_AUTH_URL,
        bing_translate_url: str = BING_TRANSLATE_URL,
        google_translate_url: str = GOOGLE_TRANSLATE_URL,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve() if workspace_root is not None else None
        self.global_home = get_global_home(global_home)
        self.timeout = max(0.5, float(timeout))
        self.cache_size = max(1, int(cache_size))
        self._provider_client = provider_client or ProviderClient()
        self._registry = registry
        self._external_ledger = ledger
        self.bing_auth_url = bing_auth_url
        self.bing_translate_url = bing_translate_url
        self.google_translate_url = google_translate_url

        self._cache_lock = threading.Lock()
        self._cache: OrderedDict[tuple[Any, ...], tuple[str, str]] = OrderedDict()
        self._bing_token_lock = threading.Lock()
        self._bing_token: str = ""
        self._bing_token_expiry: float = 0.0

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()
        with self._bing_token_lock:
            self._bing_token = ""
            self._bing_token_expiry = 0.0

    def _cache_get(self, key: tuple[Any, ...]) -> tuple[str, str] | None:
        with self._cache_lock:
            val = self._cache.get(key)
            if val is not None:
                self._cache.move_to_end(key)
            return val

    def _cache_put(self, key: tuple[Any, ...], value: tuple[str, str]) -> None:
        with self._cache_lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)

    def _resolve_policy_gate(self) -> tuple[bool, list[str] | None]:
        """Return ``(remote_data_allowed, local_prefixes)`` fail-closed."""
        if self.workspace_root is None:
            return True, None
        try:
            cfg = policy.resolve(self.workspace_root)
        except Exception as exc:
            raise TranslationError(
                f"Policy error prevents outbound translation: {exc}",
                code="remote_data_disabled",
            ) from None
        return bool(cfg.get("remote_data", True)), cfg.get("local_models")

    # ------------------------------------------------------------------
    # Bing / Edge Translate backend
    # ------------------------------------------------------------------

    def _get_bing_token(self) -> str:
        now = time.monotonic()
        with self._bing_token_lock:
            if self._bing_token and now < self._bing_token_expiry:
                return self._bing_token

        _, _, raw = _http_request(
            self.bing_auth_url,
            service="bing",
            method="GET",
            headers={"Accept": "text/plain, */*"},
            timeout=self.timeout,
        )
        token = raw.strip()
        if not token:
            raise TranslationError(
                "Bing translate auth endpoint returned an empty token",
                code="auth_failed",
                service="bing",
            )
        with self._bing_token_lock:
            self._bing_token = token
            self._bing_token_expiry = time.monotonic() + _BING_TOKEN_TTL_SECONDS
        return token

    def _translate_bing(self, protected_text: str, target_lang: str) -> str:
        token = self._get_bing_token()
        bing_to = _bing_lang_code(target_lang)
        query = urllib.parse.urlencode(
            {"from": "", "to": bing_to, "api-version": "3.0", "includeSentenceLength": "true"}
        )
        sep = "&" if "?" in self.bing_translate_url else "?"
        url = f"{self.bing_translate_url}{sep}{query}"
        body = json.dumps([{"Text": protected_text}], ensure_ascii=False).encode("utf-8")
        _, _, raw = _http_request(
            url,
            service="bing",
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            },
            data=body,
            timeout=self.timeout,
        )
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise TranslationError(
                f"Bing translate returned invalid JSON: {exc}",
                code="parse_error",
                service="bing",
            ) from None

        if (
            isinstance(payload, list)
            and payload
            and isinstance(payload[0], dict)
            and isinstance(payload[0].get("translations"), list)
            and payload[0]["translations"]
            and isinstance(payload[0]["translations"][0], dict)
            and isinstance(payload[0]["translations"][0].get("text"), str)
        ):
            return payload[0]["translations"][0]["text"]

        raise TranslationError(
            "Bing translate returned unexpected response payload",
            code="parse_error",
            service="bing",
        )

    # ------------------------------------------------------------------
    # Google Translate public JSON backend
    # ------------------------------------------------------------------

    def _translate_google(self, protected_text: str, target_lang: str) -> str:
        base_params = {
            "client": "gtx",
            "sl": "auto",
            "tl": target_lang,
            "dt": "t",
        }
        sep = "&" if "?" in self.google_translate_url else "?"
        if len(protected_text) <= 1500:
            query = urllib.parse.urlencode({**base_params, "q": protected_text})
            url = f"{self.google_translate_url}{sep}{query}"
            _, _, raw = _http_request(
                url,
                service="google",
                method="GET",
                headers={"Accept": "application/json"},
                timeout=self.timeout,
            )
        else:
            query = urllib.parse.urlencode(base_params)
            url = f"{self.google_translate_url}{sep}{query}"
            form = urllib.parse.urlencode({"q": protected_text}).encode("utf-8")
            _, _, raw = _http_request(
                url,
                service="google",
                method="POST",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
                    "Accept": "application/json",
                },
                data=form,
                timeout=self.timeout,
            )

        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise TranslationError(
                f"Google translate returned invalid JSON: {exc}",
                code="parse_error",
                service="google",
            ) from None

        if isinstance(payload, list) and payload and isinstance(payload[0], list):
            parts = [
                seg[0]
                for seg in payload[0]
                if isinstance(seg, list) and seg and isinstance(seg[0], str)
            ]
            if parts or protected_text == "":
                return "".join(parts)

        raise TranslationError(
            "Google translate returned unexpected response payload",
            code="parse_error",
            service="google",
        )

    # ------------------------------------------------------------------
    # FoM Model Spine backend
    # ------------------------------------------------------------------

    def _resolve_requested_model(
        self,
        *,
        cfg: TranslationConfig,
        model_choice: str | None,
        main_model: str | None,
        reg: ProviderRegistry,
    ) -> str:
        choice = str(model_choice if model_choice is not None else cfg.model_choice or "aux").strip()
        if not choice:
            choice = "aux"

        if choice == "aux":
            if cfg.aux_model:
                return cfg.aux_model
            if main_model and str(main_model).strip():
                return str(main_model).strip()
            cat = reg.list_models(include_federated_magpie=False)
            if cat.get("selected"):
                return str(cat["selected"])
            raise TranslationError(
                "No auxiliary or default model configured for model translation",
                code="no_model_configured",
                service="model",
            )

        if choice == "main":
            if main_model and str(main_model).strip():
                return str(main_model).strip()
            sel = reg.get_selected_model() or reg.list_models(include_federated_magpie=False).get("selected")
            if sel:
                return str(sel)
            raise TranslationError(
                "No main model selected for model translation",
                code="no_model_configured",
                service="model",
            )

        return choice

    def _translate_model(
        self,
        protected_text: str,
        *,
        target_lang: str,
        cfg: TranslationConfig,
        model_choice: str | None,
        main_model: str | None,
        reasoning_effort: str | None,
        kind: str,
        redaction_session: RedactionSession | None,
        remote_data: bool,
        local_prefixes: list[str] | None,
    ) -> tuple[str, str]:
        reg = self._registry or ProviderRegistry(self.global_home)
        requested_model = self._resolve_requested_model(
            cfg=cfg,
            model_choice=model_choice,
            main_model=main_model,
            reg=reg,
        )

        eff_effort_raw = str(
            reasoning_effort if reasoning_effort is not None else cfg.reasoning_effort or "default"
        ).strip().lower()
        eff_effort: str | None = None if eff_effort_raw in ("", "default") else eff_effort_raw

        owned_ledger: UsageLedger | None = None
        if self._external_ledger is not None:
            ledger = self._external_ledger
        else:
            owned_ledger = UsageLedger(self.global_home)
            ledger = owned_ledger

        try:
            mrouter = ModelRouter(reg, ledger)
            plan = mrouter.plan_route(
                requested_model,
                remote_data=remote_data,
                local_prefixes=local_prefixes,
                reasoning_effort=eff_effort,
            )

            # Enforce strict loopback-only boundary when remote_data=False.
            if not remote_data:
                loopback_cands = []
                for cand in plan.candidates:
                    if (
                        _is_loopback_url(cand.api_base)
                        and not _matches_known_remote(cand.candidate_id.lower())
                        and not _matches_known_remote(cand.raw_model.lower())
                    ):
                        loopback_cands.append(cand)
                    else:
                        plan.skipped.append(
                            {
                                "candidate_id": cand.candidate_id,
                                "provider_id": cand.provider_id,
                                "model": cand.raw_model,
                                "reason": "remote_data_blocked",
                            }
                        )
                plan.candidates = loopback_cands
                if not plan.candidates:
                    raise TranslationError(
                        f"remote_data=false blocks non-loopback model {requested_model!r}",
                        code="remote_data_disabled",
                        service="model",
                    )

            if not plan.candidates:
                reasons = [str(s.get("reason") or "") for s in plan.skipped]
                if not remote_data and "remote_data_blocked" in reasons:
                    raise TranslationError(
                        f"remote_data=false blocks non-loopback model {requested_model!r}",
                        code="remote_data_disabled",
                        service="model",
                    )
                raise TranslationError(
                    f"No eligible model candidate for {requested_model!r} "
                    f"(skipped: {', '.join(reasons) or 'none'})",
                    code="no_model_candidate",
                    service="model",
                )

            if kind in ("cot", "reasoning"):
                sys_prompt = (
                    f"You are a precise technical translator. Translate the user's reasoning/thinking trace "
                    f"into {target_lang}. Preserve logical structure, technical terms, and every "
                    f"[[FOM_CODE_N]] placeholder verbatim. Output ONLY the translated text."
                )
            else:
                sys_prompt = (
                    f"You are a precise translator. Translate the user's text into {target_lang}. "
                    f"Preserve Markdown formatting and every [[FOM_CODE_N]] placeholder verbatim without "
                    f"modifying or removing them. Output ONLY the translated text."
                )

            messages = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": protected_text},
            ]

            def _call_target(target: Any) -> Any:
                target_prefixes = local_prefixes
                if not remote_data and bool(getattr(target, "local", False)):
                    base_p = (
                        list(local_prefixes)
                        if local_prefixes is not None
                        else list(DEFAULT_LOCAL_PREFIXES)
                    )
                    target_prefixes = list(
                        dict.fromkeys([*base_p, str(target.raw_model), str(target.candidate_id)])
                    )
                return self._provider_client.chat_stream(
                    messages=messages,
                    model=target.raw_model,
                    api_base=target.api_base,
                    api_key=target.api_key,
                    provider=target.protocol,
                    reasoning_effort=eff_effort or target.reasoning_effort,
                    pricing=target.pricing,
                    remote_data=remote_data,
                    local_prefixes=target_prefixes,
                    timeout=self.timeout,
                    stream=False,
                    extra_headers=target.headers,
                    redaction=redaction_session,
                    unmasked=bool(getattr(target, "unmasked", False)) and redaction_session is None,
                )

            try:
                resp, trace = mrouter.execute_with_failover(
                    plan,
                    _call_target,
                    source="translator",
                    workspace=str(self.workspace_root or ""),
                )
            except PermissionError as exc:
                raise TranslationError(
                    str(exc),
                    code="remote_data_disabled",
                    service="model",
                ) from None
            except Exception as exc:
                raise TranslationError(
                    f"Model translation failed: {redact_text(str(exc), limit=300)}",
                    code="model_error",
                    service="model",
                ) from None

            resp_redactions = int(getattr(resp, "redactions_count", 0) or 0)
            if resp_redactions > 0:
                for row in ledger.recent_requests(window="all", limit=5):
                    if row.get("route_id") == plan.route_id:
                        row["redactions_count"] = resp_redactions
                        ledger.record_request(row)
                        break

            winner = trace.get("winner") if isinstance(trace, dict) else None
            served_model = (
                str(winner.get("candidate_id") or "")
                if isinstance(winner, dict)
                else requested_model
            )
            return str(getattr(resp, "text", "") or "").strip(), served_model
        finally:
            if owned_ledger is not None:
                owned_ledger.close()

    # ------------------------------------------------------------------
    # Public translate() API
    # ------------------------------------------------------------------

    def translate(
        self,
        text: str,
        *,
        target_lang: str | None = None,
        service: str | None = None,
        model_choice: str | None = None,
        main_model: str | None = None,
        reasoning_effort: str | None = None,
        kind: str = "text",
        redaction_session: RedactionSession | None = None,
    ) -> dict[str, Any]:
        """Translate *text* while protecting fenced and inline code verbatim."""
        original = str(text or "")
        cfg = load_translation_config(self.global_home)

        eff_service = str(service if service is not None else cfg.service or "bing").strip().lower()
        if eff_service not in SUPPORTED_TRANSLATION_SERVICES:
            raise TranslationError(
                f"Unsupported translation service: {eff_service!r}",
                code="invalid_service",
                service=eff_service,
            )

        resolved_lang = resolve_target_lang(
            original,
            configured_target=target_lang if target_lang is not None else cfg.target_lang,
        )

        # Fail-closed remote_data=false policy gate BEFORE any network or cache action.
        remote_data, local_prefixes = self._resolve_policy_gate()
        if not remote_data and eff_service in ("bing", "google"):
            raise TranslationError(
                f"Translation service {eff_service!r} is blocked because remote_data=false in workspace policy.",
                code="remote_data_disabled",
                service=eff_service,
            )

        protected_text, blocks = protect_code_blocks(original)
        protected_count = len(blocks)

        # If nothing remains outside code placeholders/whitespace, return verbatim without I/O.
        stripped_without_tokens = protected_text
        for token, _ in blocks:
            stripped_without_tokens = stripped_without_tokens.replace(token, "")
        if not stripped_without_tokens.strip():
            return {
                "text": original,
                "translated_text": original,
                "service": eff_service,
                "model": "",
                "target_lang": resolved_lang,
                "cached": False,
                "protected_blocks": protected_count,
                "error": None,
            }

        eff_model_choice = (
            str(model_choice if model_choice is not None else cfg.model_choice or "aux").strip()
            if eff_service == "model"
            else ""
        )
        eff_effort = (
            str(reasoning_effort if reasoning_effort is not None else cfg.reasoning_effort or "default").strip().lower()
            if eff_service == "model"
            else ""
        )
        cache_key = (
            eff_service,
            eff_model_choice,
            cfg.aux_model if eff_service == "model" and eff_model_choice == "aux" else "",
            str(main_model or "") if eff_service == "model" and eff_model_choice in ("main", "aux") else "",
            eff_effort,
            resolved_lang,
            str(kind or "text"),
            protected_text,
        )

        red_active = bool(
            redaction_session is not None
            and redaction_session.config.effective_flags().get("enabled")
        )
        outbound_text = protected_text
        red_tokens: list[tuple[str, str]] = []
        redacted_for_http = False
        if red_active and redaction_session is not None and eff_service in ("bing", "google"):
            redacted_candidate = redaction_session.redact_str(protected_text)
            if redacted_candidate != protected_text:
                redacted_for_http = True
                outbound_text, red_tokens = _protect_redaction_tokens(redacted_candidate)

        use_cache = (
            (not red_active)
            if eff_service == "model"
            else (not redacted_for_http)
        )

        if use_cache:
            hit = self._cache_get(cache_key)
            if hit is not None:
                cached_translated_protected, cached_model = hit
                restored = restore_code_blocks(cached_translated_protected, blocks)
                return {
                    "text": original,
                    "translated_text": restored,
                    "service": eff_service,
                    "model": cached_model,
                    "target_lang": resolved_lang,
                    "cached": True,
                    "protected_blocks": protected_count,
                    "error": None,
                }

        served_model = ""
        if eff_service == "bing":
            translated_protected = self._translate_bing(outbound_text, resolved_lang)
        elif eff_service == "google":
            translated_protected = self._translate_google(outbound_text, resolved_lang)
        else:
            translated_protected, served_model = self._translate_model(
                protected_text,
                target_lang=resolved_lang,
                cfg=cfg,
                model_choice=model_choice,
                main_model=main_model,
                reasoning_effort=reasoning_effort,
                kind=str(kind or "text"),
                redaction_session=redaction_session,
                remote_data=remote_data,
                local_prefixes=local_prefixes,
            )

        if redacted_for_http and redaction_session is not None:
            translated_protected = _restore_redaction_tokens(translated_protected, red_tokens)
            if redaction_session.config.reversible:
                translated_protected = redaction_session.restore_str(translated_protected)

        if use_cache:
            self._cache_put(cache_key, (translated_protected, served_model))

        restored = restore_code_blocks(translated_protected, blocks)
        return {
            "text": original,
            "translated_text": restored,
            "service": eff_service,
            "model": served_model,
            "target_lang": resolved_lang,
            "cached": False,
            "protected_blocks": protected_count,
            "error": None,
        }


__all__ = [
    "BING_AUTH_URL",
    "BING_TRANSLATE_URL",
    "GOOGLE_TRANSLATE_URL",
    "SUPPORTED_REASONING_EFFORTS",
    "SUPPORTED_TRANSLATION_SERVICES",
    "TranslationConfig",
    "TranslationError",
    "TranslationRouter",
    "list_translation_models",
    "load_translation_config",
    "needs_translation",
    "protect_code_blocks",
    "resolve_target_lang",
    "restore_code_blocks",
    "save_translation_config",
]
