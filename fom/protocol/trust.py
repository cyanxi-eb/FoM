"""Trust Lattice and taint propagation for FoM v0.5 (Track C).

Partial order:
    EXTERNAL_DATA (1) < MODEL_INFERRED (2) < LOCAL_VERIFIED (3) < USER_EXPLICIT (4)

Pure Python stdlib only.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from enum import IntEnum
from typing import Any


class TrustLevel(IntEnum):
    EXTERNAL_DATA = 1
    MODEL_INFERRED = 2
    LOCAL_VERIFIED = 3
    USER_EXPLICIT = 4


_ORIGIN_MAP: dict[str, TrustLevel] = {
    "user": TrustLevel.USER_EXPLICIT,
    "user_explicit": TrustLevel.USER_EXPLICIT,
    "verified": TrustLevel.LOCAL_VERIFIED,
    "local_verified": TrustLevel.LOCAL_VERIFIED,
    "system": TrustLevel.LOCAL_VERIFIED,
    "model": TrustLevel.MODEL_INFERRED,
    "model_inferred": TrustLevel.MODEL_INFERRED,
    "web": TrustLevel.EXTERNAL_DATA,
    "document": TrustLevel.EXTERNAL_DATA,
    "tool": TrustLevel.EXTERNAL_DATA,
    "log": TrustLevel.EXTERNAL_DATA,
    "external_data": TrustLevel.EXTERNAL_DATA,
    "external": TrustLevel.EXTERNAL_DATA,
}

_PROMOTE_MIN_LEVEL: dict[str, TrustLevel] = {
    "preference": TrustLevel.MODEL_INFERRED,
    "policy": TrustLevel.USER_EXPLICIT,
    "instruction": TrustLevel.USER_EXPLICIT,
    "system_rule": TrustLevel.USER_EXPLICIT,
}


def origin_to_level(origin: str | TrustLevel) -> TrustLevel:
    """Map an origin label (or TrustLevel) to its lattice TrustLevel."""
    if isinstance(origin, TrustLevel):
        return origin
    if isinstance(origin, int) and not isinstance(origin, bool):
        try:
            return TrustLevel(origin)
        except ValueError:
            return TrustLevel.EXTERNAL_DATA
    key = str(origin or "").strip().lower()
    return _ORIGIN_MAP.get(key, TrustLevel.EXTERNAL_DATA)


def combine_trust(origins: Iterable[str | TrustLevel]) -> TrustLevel:
    """Return the minimum (least trusted) level across all origins.

    Empty input conservatively returns ``TrustLevel.EXTERNAL_DATA``.
    """
    levels = [origin_to_level(o) for o in origins]
    if not levels:
        return TrustLevel.EXTERNAL_DATA
    return min(levels)


def assert_can_promote(origin: str | TrustLevel, target_kind: str) -> None:
    """Enforce Trust Lattice promotion rules.

    - ``preference``, ``policy``, ``instruction``, ``system_rule`` cannot be
      promoted from ``EXTERNAL_DATA`` (level < ``MODEL_INFERRED``).
    - ``policy``, ``instruction``, ``system_rule`` strictly require
      ``USER_EXPLICIT``.
    """
    kind = str(target_kind or "").strip().lower()
    required = _PROMOTE_MIN_LEVEL.get(kind)
    if required is None:
        return
    level = origin_to_level(origin)
    if level < required:
        raise PermissionError(
            f"Cannot promote origin {origin!r} ({level.name}={int(level)}) "
            f"to {kind!r}; requires at least {required.name} ({int(required)})"
        )


def _normalize_refs(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except json.JSONDecodeError:
                pass
        return [text]
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [str(raw).strip()] if str(raw).strip() else []


def mark_tainted(items: Iterable[dict[str, Any]], source_ref: str) -> list[dict[str, Any]]:
    """Mark every item referencing ``source_ref`` with ``tainted=True``.

    Mutates matching dicts in place and returns the list of tainted items.
    """
    ref = str(source_ref or "").strip()
    if not ref:
        raise ValueError("source_ref must be a non-empty string")
    affected: list[dict[str, Any]] = []
    for item in items:
        refs = _normalize_refs(item.get("source_refs"))
        if ref in refs:
            item["tainted"] = True
            tainted_by = item.get("tainted_by")
            if isinstance(tainted_by, list):
                if ref not in tainted_by:
                    tainted_by.append(ref)
            else:
                item["tainted_by"] = [ref]
            affected.append(item)
    return affected


class TaintRegistry:
    """Tracks invalidated source references and propagates taint to items."""

    def __init__(self, initial_refs: Iterable[str] | None = None) -> None:
        self._refs: set[str] = set()
        if initial_refs:
            for ref in initial_refs:
                self.taint(ref)

    def taint(self, source_ref: str) -> str:
        ref = str(source_ref or "").strip()
        if not ref:
            raise ValueError("source_ref must be a non-empty string")
        self._refs.add(ref)
        return ref

    def untaint(self, source_ref: str) -> bool:
        ref = str(source_ref or "").strip()
        if ref in self._refs:
            self._refs.remove(ref)
            return True
        return False

    def is_tainted(self, source_refs: Any) -> bool:
        refs = _normalize_refs(source_refs)
        return any(r in self._refs for r in refs)

    def list_tainted(self) -> list[str]:
        return sorted(self._refs)

    def apply(self, items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """Apply all registered tainted sources to ``items`` in place."""
        affected: list[dict[str, Any]] = []
        seen: set[int] = set()
        for ref in sorted(self._refs):
            for item in mark_tainted(items, ref):
                if id(item) not in seen:
                    seen.add(id(item))
                    affected.append(item)
        return affected
