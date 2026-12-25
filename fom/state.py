"""FoM state module: durable control tasks and workspace databases.

This module is stdlib-only and stores everything under ``<root>/.fom``:

* ``control.sqlite3`` - scheduler-owned task state and history.
* ``workspace/private.sqlite3`` - the model's persistent private workspace.
* ``workspace/shared.sqlite3`` - the project shared workspace.

Workspace SQL is executed on a separate connection with a SQLite authorizer
that denies ATTACH/DETACH (and a few unsafe PRAGMAs), so workspace statements
cannot reach the control database.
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
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_STATUSES = (
    "pending",
    "claimed",
    "submitted",
    "verified",
    "needs_revision",
    "paused",
    "cancelled",
)
_CLAIMABLE = ("pending", "needs_revision")
_ACTIVE_FOR_PAUSE = ("pending", "claimed", "needs_revision")
_CANCELLABLE = ("pending", "claimed", "submitted", "needs_revision", "paused")

# SQLite authorizer action codes (kept as literals for older Python builds).
_SQLITE_ATTACH = getattr(sqlite3, "SQLITE_ATTACH", 24)
_SQLITE_DETACH = getattr(sqlite3, "SQLITE_DETACH", 25)
_SQLITE_PRAGMA = getattr(sqlite3, "SQLITE_PRAGMA", 19)
_SQLITE_DENY = getattr(sqlite3, "SQLITE_DENY", 1)
_SQLITE_OK = getattr(sqlite3, "SQLITE_OK", 0)

# Spaces that workspace SQL may use.  ``project`` is an alias for ``shared``.
_SPACE_FILES = {
    "private": ("workspace", "private.sqlite3"),
    "shared": ("workspace", "shared.sqlite3"),
    "project": ("workspace", "shared.sqlite3"),
}

_FORBIDDEN_PRAGMAS = {
    "writable_schema",
    "temp_store_directory",
    "data_store_directory",
    "trusted_schema",
}

_CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    input_version TEXT NOT NULL DEFAULT '1',
    source_refs TEXT NOT NULL DEFAULT '[]',
    handoff TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    revision_note TEXT NOT NULL DEFAULT '',
    owner TEXT,
    claim_token TEXT,
    lease_until REAL,
    pause_reason TEXT NOT NULL DEFAULT '',
    paused_from TEXT,
    verified_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    claimed_at TEXT,
    submitted_at TEXT,
    verified_at TEXT,
    parent_id TEXT,
    depends_on TEXT NOT NULL DEFAULT '[]',
    verifier_spec TEXT NOT NULL DEFAULT '{}',
    budget_usd REAL,
    heartbeat_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE TABLE IF NOT EXISTS task_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    actor TEXT,
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, seq);
"""

_TASK_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("parent_id", "TEXT"),
    ("depends_on", "TEXT NOT NULL DEFAULT '[]'"),
    ("verifier_spec", "TEXT NOT NULL DEFAULT '{}'"),
    ("budget_usd", "REAL"),
    ("heartbeat_at", "TEXT"),
)

