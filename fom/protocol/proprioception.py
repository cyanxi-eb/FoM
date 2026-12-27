"""Proprioception signal store and per-session sensor for FoM v0.8.

Stores redacted, truncated runtime friction signals in JSONL and per-limb
execution statistics in atomic JSON under ``<root>/.fom/adaptation/``.

Pure Python 3.11+ standard library. Explicit UTF-8 I/O for Windows.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from fom.protocol.trust import TrustLevel, origin_to_level
from fom.runtime import db
from fom.runtime.redact import redact_obj, redact_text

SIGNAL_TYPES: tuple[str, ...] = (
    "discover_miss",
    "discover_reformulation",
    "exec_failure",
    "exec_recovery",
    "spill_churn",
    "repeated_inline_script",
    "user_steering",
    "approval_denied",
    "checkpoint_rollback",
)

_SIGNAL_TYPES_SET = frozenset(SIGNAL_TYPES)

_ONCE_CUES: tuple[str, ...] = (
    "这次",
    "本次",
    "本轮",
    "暂时",
    "just this time",
    "for now",
)

_PERSISTENT_CUES: tuple[str, ...] = (
    "以后",
    "始终",
    "每次",
    "在这台电脑",
    "记住",
    "always",
    "from now on",
)

_EXT_RE = re.compile(
    r"(?i)(?<!\.)\.(?:jsonl|json|xlsx|sqlite|csv|tsv|db|md)(?![A-Za-z0-9_])"
)

_INLINE_SCRIPT_RE = re.compile(
    r"(?i)\b(?:python(?:3(?:\.\d+)?)?(?:\.exe)?\s+-c"
    r"|py(?:\.exe)?(?:\s+-\d+(?:\.\d+)?)?\s+-c"
    r"|(?:powershell|pwsh)(?:\.exe)?\s+(?:-Command|-c))\b"
)

_WS_RE = re.compile(r"\s+")
_MAX_PAYLOAD_STR = 300
_MAX_ERROR_STR = 160
_MAX_RECENT_LIMBS = 20
_ANON_SESSION_BUCKET = "__anon__"


def classify_steering_scope(text: str) -> str:
    """Classify whether a user steering instruction is ``once``, ``persistent``, or ``ambiguous``.

    When both single-turn and persistent cues appear, ``once`` takes precedence
    so narrow temporary overrides do not accidentally become permanent rules.
    """
    raw = str(text or "")
    low = raw.lower()
    if any(cue in raw or cue in low for cue in _ONCE_CUES):
        return "once"
    if any(cue in raw or cue in low for cue in _PERSISTENT_CUES):
        return "persistent"
    return "ambiguous"


def _norm_key(value: Any) -> str:
    return _WS_RE.sub(" ", str(value or "").strip().lower())


def _sanitize_value(value: Any, limit: int = _MAX_PAYLOAD_STR) -> Any:
    """Recursively redact secrets and truncate every string in *value*."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, limit=limit)
    if isinstance(value, dict):
        redacted = redact_obj(value, limit=limit)
        out: dict[str, Any] = {}
        for k, v in redacted.items():
            key = str(k)
            out[key] = _sanitize_value(v, limit=limit)
        return out
    if isinstance(value, (list, tuple, set)):
        return [_sanitize_value(item, limit=limit) for item in value]
    return redact_text(str(value), limit=limit)


def _extract_extensions(*texts: str) -> list[str]:
    found: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in _EXT_RE.finditer(text):
            found.add(match.group(0).lower())
    return sorted(found)


