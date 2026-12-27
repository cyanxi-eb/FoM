"""Intelligent multi-provider model router, routing groups, sticky sessions, and failover.

Pure Python 3.11+ standard library. Supports 7 routing strategies (``order``,
``rotate``, ``weight``, ``fast``, ``cheap``, ``free-cheap``, ``fit``), prefix-cache
affinity via ``stays='session'``, hard ``remote_data=False`` egress blocking across
both primary and fallback candidates, provider/key budget circuit breakers, and
explainable route traces persisted to :class:`UsageLedger`.
"""

from __future__ import annotations

import copy
import fnmatch
import math
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from fom.engine.registry import (
    PROVIDER_ID_RE,
    SUPPORTED_PROTOCOLS,
    ProviderRegistry,
    VENDOR_PRESETS,
    mask_headers,
    read_spine_config,
    update_spine_config,
)
from fom.engine.usage_ledger import UsageLedger
from fom.runtime.budget import compute_cost_usd
from fom.runtime.guard import _matches_known_remote, is_local_model
from fom.runtime.redact import redact_text

ROUTING_STRATEGIES = ("order", "rotate", "weight", "fast", "cheap", "free-cheap", "fit")
STAYS_MODES = ("off", "turn", "session")
KNOWN_REASONING_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "none"})