_HANDOFF_SCHEMA = """
CREATE TABLE IF NOT EXISTS handoff_refs (
    object_name TEXT PRIMARY KEY,
    read_hint TEXT NOT NULL,
    input_version TEXT NOT NULL,
    created_by_model TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    source_refs TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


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
    if not p.is_absolute():
        p = p.resolve()
    return p


def _fom_dir(root: Any) -> Path:
    return _root_path(root) / ".fom"


def _control_path(root: Any) -> Path:
    return _fom_dir(root) / "control.sqlite3"


def _space_path(root: Any, space: str) -> Path:
    key = (space or "private").strip().lower()
    if key not in _SPACE_FILES:
        raise ValueError(f"unknown workspace space {space!r}; expected 'private' or 'shared'")
    subdir, filename = _SPACE_FILES[key]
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


def _ensure_handoff_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_HANDOFF_SCHEMA)


def _connect_control(root: Any) -> sqlite3.Connection:
    cpath = _control_path(root)
    if not cpath.exists():
        init(root)
    conn = sqlite3.connect(str(cpath), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    _migrate_control(conn)
    return conn


def _clean_str(value: Any, field: str, *, allow_empty: bool = True) -> str:
    if value is None:
        if allow_empty:
            return ""
        raise ValueError(f"{field} is required")
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not value and not allow_empty:
        raise ValueError(f"{field} is required")
    return value


def _clean_refs(refs: Iterable[str] | None) -> list[str]:
    result: list[str] = []
    if refs is None:
        return result
    for ref in refs:
        r = _clean_str(ref, "source reference", allow_empty=False)
        if r not in result:
            result.append(r)
    return result


def _merge_refs(existing: list[str], extra: list[str]) -> list[str]:
    merged = list(existing)
    for ref in extra:
        if ref not in merged:
            merged.append(ref)
    return merged


def _load_refs(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [str(x) for x in data]


def _load_json_dict(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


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


def _task_dict(row: sqlite3.Row, expose_token=False) -> dict[str, Any]:
    d = dict(row)
    if not expose_token:
        d["claim_token"] = None
    d["source_refs"] = _load_refs(d.get("source_refs"))
    d["depends_on"] = _load_refs(d.get("depends_on"))
    d["verifier_spec"] = _load_json_dict(d.get("verifier_spec"))
    return d


def _event_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["detail"] = json.loads(d.get("detail") or "{}")
    except Exception:
        d["detail"] = {}
    return d


def _add_event(
    conn: sqlite3.Connection,
    task_id: str,
    event: str,
    actor: str,
    detail: dict[str, Any] | None = None,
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


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _detect_dep_cycle(edges: dict[str, list[str]]) -> list[str] | None:
    """Detect a directed cycle in dependency edges using three-color DFS."""
    color: dict[str, int] = {}
    stack: list[str] = []
    stack_pos: dict[str, int] = {}

    def dfs(u: str) -> list[str] | None:
        color[u] = 1
        stack_pos[u] = len(stack)
        stack.append(u)
        for v in edges.get(u, ()):
            st = color.get(v, 0)
            if st == 1:
                return stack[stack_pos[v] :] + [v]
            if st == 0 and v in edges:
                found = dfs(v)
                if found is not None:
                    return found
        stack.pop()
        del stack_pos[u]
        color[u] = 2
        return None

    for node in edges:
        if color.get(node, 0) == 0:
            cycle = dfs(node)
            if cycle is not None:
                return cycle
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def init(root: Any) -> dict[str, Any]:
    """Create the FoM state layout under ``root/.fom`` idempotently.

    Returns a JSON-serializable description of the control and workspace
    database paths.
    """
    base = _root_path(root)
    base.mkdir(parents=True, exist_ok=True)
    fom = base / ".fom"
    workspace = fom / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)

    cpath = fom / "control.sqlite3"
    conn = sqlite3.connect(str(cpath), timeout=10.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.DatabaseError:
            pass
        conn.executescript(_CONTROL_SCHEMA)
        _migrate_control(conn)
    finally:
        conn.close()

    return {
        "root": str(base),
        "fom": str(fom),
        "control": str(cpath),
        "spaces": {
            "private": str(workspace / "private.sqlite3"),
            "shared": str(workspace / "shared.sqlite3"),
        },
    }


def task_new(
    root: Any,
    title: str,
    description: str = "",
    source_refs: Iterable[str] | None = None,
    input_version: str = "1",
    parent_id: str | None = None,
    depends_on: Iterable[str] | None = None,
    verifier_spec: dict[str, Any] | None = None,
    budget_usd: float | None = None,
    validate_deps: bool = True,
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
    now = _now_iso()
    conn = _connect_control(root)
    try:
        _begin(conn)
        if validate_deps and deps:
            existing_rows = conn.execute("SELECT id, depends_on FROM tasks").fetchall()
            existing_ids = {r["id"] for r in existing_rows}
            edges: dict[str, list[str]] = {}
            for r in existing_rows:
                edges[r["id"]] = [
                    d for d in _load_refs(r["depends_on"]) if d in existing_ids or d == task_id
                ]
            edges[task_id] = [d for d in deps if d in existing_ids or d == task_id]
            cycle = _detect_dep_cycle(edges)
            if cycle is not None:
                raise ValueError(f"dependency cycle detected: {' -> '.join(cycle)}")
        conn.execute(
            """INSERT INTO tasks(
                   id, title, description, status, input_version, source_refs,
                   parent_id, depends_on, verifier_spec, budget_usd,
                   created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                task_id,
                title,
                description,
                "pending",
                input_version,
                json.dumps(refs, ensure_ascii=False),
                clean_parent,
                json.dumps(deps, ensure_ascii=False),
                json.dumps(spec, ensure_ascii=False),
                budget,
                now,
                now,
            ),
        )
        detail: dict[str, Any] = {"input_version": input_version}
        if clean_parent is not None:
            detail["parent_id"] = clean_parent
        if deps:
            detail["depends_on"] = deps
        if spec:
            detail["verifier_spec"] = spec
        if budget is not None:
            detail["budget_usd"] = budget
        _add_event(conn, task_id, "created", _default_actor(), detail)
        conn.commit()
        return _task_dict(_fetch_task(conn, task_id))
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def task_list(root: Any, status: str | None = None) -> list[dict[str, Any]]:
    conn = _connect_control(root)
    try:
        if status:
            st = _clean_str(status, "status", allow_empty=False).lower()
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY created_at, id", (st,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tasks ORDER BY created_at, id").fetchall()
        return [_task_dict(r) for r in rows]
    finally:
        conn.close()


