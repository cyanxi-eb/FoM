"""Declarative Trust-Lattice-guarded hook reflexes for FoM v0.8.

Persists declarative matching rules (zero ``eval``/``exec``) under
``<root>/.fom/adaptation/reflexes.json`` and attaches them to ``HookManager``.

Pure Python 3.11+ standard library. Explicit UTF-8 I/O for Windows.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from fom.protocol.plugins import PluginManager
from fom.protocol.trust import TrustLevel, origin_to_level
from fom.runtime import db

REFLEX_EVENTS: tuple[str, ...] = ("PreToolUse", "PostToolUse", "Stop")
REFLEX_EFFECTS: tuple[str, ...] = ("advisory_note", "block_with_hint")
REFLEX_CATEGORIES: tuple[str, ...] = ("model_workaround", "env_fact", "rare_high_stakes")

_ALLOWED_MATCH_KEYS = frozenset(
    {
        "tool",
        "arg_field",
        "regex",
        "contains",
        "ok",
        "output_contains",
        "text_not_contains",
        "text_regex",
    }
)

_MAX_REGEX_LEN = 200


def _read_braced_quantifier(pattern: str, start: int) -> int | None:
    """If ``pattern[start:]`` begins with ``{m}``, ``{m,}``, or ``{m,n}``, return end index."""
    n = len(pattern)
    if start >= n or pattern[start] != "{":
        return None
    j = start + 1
    if j >= n or not pattern[j].isdigit():
        return None
    while j < n and pattern[j].isdigit():
        j += 1
    if j < n and pattern[j] == ",":
        j += 1
        while j < n and pattern[j].isdigit():
            j += 1
    if j < n and pattern[j] == "}":
        return j + 1
    return None


def _has_unsafe_quantifiers(pattern: str) -> bool:
    """Detect nested/stacked quantifiers and quantified alternations prone to ReDoS."""
    n = len(pattern)
    i = 0
    in_char_class = False
    # Stack of [has_inner_quantifier, has_alternation] for active groups.
    group_stack: list[list[bool]] = []
    last_was_quantifier = False
    last_was_lazy_candidate = False

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            last_was_quantifier = False
            last_was_lazy_candidate = False
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            # Handle literal ']' immediately after '[' or '[^'.
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            last_was_quantifier = False
            last_was_lazy_candidate = False
            continue
        if ch == "(":
            group_stack.append([False, False])
            i += 1
            last_was_quantifier = False
            last_was_lazy_candidate = False
            continue
        if ch == "|":
            if group_stack:
                group_stack[-1][1] = True
            last_was_quantifier = False
            last_was_lazy_candidate = False
            i += 1
            continue
        if ch == ")":
            has_inner_q, has_alt = group_stack.pop() if group_stack else [False, False]
            i += 1
            # Check if a quantifier immediately follows the closing parenthesis.
            q_end = _read_braced_quantifier(pattern, i)
            if q_end is not None:
                if has_inner_q or has_alt:
                    return True
                i = q_end
                last_was_quantifier = True
                last_was_lazy_candidate = True
            elif i < n and pattern[i] in "+*?":
                if has_inner_q or has_alt:
                    return True
                last_was_quantifier = True
                last_was_lazy_candidate = pattern[i] in "+*"
                i += 1
            else:
                last_was_quantifier = False
                last_was_lazy_candidate = False
            if last_was_quantifier and group_stack:
                group_stack[-1][0] = True
            continue

        q_end = _read_braced_quantifier(pattern, i)
        if q_end is not None:
            if last_was_quantifier:
                return True
            if group_stack:
                group_stack[-1][0] = True
            last_was_quantifier = True
            last_was_lazy_candidate = True
            i = q_end
            continue

        if ch in "+*":
            if last_was_quantifier:
                return True
            if group_stack:
                group_stack[-1][0] = True
            last_was_quantifier = True
            last_was_lazy_candidate = True
            i += 1
            continue

        if ch == "?":
            if last_was_quantifier:
                # Permit a single non-greedy '?' modifier immediately after +, *, or {m,n}.
                if last_was_lazy_candidate:
                    last_was_lazy_candidate = False
                    i += 1
                    continue
                return True
            if group_stack:
                group_stack[-1][0] = True
            last_was_quantifier = True
            last_was_lazy_candidate = False
            i += 1
            continue

        last_was_quantifier = False
        last_was_lazy_candidate = False
        i += 1

    return False


def _validate_safe_regex(pattern: str) -> re.Pattern[str]:
    """Validate length, syntax, and absence of ReDoS-prone nested quantifiers."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("Regex pattern must be a non-empty string")
    if len(pattern) > _MAX_REGEX_LEN:
        raise ValueError(f"Regex pattern exceeds maximum length ({_MAX_REGEX_LEN})")
    if _has_unsafe_quantifiers(pattern):
        raise ValueError(f"Regex pattern rejected due to unsafe nested/stacked quantifiers: {pattern!r}")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern {pattern!r}: {exc}") from exc


