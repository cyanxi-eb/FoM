"""SQLite WAL session, message, monotonic event, and approval store."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fom.runtime.redact import redact_obj

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT DEFAULT '',
    model TEXT,
    provider TEXT DEFAULT 'openai-chat',
    status TEXT DEFAULT 'active',
    system_prompt TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    total_input_tokens INTEGER DEFAULT 0,
    total_cached_tokens INTEGER DEFAULT 0,
    total_output_tokens INTEGER DEFAULT 0,
    total_cost_usd REAL,
    context_tokens INTEGER DEFAULT 0,
    context_window INTEGER,
    meta_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content_json TEXT NOT NULL,
    tool_call_id TEXT,
    tool_name TEXT,
    evicted INTEGER DEFAULT 0,
    compacted INTEGER DEFAULT 0,
    spill_path TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session_seq ON messages(session_id, seq);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, seq);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    summary TEXT DEFAULT '',
    command_preview TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    decision TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_session ON approvals(session_id, status);
"""


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _decode_content_json(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {"content": str(raw or "")}
    if isinstance(data, dict) and data.get("_fom_envelope"):
        out: dict[str, Any] = {"content": data.get("content", "")}
        for k in ("tool_calls", "images", "origin", "trust_level", "compacted_summary"):
            if k in data:
                out[k] = data[k]
        return out
    return {"content": data}


def _encode_content_json(
    content: Any,
    tool_calls: list[dict[str, Any]] | None = None,
    images: list[Any] | None = None,
    origin: str | None = None,
    trust_level: int | None = None,
    compacted_summary: bool = False,
) -> str:
    if (
        tool_calls is None
        and images is None
        and origin is None
        and trust_level is None
        and not compacted_summary
    ):
        return json.dumps(content, ensure_ascii=False)
    envelope: dict[str, Any] = {"_fom_envelope": True, "content": content}
    if tool_calls is not None:
        envelope["tool_calls"] = tool_calls
    if images is not None:
        envelope["images"] = images
    if origin is not None:
        envelope["origin"] = origin
    if trust_level is not None:
        envelope["trust_level"] = int(trust_level)
    if compacted_summary:
        envelope["compacted_summary"] = True
    return json.dumps(envelope, ensure_ascii=False)


class SessionStore:
    """Thread-safe SQLite WAL store backed by ``<root>/.fom/sessions.sqlite3``."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.db_path = self.root / ".fom" / "sessions.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.DatabaseError:
                    pass
                conn.executescript(_SCHEMA)
            finally:
                conn.close()

    def _row_to_session(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["meta"] = json.loads(d.get("meta_json") or "{}")
        except (TypeError, ValueError):
            d["meta"] = {}
        return d

    def _row_to_message(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        decoded = _decode_content_json(d["content_json"])
        d.update(decoded)
        return d

    def _row_to_event(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["payload"] = json.loads(d.get("payload_json") or "{}")
        except (TypeError, ValueError):
            d["payload"] = {}
        return d

    def create_session(
        self,
        title: str = "",
        model: str | None = None,
        provider: str = "openai-chat",
        system_prompt: str = "",
        context_window: int | None = None,
        session_id: str | None = None,
        meta: dict[str, Any] | None = None,
        status: str = "active",
    ) -> dict[str, Any]:
        sid = session_id or ("sess-" + uuid.uuid4().hex[:12])
        now = _now_iso()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """INSERT INTO sessions(
                           id, title, model, provider, status, system_prompt,
                           created_at, updated_at, total_input_tokens,
                           total_cached_tokens, total_output_tokens, total_cost_usd,
                           context_tokens, context_window, meta_json
                       ) VALUES (?,?,?,?,?,?,?,?,0,0,0,NULL,0,?,?)""",
                    (
                        sid,
                        str(title or ""),
                        model,
                        str(provider or "openai-chat"),
                        str(status or "active"),
                        str(system_prompt or ""),
                        now,
                        now,
                        context_window,
                        meta_json,
                    ),
                )
                row = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
                conn.commit()
                return self._row_to_session(row)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return self._row_to_session(row) if row is not None else None
        finally:
            conn.close()

    def list_sessions(self, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM sessions WHERE status = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [self._row_to_session(r) for r in rows]
        finally:
            conn.close()

    def update_session(self, session_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "title",
            "model",
            "provider",
            "status",
            "system_prompt",
            "context_tokens",
            "context_window",
            "meta_json",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k == "meta":
                updates["meta_json"] = json.dumps(v or {}, ensure_ascii=False)
            elif k in allowed:
                updates[k] = v
        if not updates:
            return self.get_session(session_id)
        updates["updated_at"] = _now_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [session_id]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(f"UPDATE sessions SET {cols} WHERE id = ?", params)
                row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
                conn.commit()
                return self._row_to_session(row) if row is not None else None
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def append_message(
        self,
        session_id: str,
        role: str,
        content: Any,
        tool_call_id: str | None = None,
        tool_name: str | None = None,
        spill_path: str | None = None,
        evicted: int = 0,
        compacted: int = 0,
        tool_calls: list[dict[str, Any]] | None = None,
        images: list[Any] | None = None,
        origin: str | None = None,
        trust_level: int | None = None,
        compacted_summary: bool = False,
    ) -> dict[str, Any]:
        now = _now_iso()
        content_json = _encode_content_json(
            content,
            tool_calls=tool_calls,
            images=images,
            origin=origin,
            trust_level=trust_level,
            compacted_summary=compacted_summary,
        )
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """INSERT INTO messages(
                           session_id, role, content_json, tool_call_id, tool_name,
                           evicted, compacted, spill_path, created_at
                       ) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        session_id,
                        str(role),
                        content_json,
                        tool_call_id,
                        tool_name,
                        int(bool(evicted)),
                        int(bool(compacted)),
                        spill_path,
                        now,
                    ),
                )
                seq = cur.lastrowid
                conn.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (now, session_id),
                )
                row = conn.execute("SELECT * FROM messages WHERE seq = ?", (seq,)).fetchone()
                conn.commit()
                return self._row_to_message(row)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def get_active_messages(
        self,
        session_id: str,
        include_evicted: bool = False,
        include_compacted: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["session_id = ?"]
        params: list[Any] = [session_id]
        if not include_evicted:
            clauses.append("evicted = 0")
        if not include_compacted:
            clauses.append("compacted = 0")
        sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY seq ASC"
        conn = self._connect()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_message(r) for r in rows]
        finally:
            conn.close()

    def get_all_messages(self, session_id: str) -> list[dict[str, Any]]:
        return self.get_active_messages(session_id, include_evicted=True, include_compacted=True)

    def mark_message_evicted(self, session_id: str, message_seq: int) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE messages SET evicted = 1 WHERE session_id = ? AND seq = ?",
                    (session_id, int(message_seq)),
                )
                conn.commit()
                return cur.rowcount > 0
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def mark_messages_compacted(self, session_id: str, seqs: list[int]) -> int:
        if not seqs:
            return 0
        placeholders = ",".join("?" for _ in seqs)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    f"UPDATE messages SET compacted = 1 WHERE session_id = ? AND seq IN ({placeholders})",
                    [session_id, *[int(s) for s in seqs]],
                )
                conn.commit()
                return int(cur.rowcount)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def emit_event(
        self,
        session_id: str | None,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _now_iso()
        safe_payload = redact_obj(payload or {})
        payload_json = json.dumps(safe_payload, ensure_ascii=False, default=str)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "INSERT INTO events(session_id, type, payload_json, created_at) VALUES (?,?,?,?)",
                    (session_id, str(event_type), payload_json, now),
                )
                seq = cur.lastrowid
                row = conn.execute("SELECT * FROM events WHERE seq = ?", (seq,)).fetchone()
                conn.commit()
                return self._row_to_event(row)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def events_since(
        self,
        cursor: int = 0,
        session_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if session_id is not None:
                rows = conn.execute(
                    "SELECT * FROM events WHERE seq > ? AND session_id = ? ORDER BY seq ASC LIMIT ?",
                    (int(cursor), session_id, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                    (int(cursor), int(limit)),
                ).fetchall()
            return [self._row_to_event(r) for r in rows]
        finally:
            conn.close()

    def fork_session(
        self,
        session_id: str,
        up_to_seq: int | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        parent = self.get_session(session_id)
        if parent is None:
            raise ValueError(f"Session not found: {session_id}")
        new_id = "sess-" + uuid.uuid4().hex[:12]
        now = _now_iso()
        new_title = title if title is not None else f"fork:{parent.get('title') or session_id}"
        meta = dict(parent.get("meta") or {})
        meta["forked_from"] = session_id
        if up_to_seq is not None:
            meta["forked_up_to_seq"] = int(up_to_seq)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """INSERT INTO sessions(
                           id, title, model, provider, status, system_prompt,
                           created_at, updated_at, total_input_tokens,
                           total_cached_tokens, total_output_tokens, total_cost_usd,
                           context_tokens, context_window, meta_json
                       ) VALUES (?,?,?,?,?,?,?,?,0,0,0,NULL,0,?,?)""",
                    (
                        new_id,
                        new_title,
                        parent.get("model"),
                        parent.get("provider") or "openai-chat",
                        "active",
                        parent.get("system_prompt") or "",
                        now,
                        now,
                        parent.get("context_window"),
                        json.dumps(meta, ensure_ascii=False),
                    ),
                )
                if up_to_seq is not None:
                    rows = conn.execute(
                        "SELECT * FROM messages WHERE session_id = ? AND seq <= ? ORDER BY seq ASC",
                        (session_id, int(up_to_seq)),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM messages WHERE session_id = ? ORDER BY seq ASC",
                        (session_id,),
                    ).fetchall()
                for r in rows:
                    conn.execute(
                        """INSERT INTO messages(
                               session_id, role, content_json, tool_call_id, tool_name,
                               evicted, compacted, spill_path, created_at
                           ) VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            new_id,
                            r["role"],
                            r["content_json"],
                            r["tool_call_id"],
                            r["tool_name"],
                            r["evicted"],
                            r["compacted"],
                            r["spill_path"],
                            r["created_at"],
                        ),
                    )
                new_row = conn.execute("SELECT * FROM sessions WHERE id = ?", (new_id,)).fetchone()
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()
        self.emit_event(
            new_id,
            "session_forked",
            {"parent_session_id": session_id, "up_to_seq": up_to_seq, "copied_messages": len(rows)},
        )
        return self._row_to_session(new_row)

    def create_approval(
        self,
        session_id: str,
        tool_name: str,
        summary: str,
        command_preview: str = "",
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        aid = approval_id or ("apr-" + uuid.uuid4().hex[:12])
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """INSERT INTO approvals(
                           id, session_id, tool_name, summary, command_preview,
                           status, decision, created_at, resolved_at
                       ) VALUES (?,?,?,?,?,'pending',NULL,?,NULL)""",
                    (aid, session_id, str(tool_name), str(summary), str(command_preview), now),
                )
                row = conn.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
                conn.commit()
                return dict(row)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def resolve_approval(
        self,
        approval_id: str,
        decision: str,
        status: str | None = None,
    ) -> dict[str, Any]:
        dec = str(decision or "").strip().lower()
        if status is None:
            if dec in ("allow", "approve", "approved", "yes", "ok", "true"):
                norm_status = "approved"
            else:
                norm_status = "denied"
        else:
            norm_status = str(status)
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
                if row is None:
                    raise ValueError(f"Approval not found: {approval_id}")
                cur = conn.execute(
                    "UPDATE approvals SET status = ?, decision = ?, resolved_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (norm_status, dec, now, approval_id),
                )
                if cur.rowcount != 1:
                    latest = conn.execute(
                        "SELECT status FROM approvals WHERE id = ?", (approval_id,)
                    ).fetchone()
                    cur_status = latest["status"] if latest is not None else row["status"]
                    raise RuntimeError(
                        f"Approval {approval_id} is already resolved (status={cur_status})"
                    )
                updated = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
                conn.commit()
                return dict(updated)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def wait_approval(
        self,
        approval_id: str,
        timeout: float = 300.0,
        poll_interval: float = 0.05,
        cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + float(timeout)
        while True:
            rec = self.get_approval(approval_id)
            if rec is None:
                raise ValueError(f"Approval not found: {approval_id}")
            if rec["status"] != "pending":
                return rec
            if cancel is not None and cancel.is_set():
                try:
                    return self.resolve_approval(approval_id, "cancelled", status="cancelled")
                except RuntimeError:
                    latest = self.get_approval(approval_id)
                    if latest is None:
                        raise ValueError(f"Approval not found: {approval_id}")
                    return latest
            if time.monotonic() >= deadline:
                try:
                    return self.resolve_approval(approval_id, "timeout", status="timeout")
                except RuntimeError:
                    latest = self.get_approval(approval_id)
                    if latest is None:
                        raise ValueError(f"Approval not found: {approval_id}")
                    return latest
            time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))

    def update_usage(
        self,
        session_id: str,
        input_tokens: int | None = 0,
        cached_tokens: int | None = 0,
        output_tokens: int | None = 0,
        cost_usd: float | None = None,
        context_tokens: int | None = None,
        context_window: int | None = None,
    ) -> dict[str, Any]:
        now = _now_iso()
        inp = int(input_tokens or 0)
        cac = int(cached_tokens or 0)
        out = int(output_tokens or 0)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
                if row is None:
                    raise ValueError(f"Session not found: {session_id}")
                new_cost = row["total_cost_usd"]
                if cost_usd is not None:
                    new_cost = float(new_cost or 0.0) + float(cost_usd)
                new_ctx = context_tokens if context_tokens is not None else row["context_tokens"]
                new_win = context_window if context_window is not None else row["context_window"]
                conn.execute(
                    """UPDATE sessions
                       SET total_input_tokens = total_input_tokens + ?,
                           total_cached_tokens = total_cached_tokens + ?,
                           total_output_tokens = total_output_tokens + ?,
                           total_cost_usd = ?,
                           context_tokens = ?,
                           context_window = ?,
                           updated_at = ?
                       WHERE id = ?""",
                    (inp, cac, out, new_cost, new_ctx, new_win, now, session_id),
                )
                updated = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
                conn.commit()
                return self._row_to_session(updated)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()