def _cluster_key_for_signal(signal: dict[str, Any]) -> str:
    stype = str(signal.get("signal_type") or "")
    payload = signal.get("payload") if isinstance(signal.get("payload"), dict) else {}
    if stype == "discover_miss":
        return _norm_key(payload.get("query"))
    if stype == "discover_reformulation":
        return _norm_key(payload.get("initial_query") or payload.get("recovered_query"))
    if stype == "exec_failure":
        return _norm_key(payload.get("limb_id") or payload.get("tool") or payload.get("error"))
    if stype == "exec_recovery":
        failed = _norm_key(payload.get("failed_limb"))
        recovered = _norm_key(payload.get("recovered_limb"))
        return f"{failed}->{recovered}"
    if stype == "spill_churn":
        limb = _norm_key(payload.get("limb_id"))
        exts = payload.get("extensions")
        if isinstance(exts, list) and exts:
            return f"{limb}|{','.join(sorted(_norm_key(e) for e in exts if str(e).strip()))}"
        return limb
    if stype == "repeated_inline_script":
        exts = payload.get("extensions")
        if isinstance(exts, list) and exts:
            return ",".join(sorted(_norm_key(e) for e in exts if str(e).strip()))
        return "inline_script"
    if stype == "user_steering":
        scope = _norm_key(payload.get("scope") or "ambiguous")
        text = _norm_key(payload.get("text"))
        return f"{scope}|{text}"
    if stype == "approval_denied":
        return _norm_key(payload.get("tool_name") or payload.get("tool"))
    if stype == "checkpoint_rollback":
        limbs = payload.get("limb_ids")
        if isinstance(limbs, list) and limbs:
            return ",".join(sorted(_norm_key(x) for x in limbs if str(x).strip()))
        return _norm_key(payload.get("checkpoint_id"))
    return _norm_key(payload.get("target") or payload.get("limb_id") or payload.get("query"))


def _default_stat_entry() -> dict[str, Any]:
    return {
        "calls": 0,
        "successes": 0,
        "failures": 0,
        "spills": 0,
        "rollbacks_after_use": 0,
        "total_ms": 0.0,
        "avg_ms": 0.0,
        "success_rate": 0.0,
        "last_used_at": "",
        "last_error": "",
    }


