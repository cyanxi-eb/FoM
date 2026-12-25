"""FoM state module: durable control tasks and workspace databases.

Stores control state in ``<root>/.fom/control.sqlite3`` and workspace SQL in
``<root>/.fom/workspace/{private,shared}.sqlite3`` with a SQLite authorizer
denying ATTACH/DETACH and unsafe PRAGMAs.
"""

from __future__ import annotations

import argparse
import getpass
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fom.runtime import db

_CLAIMABLE = ("pending", "needs_revision")
_ACTIVE_FOR_PAUSE = ("pending", "claimed", "needs_revision")
_CANCELLABLE = ("pending", "claimed", "submitted", "needs_revision", "paused")
_SCHEMA_VERSION = 1
_TX_LOCAL = threading.local()

_SQLITE_ATTACH = getattr(sqlite3, "SQLITE_ATTACH", 24)
_SQLITE_DETACH = getattr(sqlite3, "SQLITE_DETACH", 25)
_SQLITE_PRAGMA = getattr(sqlite3, "SQLITE_PRAGMA", 19)
_SQLITE_DENY = getattr(sqlite3, "SQLITE_DENY", 1)
_SQLITE_OK = getattr(sqlite3, "SQLITE_OK", 0)

_SPACE_FILES = {
    "private": ("workspace", "private.sqlite3"),
    "shared": ("workspace", "shared.sqlite3"),
    "project": ("workspace", "shared.sqlite3"),
}
_FORBIDDEN_PRAGMAS = {"writable_schema", "temp_store_directory", "data_store_directory", "trusted_schema"}

_CONTROL_SCHEMA = """CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
    input_version TEXT NOT NULL DEFAULT '1', source_refs TEXT NOT NULL DEFAULT '[]', handoff TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '', revision_note TEXT NOT NULL DEFAULT '',
    owner TEXT, claim_token TEXT, lease_until REAL, pause_reason TEXT NOT NULL DEFAULT '', paused_from TEXT,
    verified_by TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, claimed_at TEXT, submitted_at TEXT,
    verified_at TEXT, parent_id TEXT, depends_on TEXT NOT NULL DEFAULT '[]', verifier_spec TEXT NOT NULL DEFAULT '{}',
    budget_usd REAL, heartbeat_at TEXT);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE TABLE IF NOT EXISTS task_events (seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    at TEXT NOT NULL, event TEXT NOT NULL, actor TEXT, detail TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, seq);"""
_TASK_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("parent_id", "TEXT"), ("depends_on", "TEXT NOT NULL DEFAULT '[]'"),
    ("verifier_spec", "TEXT NOT NULL DEFAULT '{}'"), ("budget_usd", "REAL"), ("heartbeat_at", "TEXT"),
)
_HANDOFF_SCHEMA = """CREATE TABLE IF NOT EXISTS handoff_refs (
    object_name TEXT PRIMARY KEY, read_hint TEXT NOT NULL, input_version TEXT NOT NULL,
    created_by_model TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
    source_refs TEXT NOT NULL DEFAULT '[]', updated_at TEXT NOT NULL);"""

_now_iso = db.now_iso


# ---------------------------------------------------------------------------
# Helpers & connection lifecycle
# ---------------------------------------------------------------------------

def _default_actor() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    return user or os.environ.get("USERNAME") or os.environ.get("USER") or "local"


def _root_path(root: Any) -> Path:
    if root is None:
        raise ValueError("root is required")
    p = Path(root)
    return p if p.is_absolute() else p.resolve()


def _fom_dir(root: Any) -> Path:
    return _root_path(root) / ".fom"


def _control_path(root: Any) -> Path:
    return _fom_dir(root) / "control.sqlite3"


def _space_key(space: str | None) -> str:
    key = (space or "private").strip().lower()
    if key not in _SPACE_FILES:
        raise ValueError(f"unknown workspace space {space!r}; expected 'private' or 'shared'")
    return key


def _space_path(root: Any, space: str) -> Path:
    subdir, filename = _SPACE_FILES[_space_key(space)]
    return _fom_dir(root) / subdir / filename


def _migrate_control(conn: sqlite3.Connection) -> None:
    """Idempotently add v0.5 columns to legacy control.sqlite3 databases."""
    rows = conn.execute("PRAGMA table_info(tasks)").fetchall()
    if not rows:
        return
    existing = {r[1] for r in rows}
    for col, col_def in _TASK_MIGRATION_COLUMNS:
        if col in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_def}")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id)")


