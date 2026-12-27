"""Thread-safe SQLite WAL request usage and route explainability ledger.

Pure Python 3.11+ standard library. Uses thread-local connection pooling with
deterministic ``.close()`` and ``weakref.finalize`` so Windows temporary
directories delete cleanly without ``PermissionError`` (``WinError 32``).
Preserves honest accounting: missing ``input_tokens``, ``output_tokens``, or
``cost_usd`` remain ``NULL`` in SQLite and ``None`` in Python.
"""

from __future__ import annotations

import copy
import csv
import io
import json
import math
import re
import sqlite3
import threading
import time
import uuid
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fom.engine.registry import _mask_secret, get_global_home, mask_headers
from fom.runtime import db
from fom.runtime.redact import redact_obj, redact_text

_INIT_TAG = "usage_ledger_v09"
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*$", re.IGNORECASE)
_DURATION_UNITS = {
    "": 1.0,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_requests (
    route_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    epoch_s REAL NOT NULL,
    day TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'native',
    workspace TEXT DEFAULT '',
    session_id TEXT DEFAULT '',
    gateway_key_id TEXT DEFAULT '',
    requested_model TEXT DEFAULT '',
    group_id TEXT DEFAULT '',
    served_provider TEXT DEFAULT '',
    served_model TEXT DEFAULT '',
    key_id TEXT DEFAULT '',
    protocol TEXT DEFAULT '',
    status_code INTEGER,
    status TEXT NOT NULL DEFAULT 'ok',
    latency_ms REAL,
    ttft_ms REAL,
    input_tokens INTEGER,
    cached_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    redactions_count INTEGER NOT NULL DEFAULT 0,
    error_text TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_epoch ON usage_requests(epoch_s);
CREATE INDEX IF NOT EXISTS idx_usage_provider ON usage_requests(served_provider, epoch_s);
CREATE INDEX IF NOT EXISTS idx_usage_model ON usage_requests(served_model, epoch_s);
CREATE INDEX IF NOT EXISTS idx_usage_gw_key ON usage_requests(gateway_key_id, epoch_s);
CREATE INDEX IF NOT EXISTS idx_usage_workspace ON usage_requests(workspace, epoch_s);

CREATE TABLE IF NOT EXISTS route_traces (
    route_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    epoch_s REAL NOT NULL,
    requested_model TEXT DEFAULT '',
    resolved_group TEXT,
    strategy TEXT DEFAULT 'order',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    skipped_json TEXT NOT NULL DEFAULT '[]',
    attempts_json TEXT NOT NULL DEFAULT '[]',
    winner_json TEXT,
    total_ms REAL
);
CREATE INDEX IF NOT EXISTS idx_route_traces_epoch ON route_traces(epoch_s);
"""

CSV_COLUMNS = (
    "route_id",
    "created_at",
    "source",
    "workspace",
    "requested_model",
    "served_provider",
    "served_model",
    "input_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "output_tokens",
    "cost_usd",
    "latency_ms",
    "status",
    "redactions_count",
)


def _close_conns(conns: list[sqlite3.Connection], lock: threading.Lock) -> None:
    with lock:
        pending = list(conns)
        conns.clear()
    for conn in pending:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _opt_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(value)
    return None


def _opt_float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) and f >= 0.0 else None
    return None


def _iso_from_epoch(epoch_s: float) -> str:
    return (
        datetime.fromtimestamp(epoch_s, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _day_from_epoch(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).strftime("%Y-%m-%d")


def parse_duration_seconds(value: str | float | int) -> float:
    """Parse duration like ``'90m'``, ``'24h'``, ``'1.5d'``, ``'30s'``, or seconds float."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid duration: {value!r}")
    if isinstance(value, (int, float)):
        f = float(value)
        if not math.isfinite(f) or f < 0:
            raise ValueError(f"Duration must be non-negative finite number: {value!r}")
        return f
    text = str(value or "").strip()
    m = _DURATION_RE.match(text)
    if not m:
        raise ValueError(f"Unsupported duration format: {value!r}")
    amount = float(m.group(1))
    unit = m.group(2).lower()
    seconds = amount * _DURATION_UNITS[unit]
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"Invalid duration value: {value!r}")
    return seconds


