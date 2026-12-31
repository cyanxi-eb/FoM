"""Swarm Collaboration Board for FoM v1.0.

Backs ``/swarm``: multiple agents collaborating in isolated sessions over a
shared SQLite WAL message board under ``<workspace>/.fom/swarm/<swarm_id>/board.sqlite3``.
"""

from __future__ import annotations

import inspect
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from fom.orchestrator.worktree import WorktreeManager
from fom.runtime.db import configure_conn, now_iso

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9_-]{0,31})")
_WORKER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_SAFE_SWARM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ALLOWED_WORKSPACE_MODES = frozenset({"inherit", "share", "branch"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS swarms (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    swarm_id TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'worker',
    model TEXT NOT NULL DEFAULT '',
    workspace_mode TEXT NOT NULL DEFAULT 'inherit',
    workspace_path TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'waiting',
    brief TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (swarm_id, name)
);

CREATE TABLE IF NOT EXISTS posts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    swarm_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    text TEXT NOT NULL,
    mentions_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_swarm_seq ON posts(swarm_id, seq);

CREATE TABLE IF NOT EXISTS member_meta (
    swarm_id TEXT NOT NULL,
    name TEXT NOT NULL,
    last_seq INTEGER NOT NULL DEFAULT 0,
    worktree_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (swarm_id, name)
);
"""


def _validate_worker_name(name: str) -> str:
    clean = str(name or "").strip().lower()
    if not clean or not _WORKER_NAME_RE.match(clean):
        raise ValueError(
            f"invalid worker name {name!r}: must match ^[a-z0-9][a-z0-9_-]{{0,23}}$"
        )
    if clean == "all" or clean == "coordinator" or clean.startswith("coordinator-"):
        raise ValueError(f"reserved worker name: {clean!r}")
    return clean


def _validate_swarm_id(swarm_id: str) -> str:
    sid = str(swarm_id or "").strip()
    if not sid or ".." in sid or not _SAFE_SWARM_ID_RE.match(sid):
        raise ValueError(f"invalid swarm_id: {swarm_id!r}")
    return sid


def _row_to_swarm(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "goal": row["goal"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_member(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "swarm_id": row["swarm_id"],
        "name": row["name"],
        "role": row["role"],
        "model": row["model"],
        "workspace_mode": row["workspace_mode"],
        "workspace_path": row["workspace_path"],
        "state": row["state"],
        "brief": row["brief"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_post(row: sqlite3.Row) -> dict[str, Any]:
    try:
        mentions = json.loads(row["mentions_json"] or "[]")
    except ValueError:
        mentions = []
    return {
        "seq": int(row["seq"]),
        "swarm_id": row["swarm_id"],
        "sender": row["sender"],
        "text": row["text"],
        "mentions": mentions if isinstance(mentions, list) else [],
        "created_at": row["created_at"],
    }


class SwarmManager:
    """SQLite-backed collaboration board and worker lifecycle manager for FoM Swarms."""

    def __init__(self, workspace_root: Path | str, swarm_id: str | None = None) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.swarms_root = self.workspace_root / ".fom" / "swarm"
        self.swarm_id: str | None = _validate_swarm_id(swarm_id) if swarm_id else None
        self.worktrees = WorktreeManager(self.workspace_root)
        self._conn: sqlite3.Connection | None = None
        self._conn_path: Path | None = None

    @property
    def swarm_dir(self) -> Path:
        if not self.swarm_id:
            raise RuntimeError("No active swarm_id; call create() or pass swarm_id to SwarmManager")
        return self.swarms_root / self.swarm_id

    @property
    def db_path(self) -> Path:
        return self.swarm_dir / "board.sqlite3"

    def close(self) -> None:
        """Deterministically close any open SQLite handle (Windows-safe)."""
        conn = self._conn
        self._conn = None
        self._conn_path = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> "SwarmManager":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.close()
        return False

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @contextmanager
    def _open_db(self, db_file: Path | None = None, *, init: bool = True) -> Iterator[sqlite3.Connection]:
        target = db_file or self.db_path
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(target), timeout=10.0)
        try:
            configure_conn(conn, foreign_keys=True, wal=True, synchronous="NORMAL")
            conn.row_factory = sqlite3.Row
            if init:
                conn.executescript(_SCHEMA_SQL)
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @staticmethod
    def extract_mentions(text: str) -> list[str]:
        """Extract deduplicated lowercase ``@mentions`` in order of appearance."""
        seen: set[str] = set()
        out: list[str] = []
        for match in _MENTION_RE.finditer(str(text or "")):
            name = match.group(1).lower()
            if name not in seen:
                seen.add(name)
                out.append(name)
        return out

    def create(self, title: str, goal: str = "") -> dict[str, Any]:
        """Create a new swarm board database and return its metadata."""
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("title is required")
        if not self.swarm_id:
            self.swarm_id = f"swarm-{uuid.uuid4().hex[:10]}"
        ts = now_iso()
        with self._open_db(init=True) as conn:
            existing = conn.execute(
                "SELECT id FROM swarms WHERE id = ?",
                (self.swarm_id,),
            ).fetchone()
            if existing is not None:
                raise ValueError(f"swarm already exists: {self.swarm_id}")
            conn.execute(
                """
                INSERT INTO swarms(id, title, goal, status, created_at, updated_at)
                VALUES (?, ?, ?, 'active', ?, ?)
                """,
                (self.swarm_id, clean_title, str(goal or ""), ts, ts),
            )
            row = conn.execute("SELECT * FROM swarms WHERE id = ?", (self.swarm_id,)).fetchone()
            out = _row_to_swarm(row)
        out["db_path"] = str(self.db_path)
        return out

    def list_swarms(self) -> list[dict[str, Any]]:
        """List all swarms stored under ``<workspace>/.fom/swarm/``."""
        if not self.swarms_root.is_dir():
            return []
        swarms: list[dict[str, Any]] = []
        for db_file in sorted(self.swarms_root.glob("*/board.sqlite3")):
            try:
                with self._open_db(db_file, init=False) as conn:
                    rows = conn.execute("SELECT * FROM swarms").fetchall()
                    for row in rows:
                        item = _row_to_swarm(row)
                        sid = item["id"]
                        m_cnt = conn.execute(
                            "SELECT COUNT(*) FROM members WHERE swarm_id = ?",
                            (sid,),
                        ).fetchone()[0]
                        p_cnt = conn.execute(
                            "SELECT COUNT(*) FROM posts WHERE swarm_id = ?",
                            (sid,),
                        ).fetchone()[0]
                        item["member_count"] = int(m_cnt)
                        item["post_count"] = int(p_cnt)
                        item["db_path"] = str(db_file)
                        swarms.append(item)
            except sqlite3.Error:
                continue
        swarms.sort(key=lambda s: (s.get("created_at", ""), s.get("id", "")), reverse=True)
        return swarms

    def set_title(self, title: str) -> dict[str, Any]:
        """Update the active swarm's title."""
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("title is required")
        ts = now_iso()
        with self._open_db(init=True) as conn:
            cur = conn.execute(
                "UPDATE swarms SET title = ?, updated_at = ? WHERE id = ?",
                (clean_title, ts, self.swarm_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"swarm not found: {self.swarm_id}")
            row = conn.execute("SELECT * FROM swarms WHERE id = ?", (self.swarm_id,)).fetchone()
            return _row_to_swarm(row)

    def add_worker(
        self,
        name: str,
        brief: str,
        *,
        model: str | None = None,
        workspace: str = "inherit",
        tasks: list[str] | None = None,
        n: int = 1,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Spawn one worker (or a sharded ``<name>-1..k`` group) and post their brief(s)."""
        ws_mode = str(workspace or "inherit").strip().lower()
        if ws_mode not in _ALLOWED_WORKSPACE_MODES:
            raise ValueError(
                f"invalid workspace mode {workspace!r}; expected one of {sorted(_ALLOWED_WORKSPACE_MODES)}"
            )
        base_brief = str(brief or "").strip()
        if not base_brief:
            raise ValueError("brief is required")

        multi = False
        specs: list[tuple[str, str]] = []
        if tasks is not None:
            task_list = [str(t).strip() for t in tasks if str(t).strip()]
            if not task_list:
                raise ValueError("tasks must contain at least one non-empty target")
            multi = True
            for idx, target in enumerate(task_list, start=1):
                wname = _validate_worker_name(f"{name}-{idx}")
                specs.append((wname, f"{base_brief}\n\nTarget slice: {target}"))
        elif int(n) > 1:
            multi = True
            for idx in range(1, int(n) + 1):
                wname = _validate_worker_name(f"{name}-{idx}")
                specs.append((wname, base_brief))
        else:
            if int(n) < 1:
                raise ValueError("n must be >= 1")
            wname = _validate_worker_name(name)
            specs.append((wname, base_brief))

        created: list[dict[str, Any]] = []
        allocated_worktrees: list[str] = []
        ts = now_iso()
        try:
            with self._open_db(init=True) as conn:
                swarm_row = conn.execute(
                    "SELECT id FROM swarms WHERE id = ?",
                    (self.swarm_id,),
                ).fetchone()
                if swarm_row is None:
                    raise ValueError(f"swarm not found: {self.swarm_id}; call create() first")

                # Pre-validate all target worker names for collisions BEFORE allocating any worktrees
                seen_batch: set[str] = set()
                for wname, _wbrief in specs:
                    if wname in seen_batch:
                        raise ValueError(f"duplicate worker name in batch: {wname}")
                    seen_batch.add(wname)
                    existing = conn.execute(
                        "SELECT name FROM members WHERE swarm_id = ? AND name = ?",
                        (self.swarm_id, wname),
                    ).fetchone()
                    if existing is not None:
                        raise ValueError(f"worker already exists in swarm: {wname}")

                for wname, wbrief in specs:
                    worktree_id = ""
                    workspace_path = str(self.workspace_root)
                    if ws_mode in ("share", "branch"):
                        sid_tail = re.sub(r"[^A-Za-z0-9_-]+", "", str(self.swarm_id))[-10:] or "swarm"
                        worktree_id = f"sw-{sid_tail}-{wname}"[:60]
                        alloc = self.worktrees.allocate(worktree_id, mode="auto")
                        allocated_worktrees.append(worktree_id)
                        workspace_path = alloc["path"]

                    conn.execute(
                        """
                        INSERT INTO members(
                            swarm_id, name, role, model, workspace_mode, workspace_path,
                            state, brief, created_at, updated_at
                        )
                        VALUES (?, ?, 'worker', ?, ?, ?, 'waiting', ?, ?, ?)
                        """,
                        (
                            self.swarm_id,
                            wname,
                            str(model or ""),
                            ws_mode,
                            workspace_path,
                            wbrief,
                            ts,
                            ts,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO member_meta(swarm_id, name, last_seq, worktree_id)
                        VALUES (?, ?, 0, ?)
                        """,
                        (self.swarm_id, wname, worktree_id),
                    )

                    post_text = f"@{wname} {wbrief}"
                    mentions = self.extract_mentions(post_text)
                    cur = conn.execute(
                        """
                        INSERT INTO posts(swarm_id, sender, text, mentions_json, created_at)
                        VALUES (?, 'coordinator', ?, ?, ?)
                        """,
                        (self.swarm_id, post_text, json.dumps(mentions, ensure_ascii=False), ts),
                    )
                    post_seq = int(cur.lastrowid or 0)
                    conn.execute(
                        "UPDATE swarms SET updated_at = ? WHERE id = ?",
                        (ts, self.swarm_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM members WHERE swarm_id = ? AND name = ?",
                        (self.swarm_id, wname),
                    ).fetchone()
                    member_dict = _row_to_member(row)
                    member_dict["post_seq"] = post_seq
                    created.append(member_dict)
        except Exception:
            for wt_id in reversed(allocated_worktrees):
                try:
                    self.worktrees.release(wt_id, keep=False)
                except Exception:
                    pass
            raise

        return created if multi else created[0]

    def status(self) -> dict[str, Any]:
        """Return swarm metadata, member roster, and board head counters."""
        with self._open_db(init=True) as conn:
            srow = conn.execute(
                "SELECT * FROM swarms WHERE id = ?",
                (self.swarm_id,),
            ).fetchone()
            if srow is None:
                raise ValueError(f"swarm not found: {self.swarm_id}")
            mrows = conn.execute(
                "SELECT * FROM members WHERE swarm_id = ? ORDER BY created_at ASC, name ASC",
                (self.swarm_id,),
            ).fetchall()
            prow = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(seq), 0) AS max_seq FROM posts WHERE swarm_id = ?",
                (self.swarm_id,),
            ).fetchone()
            return {
                "swarm": _row_to_swarm(srow),
                "members": [_row_to_member(r) for r in mrows],
                "post_count": int(prow["cnt"]),
                "latest_seq": int(prow["max_seq"]),
            }

    def post(self, sender: str, text: str) -> dict[str, Any]:
        """Post a message to the shared board and extract ``@mentions``."""
        clean_sender = str(sender or "").strip()
        clean_text = str(text or "").strip()
        if not clean_sender:
            raise ValueError("sender is required")
        if not clean_text:
            raise ValueError("text is required")
        mentions = self.extract_mentions(clean_text)
        ts = now_iso()
        with self._open_db(init=True) as conn:
            srow = conn.execute(
                "SELECT id FROM swarms WHERE id = ?",
                (self.swarm_id,),
            ).fetchone()
            if srow is None:
                raise ValueError(f"swarm not found: {self.swarm_id}")
            cur = conn.execute(
                """
                INSERT INTO posts(swarm_id, sender, text, mentions_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (self.swarm_id, clean_sender, clean_text, json.dumps(mentions, ensure_ascii=False), ts),
            )
            seq = int(cur.lastrowid or 0)
            conn.execute(
                "UPDATE swarms SET updated_at = ? WHERE id = ?",
                (ts, self.swarm_id),
            )
            row = conn.execute("SELECT * FROM posts WHERE seq = ?", (seq,)).fetchone()
            return _row_to_post(row)

    def read_board(self, since: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        """Read board posts with ``seq > since`` oldest-first."""
        lim = max(1, int(limit))
        since_seq = max(0, int(since))
        with self._open_db(init=True) as conn:
            rows = conn.execute(
                """
                SELECT * FROM posts
                WHERE swarm_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (self.swarm_id, since_seq, lim),
            ).fetchall()
            return [_row_to_post(r) for r in rows]

    def switch_model(
        self,
        name: str,
        model: str,
        reason: str = "",
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Switch a worker, a ``<base>-<k>`` group, or ``all`` live workers to *model*."""
        target = str(name or "").strip().lower()
        new_model = str(model or "").strip()
        if not target:
            raise ValueError("name is required")
        if not new_model:
            raise ValueError("model is required")
        ts = now_iso()

        with self._open_db(init=True) as conn:
            if target == "all":
                rows = conn.execute(
                    "SELECT * FROM members WHERE swarm_id = ? AND state != 'killed' ORDER BY name ASC",
                    (self.swarm_id,),
                ).fetchall()
                multi = True
            else:
                exact = conn.execute(
                    "SELECT * FROM members WHERE swarm_id = ? AND name = ?",
                    (self.swarm_id, target),
                ).fetchone()
                if exact is not None:
                    if exact["state"] == "killed":
                        raise ValueError(f"cannot switch model for killed worker: {target}")
                    rows = [exact]
                    multi = False
                else:
                    # Match sharded group <base>-<digits>
                    all_rows = conn.execute(
                        "SELECT * FROM members WHERE swarm_id = ? AND state != 'killed' ORDER BY name ASC",
                        (self.swarm_id,),
                    ).fetchall()
                    pat = re.compile(rf"^{re.escape(target)}-\d+$")
                    rows = [r for r in all_rows if pat.match(r["name"])]
                    multi = True

            if not rows:
                raise ValueError(f"no live worker found matching {name!r}")

            updated: list[dict[str, Any]] = []
            for row in rows:
                wname = row["name"]
                conn.execute(
                    "UPDATE members SET model = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                    (new_model, ts, self.swarm_id, wname),
                )
                note = f"@{wname} Model switched to {new_model}"
                if reason:
                    note += f" (reason: {reason})"
                mentions = self.extract_mentions(note)
                conn.execute(
                    """
                    INSERT INTO posts(swarm_id, sender, text, mentions_json, created_at)
                    VALUES (?, 'coordinator', ?, ?, ?)
                    """,
                    (self.swarm_id, note, json.dumps(mentions, ensure_ascii=False), ts),
                )
                fresh = conn.execute(
                    "SELECT * FROM members WHERE swarm_id = ? AND name = ?",
                    (self.swarm_id, wname),
                ).fetchone()
                updated.append(_row_to_member(fresh))
            conn.execute(
                "UPDATE swarms SET updated_at = ? WHERE id = ?",
                (ts, self.swarm_id),
            )
            return updated if multi else updated[0]

    def kill_worker(self, name: str) -> dict[str, Any]:
        """Permanently kill a worker and clean up its isolated worktree if one was allocated."""
        target = str(name or "").strip().lower()
        ts = now_iso()
        worktree_id = ""
        ws_mode = "inherit"

        with self._open_db(init=True) as conn:
            row = conn.execute(
                "SELECT * FROM members WHERE swarm_id = ? AND name = ?",
                (self.swarm_id, target),
            ).fetchone()
            if row is None:
                raise ValueError(f"worker not found: {name!r}")
            ws_mode = row["workspace_mode"]
            meta = conn.execute(
                "SELECT worktree_id FROM member_meta WHERE swarm_id = ? AND name = ?",
                (self.swarm_id, target),
            ).fetchone()
            if meta is not None:
                worktree_id = str(meta["worktree_id"] or "")
            conn.execute(
                "UPDATE members SET state = 'killed', updated_at = ? WHERE swarm_id = ? AND name = ?",
                (ts, self.swarm_id, target),
            )
            conn.execute(
                "UPDATE swarms SET updated_at = ? WHERE id = ?",
                (ts, self.swarm_id),
            )

        wt_info: dict[str, Any] | None = None
        released = False
        if worktree_id:
            wt_info = self.worktrees.release(worktree_id, keep=False)
            released = bool(wt_info.get("removed"))

        return {
            "name": target,
            "state": "killed",
            "workspace_mode": ws_mode,
            "worktree_released": released,
            "worktree_info": wt_info,
        }

    def _invoke_worker_runner(
        self,
        worker_runner: Callable[..., Any],
        member: dict[str, Any],
        unread_posts: list[dict[str, Any]],
    ) -> Any:
        sig = inspect.signature(worker_runner)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == p.VAR_POSITIONAL for p in sig.parameters.values())
        if len(pos_params) >= 2 or has_varargs:
            return worker_runner(member, unread_posts)
        return worker_runner({"member": member, "posts": unread_posts})

    def run_pending_mentions(
        self,
        worker_runner: Callable[..., Any],
        *,
        max_rounds: int = 8,
    ) -> dict[str, Any]:
        """Wake waiting workers with unread ``@mentions`` and record their replies."""
        if not callable(worker_runner):
            raise ValueError("worker_runner must be callable")
        rounds_cap = max(1, int(max_rounds))
        rounds_run = 0
        turns: list[dict[str, Any]] = []
        posts_created: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        for _ in range(rounds_cap):
            # Discover waiting workers with unread mentioning posts
            due: list[tuple[dict[str, Any], list[dict[str, Any]], int]] = []
            with self._open_db(init=True) as conn:
                mrows = conn.execute(
                    """
                    SELECT m.*, COALESCE(mm.last_seq, 0) AS last_seq
                    FROM members m
                    LEFT JOIN member_meta mm
                      ON mm.swarm_id = m.swarm_id AND mm.name = m.name
                    WHERE m.swarm_id = ? AND m.state = 'waiting'
                    ORDER BY m.created_at ASC, m.name ASC
                    """,
                    (self.swarm_id,),
                ).fetchall()
                for mrow in mrows:
                    wname = mrow["name"]
                    last_seq = int(mrow["last_seq"])
                    prows = conn.execute(
                        """
                        SELECT * FROM posts
                        WHERE swarm_id = ? AND seq > ?
                        ORDER BY seq ASC
                        """,
                        (self.swarm_id, last_seq),
                    ).fetchall()
                    if not prows:
                        continue
                    unread = [_row_to_post(r) for r in prows]
                    triggered = any(
                        p["sender"] != wname and (wname in p["mentions"] or "all" in p["mentions"])
                        for p in unread
                    )
                    if triggered:
                        due.append((_row_to_member(mrow), unread, unread[-1]["seq"]))

            if not due:
                break

            rounds_run += 1
            for member, unread, max_seen_seq in due:
                wname = member["name"]
                ts_start = now_iso()
                with self._open_db(init=True) as conn:
                    conn.execute(
                        "UPDATE members SET state = 'working', updated_at = ? WHERE swarm_id = ? AND name = ?",
                        (ts_start, self.swarm_id, wname),
                    )
                    conn.execute(
                        """
                        INSERT INTO member_meta(swarm_id, name, last_seq, worktree_id)
                        VALUES (?, ?, ?, '')
                        ON CONFLICT(swarm_id, name) DO UPDATE SET last_seq = excluded.last_seq
                        """,
                        (self.swarm_id, wname, max_seen_seq),
                    )

                next_state = "waiting"
                reply_texts: list[str] = []
                turn_error: str | None = None
                try:
                    raw = self._invoke_worker_runner(worker_runner, member, unread)
                    if isinstance(raw, str):
                        if raw.strip():
                            reply_texts.append(raw.strip())
                    elif isinstance(raw, dict):
                        if isinstance(raw.get("posts"), list):
                            for item in raw["posts"]:
                                if str(item or "").strip():
                                    reply_texts.append(str(item).strip())
                        for key in ("text", "reply", "message"):
                            if isinstance(raw.get(key), str) and raw[key].strip():
                                reply_texts.append(raw[key].strip())
                                break
                        if raw.get("state") in ("waiting", "stopped", "killed"):
                            next_state = str(raw["state"])
                except Exception as exc:
                    turn_error = str(exc)
                    errors.append({"worker": wname, "error": turn_error})

                created_for_turn: list[dict[str, Any]] = []
                for rtext in reply_texts:
                    created_post = self.post(wname, rtext)
                    created_for_turn.append(created_post)
                    posts_created.append(created_post)

                ts_end = now_iso()
                with self._open_db(init=True) as conn:
                    # Only update state if worker wasn't killed during its own callback.
                    # Keep last_seq at max_seen_seq (never jump to own reply seq) so
                    # peer posts written concurrently in the same round are not skipped.
                    cur_row = conn.execute(
                        "SELECT state FROM members WHERE swarm_id = ? AND name = ?",
                        (self.swarm_id, wname),
                    ).fetchone()
                    if cur_row is not None and cur_row["state"] != "killed":
                        conn.execute(
                            "UPDATE members SET state = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                            (next_state, ts_end, self.swarm_id, wname),
                        )

                turns.append(
                    {
                        "round": rounds_run,
                        "worker": wname,
                        "unread_count": len(unread),
                        "posts": created_for_turn,
                        "state": next_state,
                        "error": turn_error,
                    }
                )

        return {
            "rounds": rounds_run,
            "turns": turns,
            "posts_created": posts_created,
            "errors": errors,
            "status": self.status(),
        }


__all__ = ["SwarmManager"]