_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b|\bstatus[=:\s]+(\d{3})\b", re.IGNORECASE)
_RETRYABLE_HTTP_CODES = frozenset(
    {301, 302, 303, 307, 308, 408, 409, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
)
_AUTH_KEY_HTTP_CODES = frozenset({401, 403})
_NON_RETRYABLE_PAYLOAD_CODES = frozenset({400, 422})
_EXPLORE_LATENCY_MS = 300.0
_MAX_GROUP_DEPTH = 16


@dataclass
class RouteTarget:
    """Concrete upstream target resolved by :meth:`ModelRouter.plan_route`."""

    candidate_id: str
    provider_id: str
    raw_model: str
    protocol: str
    api_base: str
    api_key: str
    key_id: str
    masked_key: str
    headers: dict[str, str] = field(default_factory=dict)
    pricing: dict[str, Any] | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    local: bool = False
    free: bool = False
    unmasked: bool = False
    reasoning_effort: str | None = None
    reason: str = ""

    def to_public_dict(self, *, reveal_keys: bool = True) -> dict[str, Any]:
        """Serialize without ``api_key`` or sensitive plaintext header values."""
        return {
            "candidate_id": self.candidate_id,
            "provider_id": self.provider_id,
            "raw_model": self.raw_model,
            "protocol": self.protocol,
            "api_base": self.api_base,
            "key_id": self.key_id if reveal_keys else ("[masked]" if self.key_id else ""),
            "masked_key": self.masked_key if reveal_keys else ("••••" if self.masked_key else ""),
            "headers": mask_headers(self.headers),
            "pricing": copy.deepcopy(self.pricing),
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "local": self.local,
            "free": self.free,
            "unmasked": self.unmasked,
            "reasoning_effort": self.reasoning_effort,
            "reason": self.reason,
        }


@dataclass
class RoutePlan:
    """Ordered execution plan and explainability trace produced by :meth:`ModelRouter.plan_route`."""

    route_id: str
    requested_model: str
    resolved_group: str | None
    strategy: str
    candidates: list[RouteTarget]
    skipped: list[dict[str, Any]]
    sticky_hit: bool = False

    def to_public_dict(self, *, reveal_keys: bool = True) -> dict[str, Any]:
        return {
            "route_id": self.route_id,
            "requested_model": self.requested_model,
            "resolved_group": self.resolved_group,
            "strategy": self.strategy,
            "sticky_hit": self.sticky_hit,
            "candidates": [c.to_public_dict(reveal_keys=reveal_keys) for c in self.candidates],
            "skipped": copy.deepcopy(self.skipped),
        }


def _normalize_group_id(name_or_id: str) -> str:
    gid = str(name_or_id or "").strip()
    if gid.startswith("group/"):
        gid = gid[len("group/") :].strip()
    if not PROVIDER_ID_RE.fullmatch(gid):
        raise ValueError(f"Invalid group_id: {name_or_id!r}")
    return gid


def _split_model_and_weight(spec: str) -> tuple[str, int | None]:
    s = str(spec or "").strip()
    if "=" in s:
        left, right = s.rsplit("=", 1)
        if left.strip() and right.strip().isdigit():
            w = int(right.strip())
            if w > 0:
                return left.strip(), w
    return s, None


def _split_effort_suffix(spec: str) -> tuple[str, str | None]:
    """Split trailing ``:<effort>`` only when ``<effort>`` is a known reasoning level.

    Leaves Ollama tags such as ``ollama/qwen2.5-coder:7b`` or ``:latest`` intact.
    """
    s = str(spec or "").strip()
    if ":" not in s:
        return s, None
    base, tail = s.rsplit(":", 1)
    if base and tail.lower() in KNOWN_REASONING_EFFORTS and not base.endswith(("native", "magpie")):
        return base, tail.lower()
    return s, None


def _is_loopback_or_lan_url(api_base: str) -> bool:
    parsed = urlparse(str(api_base or "").strip())
    host = (parsed.hostname or "").strip("[]").lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    return is_local_model("local/probe", api_base)


def _is_candidate_local(
    provider_rec: dict[str, Any],
    candidate_id: str,
    api_base: str,
    local_prefixes: list[str] | None,
) -> bool:
    """Enforce ``remote_data=False`` boundary accurately across custom local and remote hosts."""
    if not _is_loopback_or_lan_url(api_base):
        return False
    if is_local_model(candidate_id, api_base, local_prefixes):
        return True
    if bool(provider_rec.get("local")) and not _matches_known_remote(candidate_id.lower()):
        return True
    return False


def _matches_allowed_model_patterns(
    candidate_id: str,
    raw_model: str,
    allowed_model_patterns: list[str] | None,
    *,
    resolved_group: str | None = None,
) -> bool:
    """Match *candidate_id* against scoped key patterns without provider-prefix confusion.

    Patterns containing ``'/'`` (e.g. ``'deepseek/*'``) are strictly anchored to
    ``candidate_id`` (``<provider_id>/<raw_model>``) or ``group/<resolved_group>``
    and NEVER matched against ``raw_model`` alone, preventing ``deepseek/*`` from
    inadvertently matching aggregator models like ``openrouter/deepseek/deepseek-chat``.
    """
    if allowed_model_patterns is None:
        return True
    pats = [str(p).strip() for p in allowed_model_patterns if str(p).strip()]
    if "all" in pats or "*" in pats:
        return True
    group_ref = f"group/{resolved_group}" if resolved_group is not None else None
    for raw_pat in pats:
        pat = raw_pat[len("native:") :].strip() if raw_pat.startswith("native:") else raw_pat
        if not pat:
            continue
        if pat in ("all", "*"):
            return True
        if "/" in pat:
            if fnmatch.fnmatch(candidate_id, pat):
                return True
            if group_ref is not None and fnmatch.fnmatch(group_ref, pat):
                return True
        else:
            if fnmatch.fnmatch(candidate_id, pat) or fnmatch.fnmatch(raw_model, pat):
                return True
    return False


def _unit_price(pricing: dict[str, Any] | None, is_free: bool) -> float:
    if is_free:
        return 0.0
    if not isinstance(pricing, dict):
        return float("inf")
    p = pricing.get("prompt")
    c = pricing.get("completion")
    if isinstance(p, (int, float)) and isinstance(c, (int, float)) and not isinstance(p, bool) and not isinstance(c, bool):
        val = float(p) + float(c)
        if math.isfinite(val) and val >= 0.0:
            return val
    return float("inf")


def _extract_http_status(exc: BaseException) -> int | None:
    for attr in ("status_code", "code", "status"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    m = _HTTP_STATUS_RE.search(str(exc))
    if m:
        code_str = m.group(1) or m.group(2)
        if code_str and code_str.isdigit():
            return int(code_str)
    return None


def _extract_response_usage(resp: Any) -> dict[str, Any]:
    usage_obj: Any = None
    if hasattr(resp, "usage") and isinstance(getattr(resp, "usage"), dict):
        usage_obj = getattr(resp, "usage")
    elif isinstance(resp, dict):
        if isinstance(resp.get("usage"), dict):
            usage_obj = resp["usage"]
        elif any(k in resp for k in ("input_tokens", "output_tokens", "cost_usd")):
            usage_obj = resp
    if not isinstance(usage_obj, dict):
        return {}
    return dict(usage_obj)


@dataclass
class _PrimaryMember:
    """Intermediate healthy model member prior to strategy ordering and address/key expansion."""

    member_key: str
    candidate_id: str
    provider_id: str
    raw_model: str
    protocol: str
    addresses: list[str]
    slots: list[dict[str, Any]]
    headers: dict[str, str]
    pricing: dict[str, Any] | None
    context_window: int | None
    max_output_tokens: int | None
    local_flags: dict[str, bool]
    free: bool
    unmasked: bool
    reasoning_effort: str | None
    weight: int
    decl_index: int


class ModelRouter:
    """Smart model router with group strategies, sticky sessions, and automatic failover."""

    def __init__(
        self,
        registry: ProviderRegistry,
        ledger: UsageLedger | None = None,
    ) -> None:
        self.registry = registry
        self.ledger = ledger
        self._state_lock = threading.RLock()
        self._rr_counters: dict[str, int] = {}
        self._swrr_current: dict[str, dict[str, int]] = {}
        self._key_rr_counters: dict[str, int] = {}
        self._session_pins: dict[tuple[str, str], tuple[str, str, str]] = {}

    # ------------------------------------------------------------------
    # Routing Group CRUD (stored in <global_home>/spine.json["groups"])
    # ------------------------------------------------------------------

    def _format_group(self, gid: str, rec: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": gid,
            "ref": f"group/{gid}",
            "name": str(rec.get("name") or gid),
            "models": list(rec.get("models") or []),
            "routing": str(rec.get("routing") or "order"),
            "stays": str(rec.get("stays") or "session"),
            "weights": dict(rec.get("weights") or {}),
            "fallback": list(rec.get("fallback") or []),
            "note": str(rec.get("note") or ""),
        }

    def list_groups(self) -> list[dict[str, Any]]:
        cfg = read_spine_config(self.registry.global_dir)
        groups = cfg.get("groups")
        if not isinstance(groups, dict):
            return []
        return [
            self._format_group(gid, rec)
            for gid, rec in groups.items()
            if isinstance(rec, dict)
        ]

    def get_group(self, group_id: str) -> dict[str, Any] | None:
        raw = str(group_id or "").strip()
        if raw.startswith("group/"):
            raw = raw[len("group/") :].strip()
        cfg = read_spine_config(self.registry.global_dir)
        groups = cfg.get("groups")
        if not isinstance(groups, dict):
            return None
        rec = groups.get(raw)
        return self._format_group(raw, rec) if isinstance(rec, dict) else None

    def add_group(
        self,
        name_or_id: str,
        *,
        group_id: str | None = None,
        models: list[str] | None = None,
        routing: str = "order",
        stays: str = "session",
        weights: dict[str, int] | None = None,
        fallback: list[str] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        gid = _normalize_group_id(group_id if group_id is not None else name_or_id)
        display_name = str(name_or_id or gid).strip()
        if display_name.startswith("group/"):
            display_name = display_name[len("group/") :].strip() or gid

        if routing not in ROUTING_STRATEGIES:
            raise ValueError(f"Unsupported routing strategy {routing!r}; expected one of {ROUTING_STRATEGIES}")
        if stays not in STAYS_MODES:
            raise ValueError(f"Unsupported stays mode {stays!r}; expected one of {STAYS_MODES}")
        if not isinstance(models, list) or not models:
            raise ValueError("models must be a non-empty list of model or group references")

        clean_models: list[str] = []
        clean_weights: dict[str, int] = {}
        for m in models:
            ms, inline_w = _split_model_and_weight(str(m))
            if not ms:
                continue
            clean_models.append(ms)
            if inline_w is not None:
                clean_weights[ms] = inline_w

        if not clean_models:
            raise ValueError("models must contain at least one non-empty model spec")

        for wk, wv in (weights or {}).items():
            ks = str(wk).strip()
            if not ks:
                continue
            if isinstance(wv, bool) or not isinstance(wv, int) or wv < 1:
                raise ValueError(f"Weight for {ks!r} must be a positive integer")
            clean_weights[ks] = int(wv)

        clean_fallback = [str(f).strip() for f in (fallback or []) if str(f).strip()]
        record = {
            "id": gid,
            "name": display_name,
            "models": clean_models,
            "routing": routing,
            "stays": stays,
            "weights": clean_weights,
            "fallback": clean_fallback,
            "note": str(note or ""),
        }

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            groups = cfg.setdefault("groups", {})
            if not isinstance(groups, dict):
                groups = {}
                cfg["groups"] = groups
            groups[gid] = record
            return self._format_group(gid, record)

        return update_spine_config(_mutate, self.registry.global_dir)

    def update_group(self, group_id: str, **patch: Any) -> dict[str, Any]:
        gid = _normalize_group_id(group_id)

        def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
            groups = cfg.get("groups")
            if not isinstance(groups, dict) or gid not in groups or not isinstance(groups[gid], dict):
                raise KeyError(f"Unknown group: {gid!r}")
            rec = groups[gid]
            if "routing" in patch and patch["routing"] is not None:
                if patch["routing"] not in ROUTING_STRATEGIES:
                    raise ValueError(f"Unsupported routing strategy: {patch['routing']!r}")
                rec["routing"] = str(patch["routing"])
            if "stays" in patch and patch["stays"] is not None:
                if patch["stays"] not in STAYS_MODES:
                    raise ValueError(f"Unsupported stays mode: {patch['stays']!r}")
                rec["stays"] = str(patch["stays"])
            if "models" in patch and patch["models"] is not None:
                if not isinstance(patch["models"], list) or not patch["models"]:
                    raise ValueError("models must be a non-empty list")
                cm: list[str] = []
                cw = dict(rec.get("weights") or {})
                for item in patch["models"]:
                    ms, iw = _split_model_and_weight(str(item))
                    if ms:
                        cm.append(ms)
                        if iw is not None:
                            cw[ms] = iw
                if not cm:
                    raise ValueError("models must contain at least one non-empty model spec")
                rec["models"] = cm
                rec["weights"] = cw
            if "weights" in patch and patch["weights"] is not None:
                if not isinstance(patch["weights"], dict):
                    raise ValueError("weights must be a dict")
                nw: dict[str, int] = {}
                for wk, wv in patch["weights"].items():
                    ks = str(wk).strip()
                    if ks:
                        if isinstance(wv, bool) or not isinstance(wv, int) or wv < 1:
                            raise ValueError(f"Weight for {ks!r} must be a positive integer")
                        nw[ks] = int(wv)
                rec["weights"] = nw
            if "fallback" in patch and patch["fallback"] is not None:
                rec["fallback"] = [str(f).strip() for f in patch["fallback"] if str(f).strip()]
            if "note" in patch and patch["note"] is not None:
                rec["note"] = str(patch["note"])
            if "name" in patch and patch["name"] is not None:
                rec["name"] = str(patch["name"]).strip() or gid
            return self._format_group(gid, rec)

        return update_spine_config(_mutate, self.registry.global_dir)

    def remove_group(self, group_id: str) -> bool:
        gid = str(group_id or "").strip()
        if gid.startswith("group/"):
            gid = gid[len("group/") :].strip()

        def _mutate(cfg: dict[str, Any]) -> bool:
            groups = cfg.get("groups")
            if not isinstance(groups, dict) or gid not in groups:
                return False
            groups.pop(gid, None)
            return True

        removed = bool(update_spine_config(_mutate, self.registry.global_dir))
        if removed:
            with self._state_lock:
                self._rr_counters.pop(gid, None)
                self._swrr_current.pop(gid, None)
                for key in [k for k in self._session_pins if k[0] == gid]:
                    self._session_pins.pop(key, None)
        return removed

    # ------------------------------------------------------------------
    # Route Resolution, Filtering & Ordering
    # ------------------------------------------------------------------

    def _expand_spec(
        self,
        spec: str,
        *,
        groups_map: dict[str, Any],
        providers_map: dict[str, dict[str, Any]],
        inherited_effort: str | None,
        inherited_weight: int,
        active_stack: set[str],
        depth: int,
        skipped: list[dict[str, Any]],
        fallback_acc: list[tuple[str, str | None]],
    ) -> list[tuple[str, str, str | None, int]]:
        """Expand a model or ``group/<id>`` spec into ``[(provider_id, raw_model, effort, weight), ...]``."""
        if depth > _MAX_GROUP_DEPTH:
            skipped.append({"candidate_id": spec, "reason": "group_max_depth"})
            return []

        raw = str(spec or "").strip()
        if not raw:
            return []
        if raw.startswith("native:"):
            raw = raw[len("native:") :].strip()

        base_spec, parsed_effort = _split_effort_suffix(raw)
        eff_effort = parsed_effort or inherited_effort

        if base_spec.startswith("group/"):
            gid = base_spec[len("group/") :].strip()
            if gid in active_stack:
                skipped.append({"candidate_id": f"group/{gid}", "reason": "group_cycle"})
                return []
            g_rec = groups_map.get(gid)
            if not isinstance(g_rec, dict):
                skipped.append({"candidate_id": f"group/{gid}", "reason": "unknown_group"})
                return []
            g_weights = g_rec.get("weights") if isinstance(g_rec.get("weights"), dict) else {}
            out: list[tuple[str, str, str | None, int]] = []
            next_stack = active_stack | {gid}
            for child in g_rec.get("models") or []:
                child_str, inline_w = _split_model_and_weight(str(child))
                w = int(g_weights.get(child_str) or g_weights.get(str(child)) or inline_w or inherited_weight or 1)
                out.extend(
                    self._expand_spec(
                        child_str,
                        groups_map=groups_map,
                        providers_map=providers_map,
                        inherited_effort=eff_effort,
                        inherited_weight=max(1, w),
                        active_stack=next_stack,
                        depth=depth + 1,
                        skipped=skipped,
                        fallback_acc=fallback_acc,
                    )
                )
            for fb in g_rec.get("fallback") or []:
                fb_s = str(fb).strip()
                if fb_s:
                    fallback_acc.append((fb_s, eff_effort))
            return out

        if base_spec.startswith("magpie:"):
            raw_mod = base_spec[len("magpie:") :].strip()
            if not raw_mod:
                return []
            if "magpie" in providers_map:
                return [("magpie", raw_mod, eff_effort, inherited_weight)]
            skipped.append({"candidate_id": f"magpie/{raw_mod}", "provider_id": "magpie", "reason": "unknown_provider"})
            return []

        if "/" in base_spec:
            prov_cand, mod_cand = base_spec.split("/", 1)
            if prov_cand in providers_map and mod_cand:
                p_rec = providers_map[prov_cand]
                for p_fb in p_rec.get("fallback") or []:
                    p_fb_s = str(p_fb).strip()
                    if p_fb_s:
                        fallback_acc.append((p_fb_s, eff_effort))
                return [(prov_cand, mod_cand, eff_effort, inherited_weight)]

            # Check if full slash-id (e.g. "openai/gpt-4.1-mini" on openrouter) exists as a raw model
            matched: list[tuple[str, str, str | None, int]] = []
            for pid, p_rec in providers_map.items():
                for m in p_rec.get("models") or []:
                    if isinstance(m, dict) and str(m.get("id") or "") == base_spec:
                        matched.append((pid, base_spec, eff_effort, inherited_weight))
                        for p_fb in p_rec.get("fallback") or []:
                            if str(p_fb).strip():
                                fallback_acc.append((str(p_fb).strip(), eff_effort))
            if matched:
                return matched

            skipped.append(
                {
                    "candidate_id": base_spec,
                    "provider_id": prov_cand,
                    "model": mod_cand,
                    "reason": "unknown_provider",
                }
            )
            return []

        # Bare token: could be a bare provider_id (used in fallback=["deepseek"]) or a bare model_id
        if base_spec in providers_map:
            p_rec = providers_map[base_spec]
            p_models = [m for m in (p_rec.get("models") or []) if isinstance(m, dict) and m.get("id")]
            if p_models:
                return [(base_spec, str(p_models[0]["id"]), eff_effort, inherited_weight)]

        matched_bare: list[tuple[str, str, str | None, int]] = []
        for pid, p_rec in providers_map.items():
            for m in p_rec.get("models") or []:
                if isinstance(m, dict) and str(m.get("id") or "") == base_spec:
                    matched_bare.append((pid, base_spec, eff_effort, inherited_weight))
                    for p_fb in p_rec.get("fallback") or []:
                        if str(p_fb).strip():
                            fallback_acc.append((str(p_fb).strip(), eff_effort))
        if not matched_bare:
            skipped.append({"candidate_id": base_spec, "reason": "unknown_model"})
        return matched_bare

    def _lookup_model_meta(
        self,
        provider_id: str,
        provider_rec: dict[str, Any],
        raw_model: str,
    ) -> dict[str, Any]:
        for m in provider_rec.get("models") or []:
            if isinstance(m, dict) and str(m.get("id") or "") == raw_model:
                return m
        preset_id = str(provider_rec.get("preset") or provider_id)
        preset = VENDOR_PRESETS.get(preset_id) or {}
        for m in preset.get("default_models") or []:
            if isinstance(m, dict) and str(m.get("id") or "") == raw_model:
                return m
        return {"id": raw_model}

    def _evaluate_member(
        self,
        *,
        provider_id: str,
        raw_model: str,
        effort: str | None,
        weight: int,
        decl_index: int,
        providers_map: dict[str, dict[str, Any]],
        resolved_group: str | None,
        estimated_tokens: int,
        require_vision: bool,
        remote_data: bool,
        local_prefixes: list[str] | None,
        allowed_model_patterns: list[str] | None,
        ts: float,
        skipped: list[dict[str, Any]],
    ) -> _PrimaryMember | None:
        candidate_id = f"{provider_id}/{raw_model}"
        p_rec = providers_map.get(provider_id)
        if p_rec is None:
            skipped.append(
                {"candidate_id": candidate_id, "provider_id": provider_id, "model": raw_model, "reason": "unknown_provider"}
            )
            return None

        # 1. allowed_model_patterns glob check
        if not _matches_allowed_model_patterns(
            candidate_id,
            raw_model,
            allowed_model_patterns,
            resolved_group=resolved_group,
        ):
            skipped.append(
                {
                    "candidate_id": candidate_id,
                    "provider_id": provider_id,
                    "model": raw_model,
                    "reason": "key_disallowed",
                }
            )
            return None

        # 2. Provider enabled / temporary pause expiry check
        if not self.registry.is_provider_enabled(provider_id, now=ts):
            skipped.append(
                {
                    "candidate_id": candidate_id,
                    "provider_id": provider_id,
                    "model": raw_model,
                    "reason": "provider_disabled",
                }
            )
            return None

        # 3. Build addresses list and enforce remote_data=False egress boundary per address!
        raw_addrs = [str(p_rec.get("api_base") or "").rstrip("/")]
        for extra in p_rec.get("addresses") or []:
            u = str(extra or "").rstrip("/")
            if u and u not in raw_addrs:
                raw_addrs.append(u)

        valid_addrs: list[str] = []
        local_flags: dict[str, bool] = {}
        for addr in raw_addrs:
            if not addr:
                continue
            is_loc = _is_candidate_local(p_rec, candidate_id, addr, local_prefixes)
            local_flags[addr] = is_loc
            if remote_data is False and not is_loc:
                continue
            valid_addrs.append(addr)

        if not valid_addrs:
            skipped.append(
                {
                    "candidate_id": candidate_id,
                    "provider_id": provider_id,
                    "model": raw_model,
                    "reason": "remote_data_blocked",
                }
            )
            return None

        # 4. Vision capability filter
        meta = self._lookup_model_meta(provider_id, p_rec, raw_model)
        if require_vision and meta.get("image") is False:
            skipped.append(
                {
                    "candidate_id": candidate_id,
                    "provider_id": provider_id,
                    "model": raw_model,
                    "reason": "vision_unsupported",
                }
            )
            return None

        # 5. Provider daily/monthly USD & daily token budget check
        if self.ledger is not None:
            b_daily_usd = p_rec.get("budget_daily_usd")
            b_monthly_usd = p_rec.get("budget_monthly_usd")
            b_daily_tok = p_rec.get("budget_daily_tokens")
            if b_daily_usd is not None or b_daily_tok is not None:
                d_spend = self.ledger.spend_in_window(provider_id=provider_id, window="today", now=ts)
                if b_daily_usd is not None and d_spend["cost_usd"] >= float(b_daily_usd):
                    skipped.append(
                        {
                            "candidate_id": candidate_id,
                            "provider_id": provider_id,
                            "model": raw_model,
                            "reason": "budget_exhausted",
                            "detail": "daily_usd",
                        }
                    )
                    return None
                if b_daily_tok is not None and (
                    d_spend["tokens"] >= int(b_daily_tok)
                    or (estimated_tokens > 0 and d_spend["tokens"] + int(estimated_tokens) > int(b_daily_tok))
                ):
                    skipped.append(
                        {
                            "candidate_id": candidate_id,
                            "provider_id": provider_id,
                            "model": raw_model,
                            "reason": "budget_exhausted",
                            "detail": "daily_tokens",
                        }
                    )
                    return None
            if b_monthly_usd is not None:
                m_spend = self.ledger.spend_in_window(provider_id=provider_id, window="30d", now=ts)
                if m_spend["cost_usd"] >= float(b_monthly_usd):
                    skipped.append(
                        {
                            "candidate_id": candidate_id,
                            "provider_id": provider_id,
                            "model": raw_model,
                            "reason": "budget_exhausted",
                            "detail": "monthly_usd",
                        }
                    )
                    return None

        # 6. Credential slots, cooldown, and per-key daily USD cap
        slots, empty_reason = self.registry.credential_state(provider_id, now=ts)
        if not slots:
            skipped.append(
                {
                    "candidate_id": candidate_id,
                    "provider_id": provider_id,
                    "model": raw_model,
                    "reason": empty_reason or "missing_credentials",
                }
            )
            return None

        healthy_slots: list[dict[str, Any]] = []
        for slot in slots:
            cap = slot.get("daily_usd_cap")
            if cap is not None and self.ledger is not None:
                k_spend = self.ledger.spend_in_window(
                    provider_id=provider_id,
                    key_id=slot["key_id"],
                    window="today",
                    now=ts,
                )
                if k_spend["cost_usd"] >= float(cap):
                    skipped.append(
                        {
                            "candidate_id": candidate_id,
                            "provider_id": provider_id,
                            "model": raw_model,
                            "key_id": slot["key_id"],
                            "reason": "key_budget_exhausted",
                        }
                    )
                    continue
            healthy_slots.append(slot)

        if not healthy_slots:
            return None

        # Rotate multi-key pools across requests while keeping failover across all healthy keys
        if len(healthy_slots) > 1:
            with self._state_lock:
                k_idx = self._key_rr_counters.get(provider_id, 0)
                self._key_rr_counters[provider_id] = k_idx + 1
            shift = k_idx % len(healthy_slots)
            healthy_slots = healthy_slots[shift:] + healthy_slots[:shift]

        proto = (
            str(meta["protocol"])
            if meta.get("protocol") in SUPPORTED_PROTOCOLS
            else str(p_rec.get("protocol") or "openai-chat")
        )
        is_free = bool(meta["free"]) if meta.get("free") is not None else bool(p_rec.get("free", False))
        headers = {str(k): str(v) for k, v in (p_rec.get("headers") or {}).items() if k and v is not None}

        return _PrimaryMember(
            member_key=f"{candidate_id}:{effort or ''}",
            candidate_id=candidate_id,
            provider_id=provider_id,
            raw_model=raw_model,
            protocol=proto,
            addresses=valid_addrs,
            slots=healthy_slots,
            headers=headers,
            pricing=copy.deepcopy(meta.get("pricing")),
            context_window=meta.get("context_window"),
            max_output_tokens=meta.get("max_output_tokens"),
            local_flags=local_flags,
            free=is_free,
            unmasked=bool(p_rec.get("unmasked", False)),
            reasoning_effort=effort,
            weight=max(1, int(weight)),
            decl_index=decl_index,
        )

    def _order_primary_members(
        self,
        members: list[_PrimaryMember],
        *,
        strategy: str,
        group_key: str,
        estimated_tokens: int,
        advance_state: bool = True,
    ) -> list[_PrimaryMember]:
        if len(members) <= 1:
            return list(members)

        if strategy == "order":
            return list(members)

        if strategy == "rotate":
            with self._state_lock:
                idx = self._rr_counters.get(group_key, 0)
                if advance_state:
                    self._rr_counters[group_key] = idx + 1
            offset = idx % len(members)
            return members[offset:] + members[:offset]

        if strategy == "weight":
            with self._state_lock:
                cur = self._swrr_current.setdefault(group_key, {})
                working = {m.member_key: int(cur.get(m.member_key, 0)) for m in members}
                total_w = sum(m.weight for m in members)
                for m in members:
                    working[m.member_key] += m.weight
                winner = max(members, key=lambda m: (working[m.member_key], -m.decl_index))
                if advance_state:
                    working[winner.member_key] -= total_w
                    self._swrr_current[group_key] = working
                rest = sorted(
                    [m for m in members if m.member_key != winner.member_key],
                    key=lambda m: (-working[m.member_key], m.decl_index),
                )
            return [winner, *rest]

        if strategy == "fast":
            lat_map = self.ledger.provider_latency_stats() if self.ledger is not None else {}

            def _lat_key(m: _PrimaryMember) -> tuple[float, int]:
                lat = lat_map.get(m.candidate_id)
                if lat is None:
                    lat = lat_map.get(m.provider_id)
                eff = _EXPLORE_LATENCY_MS if lat is None else float(lat)
                return (eff, m.decl_index)

            return sorted(members, key=_lat_key)

        if strategy == "cheap":
            return sorted(
                members,
                key=lambda m: (_unit_price(m.pricing, m.free), m.decl_index),
            )

        if strategy == "free-cheap":
            return sorted(
                members,
                key=lambda m: (
                    0 if (m.free or all(m.local_flags.values())) else 1,
                    _unit_price(m.pricing, m.free),
                    m.decl_index,
                ),
            )

        if strategy == "fit":
            needed = math.ceil(max(0, int(estimated_tokens)) * 1.25)

            def _fit_key(m: _PrimaryMember) -> tuple[int, float, float, int]:
                cw = m.context_window
                price = _unit_price(m.pricing, m.free)
                if cw is not None and cw >= needed:
                    return (0, float(cw), price, m.decl_index)
                if cw is None:
                    return (1, 0.0, price, m.decl_index)
                return (2, -float(cw), price, m.decl_index)

            return sorted(members, key=_fit_key)

        return list(members)

    def _expand_member_targets(self, member: _PrimaryMember, reason: str) -> list[RouteTarget]:
        targets: list[RouteTarget] = []
        # For each credential slot, try primary api_base followed immediately by backup addresses!
        for slot in member.slots:
            for idx, addr in enumerate(member.addresses):
                addr_reason = reason if idx == 0 else f"{reason}:backup_address"
                targets.append(
                    RouteTarget(
                        candidate_id=member.candidate_id,
                        provider_id=member.provider_id,
                        raw_model=member.raw_model,
                        protocol=member.protocol,
                        api_base=addr,
                        api_key=slot["api_key"],
                        key_id=slot["key_id"],
                        masked_key=slot["masked"],
                        headers=dict(member.headers),
                        pricing=copy.deepcopy(member.pricing),
                        context_window=member.context_window,
                        max_output_tokens=member.max_output_tokens,
                        local=bool(member.local_flags.get(addr, False)),
                        free=member.free,
                        unmasked=member.unmasked,
                        reasoning_effort=member.reasoning_effort,
                        reason=addr_reason,
                    )
                )
        return targets

    def plan_route(
        self,
        requested_model: str,
        *,
        session_id: str | None = None,
        estimated_tokens: int = 0,
        require_vision: bool = False,
        remote_data: bool = True,
        local_prefixes: list[str] | None = None,
        allowed_model_patterns: list[str] | None = None,
        reasoning_effort: str | None = None,
        now: float | None = None,
    ) -> RoutePlan:
        """Build an explainable ordered :class:`RoutePlan` for *requested_model*."""
        ts = time.time() if now is None else float(now)
        route_id = "rt-" + uuid.uuid4().hex[:12]
        req = str(requested_model or "").strip()

        cfg = read_spine_config(self.registry.global_dir)
        groups_map = cfg.get("groups") if isinstance(cfg.get("groups"), dict) else {}
        providers_map = self.registry._list_internal_providers(now=ts)

        skipped: list[dict[str, Any]] = []
        fallback_specs: list[tuple[str, str | None]] = []

        stripped_req = req[len("native:") :].strip() if req.startswith("native:") else req
        base_req, req_effort = _split_effort_suffix(stripped_req)
        top_effort = req_effort or reasoning_effort

        resolved_group: str | None = None
        strategy = "order"
        stays = "off"

        if base_req.startswith("group/"):
            gid = base_req[len("group/") :].strip()
            g_rec = groups_map.get(gid)
            if not isinstance(g_rec, dict):
                skipped.append({"candidate_id": base_req, "reason": "unknown_group"})
                return RoutePlan(
                    route_id=route_id,
                    requested_model=req,
                    resolved_group=gid or None,
                    strategy="order",
                    candidates=[],
                    skipped=skipped,
                    sticky_hit=False,
                )
            resolved_group = gid
            strategy = str(g_rec.get("routing") or "order")
            stays = str(g_rec.get("stays") or "session")
            expanded_primary = self._expand_spec(
                f"group/{gid}",
                groups_map=groups_map,
                providers_map=providers_map,
                inherited_effort=top_effort,
                inherited_weight=1,
                active_stack=set(),
                depth=0,
                skipped=skipped,
                fallback_acc=fallback_specs,
            )
        else:
            expanded_primary = self._expand_spec(
                stripped_req,
                groups_map=groups_map,
                providers_map=providers_map,
                inherited_effort=top_effort,
                inherited_weight=1,
                active_stack=set(),
                depth=0,
                skipped=skipped,
                fallback_acc=fallback_specs,
            )

        # Deduplicate primary specs while preserving first-seen declaration order
        primary_members: list[_PrimaryMember] = []
        seen_primary_specs: set[tuple[str, str, str | None]] = set()
        for decl_idx, (pid, raw_mod, eff, w) in enumerate(expanded_primary):
            spec_key = (pid, raw_mod, eff)
            if spec_key in seen_primary_specs:
                continue
            seen_primary_specs.add(spec_key)
            member = self._evaluate_member(
                provider_id=pid,
                raw_model=raw_mod,
                effort=eff,
                weight=w,
                decl_index=decl_idx,
                providers_map=providers_map,
                resolved_group=resolved_group,
                estimated_tokens=estimated_tokens,
                require_vision=require_vision,
                remote_data=remote_data,
                local_prefixes=local_prefixes,
                allowed_model_patterns=allowed_model_patterns,
                ts=ts,
                skipped=skipped,
            )
            if member is not None:
                primary_members.append(member)

        # Expand and evaluate fallback specs (appended strictly AFTER primary candidates)
        expanded_fallbacks: list[tuple[str, str, str | None, int]] = []
        nested_fb_acc: list[tuple[str, str | None]] = []
        for fb_spec, fb_eff in fallback_specs:
            expanded_fallbacks.extend(
                self._expand_spec(
                    fb_spec,
                    groups_map=groups_map,
                    providers_map=providers_map,
                    inherited_effort=fb_eff,
                    inherited_weight=1,
                    active_stack={resolved_group} if resolved_group else set(),
                    depth=1,
                    skipped=skipped,
                    fallback_acc=nested_fb_acc,
                )
            )
        for fb_spec, fb_eff in nested_fb_acc:
            expanded_fallbacks.extend(
                self._expand_spec(
                    fb_spec,
                    groups_map=groups_map,
                    providers_map=providers_map,
                    inherited_effort=fb_eff,
                    inherited_weight=1,
                    active_stack={resolved_group} if resolved_group else set(),
                    depth=2,
                    skipped=skipped,
                    fallback_acc=[],
                )
            )

        fallback_members: list[_PrimaryMember] = []
        seen_fb_specs: set[tuple[str, str, str | None]] = set(seen_primary_specs)
        for fb_idx, (pid, raw_mod, eff, w) in enumerate(expanded_fallbacks):
            spec_key = (pid, raw_mod, eff)
            if spec_key in seen_fb_specs:
                continue
            seen_fb_specs.add(spec_key)
            member = self._evaluate_member(
                provider_id=pid,
                raw_model=raw_mod,
                effort=eff,
                weight=w,
                decl_index=fb_idx,
                providers_map=providers_map,
                resolved_group=resolved_group,
                estimated_tokens=estimated_tokens,
                require_vision=require_vision,
                remote_data=remote_data,
                local_prefixes=local_prefixes,
                allowed_model_patterns=allowed_model_patterns,
                ts=ts,
                skipped=skipped,
            )
            if member is not None:
                fallback_members.append(member)

        # Check session stickiness BEFORE advancing rotate/weight counters
        sticky_hit = False
        pinned_tuple: tuple[str, str, str] | None = None
        if resolved_group and stays == "session" and session_id:
            with self._state_lock:
                cand_pin = self._session_pins.get((resolved_group, str(session_id)))
            if cand_pin is not None:
                pin_pid, pin_mod, _ = cand_pin
                if any(m.provider_id == pin_pid and m.raw_model == pin_mod for m in primary_members):
                    sticky_hit = True
                    pinned_tuple = cand_pin

        ordered_primary = self._order_primary_members(
            primary_members,
            strategy=strategy,
            group_key=resolved_group or req,
            estimated_tokens=estimated_tokens,
            advance_state=not sticky_hit,
        )

        if sticky_hit and pinned_tuple is not None:
            pin_pid, pin_mod, _ = pinned_tuple
            pinned_members = [m for m in ordered_primary if m.provider_id == pin_pid and m.raw_model == pin_mod]
            other_members = [m for m in ordered_primary if not (m.provider_id == pin_pid and m.raw_model == pin_mod)]
            ordered_primary = [*pinned_members, *other_members]

        candidates: list[RouteTarget] = []
        seen_targets: set[tuple[str, str, str, str]] = set()

        for idx, member in enumerate(ordered_primary):
            reason = "sticky_session" if (sticky_hit and idx == 0) else f"primary:{strategy}"
            for target in self._expand_member_targets(member, reason=reason):
                tkey = (target.provider_id, target.raw_model, target.key_id, target.api_base)
                if tkey not in seen_targets:
                    seen_targets.add(tkey)
                    candidates.append(target)

        # If pinned specific key_id is present on the pinned primary provider, place it at index 0
        if sticky_hit and pinned_tuple is not None and candidates:
            pin_pid, pin_mod, pin_kid = pinned_tuple
            for i, t in enumerate(candidates):
                if t.provider_id == pin_pid and t.raw_model == pin_mod and t.key_id == pin_kid:
                    if i > 0:
                        picked = candidates.pop(i)
                        picked.reason = "sticky_session"
                        candidates.insert(0, picked)
                    break

        for member in fallback_members:
            for target in self._expand_member_targets(member, reason="fallback"):
                tkey = (target.provider_id, target.raw_model, target.key_id, target.api_base)
                if tkey not in seen_targets:
                    seen_targets.add(tkey)
                    candidates.append(target)

        # Establish session pin when healthy primary candidate is chosen
        if resolved_group and stays == "session" and session_id and candidates and ordered_primary:
            top = candidates[0]
            with self._state_lock:
                self._session_pins[(resolved_group, str(session_id))] = (
                    top.provider_id,
                    top.raw_model,
                    top.key_id,
                )

        return RoutePlan(
            route_id=route_id,
            requested_model=req,
            resolved_group=resolved_group,
            strategy=strategy,
            candidates=candidates,
            skipped=skipped,
            sticky_hit=sticky_hit,
        )

    # ------------------------------------------------------------------
    # Execution with Automatic Failover & Ledger Recording
    # ------------------------------------------------------------------

    def execute_with_failover(
        self,
        plan: RoutePlan,
        call_fn: Callable[[RouteTarget], Any],
        *,
        session_id: str | None = None,
        source: str = "native",
        workspace: str = "",
        gateway_key_id: str = "",
        redactions_count: int = 0,
        is_retryable_fn: Callable[[Exception], bool] | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        """Execute *call_fn* across *plan.candidates* with cooldown, failover, and ledger recording."""
        t_start = time.perf_counter()
        epoch_now = time.time()
        attempts: list[dict[str, Any]] = []

        if not plan.candidates:
            total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
            reasons = [str(s.get("reason") or "") for s in plan.skipped]
            err_msg = (
                f"No eligible route candidates for {plan.requested_model!r} "
                f"(skipped: {', '.join(reasons) or 'none'})"
            )
            trace_dict = {
                "route_id": plan.route_id,
                "epoch_s": epoch_now,
                "requested_model": plan.requested_model,
                "resolved_group": plan.resolved_group,
                "strategy": plan.strategy,
                "sticky_hit": plan.sticky_hit,
                "candidates": [],
                "skipped": copy.deepcopy(plan.skipped),
                "attempts": [],
                "winner": None,
                "total_ms": total_ms,
            }
            if self.ledger is not None:
                self.ledger.record_route(trace_dict)
                self.ledger.record_request(
                    {
                        "route_id": plan.route_id,
                        "epoch_s": epoch_now,
                        "source": source,
                        "workspace": workspace,
                        "session_id": session_id or "",
                        "gateway_key_id": gateway_key_id,
                        "requested_model": plan.requested_model,
                        "group_id": plan.resolved_group or "",
                        "status": "blocked" if "remote_data_blocked" in reasons else "error",
                        "latency_ms": total_ms,
                        "redactions_count": redactions_count,
                        "error_text": err_msg,
                    }
                )
            if reasons and all(r == "remote_data_blocked" for r in reasons):
                raise PermissionError(err_msg)
            raise RuntimeError(err_msg)

        last_exc: Exception | None = None
        last_status_code: int | None = None
        last_target: RouteTarget = plan.candidates[0]
        total_candidates = len(plan.candidates)

        for idx, target in enumerate(plan.candidates):
            last_target = target
            has_more = idx < (total_candidates - 1)
            a_t0 = time.perf_counter()
            try:
                response = call_fn(target)
                attempt_ms = round((time.perf_counter() - a_t0) * 1000.0, 2)
                total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

                # If a prior backup address on the same provider/key triggered transient cooldown, clear it.
                if idx > 0 and any(
                    a.get("provider_id") == target.provider_id and a.get("key_id") == target.key_id
                    for a in attempts
                ):
                    self.registry.clear_cooldown(target.provider_id, target.key_id)

                attempts.append(
                    {
                        "attempt": idx + 1,
                        "candidate_id": target.candidate_id,
                        "provider_id": target.provider_id,
                        "raw_model": target.raw_model,
                        "api_base": target.api_base,
                        "key_id": target.key_id,
                        "masked_key": target.masked_key,
                        "status": "ok",
                        "status_code": 200,
                        "latency_ms": attempt_ms,
                    }
                )
                winner_public = target.to_public_dict(reveal_keys=True)

                if plan.resolved_group and session_id:
                    grp = self.get_group(plan.resolved_group)
                    if grp is not None and grp.get("stays") == "session":
                        with self._state_lock:
                            self._session_pins[(plan.resolved_group, str(session_id))] = (
                                target.provider_id,
                                target.raw_model,
                                target.key_id,
                            )

                usage = _extract_response_usage(response)
                inp = usage.get("input_tokens")
                cached = usage.get("cached_tokens")
                cwrite = usage.get("cache_write_tokens")
                out = usage.get("output_tokens")
                cost = usage.get("cost_usd")
                if cost is None and target.pricing and inp is not None and out is not None:
                    cost = compute_cost_usd(usage, target.pricing)
                ttft_ms = usage.get("ttft_ms")

                trace_dict = {
                    "route_id": plan.route_id,
                    "epoch_s": epoch_now,
                    "requested_model": plan.requested_model,
                    "resolved_group": plan.resolved_group,
                    "strategy": plan.strategy,
                    "sticky_hit": plan.sticky_hit,
                    "candidates": [c.to_public_dict(reveal_keys=True) for c in plan.candidates],
                    "skipped": copy.deepcopy(plan.skipped),
                    "attempts": attempts,
                    "winner": winner_public,
                    "total_ms": total_ms,
                }
                if self.ledger is not None:
                    self.ledger.record_route(trace_dict)
                    self.ledger.record_request(
                        {
                            "route_id": plan.route_id,
                            "epoch_s": epoch_now,
                            "source": source,
                            "workspace": workspace,
                            "session_id": session_id or "",
                            "gateway_key_id": gateway_key_id,
                            "requested_model": plan.requested_model,
                            "group_id": plan.resolved_group or "",
                            "served_provider": target.provider_id,
                            "served_model": target.raw_model,
                            "key_id": target.key_id,
                            "protocol": target.protocol,
                            "status_code": 200,
                            "status": "ok",
                            "latency_ms": attempt_ms,
                            "ttft_ms": ttft_ms,
                            "input_tokens": inp,
                            "cached_tokens": cached,
                            "cache_write_tokens": cwrite,
                            "output_tokens": out,
                            "cost_usd": cost,
                            "redactions_count": redactions_count,
                            "error_text": None,
                        }
                    )
                return response, trace_dict

            except Exception as exc:
                attempt_ms = round((time.perf_counter() - a_t0) * 1000.0, 2)
                last_exc = exc
                status_code = _extract_http_status(exc)
                last_status_code = status_code
                safe_err = redact_text(str(exc), limit=500)

                attempts.append(
                    {
                        "attempt": idx + 1,
                        "candidate_id": target.candidate_id,
                        "provider_id": target.provider_id,
                        "raw_model": target.raw_model,
                        "api_base": target.api_base,
                        "key_id": target.key_id,
                        "masked_key": target.masked_key,
                        "status": "error",
                        "status_code": status_code,
                        "latency_ms": attempt_ms,
                        "error": safe_err,
                    }
                )

                if isinstance(exc, PermissionError):
                    break

                if is_retryable_fn is not None:
                    retryable = bool(is_retryable_fn(exc))
                    mark_cd = retryable or (status_code in _AUTH_KEY_HTTP_CODES)
                elif status_code in _NON_RETRYABLE_PAYLOAD_CODES:
                    # HTTP 400/422 invalid request payload: fail fast, do NOT poison provider cooldown!
                    retryable = False
                    mark_cd = False
                elif status_code in _AUTH_KEY_HTTP_CODES:
                    # HTTP 401/403 key error: mark key cooldown and try next key/fallback if available!
                    retryable = True
                    mark_cd = True
                elif status_code in _RETRYABLE_HTTP_CODES or isinstance(
                    exc, (TimeoutError, ConnectionError, OSError)
                ):
                    retryable = True
                    mark_cd = True
                else:
                    retryable = False
                    mark_cd = False

                if mark_cd:
                    self.registry.mark_cooldown(
                        target.provider_id,
                        target.key_id,
                        reason=safe_err,
                        status_code=status_code,
                    )

                if retryable and has_more:
                    continue
                break

        total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        trace_dict = {
            "route_id": plan.route_id,
            "epoch_s": epoch_now,
            "requested_model": plan.requested_model,
            "resolved_group": plan.resolved_group,
            "strategy": plan.strategy,
            "sticky_hit": plan.sticky_hit,
            "candidates": [c.to_public_dict(reveal_keys=True) for c in plan.candidates],
            "skipped": copy.deepcopy(plan.skipped),
            "attempts": attempts,
            "winner": None,
            "total_ms": total_ms,
        }
        if self.ledger is not None:
            self.ledger.record_route(trace_dict)
            self.ledger.record_request(
                {
                    "route_id": plan.route_id,
                    "epoch_s": epoch_now,
                    "source": source,
                    "workspace": workspace,
                    "session_id": session_id or "",
                    "gateway_key_id": gateway_key_id,
                    "requested_model": plan.requested_model,
                    "group_id": plan.resolved_group or "",
                    "served_provider": last_target.provider_id,
                    "served_model": last_target.raw_model,
                    "key_id": last_target.key_id,
                    "protocol": last_target.protocol,
                    "status_code": last_status_code,
                    "status": "error",
                    "latency_ms": total_ms,
                    "redactions_count": redactions_count,
                    "error_text": redact_text(str(last_exc), limit=500) if last_exc else "route failed",
                }
            )
        assert last_exc is not None
        raise last_exc


__all__ = [
    "KNOWN_REASONING_EFFORTS",
    "ModelRouter",
    "ROUTING_STRATEGIES",
    "RoutePlan",
    "RouteTarget",
    "STAYS_MODES",
]
