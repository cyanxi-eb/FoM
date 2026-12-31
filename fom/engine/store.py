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

from fom.protocol.trust import TrustLevel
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

    def reconcile_orphans(
        self,
        active_session_ids: set[str] | None = None,
        *,
        apply: bool = True,
    ) -> dict[str, Any]:
        """Detect (and optionally repair) orphaned runs and unclosed tool calls.

        Never marks orphaned runs as ``done`` or ``error`` and never deletes history.
        """
        active_set = {str(s) for s in (active_session_ids or ()) if s}
        conn = self._get_conn()
        sessions = [_row_to_session(r) for r in conn.execute("SELECT * FROM sessions ORDER BY created_at ASC, id ASC").fetchall()]

        runs_dir = self.root / ".fom" / "runs"
        running_run_files: dict[str, list[Path]] = {}
        unscoped_run_files: list[Path] = []
        if runs_dir.is_dir():
            for rp in sorted(runs_dir.glob("*.json")):
                try:
                    data = json.loads(rp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict) or data.get("status") != "running":
                    continue
                rsid = data.get("session_id")
                if rsid and str(rsid) in active_set:
                    continue
                if rsid:
                    running_run_files.setdefault(str(rsid), []).append(rp)
                else:
                    unscoped_run_files.append(rp)

        orphaned_runs = 0
        orphaned_tool_calls = 0
        repaired = 0
        details: list[dict[str, Any]] = []
        seen_session_ids: set[str] = set()

        def _mark_run_file_interrupted(rp: Path, now_ts: str) -> bool:
            try:
                data = json.loads(rp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            if not isinstance(data, dict) or data.get("status") != "running":
                return False
            data["status"] = "interrupted"
            data.setdefault("finished_at", now_ts)
            data["interrupted_at"] = now_ts
            db.atomic_write_json(rp, data, indent=2)
            return True

        for sess in sessions:
            sid = str(sess["id"])
            seen_session_ids.add(sid)
            if sid in active_set:
                continue

            ev_rows = conn.execute(
                "SELECT * FROM events WHERE session_id = ? ORDER BY seq ASC", (sid,)
            ).fetchall()
            events = [_row_to_event(r) for r in ev_rows]

            starts = sum(1 for e in events if e["type"] == "session_start")
            ends = sum(1 for e in events if e["type"] == "run_end")
            prev_status = str(sess.get("status") or "")
            matched_run_files = list(running_run_files.get(sid, ()))
            is_orphan_run = (starts > ends) or (prev_status == "running") or bool(matched_run_files)

            # 1) Detect dangling tool_start events without matching tool_end.
            open_event_tools: list[dict[str, Any]] = []
            closed_event_call_ids: set[str] = set()
            for ev in events:
                etype = ev["type"]
                pl = ev.get("payload") or {}
                cid = str(pl.get("call_id") or "")
                tname = str(pl.get("name") or "")
                if etype == "tool_start":
                    open_event_tools.append({"call_id": cid, "name": tname, "seq": ev["seq"]})
                elif etype == "tool_end":
                    if cid:
                        closed_event_call_ids.add(cid)
                        for i, item in enumerate(open_event_tools):
                            if item["call_id"] == cid:
                                open_event_tools.pop(i)
                                break
                    else:
                        for i, item in enumerate(open_event_tools):
                            if item["name"] == tname:
                                open_event_tools.pop(i)
                                break

            # 2) Detect trailing assistant message with unclosed tool_calls.
            active_msgs = self.get_active_messages(sid)
            answered_msg_call_ids: set[str] = set()
            unclosed_msg_tools: list[dict[str, str]] = []
            last_asst_tc_idx = -1
            for idx, msg in enumerate(active_msgs):
                if msg.get("role") == "assistant" and msg.get("tool_calls"):
                    last_asst_tc_idx = idx
            if last_asst_tc_idx >= 0:
                for msg in active_msgs[last_asst_tc_idx + 1 :]:
                    if msg.get("role") == "tool" and msg.get("tool_call_id"):
                        answered_msg_call_ids.add(str(msg["tool_call_id"]))
                for tc in active_msgs[last_asst_tc_idx].get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    cid = str(tc.get("id") or "")
                    tname = str(tc.get("name") or "")
                    if cid and cid in answered_msg_call_ids:
                        continue
                    unclosed_msg_tools.append({"call_id": cid, "name": tname})

            # Combine and deduplicate orphan tool calls while preserving source needs.
            all_tool_msg_ids = {
                str(m.get("tool_call_id"))
                for m in active_msgs
                if m.get("role") == "tool" and m.get("tool_call_id")
            }
            orphan_tcs: list[dict[str, Any]] = []
            seen_tc_keys: set[tuple[str, str]] = set()
            for item in unclosed_msg_tools:
                key = (item["call_id"], item["name"]) if not item["call_id"] else (item["call_id"], "")
                if key not in seen_tc_keys:
                    seen_tc_keys.add(key)
                    orphan_tcs.append(
                        {
                            "call_id": item["call_id"],
                            "name": item["name"],
                            "needs_msg": True,
                            "needs_event": (not item["call_id"]) or (item["call_id"] not in closed_event_call_ids),
                        }
                    )
            for item in open_event_tools:
                key = (item["call_id"], item["name"]) if not item["call_id"] else (item["call_id"], "")
                if key not in seen_tc_keys:
                    seen_tc_keys.add(key)
                    orphan_tcs.append(
                        {
                            "call_id": item["call_id"],
                            "name": item["name"],
                            "needs_msg": (not item["call_id"]) or (item["call_id"] not in all_tool_msg_ids),
                            "needs_event": True,
                        }
                    )
                else:
                    for existing_tc in orphan_tcs:
                        ekey = (existing_tc["call_id"], existing_tc["name"]) if not existing_tc["call_id"] else (existing_tc["call_id"], "")
                        if ekey == key:
                            existing_tc["needs_event"] = True
                            break

            if not is_orphan_run and not orphan_tcs:
                continue

            if is_orphan_run:
                orphaned_runs += 1
            orphaned_tool_calls += len(orphan_tcs)

            repaired_this = False
            touched_run_files: list[str] = []
            if apply:
                now_ts = db.now_iso()
                for tc in orphan_tcs:
                    cid = tc["call_id"]
                    tname = tc["name"]
                    if tc["needs_msg"]:
                        self.append_message(
                            sid,
                            role="tool",
                            content="[interrupted: orphan tool_call]",
                            tool_call_id=cid or None,
                            tool_name=tname or None,
                            origin="system",
                            trust_level=int(TrustLevel.LOCAL_VERIFIED),
                        )
                    if tc["needs_event"]:
                        self.emit_event(
                            sid,
                            "tool_end",
                            {
                                "name": tname,
                                "call_id": cid,
                                "ok": False,
                                "status": "orphan",
                                "reconciled": True,
                            },
                        )

                missing_ends = max(0, starts - ends)
                if missing_ends == 0 and (is_orphan_run or orphan_tcs):
                    missing_ends = 1
                for _ in range(missing_ends):
                    self.emit_event(
                        sid,
                        "run_end",
                        {
                            "status": "interrupted",
                            "reason": "orphan_reconciled",
                            "orphaned_tool_calls": len(orphan_tcs),
                        },
                    )
                self.update_session(sid, status="interrupted")

                for rp in matched_run_files:
                    if _mark_run_file_interrupted(rp, now_ts):
                        touched_run_files.append(str(rp))
                repaired += 1
                repaired_this = True
            else:
                touched_run_files = [str(rp) for rp in matched_run_files]

            details.append(
                {
                    "session_id": sid,
                    "orphaned_run": is_orphan_run,
                    "orphaned_tool_calls": [
                        {"call_id": tc["call_id"], "name": tc["name"]} for tc in orphan_tcs
                    ],
                    "previous_status": prev_status,
                    "new_status": "interrupted" if apply else prev_status,
                    "repaired": repaired_this,
                    "run_files": touched_run_files,
                }
            )

        # Handle running .fom/runs/*.json files whose session_id is absent from sessions table.
        orphan_file_groups: list[tuple[str | None, list[Path]]] = [
            (rsid, paths)
            for rsid, paths in running_run_files.items()
            if rsid not in seen_session_ids and rsid not in active_set
        ]
        if unscoped_run_files:
            orphan_file_groups.append((None, unscoped_run_files))

        for rsid, paths in orphan_file_groups:
            orphaned_runs += len(paths)
            touched: list[str] = []
            repaired_this = False
            if apply:
                now_ts = db.now_iso()
                for rp in paths:
                    if _mark_run_file_interrupted(rp, now_ts):
                        touched.append(str(rp))
                if touched:
                    repaired += len(touched)
                    repaired_this = True
            else:
                touched = [str(rp) for rp in paths]
            details.append(
                {
                    "session_id": rsid,
                    "orphaned_run": True,
                    "orphaned_tool_calls": [],
                    "previous_status": "running",
                    "new_status": "interrupted" if apply else "running",
                    "repaired": repaired_this,
                    "run_files": touched,
                }
            )

        return {
            "orphaned_runs": orphaned_runs,
            "orphaned_tool_calls": orphaned_tool_calls,
            "repaired": repaired,
            "details": details,
        }