def task_show(root: Any, task_id: str) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    conn = _connect_control(root)
    try:
        row = _fetch_task(conn, task_id)
        events = conn.execute(
            "SELECT seq, task_id, at, event, actor, detail FROM task_events "
            "WHERE task_id = ? ORDER BY seq",
            (task_id,),
        ).fetchall()
        result = _task_dict(row)
        result["history"] = [_event_dict(e) for e in events]
        return result
    finally:
        conn.close()


def task_claim(
    root: Any,
    task_id: str,
    owner: str | None = None,
    lease_seconds: int | float = 3600,
) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    owner = _clean_str(owner, "owner") or _default_actor()
    try:
        lease_seconds = float(lease_seconds)
    except (TypeError, ValueError):
        raise ValueError("lease_seconds must be a positive number")
    if not (lease_seconds > 0) or lease_seconds == float("inf"):
        raise ValueError("lease_seconds must be a positive number")

    conn = _connect_control(root)
    try:
        _begin(conn)
        row = _fetch_task(conn, task_id)
        now_ts = time.time()
        now = _now_iso()
        status = row["status"]
        old_lease = row["lease_until"]
        claimable = status in _CLAIMABLE or (
            status == "claimed" and (old_lease is None or float(old_lease) <= now_ts)
        )
        if not claimable:
            raise RuntimeError(f"task {task_id} is not claimable (status={status})")
        deps = _load_refs(row["depends_on"] if "depends_on" in row.keys() else "[]")
        if deps:
            unverified: list[str] = []
            for dep in deps:
                dep_row = conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (dep,)
                ).fetchone()
                if dep_row is None:
                    unverified.append(f"{dep}(missing)")
                elif dep_row["status"] != "verified":
                    unverified.append(f"{dep}({dep_row['status']})")
            if unverified:
                raise RuntimeError(f"dependencies not verified: {', '.join(unverified)}")
        # Hex token: URL-safe and never starts with "-" (argparse would treat
        # a leading dash as an option when passed as ``--token VALUE``).
        token = secrets.token_hex(24)
        new_lease = now_ts + lease_seconds
        cur = conn.execute(
            """UPDATE tasks
               SET status = 'claimed', owner = ?, claim_token = ?, lease_until = ?,
                   claimed_at = ?, heartbeat_at = ?, updated_at = ?
               WHERE id = ? AND status = ? AND IFNULL(claim_token, '') = ?
                 AND IFNULL(lease_until, 0) = ?""",
            (
                owner,
                token,
                new_lease,
                now,
                now,
                now,
                task_id,
                status,
                row["claim_token"] or "",
                old_lease if old_lease is not None else 0,
            ),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} claim race lost")
        _add_event(
            conn,
            task_id,
            "claimed",
            owner,
            {"lease_until": new_lease, "previous_status": status},
        )
        conn.commit()
        result = _task_dict(_fetch_task(conn, task_id), expose_token=True)
        # Convenience alias for callers that expect ``token`` directly.
        result["token"] = token
        return result
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def task_submit(
    root: Any,
    task_id: str,
    token: str,
    handoff: str,
    result: str | None = None,
    source_refs: Iterable[str] | None = None,
    input_version: str | None = None,
) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    token = _clean_str(token, "token", allow_empty=False)
    handoff = _clean_str(handoff, "handoff", allow_empty=False)
    extra_refs = _clean_refs(source_refs)

    conn = _connect_control(root)
    try:
        _begin(conn)
        row = _fetch_task(conn, task_id)
        if row["status"] != "claimed":
            raise RuntimeError(f"task {task_id} is not claimed (status={row['status']})")
        current_token = row["claim_token"] or ""
        if not current_token or not hmac.compare_digest(current_token, token):
            raise RuntimeError(f"invalid claim token for task {task_id}")
        now_ts = time.time()
        if row["lease_until"] is None or float(row["lease_until"]) <= now_ts:
            raise RuntimeError(f"claim lease expired for task {task_id}")
        if input_version is not None:
            expected = _clean_str(input_version, "input_version", allow_empty=False)
            if expected != row["input_version"]:
                raise RuntimeError(
                    f"input version mismatch for task {task_id}: "
                    f"expected {row['input_version']!r}, got {expected!r}"
                )
        refs = _merge_refs(_load_refs(row["source_refs"]), extra_refs)
        if not refs:
            raise ValueError("at least one source reference is required to submit")
        result_text = row["result"] if result is None else _clean_str(result, "result")
        now = _now_iso()
        cur = conn.execute(
            """UPDATE tasks
               SET status = 'submitted', handoff = ?, result = ?, source_refs = ?,
                   claim_token = NULL, lease_until = NULL, submitted_at = ?,
                   updated_at = ?, revision_note = ''
               WHERE id = ? AND status = 'claimed' AND claim_token = ?""",
            (
                handoff,
                result_text,
                json.dumps(refs, ensure_ascii=False),
                now,
                now,
                task_id,
                token,
            ),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} submit race lost")
        _add_event(
            conn,
            task_id,
            "submitted",
            row["owner"] or _default_actor(),
            {"handoff": handoff, "source_refs": refs},
        )
        conn.commit()
        return _task_dict(_fetch_task(conn, task_id))
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def task_verify(
    root: Any,
    task_id: str,
    evidence: str,
    verifier: str | None = None,
    reject: bool = False,
) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    evidence = _clean_str(evidence, "evidence", allow_empty=False)
    verifier = _clean_str(verifier, "verifier") or _default_actor()

    conn = _connect_control(root)
    try:
        _begin(conn)
        row = _fetch_task(conn, task_id)
        if row["status"] != "submitted":
            raise RuntimeError(f"task {task_id} is not awaiting verification (status={row['status']})")
        now = _now_iso()
        if reject:
            cur = conn.execute(
                """UPDATE tasks
                   SET status = 'needs_revision', revision_note = ?, verified_by = ?,
                       verified_at = NULL, updated_at = ?
                   WHERE id = ? AND status = 'submitted'""",
                (evidence, verifier, now, task_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"task {task_id} verify race lost")
            _add_event(
                conn,
                task_id,
                "revision_requested",
                verifier,
                {"evidence": evidence},
            )
        else:
            if not _clean_str(row["handoff"], "handoff").strip():
                raise ValueError("cannot verify task without handoff")
            refs = _load_refs(row["source_refs"])
            if not refs:
                raise ValueError("cannot verify task without source references")
            cur = conn.execute(
                """UPDATE tasks
                   SET status = 'verified', evidence = ?, verified_by = ?,
                       verified_at = ?, updated_at = ?
                   WHERE id = ? AND status = 'submitted'""",
                (evidence, verifier, now, now, task_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"task {task_id} verify race lost")
            _add_event(
                conn,
                task_id,
                "verified",
                verifier,
                {"evidence": evidence},
            )
        conn.commit()
        return _task_dict(_fetch_task(conn, task_id))
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def task_pause(
    root: Any,
    task_id: str,
    reason: str = "",
    token: str | None = None,
    force: bool = False,
    require_token: bool = False,
) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    reason = _clean_str(reason, "reason")
    conn = _connect_control(root)
    try:
        _begin(conn)
        row = _fetch_task(conn, task_id)
        status = row["status"]
        if status not in _ACTIVE_FOR_PAUSE:
            raise RuntimeError(f"task {task_id} cannot be paused (status={status})")
        if status == "claimed":
            now_ts = time.time()
            lease_active = row["lease_until"] is not None and float(row["lease_until"]) > now_ts
            if token is not None:
                token = _clean_str(token, "token", allow_empty=False)
                if not force and (
                    not row["claim_token"] or not hmac.compare_digest(row["claim_token"], token)
                ):
                    raise RuntimeError(f"invalid claim token for task {task_id}")
            elif require_token and lease_active and not force:
                raise RuntimeError(
                    f"task {task_id} is actively claimed; pass valid token or force=True to pause"
                )
        now = _now_iso()
        cur = conn.execute(
            """UPDATE tasks
               SET status = 'paused', paused_from = ?, pause_reason = ?,
                   claim_token = NULL, lease_until = NULL, updated_at = ?
               WHERE id = ? AND status = ?""",
            (status, reason, now, task_id, status),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} pause race lost")
        detail: dict[str, Any] = {"reason": reason, "from": status}
        if force:
            detail["force"] = True
        _add_event(conn, task_id, "paused", _default_actor(), detail)
        conn.commit()
        return _task_dict(_fetch_task(conn, task_id))
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def task_resume(root: Any, task_id: str) -> dict[str, Any]:
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    conn = _connect_control(root)
    try:
        _begin(conn)
        row = _fetch_task(conn, task_id)
        if row["status"] != "paused":
            raise RuntimeError(f"task {task_id} is not paused (status={row['status']})")
        previous = row["paused_from"] or "pending"
        target_status = "needs_revision" if previous == "needs_revision" else "pending"
        now = _now_iso()
        cur = conn.execute(
            """UPDATE tasks
               SET status = ?, paused_from = NULL, pause_reason = '',
                   claim_token = NULL, lease_until = NULL, owner = NULL, updated_at = ?
               WHERE id = ? AND status = 'paused'""",
            (target_status, now, task_id),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} resume race lost")
        _add_event(
            conn,
            task_id,
            "resumed",
            _default_actor(),
            {"previous_status": previous, "restored_status": target_status},
        )
        conn.commit()
        return _task_dict(_fetch_task(conn, task_id))
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def task_cancel(
    root: Any,
    task_id: str,
    reason: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Cancel a task, clearing any active claim token and lease."""
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    reason = _clean_str(reason, "reason")
    conn = _connect_control(root)
    try:
        _begin(conn)
        row = _fetch_task(conn, task_id)
        status = row["status"]
        if status == "cancelled":
            raise RuntimeError(f"task {task_id} is already cancelled")
        if status == "verified":
            if not force:
                raise RuntimeError(
                    f"task {task_id} is verified; pass force=True to cancel"
                )
        elif status not in _CANCELLABLE:
            raise RuntimeError(f"task {task_id} cannot be cancelled (status={status})")
        now = _now_iso()
        cur = conn.execute(
            """UPDATE tasks
               SET status = 'cancelled', claim_token = NULL, lease_until = NULL,
                   paused_from = NULL, updated_at = ?
               WHERE id = ? AND status = ?""",
            (now, task_id, status),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} cancel race lost")
        _add_event(
            conn,
            task_id,
            "cancelled",
            _default_actor(),
            {"reason": reason, "from": status, "force": bool(force)},
        )
        conn.commit()
        return _task_dict(_fetch_task(conn, task_id))
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def task_renew(
    root: Any,
    task_id: str,
    token: str,
    extend_seconds: int | float = 300,
) -> dict[str, Any]:
    """Extend a valid, unexpired claim lease and update ``heartbeat_at``."""
    task_id = _clean_str(task_id, "task_id", allow_empty=False)
    token = _clean_str(token, "token", allow_empty=False)
    try:
        extend = float(extend_seconds)
    except (TypeError, ValueError):
        raise ValueError("extend_seconds must be a positive number")
    if not (extend > 0) or extend == float("inf"):
        raise ValueError("extend_seconds must be a positive number")

    conn = _connect_control(root)
    try:
        _begin(conn)
        row = _fetch_task(conn, task_id)
        if row["status"] != "claimed":
            raise RuntimeError(f"task {task_id} is not claimed (status={row['status']})")
        current_token = row["claim_token"] or ""
        if not current_token or not hmac.compare_digest(current_token, token):
            raise RuntimeError(f"invalid claim token for task {task_id}")
        now_ts = time.time()
        old_lease = row["lease_until"]
        if old_lease is None or float(old_lease) <= now_ts:
            raise RuntimeError(f"claim lease expired for task {task_id}")
        new_lease = max(float(old_lease), now_ts) + extend
        now = _now_iso()
        cur = conn.execute(
            """UPDATE tasks
               SET lease_until = ?, heartbeat_at = ?, updated_at = ?
               WHERE id = ? AND status = 'claimed' AND claim_token = ?""",
            (new_lease, now, now, task_id, token),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"task {task_id} renew race lost")
        _add_event(
            conn,
            task_id,
            "renewed",
            row["owner"] or _default_actor(),
            {"lease_until": new_lease, "extend_seconds": extend, "heartbeat_at": now},
        )
        conn.commit()
        return _task_dict(_fetch_task(conn, task_id))
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Workspace handoff refs
# ---------------------------------------------------------------------------


def publish_handoff_ref(
    root: Any,
    object_name: str,
    read_hint: str,
    input_version: str = "1",
    space: str = "shared",
    created_by_model: str = "",
    source_refs: Iterable[str] | None = None,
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
    db_path = _space_path(root, key)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    now = _now_iso()

    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.set_authorizer(_workspace_authorizer)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        _ensure_handoff_schema(conn)
        conn.execute(
            """INSERT INTO handoff_refs(
                   object_name, read_hint, input_version, created_by_model,
                   status, source_refs, updated_at
               ) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(object_name) DO UPDATE SET
                   read_hint = excluded.read_hint,
                   input_version = excluded.input_version,
                   created_by_model = excluded.created_by_model,
                   status = excluded.status,
                   source_refs = excluded.source_refs,
                   updated_at = excluded.updated_at""",
            (obj, hint, ver, model, st, json.dumps(refs, ensure_ascii=False), now),
        )
        row = conn.execute(
            "SELECT * FROM handoff_refs WHERE object_name = ?", (obj,)
        ).fetchone()
        out = dict(row)
        out["source_refs"] = _load_refs(out.get("source_refs"))
        out["space"] = norm_space
        return out
    finally:
        conn.close()


def list_handoff_refs(
    root: Any,
    space: str = "shared",
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List published handoff pointers from a workspace database."""
    key = _space_key(space)
    norm_space = "shared" if key == "project" else key
    db_path = _space_path(root, key)
    if not db_path.exists():
        return []
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.set_authorizer(_workspace_authorizer)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        _ensure_handoff_schema(conn)
        if status:
            st = _clean_str(status, "status", allow_empty=False)
            rows = conn.execute(
                "SELECT * FROM handoff_refs WHERE LOWER(status) = LOWER(?) "
                "ORDER BY updated_at DESC, object_name ASC",
                (st,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM handoff_refs ORDER BY updated_at DESC, object_name ASC"
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["source_refs"] = _load_refs(d.get("source_refs"))
            d["space"] = norm_space
            items.append(d)
        return items
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Workspace SQL
# ---------------------------------------------------------------------------


def _has_sql_code(statement: str) -> bool:
    """Return True when a chunk contains something besides comments/semicolons."""
    without_block = re.sub(r"/\*.*?\*/", " ", statement, flags=re.S)
    without_line = re.sub(r"--[^\n]*", " ", without_block)
    return bool(without_line.strip().strip(";").strip())


def _split_sql(script: str) -> list[str]:
    """Split a SQL script into complete statements.

    ``sqlite3.complete_statement`` respects strings, comments and trigger
    bodies (``BEGIN ... END``), which a naive semicolon split would break.
    """
    statements: list[str] = []
    buf = ""
    for ch in script:
        buf += ch
        if ch == ";" and sqlite3.complete_statement(buf):
            stmt = buf.strip()
            if _has_sql_code(stmt):
                statements.append(stmt)
            buf = ""
    tail = buf.strip()
    if _has_sql_code(tail):
        statements.append(tail)
    return statements


def _workspace_authorizer(action, arg1, arg2, dbname, trigger):
    # Never allow workspace SQL to attach or detach databases (e.g. control).
    if action in (_SQLITE_ATTACH, _SQLITE_DETACH):
        return _SQLITE_DENY
    if action == _SQLITE_PRAGMA:
        name = (arg1 or "").lower()
        if name in _FORBIDDEN_PRAGMAS:
            return _SQLITE_DENY
    return _SQLITE_OK


def _deny_dangerous_statement(stmt: str) -> None:
    stripped = stmt.lstrip()
    if not stripped:
        return
    keyword = stripped.split(None, 1)[0].upper()
    if keyword == "VACUUM":
        # VACUUM INTO can write arbitrary files (including control.sqlite3)
        # without going through ATTACH; disallow file-writing VACUUM forms.
        if "INTO" in stripped.upper().split():
            raise RuntimeError("VACUUM INTO is not permitted in workspace SQL")


def _json_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "hex:" + bytes(value).hex()
    return value


def _space_key(space: str | None) -> str:
    key = (space or "private").strip().lower()
    if key not in _SPACE_FILES:
        raise ValueError(f"unknown workspace space {space!r}; expected 'private' or 'shared'")
    return key


def db_sql(root: Any, sql: str, space: str = "private") -> dict[str, Any]:
    """Execute arbitrary SQL against a workspace database, never control."""
    if sql is None or not isinstance(sql, str):
        raise ValueError("sql query must be a string")
    key = _space_key(space)
    db_path = _space_path(root, key)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    statements = _split_sql(sql)
    if not statements:
        raise ValueError("no SQL statement provided")
    for stmt in statements:
        _deny_dangerous_statement(stmt)

    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.set_authorizer(_workspace_authorizer)
    results: list[dict[str, Any]] = []
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        for stmt in statements:
            cur = conn.execute(stmt)
            columns: list[str] = []
            rows: list[list[Any]] = []
            if cur.description is not None:
                columns = [d[0] for d in cur.description]
                rows = [[_json_value(v) for v in r] for r in cur.fetchall()]
                rowcount = len(rows)
            else:
                rowcount = cur.rowcount if cur.rowcount is not None else 0
            lastrowid = cur.lastrowid
            if lastrowid is None:
                try:
                    lastrowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                except sqlite3.Error:
                    lastrowid = None
            results.append(
                {
                    "columns": columns,
                    "rows": rows,
                    "rowcount": rowcount,
                    "last_insert_rowid": lastrowid,
                }
            )
    except sqlite3.Error as exc:
        if conn.in_transaction:
            conn.rollback()
        raise RuntimeError(f"workspace SQL failed: {exc}") from exc
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()

    last = (
        results[-1]
        if results
        else {"columns": [], "rows": [], "rowcount": 0, "last_insert_rowid": None}
    )
    return {
        "space": "shared" if key == "project" else key,
        "database": str(db_path),
        "statements": len(statements),
        "columns": last["columns"],
        "rows": last["rows"],
        "rowcount": last["rowcount"],
        "last_insert_rowid": last["last_insert_rowid"],
        "results": results,
    }


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------


def _cmd_task_new(args: argparse.Namespace) -> Any:
    spec = None
    if getattr(args, "verifier_spec", None):
        try:
            spec = json.loads(args.verifier_spec)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid --verifier-spec JSON: {exc}") from exc
    return task_new(
        args.root,
        args.title,
        description=args.description or "",
        source_refs=args.source or [],
        input_version=args.input_version or "1",
        parent_id=getattr(args, "parent_id", None),
        depends_on=getattr(args, "depends_on", None) or [],
        verifier_spec=spec,
        budget_usd=getattr(args, "budget_usd", None),
    )


def _cmd_task_renew(args: argparse.Namespace) -> Any:
    return task_renew(
        args.root,
        args.task_id,
        token=args.token,
        extend_seconds=args.extend_seconds,
    )


def _cmd_handoff_publish(args: argparse.Namespace) -> Any:
    return publish_handoff_ref(
        args.root,
        args.object_name,
        read_hint=args.read_hint,
        input_version=args.input_version or "1",
        space=args.space,
        created_by_model=args.model or "",
        source_refs=args.source or [],
        status=args.status or "active",
    )


def _cmd_handoff_list(args: argparse.Namespace) -> Any:
    return list_handoff_refs(args.root, space=args.space, status=args.status)


def _cmd_task_list(args: argparse.Namespace) -> Any:
    return task_list(args.root, status=args.status)


def _cmd_task_show(args: argparse.Namespace) -> Any:
    return task_show(args.root, args.task_id)


def _cmd_task_claim(args: argparse.Namespace) -> Any:
    return task_claim(
        args.root,
        args.task_id,
        owner=args.owner,
        lease_seconds=args.lease_seconds,
    )


def _cmd_task_submit(args: argparse.Namespace) -> Any:
    return task_submit(
        args.root,
        args.task_id,
        token=args.token,
        handoff=args.handoff,
        result=args.result,
        source_refs=args.source or [],
        input_version=args.input_version,
    )


def _cmd_task_verify(args: argparse.Namespace) -> Any:
    return task_verify(
        args.root,
        args.task_id,
        evidence=args.evidence,
        verifier=args.verifier,
        reject=args.reject,
    )


def _cmd_task_pause(args: argparse.Namespace) -> Any:
    return task_pause(
        args.root,
        args.task_id,
        reason=args.reason or "",
        token=args.token,
        force=bool(getattr(args, "force", False)),
    )


def _cmd_task_resume(args: argparse.Namespace) -> Any:
    return task_resume(args.root, args.task_id)


def _cmd_task_cancel(args: argparse.Namespace) -> Any:
    return task_cancel(
        args.root,
        args.task_id,
        reason=args.reason or "",
        force=bool(getattr(args, "force", False)),
    )


def _cmd_db_sql(args: argparse.Namespace) -> Any:
    return db_sql(args.root, args.sql, space=args.space)


def register(subparsers) -> None:
    """Register the ``task`` and ``db`` command groups on argparse."""
    task_parser = subparsers.add_parser(
        "task",
        help="manage durable control tasks (new/list/show/claim/submit/verify/pause/resume/cancel/renew)",
    )
    task_sub = task_parser.add_subparsers(dest="task_command", required=True)

    p = task_sub.add_parser("new", help="create a pending task")
    p.add_argument("title")
    p.add_argument("--description", default="")
    p.add_argument(
        "--source", action="append", default=[], metavar="REF", help="source reference (repeatable)"
    )
    p.add_argument("--input-version", default="1")
    p.add_argument("--parent-id", default=None)
    p.add_argument(
        "--depends-on", action="append", default=[], metavar="TASK_ID", help="dependency task id (repeatable)"
    )
    p.add_argument("--verifier-spec", default=None, help="JSON verifier spec dict")
    p.add_argument("--budget-usd", type=float, default=None)
    p.set_defaults(func=_cmd_task_new)

    p = task_sub.add_parser("list", help="list tasks")
    p.add_argument("--status", default=None)
    p.set_defaults(func=_cmd_task_list)

    p = task_sub.add_parser("show", help="show a task and its history")
    p.add_argument("task_id")
    p.set_defaults(func=_cmd_task_show)

    p = task_sub.add_parser("claim", help="atomically claim a task with a lease token")
    p.add_argument("task_id")
    p.add_argument("--owner", default=None)
    p.add_argument("--lease-seconds", type=float, default=3600)
    p.set_defaults(func=_cmd_task_claim)

    p = task_sub.add_parser("submit", help="submit a claimed task with handoff and sources")
    p.add_argument("task_id")
    p.add_argument("--token", required=True)
    p.add_argument("--handoff", required=True)
    p.add_argument("--result", default=None)
    p.add_argument("--source", action="append", default=[], metavar="REF")
    p.add_argument("--input-version", default=None)
    p.set_defaults(func=_cmd_task_submit)

    p = task_sub.add_parser("verify", help="verify a submitted task with evidence")
    p.add_argument("task_id")
    p.add_argument("--evidence", required=True)
    p.add_argument("--verifier", default=None)
    p.add_argument("--reject", action="store_true", help="request revision instead of accepting")
    p.set_defaults(func=_cmd_task_verify)

    p = task_sub.add_parser("pause", help="pause a task")
    p.add_argument("task_id")
    p.add_argument("--reason", default="")
    p.add_argument("--token", default=None)
    p.add_argument("--force", action="store_true", help="force pause even without matching token")
    p.set_defaults(func=_cmd_task_pause)

    p = task_sub.add_parser("resume", help="resume a paused task")
    p.add_argument("task_id")
    p.set_defaults(func=_cmd_task_resume)

    p = task_sub.add_parser("cancel", help="cancel a task")
    p.add_argument("task_id")
    p.add_argument("--reason", default="")
    p.add_argument("--force", action="store_true", help="allow cancelling a verified task")
    p.set_defaults(func=_cmd_task_cancel)

    p = task_sub.add_parser("renew", help="extend a claimed task lease and update heartbeat")
    p.add_argument("task_id")
    p.add_argument("--token", required=True)
    p.add_argument("--extend-seconds", type=float, default=300)
    p.set_defaults(func=_cmd_task_renew)

    handoff_parser = subparsers.add_parser(
        "handoff", help="publish or list workspace handoff pointers"
    )
    handoff_sub = handoff_parser.add_subparsers(dest="handoff_command", required=True)

    p = handoff_sub.add_parser("publish", help="publish or update a handoff pointer")
    p.add_argument("object_name")
    p.add_argument("--read-hint", required=True)
    p.add_argument("--input-version", default="1")
    p.add_argument("--space", default="shared", help="workspace space: shared (default) or private")
    p.add_argument("--model", default="")
    p.add_argument("--source", action="append", default=[], metavar="REF")
    p.add_argument("--status", default="active")
    p.set_defaults(func=_cmd_handoff_publish)

    p = handoff_sub.add_parser("list", help="list published handoff pointers")
    p.add_argument("--space", default="shared", help="workspace space: shared (default) or private")
    p.add_argument("--status", default=None)
    p.set_defaults(func=_cmd_handoff_list)

    db_parser = subparsers.add_parser(
        "db", help="run SQL in a workspace database (never the control database)"
    )
    db_sub = db_parser.add_subparsers(dest="db_command", required=True)
    p = db_sub.add_parser("sql", help="execute arbitrary SQL in a workspace space")
    p.add_argument("sql", metavar="QUERY")
    p.add_argument("--space", default="private", help="workspace space: private (default) or shared")
    p.set_defaults(func=_cmd_db_sql)