def _ensure_control(cpath: Path, conn: sqlite3.Connection) -> None:
    """Run control DDL/migration once per inode, with ``user_version`` fallback."""
    if not db.needs_init(cpath, "control") and conn.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
        return
    conn.executescript(_CONTROL_SCHEMA)
    _migrate_control(conn)
    conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    if conn.in_transaction:
        conn.commit()
    db.mark_initialized(cpath, "control")


@contextmanager
def _control_conn(root: Any) -> Iterator[sqlite3.Connection]:
    cpath = _control_path(root)
    if not cpath.exists():
        init(root)
    with db.use_conn(cpath, foreign_keys=True, wal=True, synchronous="NORMAL") as conn:
        _ensure_control(cpath, conn)
        yield conn


@contextmanager
def _control_tx(root: Any) -> Iterator[sqlite3.Connection]:
    """Transaction context supporting nested savepoints when pooled."""
    with _control_conn(root) as conn:
        if conn.in_transaction:
            depth = getattr(_TX_LOCAL, "depth", 0) + 1
            _TX_LOCAL.depth = depth
            sp = f"_fom_sp_{depth}"
            conn.execute(f"SAVEPOINT {sp}")
            try:
                yield conn
                conn.execute(f"RELEASE SAVEPOINT {sp}")
            except Exception:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                raise
            finally:
                _TX_LOCAL.depth = depth - 1
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            if conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def _connect_control(root: Any) -> sqlite3.Connection:
    """Standalone control connection retained for external callers (e.g. verifier)."""
    cpath = _control_path(root)
    if not cpath.exists():
        init(root)
    conn = sqlite3.connect(str(cpath), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    _ensure_control(cpath, conn)
    return conn


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


@contextmanager
def _workspace_conn(db_path: Path, *, row_factory: Any = None) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.set_authorizer(_workspace_authorizer)
    if row_factory is not None:
        conn.row_factory = row_factory
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        yield conn
    finally:
        conn.close()


def _clean_str(value: Any, field: str, *, allow_empty: bool = True) -> str:
    if value is None:
        if allow_empty:
            return ""
        raise ValueError(f"{field} is required")
    text = (value if isinstance(value, str) else str(value)).strip()
    if not text and not allow_empty:
        raise ValueError(f"{field} is required")
    return text


def _clean_refs(refs: Iterable[str] | None) -> list[str]:
    result: list[str] = []
    for ref in refs or ():
        r = _clean_str(ref, "source reference", allow_empty=False)
        if r not in result:
            result.append(r)
    return result


def _load_refs(raw: Any) -> list[str]:
    try:
        data = json.loads(raw) if raw else []
    except Exception:
        return []
    return [str(x) for x in data] if isinstance(data, list) else []


def _load_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _clean_positive(value: Any, field: str) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a positive number")
    if not (num > 0) or num == float("inf"):
        raise ValueError(f"{field} must be a positive number")
    return num


def _clean_spec(spec: dict[str, Any] | None) -> dict[str, Any]:
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise ValueError("verifier_spec must be a dict")
    json.dumps(spec, ensure_ascii=False)
    return dict(spec)


def _clean_budget(value: Any) -> float | None:
    if value is None:
        return None
    try:
        budget = float(value)
    except (TypeError, ValueError):
        raise ValueError("budget_usd must be a non-negative number")
    if budget < 0 or budget != budget or budget == float("inf"):
        raise ValueError("budget_usd must be a non-negative finite number")
    return budget


def _task_dict(row: sqlite3.Row, expose_token: bool = False) -> dict[str, Any]:
    d = dict(row)
    if not expose_token:
        d["claim_token"] = None
    d["source_refs"] = _load_refs(d.get("source_refs"))
    d["depends_on"] = _load_refs(d.get("depends_on"))
    d["verifier_spec"] = _load_json_dict(d.get("verifier_spec"))
    return d


def _event_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["detail"] = _load_json_dict(d.get("detail"))
    return d


def _add_event(
    conn: sqlite3.Connection, task_id: str, event: str, actor: str, detail: dict[str, Any] | None = None
) -> None:
    conn.execute(
        "INSERT INTO task_events(task_id, at, event, actor, detail) VALUES (?,?,?,?,?)",
        (task_id, _now_iso(), event, actor, json.dumps(detail or {}, ensure_ascii=False)),
    )


def _fetch_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"task not found: {task_id}")
    return row


