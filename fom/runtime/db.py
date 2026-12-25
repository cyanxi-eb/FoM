"""Shared SQLite pooling, atomic JSON helpers, stat signatures, and wakeup notifier.

Pure Python 3.11+ standard library. Designed for deterministic handle closure on
Windows so temporary directories and DB files never hit ``WinError 32``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SYNC_MODES = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})

_INIT_LOCK = threading.Lock()
_INIT_DONE: set[tuple[str, int, str]] = set()

_POOL_LOCAL = threading.local()


def now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 millisecond format ending with ``Z``."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def read_json(path: Path | str, default: Any = None) -> Any:
    """Read UTF-8 JSON from *path*, returning *default* if missing or corrupt."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
        return json.loads(raw)
    except (OSError, ValueError):
        return default


def atomic_write_json(path: Path | str, obj: Any, indent: int | None = 2) -> Path:
    """Atomically write *obj* as UTF-8 JSON via temp file + ``os.replace``."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, ensure_ascii=False, indent=indent).encode("utf-8")
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return dest


def _stat_pair(path: str) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (-1, -1)


def stat_sig(db_path: Path | str) -> tuple[int, int, int, int]:
    """Return ``(db_mtime_ns, db_size, wal_mtime_ns, wal_size)`` without opening SQLite.

    Missing files yield ``(-1, -1)`` for their pair.
    """
    p = str(db_path)
    db_m, db_s = _stat_pair(p)
    wal_m, wal_s = _stat_pair(p + "-wal")
    return (db_m, db_s, wal_m, wal_s)


def configure_conn(
    conn: sqlite3.Connection,
    *,
    foreign_keys: bool = True,
    wal: bool = True,
    synchronous: str = "NORMAL",
) -> sqlite3.Connection:
    """Apply FoM standard SQLite pragmas to *conn*."""
    sync = str(synchronous).upper()
    if sync not in _SYNC_MODES:
        raise ValueError(f"Unsupported synchronous mode: {synchronous!r}")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    if wal:
        for attempt in range(8):
            try:
                cur_mode = conn.execute("PRAGMA journal_mode").fetchone()
                if cur_mode and str(cur_mode[0]).lower() == "wal":
                    break
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 7:
                    time.sleep(0.01 * (attempt + 1))
                    continue
                raise
    conn.execute(f"PRAGMA synchronous={sync}")
    conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
    return conn


def _resolved_str(db_path: Path | str) -> str:
    raw = str(db_path)
    if raw == ":memory:":
        return raw
    return str(Path(db_path).resolve())


def needs_init(db_path: Path | str, tag: str = "default") -> bool:
    """Return ``True`` if *db_path* has not yet been initialized for *tag* in this process.

    Missing files, empty files (``st_size == 0``), and recreated files with a new
    inode always return ``True``.
    """
    resolved = _resolved_str(db_path)
    if resolved == ":memory:":
        return True
    try:
        st = os.stat(resolved)
    except OSError:
        return True
    if st.st_size == 0:
        return True
    key = (resolved, st.st_ino, tag)
    with _INIT_LOCK:
        return key not in _INIT_DONE


def mark_initialized(db_path: Path | str, tag: str = "default") -> None:
    """Record ``(resolved_path, st_ino, tag)`` in the process-wide init registry."""
    resolved = _resolved_str(db_path)
    if resolved == ":memory:":
        return
    try:
        st = os.stat(resolved)
    except OSError:
        return
    key = (resolved, st.st_ino, tag)
    with _INIT_LOCK:
        _INIT_DONE.add(key)


def reset_init_cache(db_path: Path | str | None = None) -> None:
    """Clear init registry entries (all entries if *db_path* is ``None``)."""
    with _INIT_LOCK:
        if db_path is None:
            _INIT_DONE.clear()
        else:
            target = _resolved_str(db_path)
            _INIT_DONE.difference_update({k for k in _INIT_DONE if k[0] == target})


def _pool_map() -> dict[str, list[Any]]:
    mapping = getattr(_POOL_LOCAL, "conns", None)
    if mapping is None:
        mapping = {}
        _POOL_LOCAL.conns = mapping
    return mapping


def _create_conn(
    resolved: str,
    *,
    foreign_keys: bool,
    wal: bool,
    synchronous: str,
    row_factory: Any,
    authorizer: Callable[..., int] | None,
) -> sqlite3.Connection:
    if resolved != ":memory:":
        Path(resolved).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(resolved, timeout=10.0)
    try:
        configure_conn(
            conn,
            foreign_keys=foreign_keys,
            wal=wal and resolved != ":memory:",
            synchronous=synchronous,
        )
        conn.row_factory = row_factory
        if authorizer is not None:
            conn.set_authorizer(authorizer)
    except Exception:
        conn.close()
        raise
    return conn


@contextmanager
def pooled(
    db_path: Path | str,
    *,
    foreign_keys: bool = True,
    wal: bool = True,
    synchronous: str = "NORMAL",
    row_factory: Any = sqlite3.Row,
    authorizer: Callable[..., int] | None = None,
) -> Iterator[sqlite3.Connection]:
    """Thread-local nested connection pool with deterministic close on outermost exit.

    Nested ``with pooled(db_path):`` calls on the same thread reuse the same
    ``sqlite3.Connection``. When the outermost block exits, the handle is closed
    immediately to avoid Windows ``WinError 32`` file locks.
    """
    resolved = _resolved_str(db_path)
    pool = _pool_map()
    entry = pool.get(resolved)
    if entry is None:
        conn = _create_conn(
            resolved,
            foreign_keys=foreign_keys,
            wal=wal,
            synchronous=synchronous,
            row_factory=row_factory,
            authorizer=authorizer,
        )
        auth_stack: list[Callable[..., int] | None] = [authorizer]
        pool[resolved] = [conn, 1, auth_stack]
        try:
            yield conn
        finally:
            pool.pop(resolved, None)
            try:
                conn.close()
            except sqlite3.Error:
                pass
        return

    conn = entry[0]
    auth_stack = entry[2]
    prev_rf = conn.row_factory
    prev_auth = auth_stack[-1]
    pushed_auth = authorizer is not None
    entry[1] += 1
    conn.row_factory = row_factory
    if pushed_auth:
        conn.set_authorizer(authorizer)
        auth_stack.append(authorizer)
    try:
        yield conn
    finally:
        entry[1] -= 1
        conn.row_factory = prev_rf
        if pushed_auth:
            auth_stack.pop()
            conn.set_authorizer(prev_auth)


def open_conn(
    db_path: Path | str,
    *,
    foreign_keys: bool = True,
    wal: bool = True,
    synchronous: str = "NORMAL",
    row_factory: Any = sqlite3.Row,
    authorizer: Callable[..., int] | None = None,
) -> tuple[sqlite3.Connection, bool]:
    """Return ``(conn, should_close)``.

    If the current thread is already inside ``pooled(db_path)``, returns the
    active pooled connection with ``should_close=False``. Otherwise opens and
    configures a fresh connection with ``should_close=True``.
    """
    resolved = _resolved_str(db_path)
    entry = _pool_map().get(resolved)
    if entry is not None:
        return entry[0], False
    conn = _create_conn(
        resolved,
        foreign_keys=foreign_keys,
        wal=wal,
        synchronous=synchronous,
        row_factory=row_factory,
        authorizer=authorizer,
    )
    return conn, True


@contextmanager
def use_conn(
    db_path: Path | str,
    *,
    foreign_keys: bool = True,
    wal: bool = True,
    synchronous: str = "NORMAL",
    row_factory: Any = sqlite3.Row,
    authorizer: Callable[..., int] | None = None,
) -> Iterator[sqlite3.Connection]:
    """Convenience context manager built on :func:`open_conn`."""
    conn, should_close = open_conn(
        db_path,
        foreign_keys=foreign_keys,
        wal=wal,
        synchronous=synchronous,
        row_factory=row_factory,
        authorizer=authorizer,
    )
    if should_close:
        try:
            yield conn
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        return

    resolved = _resolved_str(db_path)
    entry = _pool_map().get(resolved)
    prev_rf = conn.row_factory
    pushed_auth = authorizer is not None and entry is not None
    prev_auth = entry[2][-1] if pushed_auth else None
    conn.row_factory = row_factory
    if pushed_auth:
        conn.set_authorizer(authorizer)
        entry[2].append(authorizer)
    try:
        yield conn
    finally:
        conn.row_factory = prev_rf
        if pushed_auth:
            entry[2].pop()
            conn.set_authorizer(prev_auth)


class _WaitEntry:
    __slots__ = ("cond", "seq", "waiters")

    def __init__(self, lock: threading.Lock) -> None:
        self.cond = threading.Condition(lock)
        self.seq = 0
        self.waiters = 0


class ApprovalNotifier:
    """In-process per-``approval_id`` wakeup notifier backed by ``threading.Condition``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, _WaitEntry] = {}

    def notify(self, approval_id: str) -> None:
        """Wake all threads currently waiting on *approval_id*."""
        key = str(approval_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                entry.seq += 1
                entry.cond.notify_all()

    def wait(
        self,
        approval_id: str,
        timeout: float = 0.05,
        cancel: threading.Event | None = None,
    ) -> bool:
        """Wait for *approval_id* to be notified, cancelled, or time out.

        Returns ``True`` when woken by :meth:`notify`, ``False`` on timeout or cancel.
        """
        if cancel is not None and cancel.is_set():
            return False
        if timeout <= 0:
            return False
        key = str(approval_id)
        deadline = time.monotonic() + float(timeout)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = _WaitEntry(self._lock)
                self._entries[key] = entry
            entry.waiters += 1
            start_seq = entry.seq
            try:
                while entry.seq == start_seq:
                    if cancel is not None and cancel.is_set():
                        return False
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    slice_t = remaining if cancel is None else min(remaining, 0.005)
                    entry.cond.wait(timeout=slice_t)
                return True
            finally:
                entry.waiters -= 1
                if entry.waiters == 0 and self._entries.get(key) is entry:
                    self._entries.pop(key, None)


approval_notifier = ApprovalNotifier()

__all__ = [
    "ApprovalNotifier",
    "approval_notifier",
    "atomic_write_json",
    "configure_conn",
    "mark_initialized",
    "needs_init",
    "now_iso",
    "open_conn",
    "pooled",
    "read_json",
    "reset_init_cache",
    "stat_sig",
    "use_conn",
]
