"""SQLite WAL session, message, monotonic event, and approval store."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fom.runtime import db
from fom.runtime.redact import redact_obj

_INIT_TAG = "session_store"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, title TEXT DEFAULT '', model TEXT, provider TEXT DEFAULT 'openai-chat',
    status TEXT DEFAULT 'active', system_prompt TEXT DEFAULT '', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, total_input_tokens INTEGER DEFAULT 0, total_cached_tokens INTEGER DEFAULT 0,
    total_output_tokens INTEGER DEFAULT 0, total_cost_usd REAL, context_tokens INTEGER DEFAULT 0,
    context_window INTEGER, meta_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
    content_json TEXT NOT NULL, tool_call_id TEXT, tool_name TEXT, evicted INTEGER DEFAULT 0,
    compacted INTEGER DEFAULT 0, spill_path TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session_seq ON messages(session_id, seq);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, seq);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, tool_name TEXT NOT NULL,
    summary TEXT DEFAULT '', command_preview TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
    decision TEXT, created_at TEXT NOT NULL, resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_session ON approvals(session_id, status);
"""
_ALLOWED_SESSION_FIELDS = frozenset(
    {"title", "model", "provider", "status", "system_prompt", "context_tokens", "context_window", "meta_json"}
)
_ENVELOPE_KEYS = ("tool_calls", "images", "origin", "trust_level", "compacted_summary")
_APPROVE_DECISIONS = frozenset({"allow", "approve", "approved", "yes", "ok", "true"})


def _close_conns(conns: list[sqlite3.Connection], lock: threading.Lock) -> None:
    with lock:
        pending, _ = list(conns), conns.clear()
    for conn in pending:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _json_obj(raw: str | None) -> dict[str, Any]:
    try:
        val = json.loads(raw or "{}")
        return val if isinstance(val, dict) else {}
    except (TypeError, ValueError):
        return {}