class ProprioceptionStore:
    """Thread-safe workspace store for proprioception signals and limb stats."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.adaptation_dir = self.root / ".fom" / "adaptation"
        self.signals_path = self.adaptation_dir / "proprioception.jsonl"
        self.stats_path = self.adaptation_dir / "tool_stats.json"
        self._lock = threading.RLock()

    def record_signal(
        self,
        signal_type: str,
        *,
        session_id: str = "",
        origin: str = "log",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate, redact, truncate, and append a signal to ``proprioception.jsonl``."""
        stype = str(signal_type or "").strip()
        if stype not in _SIGNAL_TYPES_SET:
            raise ValueError(
                f"Unknown signal_type {signal_type!r}; expected one of {SIGNAL_TYPES}"
            )
        safe_payload = _sanitize_value(payload if isinstance(payload, dict) else {}, limit=_MAX_PAYLOAD_STR)
        record: dict[str, Any] = {
            "id": f"sig-{uuid.uuid4().hex[:10]}",
            "signal_type": stype,
            "session_id": str(session_id or ""),
            "origin": str(origin or "log"),
            "trust_level": int(origin_to_level(origin)),
            "at": db.now_iso(),
            "payload": safe_payload,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            self.signals_path.parent.mkdir(parents=True, exist_ok=True)
            with self.signals_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return dict(record)

    def _load_stats_unlocked(self) -> dict[str, dict[str, Any]]:
        raw = db.read_json(self.stats_path, default={})
        if not isinstance(raw, dict):
            return {}
        stats: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                entry = _default_stat_entry()
                entry.update(v)
                stats[str(k)] = entry
        return stats

    def record_tool_outcome(
        self,
        limb_id: str,
        *,
        ok: bool,
        duration_ms: float,
        spilled: bool = False,
        error: str = "",
    ) -> dict[str, Any]:
        """Atomically update aggregated execution statistics for *limb_id*."""
        lid = str(limb_id or "").strip()
        if not lid:
            raise ValueError("limb_id must be a non-empty string")
        dur = max(0.0, float(duration_ms))
        with self._lock:
            stats = self._load_stats_unlocked()
            entry = stats.get(lid) or _default_stat_entry()
            calls = int(entry.get("calls", 0)) + 1
            successes = int(entry.get("successes", 0)) + (1 if ok else 0)
            failures = int(entry.get("failures", 0)) + (0 if ok else 1)
            spills = int(entry.get("spills", 0)) + (1 if spilled else 0)
            total_ms = round(float(entry.get("total_ms", 0.0)) + dur, 3)
            entry["calls"] = calls
            entry["successes"] = successes
            entry["failures"] = failures
            entry["spills"] = spills
            entry["total_ms"] = total_ms
            entry["avg_ms"] = round(total_ms / calls, 3)
            entry["success_rate"] = round(successes / calls, 4)
            entry["last_used_at"] = db.now_iso()
            if error:
                entry["last_error"] = redact_text(str(error), limit=_MAX_ERROR_STR)
            stats[lid] = entry
            db.atomic_write_json(self.stats_path, stats)
            return dict(entry)

    def mark_rollback_after_limbs(
        self,
        limb_ids: list[str],
        checkpoint_id: str = "",
        *,
        session_id: str = "",
    ) -> None:
        """Increment ``rollbacks_after_use`` for each non-empty limb and emit a signal."""
        seen: set[str] = set()
        clean_ids: list[str] = []
        for raw_id in limb_ids:
            lid = str(raw_id or "").strip()
            if lid and lid not in seen:
                seen.add(lid)
                clean_ids.append(lid)
        with self._lock:
            if clean_ids:
                stats = self._load_stats_unlocked()
                for lid in clean_ids:
                    entry = stats.get(lid) or _default_stat_entry()
                    entry["rollbacks_after_use"] = int(entry.get("rollbacks_after_use", 0)) + 1
                    stats[lid] = entry
                db.atomic_write_json(self.stats_path, stats)
        self.record_signal(
            "checkpoint_rollback",
            session_id=session_id,
            origin="system",
            payload={
                "limb_ids": clean_ids,
                "checkpoint_id": str(checkpoint_id or ""),
            },
        )

    def get_tool_stats(self) -> dict[str, dict[str, Any]]:
        """Return a copy of aggregated per-limb execution stats."""
        with self._lock:
            stats = self._load_stats_unlocked()
            return {k: dict(v) for k, v in stats.items()}

    def _read_all_signals_unlocked(self) -> list[dict[str, Any]]:
        if not self.signals_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        try:
            content = self.signals_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        for line in content.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("signal_type") in _SIGNAL_TYPES_SET:
                rows.append(obj)
        return rows

    def list_signals(
        self, signal_type: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Return up to *limit* latest signals, optionally filtered by *signal_type*."""
        if signal_type is not None and signal_type not in _SIGNAL_TYPES_SET:
            raise ValueError(
                f"Unknown signal_type {signal_type!r}; expected one of {SIGNAL_TYPES}"
            )
        if limit <= 0:
            return []
        with self._lock:
            rows = self._read_all_signals_unlocked()
        if signal_type is not None:
            rows = [r for r in rows if r.get("signal_type") == signal_type]
        return rows[-int(limit):]

    def cluster_frictions(self, min_sessions: int = 1) -> list[dict[str, Any]]:
        """Cluster signals by ``(signal_type, normalized_key)`` with session deduplication.

        Multiple retries within the same session (or empty session ID bucketed
        under ``__anon__``) count as a single independent session.
        """
        with self._lock:
            rows = self._read_all_signals_unlocked()

        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            stype = str(row.get("signal_type") or "")
            key = _cluster_key_for_signal(row)
            bucket = str(row.get("session_id") or "").strip() or _ANON_SESSION_BUCKET
            origin = str(row.get("origin") or "").strip().lower()
            try:
                trust = int(row.get("trust_level", int(origin_to_level(origin))))
            except (TypeError, ValueError):
                trust = int(origin_to_level(origin))
            is_explicit_user = stype == "user_steering" or (
                origin == "user" and trust >= int(TrustLevel.USER_EXPLICIT)
            )
            at = str(row.get("at") or "")

            gkey = (stype, key)
            grp = groups.get(gkey)
            if grp is None:
                grp = {
                    "signal_type": stype,
                    "key": key,
                    "raw_count": 0,
                    "_sessions": set(),
                    "has_explicit_user_signal": False,
                    "max_trust_level": trust,
                    "first_at": at,
                    "last_at": at,
                    "samples": [],
                }
                groups[gkey] = grp

            grp["raw_count"] += 1
            grp["_sessions"].add(bucket)
            if is_explicit_user:
                grp["has_explicit_user_signal"] = True
            if trust > grp["max_trust_level"]:
                grp["max_trust_level"] = trust
            if at and (not grp["first_at"] or at < grp["first_at"]):
                grp["first_at"] = at
            if at and (not grp["last_at"] or at > grp["last_at"]):
                grp["last_at"] = at
            grp["samples"].append(row)
            if len(grp["samples"]) > 3:
                grp["samples"] = grp["samples"][-3:]

        threshold = max(0, int(min_sessions))
        clusters: list[dict[str, Any]] = []
        for grp in groups.values():
            sessions = sorted(grp.pop("_sessions"))
            indep = len(sessions)
            if indep >= threshold or grp["has_explicit_user_signal"]:
                grp["independent_sessions"] = indep
                grp["session_ids"] = sessions
                clusters.append(grp)

        clusters.sort(
            key=lambda c: (
                not c["has_explicit_user_signal"],
                -c["independent_sessions"],
                -c["raw_count"],
                -c["max_trust_level"],
                c["signal_type"],
                c["key"],
            )
        )
        return clusters


class SessionSensor:
    """Thread-safe lightweight per-session observer feeding a ``ProprioceptionStore``."""

    def __init__(
        self,
        store: ProprioceptionStore,
        session_id: str,
        enabled: bool = True,
    ) -> None:
        self.store = store
        self.session_id = str(session_id or "")
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        self._pending_miss: dict[str, str] | None = None
        self._last_failure: dict[str, str] | None = None
        self._inline_script_count = 0
        self._inline_script_exts: set[str] = set()
        self.recent_limbs: list[str] = []

    def observe_discover(self, query: str, kind: str, items: list[dict[str, Any]]) -> None:
        """Observe a ``fom_discover`` call for misses and reformulation recoveries."""
        if not self.enabled:
            return
        q_raw = str(query or "")
        q_norm = _norm_key(q_raw)
        k_str = str(kind or "")
        item_list = list(items or [])

        emit_miss = False
        emit_reform: dict[str, Any] | None = None

        with self._lock:
            if not item_list and q_norm:
                self._pending_miss = {"query": q_raw, "norm": q_norm, "kind": k_str}
                emit_miss = True
            elif item_list and self._pending_miss is not None:
                prev = self._pending_miss
                if q_norm and q_norm != prev["norm"]:
                    names: list[str] = []
                    for it in item_list[:5]:
                        if isinstance(it, dict):
                            nm = str(it.get("name") or it.get("id") or it.get("title") or "").strip()
                        else:
                            nm = str(it).strip()
                        if nm:
                            names.append(nm)
                    emit_reform = {
                        "initial_query": prev["query"],
                        "recovered_query": q_raw,
                        "kind": k_str,
                        "recovered_items": names,
                    }
                self._pending_miss = None

        if emit_miss:
            self.store.record_signal(
                "discover_miss",
                session_id=self.session_id,
                origin="tool",
                payload={"query": q_raw, "kind": k_str},
            )
        elif emit_reform is not None:
            self.store.record_signal(
                "discover_reformulation",
                session_id=self.session_id,
                origin="tool",
                payload=emit_reform,
            )

    def observe_tool_result(
        self,
        limb_id: str,
        *,
        ok: bool,
        duration_ms: float,
        spilled: bool = False,
        preview: str = "",
        error: str = "",
        command: str = "",
    ) -> None:
        """Record limb execution stats and emit friction/recovery signals."""
        if not self.enabled:
            return
        lid = str(limb_id or "").strip()
        if lid:
            self.store.record_tool_outcome(
                lid,
                ok=ok,
                duration_ms=duration_ms,
                spilled=spilled,
                error=error,
            )

        prev_str = str(preview or "")
        err_str = str(error or "")
        cmd_str = str(command or "")
        exts = _extract_extensions(prev_str, cmd_str)

        emit_inline: dict[str, Any] | None = None
        emit_failure = False
        emit_recovery: dict[str, Any] | None = None

        with self._lock:
            if lid:
                if lid in self.recent_limbs:
                    self.recent_limbs.remove(lid)
                self.recent_limbs.append(lid)
                if len(self.recent_limbs) > _MAX_RECENT_LIMBS:
                    self.recent_limbs = self.recent_limbs[-_MAX_RECENT_LIMBS:]

            if cmd_str and _INLINE_SCRIPT_RE.search(cmd_str):
                self._inline_script_count += 1
                self._inline_script_exts.update(exts)
                if self._inline_script_count >= 2:
                    emit_inline = {
                        "limb_id": lid,
                        "count": self._inline_script_count,
                        "extensions": sorted(self._inline_script_exts),
                        "command_preview": cmd_str,
                    }

            if not ok:
                self._last_failure = {
                    "limb_id": lid,
                    "preview": prev_str,
                    "error": err_str,
                }
                emit_failure = True
            elif self._last_failure is not None:
                prev_fail = self._last_failure
                self._last_failure = None
                emit_recovery = {
                    "failed_limb": prev_fail["limb_id"],
                    "recovered_limb": lid,
                    "failed_error": prev_fail["error"],
                    "failed_preview": prev_fail["preview"],
                }

        if spilled:
            self.store.record_signal(
                "spill_churn",
                session_id=self.session_id,
                origin="tool",
                payload={"limb_id": lid, "preview": prev_str, "extensions": exts},
            )
        if emit_inline is not None:
            self.store.record_signal(
                "repeated_inline_script",
                session_id=self.session_id,
                origin="tool",
                payload=emit_inline,
            )
        if emit_failure:
            self.store.record_signal(
                "exec_failure",
                session_id=self.session_id,
                origin="tool",
                payload={"limb_id": lid, "error": err_str, "preview": prev_str},
            )
        if emit_recovery is not None:
            self.store.record_signal(
                "exec_recovery",
                session_id=self.session_id,
                origin="tool",
                payload=emit_recovery,
            )

    def observe_steering(self, text: str, turn: int = 0) -> None:
        """Record an explicit user steering message with scope classification."""
        if not self.enabled:
            return
        raw = str(text or "")
        scope = classify_steering_scope(raw)
        self.store.record_signal(
            "user_steering",
            session_id=self.session_id,
            origin="user",
            payload={"scope": scope, "text": raw, "turn": int(turn)},
        )

    def observe_approval_denied(self, tool_name: str, command_preview: str = "") -> None:
        """Record a user denial at the approval gate."""
        if not self.enabled:
            return
        self.store.record_signal(
            "approval_denied",
            session_id=self.session_id,
            origin="user",
            payload={
                "tool_name": str(tool_name or ""),
                "command_preview": str(command_preview or ""),
            },
        )

    def observe_rollback(self, checkpoint_id: str = "") -> None:
        """Attribute a checkpoint rollback to recently used limbs in this session."""
        if not self.enabled:
            return
        with self._lock:
            limbs = list(self.recent_limbs)
        self.store.mark_rollback_after_limbs(
            limbs,
            checkpoint_id=str(checkpoint_id or ""),
            session_id=self.session_id,
        )


__all__ = [
    "ProprioceptionStore",
    "SIGNAL_TYPES",
    "SessionSensor",
    "classify_steering_scope",
]