def _check_claim_token(row: sqlite3.Row, task_id: str, token: str) -> None:
    current = row["claim_token"] or ""
    if not current or not hmac.compare_digest(current, token):
        raise RuntimeError(f"invalid claim token for task {task_id}")


def _detect_dep_cycle(edges: dict[str, list[str]]) -> list[str] | None:
    color: dict[str, int] = {}
    stack: list[str] = []
    pos: dict[str, int] = {}

    def dfs(u: str) -> list[str] | None:
        color[u], pos[u] = 1, len(stack)
        stack.append(u)
        for v in edges.get(u, ()):
            st = color.get(v, 0)
            if st == 1:
                return stack[pos[v] :] + [v]
            if st == 0 and v in edges and (found := dfs(v)) is not None:
                return found
        stack.pop()
        del pos[u]
        color[u] = 2
        return None

    for node in edges:
        if color.get(node, 0) == 0 and (cycle := dfs(node)) is not None:
            return cycle
    return None


# ---------------------------------------------------------------------------
# Public API: control tasks
# ---------------------------------------------------------------------------

def init(root: Any) -> dict[str, Any]:
    """Create the FoM state layout under ``root/.fom`` idempotently."""
    base = _root_path(root)
    fom = base / ".fom"
    workspace = fom / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    cpath = fom / "control.sqlite3"
    with db.use_conn(cpath, foreign_keys=True, wal=True, synchronous="NORMAL") as conn:
        _ensure_control(cpath, conn)
    return {
        "root": str(base), "fom": str(fom), "control": str(cpath),
        "spaces": {"private": str(workspace / "private.sqlite3"), "shared": str(workspace / "shared.sqlite3")},
    }


def _insert_task(
    conn: sqlite3.Connection, title: str, description: str = "", source_refs: Iterable[str] | None = None,
    input_version: str = "1", parent_id: str | None = None, depends_on: Iterable[str] | None = None,
    verifier_spec: dict[str, Any] | None = None, budget_usd: float | None = None, validate_deps: bool = True,
    *, actor: str | None = None,
) -> dict[str, Any]:
    title = _clean_str(title, "title", allow_empty=False)
    description = _clean_str(description, "description")
    input_version = _clean_str(input_version, "input_version", allow_empty=False)
    refs = _clean_refs(source_refs)
    clean_parent = _clean_str(parent_id, "parent_id") or None if parent_id is not None else None
    deps = _clean_refs(depends_on)
    spec = _clean_spec(verifier_spec)
    budget = _clean_budget(budget_usd)
    task_id = "task-" + uuid.uuid4().hex[:12]
    if task_id in deps:
        raise ValueError(f"task {task_id} cannot depend on itself")
    if validate_deps and deps:
        rows = conn.execute("SELECT id, depends_on FROM tasks").fetchall()
        ids = {r["id"] for r in rows}
        edges = {r["id"]: [d for d in _load_refs(r["depends_on"]) if d in ids or d == task_id] for r in rows}
        edges[task_id] = [d for d in deps if d in ids or d == task_id]
        if (cycle := _detect_dep_cycle(edges)) is not None:
            raise ValueError(f"dependency cycle detected: {' -> '.join(cycle)}")
    now = _now_iso()
    conn.execute(
        "INSERT INTO tasks(id, title, description, status, input_version, source_refs, "
        "parent_id, depends_on, verifier_spec, budget_usd, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (task_id, title, description, "pending", input_version, json.dumps(refs, ensure_ascii=False),
         clean_parent, json.dumps(deps, ensure_ascii=False), json.dumps(spec, ensure_ascii=False),
         budget, now, now),
    )
    detail = {"input_version": input_version}
    for k, v in (("parent_id", clean_parent), ("depends_on", deps), ("verifier_spec", spec), ("budget_usd", budget)):
        if v is not None and v not in ([], {}):
            detail[k] = v
    _add_event(conn, task_id, "created", actor or _default_actor(), detail)
    return _task_dict(_fetch_task(conn, task_id))


def task_new(
    root: Any, title: str, description: str = "", source_refs: Iterable[str] | None = None,
    input_version: str = "1", parent_id: str | None = None, depends_on: Iterable[str] | None = None,
    verifier_spec: dict[str, Any] | None = None, budget_usd: float | None = None, validate_deps: bool = True,
) -> dict[str, Any]:
    with _control_tx(root) as conn:
        return _insert_task(
            conn, title, description=description, source_refs=source_refs, input_version=input_version,
            parent_id=parent_id, depends_on=depends_on, verifier_spec=verifier_spec,
            budget_usd=budget_usd, validate_deps=validate_deps,
        )