def _clone_reflex(rec: dict[str, Any]) -> dict[str, Any]:
    out = dict(rec)
    if isinstance(rec.get("match"), dict):
        out["match"] = dict(rec["match"])
    if isinstance(rec.get("source_refs"), list):
        out["source_refs"] = list(rec["source_refs"])
    return out


def _matches_reflex(
    match_spec: dict[str, Any],
    payload: dict[str, Any],
    compiled_arg_re: re.Pattern[str] | None,
    compiled_text_re: re.Pattern[str] | None,
) -> bool:
    if not match_spec:
        return True

    if "tool" in match_spec:
        if str(payload.get("name") or "") != str(match_spec["tool"]):
            return False

    args = payload.get("arguments")
    if not isinstance(args, dict):
        args = {}
    if "arg_field" in match_spec and match_spec["arg_field"] is not None:
        field_name = str(match_spec["arg_field"])
        target_arg_str = str(args.get(field_name, ""))
    else:
        target_arg_str = json.dumps(args, ensure_ascii=False)

    if "contains" in match_spec and match_spec["contains"] is not None:
        if str(match_spec["contains"]).lower() not in target_arg_str.lower():
            return False

    if compiled_arg_re is not None:
        if compiled_arg_re.search(target_arg_str) is None:
            return False

    if "ok" in match_spec and match_spec["ok"] is not None:
        if bool(payload.get("ok")) is not bool(match_spec["ok"]):
            return False

    if "output_contains" in match_spec and match_spec["output_contains"] is not None:
        out_str = str(payload.get("output") or "")
        if str(match_spec["output_contains"]).lower() not in out_str.lower():
            return False

    if "text_not_contains" in match_spec and match_spec["text_not_contains"] is not None:
        text_str = str(payload.get("text") or "")
        if str(match_spec["text_not_contains"]) in text_str:
            return False

    if compiled_text_re is not None:
        text_str = str(payload.get("text") or "")
        if compiled_text_re.search(text_str) is None:
            return False

    return True