def _decode_content_json(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {"content": str(raw or "")}
    if isinstance(data, dict) and data.get("_fom_envelope"):
        return {"content": data.get("content", ""), **{k: data[k] for k in _ENVELOPE_KEYS if k in data}}
    return {"content": data}


def _encode_content_json(
    content: Any,
    tool_calls: list[dict[str, Any]] | None = None,
    images: list[Any] | None = None,
    origin: str | None = None,
    trust_level: int | None = None,
    compacted_summary: bool = False,
) -> str:
    if tool_calls is None and images is None and origin is None and trust_level is None and not compacted_summary:
        return json.dumps(content, ensure_ascii=False)
    env: dict[str, Any] = {"_fom_envelope": True, "content": content}
    for key, val in (("tool_calls", tool_calls), ("images", images), ("origin", origin)):
        if val is not None:
            env[key] = val
    if trust_level is not None:
        env["trust_level"] = int(trust_level)
    if compacted_summary:
        env["compacted_summary"] = True
    return json.dumps(env, ensure_ascii=False)


def _row_to_session(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["meta"] = _json_obj(d.get("meta_json"))
    return d


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d.update(_decode_content_json(d["content_json"]))
    return d


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["payload"] = _json_obj(d.get("payload_json"))
    return d


class SessionStore:
    """Thread-safe SQLite WAL store backed by ``<root>/.fom/sessions.sqlite3``."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.db_path = self.root / ".fom" / "sessions.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._gen = 0
        self._finalizer = weakref.finalize(self, _close_conns, self._conns, self._conns_lock)
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        cached = getattr(self._local, "entry", None)
        if cached is not None and cached[1] == self._gen:
            return cached[0]
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None, check_same_thread=False)
        try:
            db.configure_conn(conn, foreign_keys=True, wal=True, synchronous="NORMAL")
            conn.row_factory = sqlite3.Row
        except Exception:
            conn.close()
            raise
        with self._conns_lock:
            self._conns.append(conn)
            gen = self._gen
        self._local.entry = (conn, gen)
        return conn

    def close(self) -> None:
        """Deterministically close all thread-local SQLite handles for this store."""
        with self._conns_lock:
            self._gen += 1
            pending = list(self._conns)
            self._conns.clear()
        self._local.entry = None
        for conn in pending:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _init_db(self) -> None:
        with self._lock:
            if not db.needs_init(self.db_path, _INIT_TAG):
                return
            self._get_conn().executescript(_SCHEMA)
            db.mark_initialized(self.db_path, _INIT_TAG)

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def _insert_session(self, conn: sqlite3.Connection, sid: str, title: str, model: str | None,
                        provider: str, status: str, sys_prompt: str, now: str,
                        context_window: int | None, meta_json: str) -> None:
        conn.execute(
            """INSERT INTO sessions(id, title, model, provider, status, system_prompt, created_at, updated_at,
               total_input_tokens, total_cached_tokens, total_output_tokens, total_cost_usd,
               context_tokens, context_window, meta_json) VALUES (?,?,?,?,?,?,?,?,0,0,0,NULL,0,?,?)""",
            (sid, title, model, provider, status, sys_prompt, now, now, context_window, meta_json),
        )

    def create_session(
        self, title: str = "", model: str | None = None, provider: str = "openai-chat",
        system_prompt: str = "", context_window: int | None = None, session_id: str | None = None,
        meta: dict[str, Any] | None = None, status: str = "active",
    ) -> dict[str, Any]:
        sid, now, meta_obj = session_id or ("sess-" + uuid.uuid4().hex[:12]), db.now_iso(), meta or {}
        meta_json = json.dumps(meta_obj, ensure_ascii=False)
        t_s, p_s, s_s, sy_s = str(title or ""), str(provider or "openai-chat"), str(status or "active"), str(system_prompt or "")
        with self._lock:
            self._insert_session(self._get_conn(), sid, t_s, model, p_s, s_s, sy_s, now, context_window, meta_json)
        return {
            "id": sid, "title": t_s, "model": model, "provider": p_s, "status": s_s,
            "system_prompt": sy_s, "created_at": now, "updated_at": now,
            "total_input_tokens": 0, "total_cached_tokens": 0, "total_output_tokens": 0,
            "total_cost_usd": None, "context_tokens": 0, "context_window": context_window,
            "meta_json": meta_json, "meta": dict(meta_obj),
        }

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._get_conn().execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return _row_to_session(row) if row is not None else None

    def list_sessions(self, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
        conn = self._get_conn()
        sql = "SELECT * FROM sessions WHERE status = ? ORDER BY updated_at DESC, id DESC LIMIT ?" if status else "SELECT * FROM sessions ORDER BY updated_at DESC, id DESC LIMIT ?"
        rows = conn.execute(sql, (status, int(limit)) if status else (int(limit),)).fetchall()
        return [_row_to_session(r) for r in rows]

    def update_session(self, session_id: str, **fields: Any) -> dict[str, Any] | None:
        updates = {
            ("meta_json" if k == "meta" else k): (json.dumps(v or {}, ensure_ascii=False) if k == "meta" else v)
            for k, v in fields.items()
            if k == "meta" or k in _ALLOWED_SESSION_FIELDS
        }
        if not updates:
            return self.get_session(session_id)
        updates["updated_at"] = db.now_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        with self._tx() as conn:
            conn.execute(f"UPDATE sessions SET {cols} WHERE id = ?", [*updates.values(), session_id])
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return _row_to_session(row) if row is not None else None

    def append_message(
        self, session_id: str, role: str, content: Any, tool_call_id: str | None = None,
        tool_name: str | None = None, spill_path: str | None = None, evicted: int = 0,
        compacted: int = 0, tool_calls: list[dict[str, Any]] | None = None,
        images: list[Any] | None = None, origin: str | None = None,
        trust_level: int | None = None, compacted_summary: bool = False,
    ) -> dict[str, Any]:
        now, role_s, ev_i, cp_i = db.now_iso(), str(role), int(bool(evicted)), int(bool(compacted))
        content_json = _encode_content_json(
            content, tool_calls=tool_calls, images=images, origin=origin,
            trust_level=trust_level, compacted_summary=compacted_summary,
        )
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO messages(session_id, role, content_json, tool_call_id, tool_name, "
                "evicted, compacted, spill_path, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (session_id, role_s, content_json, tool_call_id, tool_name, ev_i, cp_i, spill_path, now),
            )
            seq = int(cur.lastrowid)
            conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
        return {
            "seq": seq, "session_id": session_id, "role": role_s, "content_json": content_json,
            "tool_call_id": tool_call_id, "tool_name": tool_name, "evicted": ev_i, "compacted": cp_i,
            "spill_path": spill_path, "created_at": now, **_decode_content_json(content_json),
        }

    def get_active_messages(
        self, session_id: str, include_evicted: bool = False, include_compacted: bool = False
    ) -> list[dict[str, Any]]:
        clauses = ["session_id = ?"]
        if not include_evicted:
            clauses.append("evicted = 0")
        if not include_compacted:
            clauses.append("compacted = 0")
        rows = self._get_conn().execute(
            f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY seq ASC", (session_id,)
        ).fetchall()
        return [_row_to_message(r) for r in rows]

    def get_all_messages(self, session_id: str) -> list[dict[str, Any]]:
        return self.get_active_messages(session_id, include_evicted=True, include_compacted=True)

    def mark_message_evicted(self, session_id: str, message_seq: int) -> bool:
        with self._lock:
            cur = self._get_conn().execute(
                "UPDATE messages SET evicted = 1 WHERE session_id = ? AND seq = ?",
                (session_id, int(message_seq)),
            )
            return cur.rowcount > 0

    def mark_messages_compacted(self, session_id: str, seqs: list[int]) -> int:
        if not seqs:
            return 0
        placeholders = ",".join("?" for _ in seqs)
        with self._lock:
            cur = self._get_conn().execute(
                f"UPDATE messages SET compacted = 1 WHERE session_id = ? AND seq IN ({placeholders})",
                [session_id, *[int(s) for s in seqs]],
            )
            return int(cur.rowcount)

    def emit_event(
        self, session_id: str | None, event_type: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        now, etype = db.now_iso(), str(event_type)
        payload_json = json.dumps(redact_obj(payload or {}), ensure_ascii=False, default=str)
        with self._lock:
            cur = self._get_conn().execute(
                "INSERT INTO events(session_id, type, payload_json, created_at) VALUES (?,?,?,?)",
                (session_id, etype, payload_json, now),
            )
            seq = int(cur.lastrowid)
        return {
            "seq": seq, "session_id": session_id, "type": etype,
            "payload_json": payload_json, "payload": json.loads(payload_json), "created_at": now,
        }

    def events_since(self, cursor: int = 0, session_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        conn = self._get_conn()
        if session_id is not None:
            rows = conn.execute(
                "SELECT * FROM events WHERE seq > ? AND session_id = ? ORDER BY seq ASC LIMIT ?",
                (int(cursor), session_id, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM events WHERE seq > ? ORDER BY seq ASC LIMIT ?", (int(cursor), int(limit))
            ).fetchall()
        return [_row_to_event(r) for r in rows]

    def fork_session(self, session_id: str, up_to_seq: int | None = None, title: str | None = None) -> dict[str, Any]:
        parent = self.get_session(session_id)
        if parent is None:
            raise ValueError(f"Session not found: {session_id}")
        new_id, now = "sess-" + uuid.uuid4().hex[:12], db.now_iso()
        new_title = title if title is not None else f"fork:{parent.get('title') or session_id}"
        meta = dict(parent.get("meta") or {})
        meta["forked_from"] = session_id
        if up_to_seq is not None:
            meta["forked_up_to_seq"] = int(up_to_seq)
        with self._tx() as conn:
            self._insert_session(
                conn, new_id, new_title, parent.get("model"), parent.get("provider") or "openai-chat",
                "active", parent.get("system_prompt") or "", now,
                parent.get("context_window"), json.dumps(meta, ensure_ascii=False),
            )
            where = "session_id = ? AND seq <= ?" if up_to_seq is not None else "session_id = ?"
            params = (new_id, session_id, int(up_to_seq)) if up_to_seq is not None else (new_id, session_id)
            cur = conn.execute(
                f"INSERT INTO messages(session_id, role, content_json, tool_call_id, tool_name, "
                f"evicted, compacted, spill_path, created_at) "
                f"SELECT ?, role, content_json, tool_call_id, tool_name, evicted, compacted, spill_path, created_at "
                f"FROM messages WHERE {where} ORDER BY seq ASC",
                params,
            )
            copied = int(max(0, cur.rowcount))
            new_row = conn.execute("SELECT * FROM sessions WHERE id = ?", (new_id,)).fetchone()
        self.emit_event(new_id, "session_forked", {"parent_session_id": session_id, "up_to_seq": up_to_seq, "copied_messages": copied})
        return _row_to_session(new_row)

    def create_approval(
        self, session_id: str, tool_name: str, summary: str,
        command_preview: str = "", approval_id: str | None = None,
    ) -> dict[str, Any]:
        aid, now = approval_id or ("apr-" + uuid.uuid4().hex[:12]), db.now_iso()
        tn, sm, cp = str(tool_name), str(summary), str(command_preview)
        with self._lock:
            self._get_conn().execute(
                """INSERT INTO approvals(
                       id, session_id, tool_name, summary, command_preview,
                       status, decision, created_at, resolved_at
                   ) VALUES (?,?,?,?,?,'pending',NULL,?,NULL)""",
                (aid, session_id, tn, sm, cp, now),
            )
        return {
            "id": aid, "session_id": session_id, "tool_name": tn, "summary": sm,
            "command_preview": cp, "status": "pending", "decision": None,
            "created_at": now, "resolved_at": None,
        }

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = self._get_conn().execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return dict(row) if row is not None else None

    def resolve_approval(self, approval_id: str, decision: str, status: str | None = None) -> dict[str, Any]:
        dec = str(decision or "").strip().lower()
        norm_status = str(status) if status is not None else ("approved" if dec in _APPROVE_DECISIONS else "denied")
        now = db.now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            if row is None:
                raise ValueError(f"Approval not found: {approval_id}")
            cur = conn.execute(
                "UPDATE approvals SET status = ?, decision = ?, resolved_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (norm_status, dec, now, approval_id),
            )
            if cur.rowcount != 1:
                latest = conn.execute("SELECT status FROM approvals WHERE id = ?", (approval_id,)).fetchone()
                cur_status = latest["status"] if latest is not None else row["status"]
                raise RuntimeError(f"Approval {approval_id} is already resolved (status={cur_status})")
            updated = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            result = dict(updated)
        db.approval_notifier.notify(approval_id)
        return result

    def wait_approval(
        self, approval_id: str, timeout: float = 300.0,
        poll_interval: float = 0.25, cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + float(timeout)
        while True:
            rec = self.get_approval(approval_id)
            if rec is None:
                raise ValueError(f"Approval not found: {approval_id}")
            if rec["status"] != "pending":
                return rec
            if cancel is not None and cancel.is_set():
                return self._resolve_or_fetch(approval_id, "cancelled", "cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._resolve_or_fetch(approval_id, "timeout", "timeout")
            db.approval_notifier.wait(approval_id, timeout=min(poll_interval, remaining), cancel=cancel)

    def _resolve_or_fetch(self, approval_id: str, decision: str, status: str) -> dict[str, Any]:
        try:
            return self.resolve_approval(approval_id, decision, status=status)
        except RuntimeError:
            latest = self.get_approval(approval_id)
            if latest is None:
                raise ValueError(f"Approval not found: {approval_id}")
            return latest

    def update_usage(
        self, session_id: str, input_tokens: int | None = 0, cached_tokens: int | None = 0,
        output_tokens: int | None = 0, cost_usd: float | None = None,
        context_tokens: int | None = None, context_window: int | None = None,
    ) -> dict[str, Any]:
        now = db.now_iso()
        inp, cac, out = int(input_tokens or 0), int(cached_tokens or 0), int(output_tokens or 0)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                raise ValueError(f"Session not found: {session_id}")
            new_cost = float(row["total_cost_usd"] or 0.0) + float(cost_usd) if cost_usd is not None else row["total_cost_usd"]
            new_ctx = context_tokens if context_tokens is not None else row["context_tokens"]
            new_win = context_window if context_window is not None else row["context_window"]
            conn.execute(
                """UPDATE sessions
                   SET total_input_tokens = total_input_tokens + ?, total_cached_tokens = total_cached_tokens + ?,
                       total_output_tokens = total_output_tokens + ?, total_cost_usd = ?,
                       context_tokens = ?, context_window = ?, updated_at = ?
                   WHERE id = ?""",
                (inp, cac, out, new_cost, new_ctx, new_win, now, session_id),
            )
            return _row_to_session(conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone())