def resolve_window_cutoff(
    *,
    window: str = "30d",
    days: float | None = None,
    last: str | float | int | None = None,
    last_seconds: float | None = None,
    now: float | None = None,
) -> tuple[float | None, str]:
    """Resolve ``(cutoff_epoch_s, label)`` from window/days/last filters."""
    ref_now = time.time() if now is None else float(now)
    if last is not None:
        dur = parse_duration_seconds(last)
        label = str(last).strip() if isinstance(last, str) else f"{dur:g}s"
        return ref_now - dur, f"last:{label}"
    if last_seconds is not None:
        dur = parse_duration_seconds(last_seconds)
        return ref_now - dur, f"last:{dur:g}s"
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, (int, float)) or not math.isfinite(days) or days < 0:
            raise ValueError(f"Invalid days filter: {days!r}")
        return ref_now - float(days) * 86400.0, f"{float(days):g}d"

    w = str(window or "all").strip().lower()
    if w in ("all", ""):
        return None, "all"
    if w == "today":
        midnight = (
            datetime.fromtimestamp(ref_now, tz=timezone.utc)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        return midnight, "today"
    if w == "month":
        month_start = (
            datetime.fromtimestamp(ref_now, tz=timezone.utc)
            .replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        return month_start, "month"
    if w == "7d":
        return ref_now - 7.0 * 86400.0, "7d"
    if w == "30d":
        return ref_now - 30.0 * 86400.0, "30d"
    dur = parse_duration_seconds(w)
    return ref_now - dur, w


def _sanitize_trace_item(item: Any, *, reveal_keys: bool) -> Any:
    """Ensure raw API keys never survive in route trace records."""
    if not isinstance(item, dict):
        return redact_obj(item)
    out: dict[str, Any] = {}
    raw_secret = item.get("api_key")
    for k, v in item.items():
        if k == "api_key":
            continue
        if k == "headers" and isinstance(v, dict):
            out[k] = mask_headers(v)
        elif k in ("error", "error_text", "detail") and isinstance(v, str):
            out[k] = redact_text(v, limit=500)
        elif k == "masked_key":
            s = str(v or "")
            out[k] = (s if reveal_keys else ("••••" if s else ""))
        elif k == "key_id":
            s = str(v or "")
            out[k] = (s if reveal_keys else ("[masked]" if s else ""))
        elif isinstance(v, dict):
            out[k] = _sanitize_trace_item(v, reveal_keys=reveal_keys)
        elif isinstance(v, list):
            out[k] = [_sanitize_trace_item(x, reveal_keys=reveal_keys) for x in v]
        else:
            out[k] = v

    if raw_secret and "masked_key" not in out:
        masked = _mask_secret(str(raw_secret))
        out["masked_key"] = masked if reveal_keys else "••••"
    return out


class UsageLedger:
    """Thread-safe SQLite WAL usage and route trace ledger at ``<global_home>/usage.sqlite3``."""

    def __init__(self, global_dir: Path | str | None = None) -> None:
        self.global_dir = get_global_home(global_dir)
        self.db_path = self.global_dir / "usage.sqlite3"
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
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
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
        """Deterministically close all thread-local SQLite handles."""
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

    def __enter__(self) -> UsageLedger:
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

    def record_request(self, entry: dict[str, Any]) -> str:
        """Record a request usage entry, preserving ``None`` token/cost fields as ``NULL``."""
        if not isinstance(entry, dict):
            raise TypeError("entry must be a dict")
        route_id = str(entry.get("route_id") or ("rt-" + uuid.uuid4().hex[:12]))
        raw_epoch = entry.get("epoch_s")
        epoch_s = (
            float(raw_epoch)
            if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool) and math.isfinite(raw_epoch)
            else time.time()
        )
        created_at = str(entry.get("created_at") or _iso_from_epoch(epoch_s))
        day = str(entry.get("day") or _day_from_epoch(epoch_s))
        source = str(entry.get("source") or "native")
        workspace = str(entry.get("workspace") or "")
        session_id = str(entry.get("session_id") or "")
        gateway_key_id = str(entry.get("gateway_key_id") or "")
        requested_model = str(entry.get("requested_model") or "")
        group_id = str(entry.get("group_id") or "")
        served_provider = str(entry.get("served_provider") or "")
        served_model = str(entry.get("served_model") or "")
        key_id = str(entry.get("key_id") or "")
        protocol = str(entry.get("protocol") or "")
        status_code = _opt_int_or_none(entry.get("status_code"))
        status = str(entry.get("status") or "ok")
        latency_ms = _opt_float_or_none(entry.get("latency_ms"))
        ttft_ms = _opt_float_or_none(entry.get("ttft_ms"))

        # Honest accounting: keep None strictly as None -> SQLite NULL!
        input_tokens = _opt_int_or_none(entry.get("input_tokens"))
        cached_tokens = _opt_int_or_none(entry.get("cached_tokens"))
        cache_write_tokens = _opt_int_or_none(entry.get("cache_write_tokens"))
        output_tokens = _opt_int_or_none(entry.get("output_tokens"))
        cost_usd = _opt_float_or_none(entry.get("cost_usd"))

        redactions_raw = entry.get("redactions_count")
        redactions_count = (
            int(redactions_raw)
            if isinstance(redactions_raw, (int, float)) and not isinstance(redactions_raw, bool) and redactions_raw > 0
            else 0
        )
        raw_err = entry.get("error_text") if entry.get("error_text") is not None else entry.get("error")
        error_text = redact_text(str(raw_err), limit=1000) if raw_err else None

        with self._tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO usage_requests (
                    route_id, created_at, epoch_s, day, source, workspace, session_id,
                    gateway_key_id, requested_model, group_id, served_provider, served_model,
                    key_id, protocol, status_code, status, latency_ms, ttft_ms,
                    input_tokens, cached_tokens, cache_write_tokens, output_tokens,
                    cost_usd, redactions_count, error_text
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    route_id,
                    created_at,
                    epoch_s,
                    day,
                    source,
                    workspace,
                    session_id,
                    gateway_key_id,
                    requested_model,
                    group_id,
                    served_provider,
                    served_model,
                    key_id,
                    protocol,
                    status_code,
                    status,
                    latency_ms,
                    ttft_ms,
                    input_tokens,
                    cached_tokens,
                    cache_write_tokens,
                    output_tokens,
                    cost_usd,
                    redactions_count,
                    error_text,
                ),
            )
        return route_id

    def record_route(self, trace: dict[str, Any]) -> str:
        """Persist an explainable route trace with all raw credentials scrubbed."""
        if not isinstance(trace, dict):
            raise TypeError("trace must be a dict")
        route_id = str(trace.get("route_id") or ("rt-" + uuid.uuid4().hex[:12]))
        raw_epoch = trace.get("epoch_s")
        epoch_s = (
            float(raw_epoch)
            if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool) and math.isfinite(raw_epoch)
            else time.time()
        )
        created_at = str(trace.get("created_at") or _iso_from_epoch(epoch_s))
        requested_model = str(trace.get("requested_model") or "")
        resolved_group = (
            str(trace["resolved_group"]) if trace.get("resolved_group") is not None else None
        )
        strategy = str(trace.get("strategy") or "order")
        total_ms = _opt_float_or_none(trace.get("total_ms"))

        # Persist masked_key & key_id (never raw api_key); get_route hides them when reveal_keys=False.
        cands = [_sanitize_trace_item(c, reveal_keys=True) for c in (trace.get("candidates") or [])]
        skipped = [_sanitize_trace_item(s, reveal_keys=True) for s in (trace.get("skipped") or [])]
        attempts = [_sanitize_trace_item(a, reveal_keys=True) for a in (trace.get("attempts") or [])]
        winner_raw = trace.get("winner")
        winner = _sanitize_trace_item(winner_raw, reveal_keys=True) if winner_raw is not None else None

        with self._tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO route_traces (
                    route_id, created_at, epoch_s, requested_model, resolved_group,
                    strategy, candidates_json, skipped_json, attempts_json, winner_json, total_ms
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    route_id,
                    created_at,
                    epoch_s,
                    requested_model,
                    resolved_group,
                    strategy,
                    json.dumps(cands, ensure_ascii=False),
                    json.dumps(skipped, ensure_ascii=False),
                    json.dumps(attempts, ensure_ascii=False),
                    json.dumps(winner, ensure_ascii=False) if winner is not None else None,
                    total_ms,
                ),
            )
        return route_id

    def get_route(self, route_id: str, *, reveal_keys: bool = False) -> dict[str, Any] | None:
        """Retrieve an explainability route trace by *route_id*."""
        rid = str(route_id or "").strip()
        if not rid:
            return None
        with self._lock:
            row = self._get_conn().execute(
                "SELECT * FROM route_traces WHERE route_id = ?",
                (rid,),
            ).fetchone()
        if row is None:
            return None

        def _loads(raw: str | None, default: Any) -> Any:
            if not raw:
                return copy.deepcopy(default)
            try:
                return json.loads(raw)
            except ValueError:
                return copy.deepcopy(default)

        cands = [_sanitize_trace_item(c, reveal_keys=reveal_keys) for c in _loads(row["candidates_json"], [])]
        skipped = [_sanitize_trace_item(s, reveal_keys=reveal_keys) for s in _loads(row["skipped_json"], [])]
        attempts = [_sanitize_trace_item(a, reveal_keys=reveal_keys) for a in _loads(row["attempts_json"], [])]
        winner_raw = _loads(row["winner_json"], None)
        winner = _sanitize_trace_item(winner_raw, reveal_keys=reveal_keys) if winner_raw is not None else None

        return {
            "route_id": row["route_id"],
            "created_at": row["created_at"],
            "epoch_s": row["epoch_s"],
            "requested_model": row["requested_model"],
            "resolved_group": row["resolved_group"],
            "strategy": row["strategy"],
            "candidates": cands,
            "skipped": skipped,
            "attempts": attempts,
            "winner": winner,
            "total_ms": row["total_ms"],
        }

    def _build_where(
        self,
        *,
        window: str = "30d",
        days: float | None = None,
        last: str | float | int | None = None,
        last_seconds: float | None = None,
        provider: str | None = None,
        model: str | None = None,
        workspace: str | None = None,
        source: str | None = None,
        gateway_key_id: str | None = None,
        status: str | None = None,
        now: float | None = None,
    ) -> tuple[str, list[Any], str]:
        cutoff, label = resolve_window_cutoff(
            window=window,
            days=days,
            last=last,
            last_seconds=last_seconds,
            now=now,
        )
        clauses: list[str] = []
        params: list[Any] = []
        if cutoff is not None:
            clauses.append("epoch_s >= ?")
            params.append(float(cutoff))
        if provider:
            clauses.append("served_provider = ?")
            params.append(str(provider).strip())
        if model:
            m = str(model).strip()
            if "/" in m:
                prov_part, mod_part = m.split("/", 1)
                clauses.append("((served_provider = ? AND served_model = ?) OR served_model = ? OR requested_model = ?)")
                params.extend([prov_part, mod_part, m, m])
            else:
                clauses.append("(served_model = ? OR requested_model = ?)")
                params.extend([m, m])
        if workspace:
            clauses.append("workspace = ?")
            params.append(str(workspace).strip())
        if source:
            clauses.append("source = ?")
            params.append(str(source).strip())
        if gateway_key_id:
            clauses.append("gateway_key_id = ?")
            params.append(str(gateway_key_id).strip())
        if status:
            clauses.append("status = ?")
            params.append(str(status).strip())
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where_sql, params, label

    def recent_requests(
        self,
        *,
        window: str = "30d",
        days: float | None = None,
        last: str | float | int | None = None,
        last_seconds: float | None = None,
        provider: str | None = None,
        model: str | None = None,
        workspace: str | None = None,
        source: str | None = None,
        gateway_key_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        where_sql, params, _ = self._build_where(
            window=window,
            days=days,
            last=last,
            last_seconds=last_seconds,
            provider=provider,
            model=model,
            workspace=workspace,
            source=source,
            gateway_key_id=gateway_key_id,
            status=status,
            now=now,
        )
        lim = max(1, int(limit))
        with self._lock:
            rows = self._get_conn().execute(
                f"SELECT * FROM usage_requests{where_sql} ORDER BY epoch_s DESC, route_id DESC LIMIT ?",
                [*params, lim],
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if d.get("error_text"):
                d["error_text"] = redact_text(str(d["error_text"]), limit=1000)
            out.append(d)
        return out

    def summarize(
        self,
        *,
        window: str = "30d",
        days: float | None = None,
        last: str | float | int | None = None,
        last_seconds: float | None = None,
        provider: str | None = None,
        model: str | None = None,
        workspace: str | None = None,
        source: str | None = None,
        gateway_key_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        where_sql, params, label = self._build_where(
            window=window,
            days=days,
            last=last,
            last_seconds=last_seconds,
            provider=provider,
            model=model,
            workspace=workspace,
            source=source,
            gateway_key_id=gateway_key_id,
            now=now,
        )
        agg_cols = """
            COUNT(*) AS requests,
            SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS succeeded,
            SUM(CASE WHEN input_tokens IS NOT NULL OR output_tokens IS NOT NULL THEN 1 ELSE 0 END) AS with_usage,
            SUM(CASE WHEN cost_usd IS NOT NULL THEN 1 ELSE 0 END) AS with_cost,
            SUM(input_tokens) AS sum_input,
            SUM(cached_tokens) AS sum_cached,
            SUM(cache_write_tokens) AS sum_cwrite,
            SUM(output_tokens) AS sum_output,
            SUM(cost_usd) AS sum_cost,
            SUM(redactions_count) AS sum_redactions,
            AVG(latency_ms) AS avg_latency
        """

        def _format_bucket(row: sqlite3.Row, key_name: str, key_val: Any) -> dict[str, Any]:
            reqs = int(row["requests"] or 0)
            succ = int(row["succeeded"] or 0)
            w_cost = int(row["with_cost"] or 0)
            w_usage = int(row["with_usage"] or 0)
            inp = int(row["sum_input"] or 0) if w_usage > 0 else None
            cac = int(row["sum_cached"] or 0) if w_usage > 0 else None
            cwr = int(row["sum_cwrite"] or 0) if w_usage > 0 else None
            out_t = int(row["sum_output"] or 0) if w_usage > 0 else None
            cost_val = round(float(row["sum_cost"]), 10) if w_cost > 0 and row["sum_cost"] is not None else None
            avg_lat = round(float(row["avg_latency"]), 2) if row["avg_latency"] is not None else None
            return {
                key_name: key_val,
                "requests": reqs,
                "succeeded": succ,
                "failed": reqs - succ,
                "with_usage": w_usage,
                "with_cost": w_cost,
                "input_tokens": inp,
                "cached_tokens": cac,
                "cache_write_tokens": cwr,
                "output_tokens": out_t,
                "cost_usd": cost_val,
                "avg_latency_ms": avg_lat,
                "redactions_count": int(row["sum_redactions"] or 0),
            }

        with self._lock:
            conn = self._get_conn()
            top = conn.execute(f"SELECT {agg_cols} FROM usage_requests{where_sql}", params).fetchone()
            prov_rows = conn.execute(
                f"SELECT served_provider AS grp, {agg_cols} FROM usage_requests{where_sql} "
                "GROUP BY served_provider ORDER BY requests DESC, grp ASC",
                params,
            ).fetchall()
            mod_rows = conn.execute(
                f"SELECT CASE WHEN served_provider != '' AND served_model != '' "
                f"THEN served_provider || '/' || served_model ELSE COALESCE(NULLIF(served_model, ''), requested_model) END AS grp, "
                f"{agg_cols} FROM usage_requests{where_sql} GROUP BY grp ORDER BY requests DESC, grp ASC",
                params,
            ).fetchall()
            day_rows = conn.execute(
                f"SELECT day AS grp, {agg_cols} FROM usage_requests{where_sql} "
                "GROUP BY day ORDER BY day DESC",
                params,
            ).fetchall()
            src_rows = conn.execute(
                f"SELECT source AS grp, {agg_cols} FROM usage_requests{where_sql} "
                "GROUP BY source ORDER BY requests DESC, grp ASC",
                params,
            ).fetchall()
            ws_rows = conn.execute(
                f"SELECT workspace AS grp, {agg_cols} FROM usage_requests{where_sql} "
                "GROUP BY workspace ORDER BY requests DESC, grp ASC",
                params,
            ).fetchall()

        reqs = int((top["requests"] if top else 0) or 0)
        succ = int((top["succeeded"] if top else 0) or 0)
        w_usage = int((top["with_usage"] if top else 0) or 0)
        w_cost = int((top["with_cost"] if top else 0) or 0)
        inp_total = int((top["sum_input"] if top else 0) or 0) if w_usage > 0 else None
        cac_total = int((top["sum_cached"] if top else 0) or 0) if w_usage > 0 else None
        cwr_total = int((top["sum_cwrite"] if top else 0) or 0) if w_usage > 0 else None
        out_total = int((top["sum_output"] if top else 0) or 0) if w_usage > 0 else None
        red_total = int((top["sum_redactions"] if top else 0) or 0)
        cost_total = (
            round(float(top["sum_cost"]), 10)
            if top is not None and w_cost > 0 and top["sum_cost"] is not None
            else None
        )
        cache_hit_rate = (
            round(cac_total / inp_total, 6)
            if inp_total is not None and cac_total is not None and inp_total > 0
            else None
        )
        avg_lat = (
            round(float(top["avg_latency"]), 2)
            if top is not None and top["avg_latency"] is not None
            else None
        )

        return {
            "window": label,
            "requests": reqs,
            "succeeded": succ,
            "failed": reqs - succ,
            "with_usage": w_usage,
            "with_cost": w_cost,
            "totals": {
                "input_tokens": inp_total,
                "cached_tokens": cac_total,
                "cache_write_tokens": cwr_total,
                "output_tokens": out_total,
                "cost_usd": cost_total,
                "redactions_count": red_total,
            },
            "cache_hit_rate": cache_hit_rate,
            "avg_latency_ms": avg_lat,
            "by_provider": [_format_bucket(r, "provider", r["grp"] or "") for r in prov_rows],
            "by_model": [_format_bucket(r, "model", r["grp"] or "") for r in mod_rows],
            "by_day": [_format_bucket(r, "day", r["grp"] or "") for r in day_rows],
            "by_source": [_format_bucket(r, "source", r["grp"] or "") for r in src_rows],
            "by_workspace": [_format_bucket(r, "workspace", r["grp"] or "") for r in ws_rows],
        }

    def export_csv(self, **filters: Any) -> str:
        """Export matching usage requests to CSV, keeping ``None`` cells blank."""
        limit = int(filters.pop("limit", 10000))
        rows = self.recent_requests(limit=limit, **filters)
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(CSV_COLUMNS)
        for row in rows:
            writer.writerow(
                ["" if row.get(col) is None else row.get(col) for col in CSV_COLUMNS]
            )
        return buf.getvalue()

    def provider_latency_stats(self, limit: int = 200) -> dict[str, float]:
        """Compute EWMA latency (ms) keyed by ``provider/model`` and ``provider``."""
        lim = max(1, int(limit))
        with self._lock:
            rows = self._get_conn().execute(
                """SELECT served_provider, served_model, latency_ms, ttft_ms, epoch_s
                   FROM (
                       SELECT served_provider, served_model, latency_ms, ttft_ms, epoch_s
                       FROM usage_requests
                       WHERE status = 'ok' AND (latency_ms IS NOT NULL OR ttft_ms IS NOT NULL)
                       ORDER BY epoch_s DESC
                       LIMIT ?
                   )
                   ORDER BY epoch_s ASC""",
                (lim,),
            ).fetchall()

        alpha = 0.35
        ewma: dict[str, float] = {}
        for r in rows:
            prov = str(r["served_provider"] or "").strip()
            mod = str(r["served_model"] or "").strip()
            sample = r["latency_ms"] if r["latency_ms"] is not None else r["ttft_ms"]
            if sample is None or not prov:
                continue
            lat = float(sample)
            if not math.isfinite(lat) or lat < 0:
                continue
            keys = [prov]
            if mod:
                keys.append(f"{prov}/{mod}")
            for k in keys:
                prev = ewma.get(k)
                ewma[k] = lat if prev is None else (alpha * lat + (1.0 - alpha) * prev)
        return {k: round(v, 2) for k, v in ewma.items()}

    def spend_in_window(
        self,
        provider_id: str | None = None,
        gateway_key_id: str | None = None,
        *,
        key_id: str | None = None,
        window: str = "today",
        days: float | None = None,
        last: str | float | int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Return cumulative ``{cost_usd, tokens, requests}`` for budget enforcement."""
        cutoff, _ = resolve_window_cutoff(
            window=window,
            days=days,
            last=last,
            now=now,
        )
        clauses: list[str] = []
        params: list[Any] = []
        if cutoff is not None:
            clauses.append("epoch_s >= ?")
            params.append(float(cutoff))
        if provider_id:
            clauses.append("served_provider = ?")
            params.append(str(provider_id).strip())
        if key_id:
            clauses.append("key_id = ?")
            params.append(str(key_id).strip())
        if gateway_key_id:
            clauses.append("gateway_key_id = ?")
            params.append(str(gateway_key_id).strip())

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            row = self._get_conn().execute(
                f"""SELECT
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0) AS tokens,
                        COUNT(*) AS requests
                    FROM usage_requests{where_sql}""",
                params,
            ).fetchone()
        return {
            "cost_usd": float(row["cost_usd"] or 0.0) if row is not None else 0.0,
            "tokens": int(row["tokens"] or 0) if row is not None else 0,
            "requests": int(row["requests"] or 0) if row is not None else 0,
        }


__all__ = [
    "CSV_COLUMNS",
    "UsageLedger",
    "parse_duration_seconds",
    "resolve_window_cutoff",
]