class ReflexRegistry:
    """Persistent registry of declarative execution reflexes guarded by Trust Lattice."""

    def __init__(self, root: str | Path, global_home: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.global_home = global_home
        self.path = self.root / ".fom" / "adaptation" / "reflexes.json"
        self._lock = threading.RLock()

    def _load_unlocked(self) -> list[dict[str, Any]]:
        raw = db.read_json(self.path, default=None)
        if isinstance(raw, dict) and isinstance(raw.get("reflexes"), list):
            return [r for r in raw["reflexes"] if isinstance(r, dict)]
        if isinstance(raw, list):
            return [r for r in raw if isinstance(r, dict)]
        return []

    def _load_plugin_reflexes(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        plugin_files = PluginManager(self.root, global_home=self.global_home).collect_reflex_files()
        for label, rpath in plugin_files:
            raw = db.read_json(rpath, default=None)
            if isinstance(raw, dict) and isinstance(raw.get("reflexes"), list):
                records = [r for r in raw["reflexes"] if isinstance(r, dict)]
            elif isinstance(raw, list):
                records = [r for r in raw if isinstance(r, dict)]
            else:
                records = []
            for idx, rec in enumerate(records):
                cloned = _clone_reflex(rec)
                orig = str(cloned.get("origin") or "external").strip() or "external"
                if "trust_level" not in cloned:
                    cloned["trust_level"] = int(origin_to_level(orig))
                if not str(cloned.get("id") or "").strip():
                    cloned["id"] = f"{label}:rfx-{idx}"
                cloned.setdefault("enabled", True)
                cloned.setdefault("tainted", False)
                cloned.setdefault("fires", 0)
                cloned["plugin"] = label
                out.append(cloned)
        return out

    def _save_unlocked(self, reflexes: list[dict[str, Any]]) -> None:
        db.atomic_write_json(self.path, {"schema": 1, "reflexes": reflexes})

    def _increment_fire(self, reflex_id: str) -> None:
        try:
            with self._lock:
                reflexes = self._load_unlocked()
                changed = False
                for rec in reflexes:
                    if str(rec.get("id") or "") == reflex_id:
                        rec["fires"] = int(rec.get("fires", 0)) + 1
                        rec["updated_at"] = db.now_iso()
                        changed = True
                        break
                if changed:
                    self._save_unlocked(reflexes)
        except OSError:
            pass

    def add_reflex(
        self,
        *,
        reflex_id: str | None = None,
        title: str,
        event: str,
        match: dict[str, Any],
        effect: str,
        message: str,
        category: str = "env_fact",
        origin: str = "user",
        source_refs: list[str] | None = None,
        tainted: bool = False,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Validate and persist a declarative reflex after Trust Lattice checks."""
        t_str = str(title or "").strip()
        m_str = str(message or "").strip()
        ev = str(event or "").strip()
        eff = str(effect or "").strip()
        cat = str(category or "").strip()
        orig = str(origin or "").strip() or "external"

        if not t_str:
            raise ValueError("title must be non-empty")
        if not m_str:
            raise ValueError("message must be non-empty")
        if ev not in REFLEX_EVENTS:
            raise ValueError(f"event must be one of {REFLEX_EVENTS}, got {event!r}")
        if eff not in REFLEX_EFFECTS:
            raise ValueError(f"effect must be one of {REFLEX_EFFECTS}, got {effect!r}")
        if cat not in REFLEX_CATEGORIES:
            raise ValueError(f"category must be one of {REFLEX_CATEGORIES}, got {category!r}")
        if not isinstance(match, dict):
            raise ValueError("match must be a dict")
        unknown_keys = sorted(set(match.keys()) - _ALLOWED_MATCH_KEYS)
        if unknown_keys:
            raise ValueError(f"Unsupported match keys: {unknown_keys}")
        if "regex" in match and match["regex"] is not None:
            _validate_safe_regex(match["regex"])
        if "text_regex" in match and match["text_regex"] is not None:
            _validate_safe_regex(match["text_regex"])
        if "ok" in match and match["ok"] is not None and not isinstance(match["ok"], bool):
            raise ValueError("match['ok'] must be a boolean")

        # Trust-Lattice hard guard.
        raw_tl = int(origin_to_level(orig))
        is_tainted = bool(tainted)
        eff_tl = min(raw_tl, int(TrustLevel.EXTERNAL_DATA)) if is_tainted else raw_tl
        if is_tainted or eff_tl <= int(TrustLevel.EXTERNAL_DATA):
            raise PermissionError("External or tainted data cannot register execution reflexes")
        if eff == "block_with_hint" and eff_tl < int(TrustLevel.LOCAL_VERIFIED):
            raise PermissionError(
                "Blocking reflexes require LOCAL_VERIFIED or USER_EXPLICIT untainted provenance"
            )

        rid = str(reflex_id).strip() if reflex_id else f"rfx-{uuid.uuid4().hex[:10]}"
        if not rid:
            rid = f"rfx-{uuid.uuid4().hex[:10]}"
        now = db.now_iso()
        record: dict[str, Any] = {
            "id": rid,
            "title": t_str,
            "event": ev,
            "match": dict(match),
            "effect": eff,
            "message": m_str,
            "category": cat,
            "origin": orig,
            "trust_level": eff_tl,
            "tainted": is_tainted,
            "source_refs": [str(r) for r in (source_refs or []) if str(r).strip()],
            "enabled": bool(enabled),
            "fires": 0,
            "created_at": now,
            "updated_at": now,
        }

        with self._lock:
            reflexes = self._load_unlocked()
            replaced = False
            for idx, existing in enumerate(reflexes):
                if str(existing.get("id") or "") == rid:
                    record["created_at"] = str(existing.get("created_at") or now)
                    record["fires"] = int(existing.get("fires", 0))
                    reflexes[idx] = record
                    replaced = True
                    break
            if not replaced:
                reflexes.append(record)
            self._save_unlocked(reflexes)

        return _clone_reflex(record)

    def list_reflexes(
        self,
        active_only: bool = False,
        *,
        include_plugins: bool = True,
    ) -> list[dict[str, Any]]:
        """List stored reflexes (plus enabled plugin reflexes), optionally filtering to active trusted entries."""
        with self._lock:
            reflexes = list(self._load_unlocked())
        if include_plugins:
            reflexes.extend(self._load_plugin_reflexes())
        out: list[dict[str, Any]] = []
        for rec in reflexes:
            if active_only:
                if not bool(rec.get("enabled", True)):
                    continue
                if bool(rec.get("tainted", False)):
                    continue
                try:
                    tl = int(rec.get("trust_level", 0))
                except (TypeError, ValueError):
                    tl = 0
                if tl <= int(TrustLevel.EXTERNAL_DATA):
                    continue
            out.append(_clone_reflex(rec))
        return out

    def set_enabled(self, reflex_id: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable an existing reflex by ID."""
        rid = str(reflex_id or "").strip()
        with self._lock:
            reflexes = self._load_unlocked()
            for rec in reflexes:
                if str(rec.get("id") or "") == rid:
                    rec["enabled"] = bool(enabled)
                    rec["updated_at"] = db.now_iso()
                    self._save_unlocked(reflexes)
                    return _clone_reflex(rec)
        raise KeyError(f"Reflex not found: {reflex_id!r}")

    def remove_reflex(self, reflex_id: str) -> dict[str, Any]:
        """Remove an existing reflex by ID and return the deleted record."""
        rid = str(reflex_id or "").strip()
        with self._lock:
            reflexes = self._load_unlocked()
            for idx, rec in enumerate(reflexes):
                if str(rec.get("id") or "") == rid:
                    removed = reflexes.pop(idx)
                    self._save_unlocked(reflexes)
                    return _clone_reflex(removed)
        raise KeyError(f"Reflex not found: {reflex_id!r}")

    def attach_to_hooks(self, hook_mgr: Any) -> int:
        """Attach all active, trust-valid reflexes to *hook_mgr*. Returns count attached."""
        attached = 0
        for rec in self.list_reflexes(active_only=True):
            rid = str(rec.get("id") or "")
            ev = str(rec.get("event") or "")
            eff = str(rec.get("effect") or "")
            msg = str(rec.get("message") or "")
            orig = str(rec.get("origin") or "unknown")
            match_spec = rec.get("match") if isinstance(rec.get("match"), dict) else {}

            if ev not in REFLEX_EVENTS or eff not in REFLEX_EFFECTS:
                continue

            # Defense in depth on persisted records.
            try:
                stored_tl = int(rec.get("trust_level", 0))
            except (TypeError, ValueError):
                stored_tl = 0
            eff_tl = min(stored_tl, int(origin_to_level(orig)))
            if bool(rec.get("tainted", False)) or eff_tl <= int(TrustLevel.EXTERNAL_DATA):
                continue
            if eff == "block_with_hint" and eff_tl < int(TrustLevel.LOCAL_VERIFIED):
                continue

            compiled_arg_re: re.Pattern[str] | None = None
            compiled_text_re: re.Pattern[str] | None = None
            try:
                if "regex" in match_spec and match_spec["regex"] is not None:
                    compiled_arg_re = _validate_safe_regex(match_spec["regex"])
                if "text_regex" in match_spec and match_spec["text_regex"] is not None:
                    compiled_text_re = _validate_safe_regex(match_spec["text_regex"])
            except ValueError:
                continue

            note_tag = f"[reflex:{rid} origin={orig}]"
            note_line = f"{note_tag} {msg}"

            def _make_handler(
                _rid: str,
                _ev: str,
                _eff: str,
                _msg: str,
                _match: dict[str, Any],
                _arg_re: re.Pattern[str] | None,
                _text_re: re.Pattern[str] | None,
                _note_tag: str,
                _note_line: str,
            ) -> Any:
                def _handler(payload: dict[str, Any]) -> dict[str, Any] | None:
                    if not _matches_reflex(_match, payload, _arg_re, _text_re):
                        return None
                    if _eff == "block_with_hint":
                        self._increment_fire(_rid)
                        return {"block": True, "reason": f"[reflex:{_rid}] {_msg}"}
                    if _ev == "PostToolUse":
                        cur_out = str(payload.get("output") or "")
                        if _note_tag in cur_out:
                            return None
                        self._increment_fire(_rid)
                        new_out = f"{cur_out}\n{_note_line}" if cur_out else _note_line
                        return {"output": new_out}
                    self._increment_fire(_rid)
                    return None

                return _handler

            hook_mgr.register(
                ev,
                _make_handler(
                    rid,
                    ev,
                    eff,
                    msg,
                    dict(match_spec),
                    compiled_arg_re,
                    compiled_text_re,
                    note_tag,
                    note_line,
                ),
            )
            attached += 1
        return attached


__all__ = [
    "REFLEX_CATEGORIES",
    "REFLEX_EFFECTS",
    "REFLEX_EVENTS",
    "ReflexRegistry",
    "_validate_safe_regex",
]