def task_list(root: Any, status: str | None = None) -> list[dict[str, Any]]:
    with _control_conn(root) as conn:
        if status:
            st = _clean_str(status, "status", allow_empty=False).lower()
            rows = conn.execute("SELECT * FROM tasks WHERE status = ? ORDER BY created_at, rowid", (st,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tasks ORDER BY created_at, rowid").fetchall()
        return [_task_dict(r) for r in rows]


def task_show(root: Any, task_id: str) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    with _control_conn(root) as conn:
        row = _fetch_task(conn, task_id)
        events = conn.execute(
            "SELECT seq, task_id, at, event, actor, detail FROM task_events WHERE task_id = ? ORDER BY seq",
            (task_id,),
        ).fetchall()
        result = _task_dict(row)
        result["history"] = [_event_dict(e) for e in events]
        return result


def task_claim(root: Any, task_id: str, owner: str | None = None, lease_seconds: int | float = 3600) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    owner = _clean_str(owner, "owner") or _default_actor()
    lease_sec = _clean_positive(lease_seconds, "lease_seconds")
    with _control_tx(root) as conn:
        row = _fetch_task(conn, task_id)
        now_ts, now = time.time(), _now_iso()
        status, old_lease = row["status"], row["lease_until"]
        if not (status in _CLAIMABLE or (status == "claimed" and (old_lease is None or float(old_lease) <= now_ts))):
            raise RuntimeError(f"task {task_id} is not claimable (status={status})")
        deps = _load_refs(row["depends_on"] if "depends_on" in row.keys() else "[]")
        if deps:
            unverified = []
            for dep in deps:
                dep_row = conn.execute("SELECT status FROM tasks WHERE id = ?", (dep,)).fetchone()
                if dep_row is None:
                    unverified.append(f"{dep}(missing)")
                elif dep_row["status"] != "verified":
                    unverified.append(f"{dep}({dep_row['status']})")
            if unverified:
                raise RuntimeError(f"dependencies not verified: {', '.join(unverified)}")
        # Hex token avoids leading "-" (argparse option collision).
        token, new_lease = secrets.token_hex(24), now_ts + lease_sec
        cur = conn.execute(
            "UPDATE tasks SET status='claimed', owner=?, claim_token=?, lease_until=?, "
            "claimed_at=?, heartbeat_at=?, updated_at=? "
            "WHERE id=? AND status=? AND IFNULL(claim_token,'')=? AND IFNULL(lease_until,0)=?",
            (owner, token, new_lease, now, now, now, task_id, status,
             row["claim_token"] or "", old_lease if old_lease is not None else 0),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} claim race lost")
        _add_event(conn, task_id, "claimed", owner, {"lease_until": new_lease, "previous_status": status})
        out = _task_dict(_fetch_task(conn, task_id), expose_token=True)
        out["token"] = token
        return out


def task_submit(
    root: Any, task_id: str, token: str, handoff: str, result: str | None = None,
    source_refs: Iterable[str] | None = None, input_version: str | None = None,
) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    token = _clean_str(token, "token", allow_empty=False)
    handoff = _clean_str(handoff, "handoff", allow_empty=False)
    extra_refs = _clean_refs(source_refs)
    with _control_tx(root) as conn:
        row = _fetch_task(conn, task_id)
        if row["status"] != "claimed":
            raise RuntimeError(f"task {task_id} is not claimed (status={row['status']})")
        _check_claim_token(row, task_id, token)
        if row["lease_until"] is None or float(row["lease_until"]) <= time.time():
            raise RuntimeError(f"claim lease expired for task {task_id}")
        if input_version is not None:
            expected = _clean_str(input_version, "input_version", allow_empty=False)
            if expected != row["input_version"]:
                raise RuntimeError(
                    f"input version mismatch for task {task_id}: expected {row['input_version']!r}, got {expected!r}"
                )
        existing = _load_refs(row["source_refs"])
        refs = existing + [r for r in extra_refs if r not in existing]
        if not refs:
            raise ValueError("at least one source reference is required to submit")
        result_text = row["result"] if result is None else _clean_str(result, "result")
        now = _now_iso()
        cur = conn.execute(
            "UPDATE tasks SET status='submitted', handoff=?, result=?, source_refs=?, "
            "claim_token=NULL, lease_until=NULL, submitted_at=?, updated_at=?, revision_note='' "
            "WHERE id=? AND status='claimed' AND claim_token=?",
            (handoff, result_text, json.dumps(refs, ensure_ascii=False), now, now, task_id, token),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} submit race lost")
        _add_event(conn, task_id, "submitted", row["owner"] or _default_actor(), {"handoff": handoff, "source_refs": refs})
        return _task_dict(_fetch_task(conn, task_id))


def task_verify(
    root: Any, task_id: str, evidence: str, verifier: str | None = None, reject: bool = False
) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    evidence = _clean_str(evidence, "evidence", allow_empty=False)
    verifier = _clean_str(verifier, "verifier") or _default_actor()
    with _control_tx(root) as conn:
        row = _fetch_task(conn, task_id)
        if row["status"] != "submitted":
            raise RuntimeError(f"task {task_id} is not awaiting verification (status={row['status']})")
        now = _now_iso()
        if reject:
            cur = conn.execute(
                "UPDATE tasks SET status='needs_revision', revision_note=?, verified_by=?, "
                "verified_at=NULL, updated_at=? WHERE id=? AND status='submitted'",
                (evidence, verifier, now, task_id),
            )
            event = "revision_requested"
        else:
            if not _clean_str(row["handoff"], "handoff"):
                raise ValueError("cannot verify task without handoff")
            if not _load_refs(row["source_refs"]):
                raise ValueError("cannot verify task without source references")
            cur = conn.execute(
                "UPDATE tasks SET status='verified', evidence=?, verified_by=?, "
                "verified_at=?, updated_at=? WHERE id=? AND status='submitted'",
                (evidence, verifier, now, now, task_id),
            )
            event = "verified"
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} verify race lost")
        _add_event(conn, task_id, event, verifier, {"evidence": evidence})
        return _task_dict(_fetch_task(conn, task_id))


def task_pause(
    root: Any, task_id: str, reason: str = "", token: str | None = None,
    force: bool = False, require_token: bool = False,
) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    reason = _clean_str(reason, "reason")
    with _control_tx(root) as conn:
        row = _fetch_task(conn, task_id)
        status = row["status"]
        if status not in _ACTIVE_FOR_PAUSE:
            raise RuntimeError(f"task {task_id} cannot be paused (status={status})")
        if status == "claimed":
            lease_active = row["lease_until"] is not None and float(row["lease_until"]) > time.time()
            if token is not None:
                clean_tok = _clean_str(token, "token", allow_empty=False)
                if not force:
                    _check_claim_token(row, task_id, clean_tok)
            elif require_token and lease_active and not force:
                raise RuntimeError(f"task {task_id} is actively claimed; pass valid token or force=True to pause")
        cur = conn.execute(
            "UPDATE tasks SET status='paused', paused_from=?, pause_reason=?, "
            "claim_token=NULL, lease_until=NULL, updated_at=? WHERE id=? AND status=?",
            (status, reason, _now_iso(), task_id, status),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} pause race lost")
        detail: dict[str, Any] = {"reason": reason, "from": status}
        if force:
            detail["force"] = True
        _add_event(conn, task_id, "paused", _default_actor(), detail)
        return _task_dict(_fetch_task(conn, task_id))


def task_resume(root: Any, task_id: str) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    with _control_tx(root) as conn:
        row = _fetch_task(conn, task_id)
        if row["status"] != "paused":
            raise RuntimeError(f"task {task_id} is not paused (status={row['status']})")
        previous = row["paused_from"] or "pending"
        target = "needs_revision" if previous == "needs_revision" else "pending"
        cur = conn.execute(
            "UPDATE tasks SET status=?, paused_from=NULL, pause_reason='', "
            "claim_token=NULL, lease_until=NULL, owner=NULL, updated_at=? WHERE id=? AND status='paused'",
            (target, _now_iso(), task_id),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} resume race lost")
        _add_event(conn, task_id, "resumed", _default_actor(), {"previous_status": previous, "restored_status": target})
        return _task_dict(_fetch_task(conn, task_id))


def task_cancel(root: Any, task_id: str, reason: str = "", force: bool = False) -> dict[str, Any]:
    """Cancel a task, clearing any active claim token and lease."""
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    reason = _clean_str(reason, "reason")
    with _control_tx(root) as conn:
        row = _fetch_task(conn, task_id)
        status = row["status"]
        if status == "cancelled":
            raise RuntimeError(f"task {task_id} is already cancelled")
        if status == "verified":
            if not force:
                raise RuntimeError(f"task {task_id} is verified; pass force=True to cancel")
        elif status not in _CANCELLABLE:
            raise RuntimeError(f"task {task_id} cannot be cancelled (status={status})")
        cur = conn.execute(
            "UPDATE tasks SET status='cancelled', claim_token=NULL, lease_until=NULL, "
            "paused_from=NULL, updated_at=? WHERE id=? AND status=?",
            (_now_iso(), task_id, status),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} cancel race lost")
        _add_event(conn, task_id, "cancelled", _default_actor(), {"reason": reason, "from": status, "force": bool(force)})
        return _task_dict(_fetch_task(conn, task_id))


def task_renew(root: Any, task_id: str, token: str, extend_seconds: int | float = 300) -> dict[str, Any]:
    """Extend a valid, unexpired claim lease and update ``heartbeat_at``."""
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    token = _clean_str(token, "token", allow_empty=False)
    extend = _clean_positive(extend_seconds, "extend_seconds")
    with _control_tx(root) as conn:
        row = _fetch_task(conn, task_id)
        if row["status"] != "claimed":
            raise RuntimeError(f"task {task_id} is not claimed (status={row['status']})")
        _check_claim_token(row, task_id, token)
        now_ts, old_lease = time.time(), row["lease_until"]
        if old_lease is None or float(old_lease) <= now_ts:
            raise RuntimeError(f"claim lease expired for task {task_id}")
        new_lease, now = max(float(old_lease), now_ts) + extend, _now_iso()
        cur = conn.execute(
            "UPDATE tasks SET lease_until=?, heartbeat_at=?, updated_at=? "
            "WHERE id=? AND status='claimed' AND claim_token=?",
            (new_lease, now, now, task_id, token),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} renew race lost")
        _add_event(conn, task_id, "renewed", row["owner"] or _default_actor(),
                   {"lease_until": new_lease, "extend_seconds": extend, "heartbeat_at": now})
        return _task_dict(_fetch_task(conn, task_id))


# ---------------------------------------------------------------------------
# Workspace handoff refs & SQL
# ---------------------------------------------------------------------------

def _workspace_authorizer(action, arg1, arg2, dbname, trigger):
    if action in (_SQLITE_ATTACH, _SQLITE_DETACH):
        return _SQLITE_DENY
    if action == _SQLITE_PRAGMA and (arg1 or "").lower() in _FORBIDDEN_PRAGMAS:
        return _SQLITE_DENY
    return _SQLITE_OK


def _handoff_row(row: sqlite3.Row, norm_space: str) -> dict[str, Any]:
    out = dict(row)
    out["source_refs"] = _load_refs(out.get("source_refs"))
    out["space"] = norm_space
    return out


def publish_handoff_ref(
    root: Any, object_name: str, read_hint: str, input_version: str = "1",
    space: str = "shared", created_by_model: str = "", source_refs: Iterable[str] | None = None,
    status: str = "active",
) -> dict[str, Any]:
    """Publish or update a handoff pointer inside a workspace database."""
    obj = _clean_str(object_name, "object_name", allow_empty=False)
    hint = _clean_str(read_hint, "read_hint", allow_empty=False)
    ver = _clean_str(input_version, "input_version", allow_empty=False)
    model = _clean_str(created_by_model, "created_by_model")
    st = _clean_str(status, "status", allow_empty=False)
    refs = _clean_refs(source_refs)
    key = _space_key(space)
    norm_space = "shared" if key == "project" else key
    with _workspace_conn(_space_path(root, key), row_factory=sqlite3.Row) as conn:
        conn.execute(_HANDOFF_SCHEMA)
        conn.execute(
            "INSERT INTO handoff_refs(object_name, read_hint, input_version, created_by_model, status, source_refs, updated_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(object_name) DO UPDATE SET read_hint=excluded.read_hint, "
            "input_version=excluded.input_version, created_by_model=excluded.created_by_model, "
            "status=excluded.status, source_refs=excluded.source_refs, updated_at=excluded.updated_at",
            (obj, hint, ver, model, st, json.dumps(refs, ensure_ascii=False), _now_iso()),
        )
        return _handoff_row(conn.execute("SELECT * FROM handoff_refs WHERE object_name = ?", (obj,)).fetchone(), norm_space)


def list_handoff_refs(root: Any, space: str = "shared", status: str | None = None) -> list[dict[str, Any]]:
    """List published handoff pointers from a workspace database."""
    key = _space_key(space)
    norm_space = "shared" if key == "project" else key
    db_path = _space_path(root, key)
    if not db_path.exists():
        return []
    with _workspace_conn(db_path, row_factory=sqlite3.Row) as conn:
        conn.execute(_HANDOFF_SCHEMA)
        if status:
            rows = conn.execute(
                "SELECT * FROM handoff_refs WHERE LOWER(status)=LOWER(?) ORDER BY updated_at DESC, object_name ASC",
                (_clean_str(status, "status", allow_empty=False),),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM handoff_refs ORDER BY updated_at DESC, object_name ASC").fetchall()
        return [_handoff_row(r, norm_space) for r in rows]


def _has_sql_code(statement: str) -> bool:
    no_comments = re.sub(r"--[^\n]*", " ", re.sub(r"/\*.*?\*/", " ", statement, flags=re.S))
    return bool(no_comments.strip().strip(";").strip())


def _split_sql(script: str) -> list[str]:
    stmts, buf = [], ""
    for ch in script:
        buf += ch
        if ch == ";" and sqlite3.complete_statement(buf):
            if _has_sql_code(s := buf.strip()):
                stmts.append(s)
            buf = ""
    if _has_sql_code(tail := buf.strip()):
        stmts.append(tail)
    return stmts


def _json_value(value: Any) -> Any:
    return "hex:" + bytes(value).hex() if isinstance(value, (bytes, bytearray, memoryview)) else value


def db_sql(root: Any, sql: str, space: str = "private") -> dict[str, Any]:
    """Execute arbitrary SQL against a workspace database, never control."""
    if not isinstance(sql, str):
        raise ValueError("sql query must be a string")
    key = _space_key(space)
    db_path = _space_path(root, key)
    statements = _split_sql(sql)
    if not statements:
        raise ValueError("no SQL statement provided")
    for stmt in statements:
        parts = stmt.lstrip().split()
        if parts and parts[0].upper() == "VACUUM" and "INTO" in (p.upper() for p in parts):
            raise RuntimeError("VACUUM INTO is not permitted in workspace SQL")
    results: list[dict[str, Any]] = []
    with _workspace_conn(db_path) as conn:
        try:
            for stmt in statements:
                cur = conn.execute(stmt)
                if cur.description is not None:
                    cols = [d[0] for d in cur.description]
                    rows = [[_json_value(v) for v in r] for r in cur.fetchall()]
                    rc = len(rows)
                else:
                    cols, rows, rc = [], [], (cur.rowcount if cur.rowcount is not None else 0)
                lastrowid = cur.lastrowid
                if lastrowid is None:
                    try:
                        lastrowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                    except sqlite3.Error:
                        lastrowid = None
                results.append({"columns": cols, "rows": rows, "rowcount": rc, "last_insert_rowid": lastrowid})
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.rollback()
            raise RuntimeError(f"workspace SQL failed: {exc}") from exc
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    last = results[-1] if results else {"columns": [], "rows": [], "rowcount": 0, "last_insert_rowid": None}
    return {"space": "shared" if key == "project" else key, "database": str(db_path), "statements": len(statements), **last, "results": results}


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------

def _cmd_task_new(a: argparse.Namespace) -> Any:
    spec = None
    if getattr(a, "verifier_spec", None):
        try:
            spec = json.loads(a.verifier_spec)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid --verifier-spec JSON: {exc}") from exc
    return task_new(
        a.root, a.title, description=a.description or "", source_refs=a.source or [],
        input_version=a.input_version or "1", parent_id=getattr(a, "parent_id", None),
        depends_on=getattr(a, "depends_on", None) or [], verifier_spec=spec, budget_usd=getattr(a, "budget_usd", None),
    )


def _add_cmd(sub, name: str, help_text: str, func, args: Iterable[tuple] = ()) -> None:
    p = sub.add_parser(name, help=help_text)
    for flags, kwargs in args:
        p.add_argument(*(flags if isinstance(flags, tuple) else (flags,)), **kwargs)
    p.set_defaults(func=func)


def register(subparsers) -> None:
    """Register the ``task``, ``handoff``, and ``db`` command groups."""
    task_sub = subparsers.add_parser(
        "task", help="manage durable control tasks (new/list/show/claim/submit/verify/pause/resume/cancel/renew)"
    ).add_subparsers(dest="task_command", required=True)
    _add_cmd(task_sub, "new", "create a pending task", _cmd_task_new, [
        ("title", {}), ("--description", {"default": ""}),
        ("--source", {"action": "append", "default": [], "metavar": "REF", "help": "source reference (repeatable)"}),
        ("--input-version", {"default": "1"}), ("--parent-id", {"default": None}),
        ("--depends-on", {"action": "append", "default": [], "metavar": "TASK_ID", "help": "dependency task id (repeatable)"}),
        ("--verifier-spec", {"default": None, "help": "JSON verifier spec dict"}),
        ("--budget-usd", {"type": float, "default": None}),
    ])
    _add_cmd(task_sub, "list", "list tasks", lambda a: task_list(a.root, status=a.status), [("--status", {"default": None})])
    _add_cmd(task_sub, "show", "show a task and its history", lambda a: task_show(a.root, a.task_id), [("task_id", {})])
    _add_cmd(task_sub, "claim", "atomically claim a task with a lease token",
             lambda a: task_claim(a.root, a.task_id, owner=a.owner, lease_seconds=a.lease_seconds),
             [("task_id", {}), ("--owner", {"default": None}), ("--lease-seconds", {"type": float, "default": 3600})])
    _add_cmd(task_sub, "submit", "submit a claimed task with handoff and sources",
             lambda a: task_submit(a.root, a.task_id, token=a.token, handoff=a.handoff, result=a.result,
                                   source_refs=a.source or [], input_version=a.input_version),
             [("task_id", {}), ("--token", {"required": True}), ("--handoff", {"required": True}),
              ("--result", {"default": None}), ("--source", {"action": "append", "default": [], "metavar": "REF"}),
              ("--input-version", {"default": None})])
    _add_cmd(task_sub, "verify", "verify a submitted task with evidence",
             lambda a: task_verify(a.root, a.task_id, evidence=a.evidence, verifier=a.verifier, reject=a.reject),
             [("task_id", {}), ("--evidence", {"required": True}), ("--verifier", {"default": None}),
              ("--reject", {"action": "store_true", "help": "request revision instead of accepting"})])
    _add_cmd(task_sub, "pause", "pause a task",
             lambda a: task_pause(a.root, a.task_id, reason=a.reason or "", token=a.token, force=bool(getattr(a, "force", False))),
             [("task_id", {}), ("--reason", {"default": ""}), ("--token", {"default": None}),
              ("--force", {"action": "store_true", "help": "force pause even without matching token"})])
    _add_cmd(task_sub, "resume", "resume a paused task", lambda a: task_resume(a.root, a.task_id), [("task_id", {})])
    _add_cmd(task_sub, "cancel", "cancel a task",
             lambda a: task_cancel(a.root, a.task_id, reason=a.reason or "", force=bool(getattr(a, "force", False))),
             [("task_id", {}), ("--reason", {"default": ""}),
              ("--force", {"action": "store_true", "help": "allow cancelling a verified task"})])
    _add_cmd(task_sub, "renew", "extend a claimed task lease and update heartbeat",
             lambda a: task_renew(a.root, a.task_id, token=a.token, extend_seconds=a.extend_seconds),
             [("task_id", {}), ("--token", {"required": True}), ("--extend-seconds", {"type": float, "default": 300})])

    handoff_sub = subparsers.add_parser(
        "handoff", help="publish or list workspace handoff pointers"
    ).add_subparsers(dest="handoff_command", required=True)
    _add_cmd(handoff_sub, "publish", "publish or update a handoff pointer",
             lambda a: publish_handoff_ref(a.root, a.object_name, read_hint=a.read_hint, input_version=a.input_version or "1",
                                           space=a.space, created_by_model=a.model or "", source_refs=a.source or [], status=a.status or "active"),
             [("object_name", {}), ("--read-hint", {"required": True}), ("--input-version", {"default": "1"}),
              ("--space", {"default": "shared", "help": "workspace space: shared (default) or private"}),
              ("--model", {"default": ""}), ("--source", {"action": "append", "default": [], "metavar": "REF"}),
              ("--status", {"default": "active"})])
    _add_cmd(handoff_sub, "list", "list published handoff pointers",
             lambda a: list_handoff_refs(a.root, space=a.space, status=a.status),
             [("--space", {"default": "shared", "help": "workspace space: shared (default) or private"}),
              ("--status", {"default": None})])

    db_sub = subparsers.add_parser(
        "db", help="run SQL in a workspace database (never the control database)"
    ).add_subparsers(dest="db_command", required=True)
    _add_cmd(db_sub, "sql", "execute arbitrary SQL in a workspace space",
             lambda a: db_sql(a.root, a.sql, space=a.space),
             [("sql", {"metavar": "QUERY"}),
              ("--space", {"default": "private", "help": "workspace space: private (default) or shared"})])
