"""Layered Memory for FoM v0.5 (Track C).

Combines:
- Global layer (``<global_dir>/global.sqlite3`` with WAL + FTS5 / CJK bigram
  index): ``user`` and ``device`` memories, ``aesthetic_samples``, ``device_facts``.
- Project layer: bridges ``fom.catalog`` (``<root>/.fom/catalog.db``) and
  ``fom.artifacts`` without modifying their schemas.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fom import artifacts as _artifacts
from fom import catalog as _catalog
from fom.protocol.trust import TrustLevel, assert_can_promote, origin_to_level

_CJK = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(f"[{_CJK}]+")

_GLOBAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL,
    key TEXT DEFAULT '',
    content TEXT NOT NULL,
    origin TEXT NOT NULL,
    trust_level INTEGER NOT NULL,
    source_refs TEXT DEFAULT '[]',
    enabled INTEGER DEFAULT 1,
    tainted INTEGER DEFAULT 0,
    created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS memories_postings (
    doc_id TEXT NOT NULL,
    term TEXT NOT NULL,
    weight REAL NOT NULL,
    PRIMARY KEY (doc_id, term)
);
CREATE INDEX IF NOT EXISTS idx_gmem_postings_term ON memories_postings(term);
CREATE INDEX IF NOT EXISTS idx_gmem_scope ON memories(scope);
CREATE TABLE IF NOT EXISTS aesthetic_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    asset_ref TEXT DEFAULT '',
    polarity TEXT NOT NULL CHECK (polarity IN ('positive', 'negative')),
    context TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    origin TEXT NOT NULL,
    created_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS device_facts (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    verified_at TEXT NOT NULL
);
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    doc_id UNINDEXED,
    content,
    tokenize='unicode61'
);
"""

_GLOBAL_SCOPES = frozenset({"user", "device"})
_ALL_SCOPES = frozenset({"user", "device", "project", "session", "task"})
_CATALOG_ORIGINS = frozenset(_catalog.ORIGINS)
_CATALOG_KINDS = frozenset(_catalog.MEMORY_KINDS)


def global_home() -> Path:
    """Return FoM's global config/data directory (``FOM_GLOBAL_HOME`` wins)."""
    override = os.environ.get("FOM_GLOBAL_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".config" / "fom").resolve()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_refs(source_refs: Any) -> list[str]:
    if source_refs is None:
        return []
    if isinstance(source_refs, str):
        text = source_refs.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except json.JSONDecodeError:
                pass
        return [text]
    out: list[str] = []
    for ref in source_refs:
        s = str(ref).strip()
        if s and s not in out:
            out.append(s)
    return out


def _terms(text: Any, include_chars: bool = False) -> dict[str, float]:
    """Tokenize ASCII words and CJK bigrams for bilingual search."""
    s = str(text or "").lower()
    out: dict[str, float] = {}

    def add(term: str, weight: float) -> None:
        if term and weight > out.get(term, 0.0):
            out[term] = weight

    for m in _WORD_RE.finditer(s):
        word = m.group(0)
        add(word, 1.0)
        if "_" in word:
            for part in word.split("_"):
                if len(part) >= 2:
                    add(part, 0.5)
    for run in _CJK_RUN_RE.findall(s):
        if len(run) == 1:
            add(run, 1.0)
        else:
            for i in range(len(run) - 1):
                add(run[i : i + 2], 1.0)
            if include_chars:
                for ch in run:
                    add(ch, 0.25)
    return out


def _fts_tokens(text: Any) -> str:
    return " ".join(sorted(_terms(text, include_chars=True).keys()))


def _score_text_pair(query: str, text: str) -> float:
    q = str(query or "").strip().lower()
    t = str(text or "").lower()
    if not q:
        return 0.0
    qt = _terms(q)
    dt = _terms(t, include_chars=True)
    score = 0.0
    for term, qw in qt.items():
        if term in dt:
            score += qw * dt[term]
    qn = re.sub(r"\s+", " ", q)
    if len(qn) >= 2 and qn in t:
        score += 4.0
    return score


def _map_catalog_origin(origin: str) -> str:
    low = str(origin or "").strip().lower()
    if low in _CATALOG_ORIGINS:
        return low
    mapping = {
        "user_explicit": "user",
        "local_verified": "system",
        "verified": "system",
        "model_inferred": "model",
        "external_data": "web",
        "external": "web",
    }
    return mapping.get(low, "model")


def _map_catalog_kind(kind: str) -> str:
    low = str(kind or "").strip().lower()
    if low in _CATALOG_KINDS:
        return low
    if low in ("policy", "instruction", "system_rule"):
        return "preference"
    return "fact"


class LayeredMemory:
    """Unified global + project layered memory with Trust Lattice enforcement."""

    def __init__(self, root: str | Path, global_dir: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.global_dir = (
            Path(global_dir).expanduser().resolve() if global_dir is not None else global_home()
        )
        self.global_db = self.global_dir / "global.sqlite3"
        self._trust_meta_path = self.root / ".fom" / "trust_meta.json"
        self._tool_schemas_path = self.root / ".fom" / "tool_schemas.json"
        self._fts_available = False
        self.global_dir.mkdir(parents=True, exist_ok=True)
        with self._connect_global():
            pass

    @contextmanager
    def _connect_global(self):
        self.global_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.global_db, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_GLOBAL_SCHEMA)
            try:
                conn.executescript(_FTS_SCHEMA)
                self._fts_available = True
            except sqlite3.OperationalError:
                self._fts_available = False
            conn.commit()
            yield conn
        finally:
            conn.close()

    def _read_json_file(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_json_file(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _index_global_memory(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        doc_id = f"gmem:{row['id']}"
        conn.execute("DELETE FROM memories_postings WHERE doc_id=?", (doc_id,))
        fields = [
            (row["key"], 3.0),
            (row["content"], 2.0),
            (row["kind"], 0.8),
            (row["scope"], 0.3),
            (row["origin"], 0.2),
        ]
        terms: dict[str, float] = {}
        parts: list[str] = []
        for text, fw in fields:
            s = str(text or "")
            if not s:
                continue
            parts.append(s)
            for term, tw in _terms(s, include_chars=True).items():
                score = tw * fw
                if score > terms.get(term, 0.0):
                    terms[term] = score
        if terms:
            conn.executemany(
                "INSERT INTO memories_postings(doc_id, term, weight) VALUES(?, ?, ?)",
                [(doc_id, t, w) for t, w in terms.items()],
            )
        if self._fts_available:
            conn.execute("DELETE FROM memories_fts WHERE doc_id=?", (doc_id,))
            joined = " ".join(parts)
            fts_text = f"{joined} {_fts_tokens(joined)}".strip()
            conn.execute(
                "INSERT INTO memories_fts(doc_id, content) VALUES(?, ?)",
                (doc_id, fts_text),
            )

    def _global_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        level = TrustLevel(int(row["trust_level"]))
        return {
            "id": f"gmem:{row['id']}",
            "layer": "global",
            "scope": row["scope"],
            "kind": row["kind"],
            "key": row["key"],
            "content": row["content"],
            "origin": row["origin"],
            "trust_level": int(level),
            "trust_name": level.name,
            "source_refs": _norm_refs(row["source_refs"]),
            "enabled": bool(row["enabled"]),
            "tainted": bool(row["tainted"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def remember(
        self,
        content: str,
        scope: str = "project",
        kind: str = "fact",
        key: str = "",
        origin: str = "user",
        source_refs: list[str] | tuple[str, ...] | str | None = None,
    ) -> dict[str, Any]:
        """Store a memory in global (``user``/``device``) or project layer.

        Validates Trust Lattice promotion rules before writing anything.
        """
        text = str(content or "").strip()
        if not text:
            raise ValueError("content must be non-empty")
        sc = str(scope or "project").strip().lower()
        if sc not in _ALL_SCOPES:
            raise ValueError(f"scope must be one of: {', '.join(sorted(_ALL_SCOPES))}")
        kd = str(kind or "fact").strip().lower()
        orig = str(origin or "").strip()
        if not orig:
            raise ValueError("origin must be non-empty")

        # Hard Trust Lattice gate before persisting anywhere.
        assert_can_promote(orig, kd)
        level = origin_to_level(orig)
        refs = _norm_refs(source_refs)
        k = str(key or "").strip()

        if sc in _GLOBAL_SCOPES:
            now = _now()
            refs_json = json.dumps(refs, ensure_ascii=False)
            with self._connect_global() as conn:
                with conn:
                    existing = None
                    if k:
                        existing = conn.execute(
                            "SELECT * FROM memories WHERE scope=? AND key=? ORDER BY id DESC LIMIT 1",
                            (sc, k),
                        ).fetchone()
                    if existing:
                        existing_level = TrustLevel(int(existing["trust_level"]))
                        if level < existing_level:
                            raise PermissionError(
                                f"cannot overwrite higher-trust memory ({sc!r}, {k!r}): "
                                f"existing={existing_level.name}({int(existing_level)}), "
                                f"new={level.name}({int(level)})"
                            )
                        keep_tainted = (
                            1
                            if int(existing["tainted"]) == 1 and level < TrustLevel.USER_EXPLICIT
                            else 0
                        )
                        conn.execute(
                            "UPDATE memories SET content=?, kind=?, origin=?, trust_level=?, "
                            "source_refs=?, enabled=1, tainted=?, updated_at=? WHERE id=?",
                            (text, kd, orig, int(level), refs_json, keep_tainted, now, existing["id"]),
                        )
                        mid = existing["id"]
                    else:
                        cur = conn.execute(
                            "INSERT INTO memories(scope, kind, key, content, origin, trust_level, "
                            "source_refs, enabled, tainted, created_at, updated_at) "
                            "VALUES(?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)",
                            (sc, kd, k, text, orig, int(level), refs_json, now, now),
                        )
                        mid = cur.lastrowid
                    row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
                    self._index_global_memory(conn, row)
            return self._global_row_to_dict(row)

        # Project/session/task layer -> bridge into fom.catalog
        cat_origin = _map_catalog_origin(orig)
        cat_kind = _map_catalog_kind(kd)
        evidence = "; ".join(refs)
        rec = _catalog.remember(
            self.root,
            content=text,
            scope=sc,
            kind=cat_kind,
            key=k,
            origin=cat_origin,
            evidence=evidence,
        )
        # Store rich trust metadata sidecar without altering catalog.db schema
        meta = self._read_json_file(self._trust_meta_path)
        meta[rec["id"]] = {
            "origin": orig,
            "kind": kd,
            "trust_level": int(level),
            "trust_name": level.name,
            "source_refs": refs,
            "tainted": False,
            "updated_at": _now(),
        }
        self._write_json_file(self._trust_meta_path, meta)

        return {
            "id": rec["id"],
            "layer": "project",
            "scope": rec["scope"],
            "kind": kd,
            "key": rec["key"],
            "content": rec["content"],
            "origin": orig,
            "trust_level": int(level),
            "trust_name": level.name,
            "source_refs": refs,
            "enabled": bool(rec["enabled"]),
            "tainted": False,
            "created_at": rec["created_at"],
            "updated_at": rec["updated_at"],
        }

    def _search_global(
        self, conn: sqlite3.Connection, query: str, scope: str | None, limit: int
    ) -> list[dict[str, Any]]:
        q = str(query or "").strip()
        rows_all = conn.execute(
            "SELECT * FROM memories WHERE enabled=1 ORDER BY id DESC"
        ).fetchall()
        if scope:
            rows_all = [r for r in rows_all if r["scope"] == scope]
        if not rows_all:
            return []
        by_doc = {f"gmem:{r['id']}": r for r in rows_all}
        scores: dict[str, float] = {}

        if q:
            qt = _terms(q)
            if qt:
                postings = conn.execute(
                    "SELECT doc_id, term, weight FROM memories_postings"
                ).fetchall()
                for p in postings:
                    doc_id = p["doc_id"]
                    if doc_id not in by_doc:
                        continue
                    qw = qt.get(p["term"])
                    if qw:
                        scores[doc_id] = scores.get(doc_id, 0.0) + qw * float(p["weight"])
                if self._fts_available:
                    # FTS5 boost using safe quoted tokens
                    fts_query = " OR ".join(
                        f'"{tok}"' for tok in sorted(qt.keys()) if tok.replace("_", "").isalnum()
                    )
                    if fts_query:
                        try:
                            fts_rows = conn.execute(
                                "SELECT doc_id, bm25(memories_fts) AS rank "
                                "FROM memories_fts WHERE memories_fts MATCH ?",
                                (fts_query,),
                            ).fetchall()
                            for fr in fts_rows:
                                if fr["doc_id"] in by_doc:
                                    scores[fr["doc_id"]] = scores.get(fr["doc_id"], 0.0) + 1.0
                        except sqlite3.OperationalError:
                            pass
            ql = re.sub(r"\s+", " ", q.lower())
            if len(ql) >= 2:
                for doc_id, r in by_doc.items():
                    blob = f"{r['key']} {r['content']}".lower()
                    if ql in blob:
                        scores[doc_id] = scores.get(doc_id, 0.0) + 6.0
            ranked = [(doc_id, sc) for doc_id, sc in scores.items() if sc > 0]
            ranked.sort(key=lambda kv: (-kv[1], kv[0]))
        else:
            ranked = [(f"gmem:{r['id']}", 0.0) for r in rows_all]

        out: list[dict[str, Any]] = []
        for doc_id, sc in ranked[:limit]:
            d = self._global_row_to_dict(by_doc[doc_id])
            d["score"] = round(float(sc), 3)
            taint_tag = " [TAINTED]" if d["tainted"] else ""
            d["why_this"] = (
                f"global {d['scope']} memory matched {q!r} "
                f"(origin={d['origin']}, trust={d['trust_name']}){taint_tag}"
                if q
                else f"global {d['scope']} memory (origin={d['origin']}, trust={d['trust_name']}){taint_tag}"
            )
            out.append(d)
        return out

    def _search_device_facts(
        self, conn: sqlite3.Connection, query: str, limit: int
    ) -> list[dict[str, Any]]:
        rows = conn.execute("SELECT * FROM device_facts ORDER BY key").fetchall()
        if not rows:
            return []
        q = str(query or "").strip()
        out: list[dict[str, Any]] = []
        for r in rows:
            blob = f"{r['key']} {r['value']} {r['source']}"
            sc = _score_text_pair(q, blob) if q else 0.0
            if q and sc <= 0:
                continue
            level = TrustLevel.LOCAL_VERIFIED
            out.append(
                {
                    "id": f"device:{r['key']}",
                    "layer": "global",
                    "scope": "device",
                    "kind": "device_fact",
                    "key": r["key"],
                    "content": f"{r['key']}={r['value']}",
                    "origin": r["source"],
                    "trust_level": int(level),
                    "trust_name": level.name,
                    "source_refs": [f"device:{r['key']}"],
                    "enabled": True,
                    "tainted": False,
                    "score": round(float(sc), 3),
                    "why_this": f"verified device fact {r['key']!r} (verified_at={r['verified_at']})",
                }
            )
        out.sort(key=lambda x: (-x["score"], x["key"]))
        return out[:limit]

    def search_all(
        self, query: str, scope: str | None = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Search global and project memories together with provenance metadata."""
        lim = int(limit)
        if lim <= 0:
            raise ValueError("limit must be a positive integer")
        sc = str(scope).strip().lower() if scope else None
        results: list[dict[str, Any]] = []

        if sc is None or sc in _GLOBAL_SCOPES:
            with self._connect_global() as conn:
                results.extend(self._search_global(conn, query, sc, lim))
                if sc is None or sc == "device":
                    results.extend(self._search_device_facts(conn, query, lim))

        if sc is None or sc not in _GLOBAL_SCOPES:
            try:
                proj_hits = _catalog.search_memory(self.root, query, limit=lim * 2)
            except Exception:
                proj_hits = []
            meta = self._read_json_file(self._trust_meta_path)
            for hit in proj_hits:
                if not hit.get("enabled", True):
                    continue
                if sc and hit.get("scope") != sc:
                    continue
                m = meta.get(hit["id"], {})
                orig = m.get("origin") or hit.get("origin", "model")
                level = TrustLevel(int(m.get("trust_level") or origin_to_level(orig)))
                refs = _norm_refs(m.get("source_refs") or hit.get("evidence"))
                tainted = bool(m.get("tainted", False))
                taint_tag = " [TAINTED]" if tainted else ""
                results.append(
                    {
                        "id": hit["id"],
                        "layer": "project",
                        "scope": hit.get("scope", "project"),
                        "kind": m.get("kind") or hit.get("kind", "fact"),
                        "key": hit.get("key", ""),
                        "content": hit.get("content", ""),
                        "origin": orig,
                        "trust_level": int(level),
                        "trust_name": level.name,
                        "source_refs": refs,
                        "enabled": bool(hit.get("enabled", True)),
                        "tainted": tainted,
                        "score": round(float(hit.get("score", 0.0)), 3),
                        "why_this": (
                            f"project {hit.get('scope', 'project')} memory matched {query!r} "
                            f"(origin={orig}, trust={level.name}){taint_tag}"
                            if str(query or "").strip()
                            else f"project {hit.get('scope', 'project')} memory "
                            f"(origin={orig}, trust={level.name}){taint_tag}"
                        ),
                    }
                )

        results.sort(
            key=lambda item: (
                -float(item.get("score", 0.0)),
                int(item.get("tainted", False)),
                -int(item.get("trust_level", 0)),
                item.get("layer", ""),
                item.get("id", ""),
            )
        )
        return results[:lim]

    def add_aesthetic_sample(
        self,
        title: str,
        asset_ref: str = "",
        polarity: str = "positive",
        context: str = "",
        reason: str = "",
        origin: str = "user",
    ) -> dict[str, Any]:
        """Store a positive or negative aesthetic reference sample globally."""
        t = str(title or "").strip()
        if not t:
            raise ValueError("title must be non-empty")
        pol = str(polarity or "positive").strip().lower()
        if pol not in ("positive", "negative"):
            raise ValueError("polarity must be 'positive' or 'negative'")
        now = _now()
        with self._connect_global() as conn:
            with conn:
                cur = conn.execute(
                    "INSERT INTO aesthetic_samples(title, asset_ref, polarity, context, reason, origin, created_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (
                        t,
                        str(asset_ref or ""),
                        pol,
                        str(context or ""),
                        str(reason or ""),
                        str(origin or "user"),
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM aesthetic_samples WHERE id=?", (cur.lastrowid,)
                ).fetchone()
        return {
            "id": f"aes:{row['id']}",
            "title": row["title"],
            "asset_ref": row["asset_ref"],
            "polarity": row["polarity"],
            "context": row["context"],
            "reason": row["reason"],
            "origin": row["origin"],
            "created_at": row["created_at"],
        }

    def search_aesthetic_samples(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        """Retrieve relevant positive/negative aesthetic samples."""
        lim = int(limit)
        if lim <= 0:
            raise ValueError("limit must be a positive integer")
        with self._connect_global() as conn:
            rows = conn.execute(
                "SELECT * FROM aesthetic_samples ORDER BY id DESC"
            ).fetchall()
        q = str(query or "").strip()
        out: list[dict[str, Any]] = []
        for r in rows:
            blob = f"{r['title']} {r['context']} {r['reason']} {r['asset_ref']} {r['polarity']}"
            sc = _score_text_pair(q, blob) if q else 0.0
            if q and sc <= 0:
                continue
            out.append(
                {
                    "id": f"aes:{r['id']}",
                    "title": r["title"],
                    "asset_ref": r["asset_ref"],
                    "polarity": r["polarity"],
                    "context": r["context"],
                    "reason": r["reason"],
                    "origin": r["origin"],
                    "created_at": r["created_at"],
                    "score": round(float(sc), 3),
                }
            )
        out.sort(key=lambda x: (-x["score"], x["id"]))
        return out[:lim]

    def detect_device_facts(self) -> list[dict[str, Any]]:
        """Probe local environment tools and persist verified facts globally."""
        es_candidates = [
            os.environ.get("FOM_ES_PATH", r"D:\Everything\es.exe"),
            shutil.which("es.exe") or "",
            shutil.which("es") or "",
            str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Everything" / "es.exe"),
        ]
        es_found = next((p for p in es_candidates if p and Path(p).exists()), "")
        probes = {
            "everything_es": es_found,
            "git": shutil.which("git") or "",
            "node": shutil.which("node") or "",
            "uv": shutil.which("uv") or "",
            "rg": shutil.which("rg") or "",
            "python": sys.executable or "",
            "os": platform.platform(),
        }
        now = _now()
        results: list[dict[str, Any]] = []
        with self._connect_global() as conn:
            with conn:
                for key, val in probes.items():
                    stored = val if val else "not_detected"
                    conn.execute(
                        "INSERT INTO device_facts(key, value, source, verified_at) "
                        "VALUES(?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                        "source=excluded.source, verified_at=excluded.verified_at",
                        (key, stored, "probe", now),
                    )
                    results.append(
                        {
                            "key": key,
                            "value": stored,
                            "source": "probe",
                            "verified_at": now,
                            "available": bool(val),
                        }
                    )
        return results

    def promote_artifact(
        self,
        artifact_name: str,
        version: str | None = None,
        summary: str | None = None,
        keywords: str | list[str] | tuple[str, ...] | None = None,
        input_schema: dict[str, Any] | None = None,
        title: str | None = None,
        when_to_use: str | None = None,
    ) -> dict[str, Any]:
        """Promote an adopted (or explicit) artifact into ``catalog.db`` as a tool."""
        info = _artifacts.inspect(self.root, artifact_name, version=version)
        target_ver = version if version is not None else info.get("adopted")
        if not target_ver:
            raise ValueError(
                f"artifact {artifact_name!r} has no adopted version; adopt one or pass version="
            )
        norm_ver = str(target_ver).strip()
        if norm_ver.isdigit():
            norm_ver = "v" + norm_ver
        rec = next((v for v in info["versions"] if v["version"] == norm_ver), None)
        if rec is None:
            raise ValueError(f"unknown version {norm_ver!r} for artifact {artifact_name!r}")
        if rec.get("stale"):
            raise ValueError(
                f"cannot promote stale artifact {artifact_name}@{norm_ver}: "
                f"{rec.get('stale_reason') or 'stale'}"
            )
        if not rec.get("verified"):
            raise ValueError(
                f"integrity check failed for artifact {artifact_name}@{norm_ver}: "
                f"{rec.get('integrity')}"
            )

        source = f"artifact:{artifact_name}@{norm_ver}"
        summary_text = (
            str(summary).strip()
            if summary is not None and str(summary).strip()
            else (rec.get("summary") or f"Artifact tool {artifact_name} ({norm_ver})")
        )
        if isinstance(keywords, (list, tuple)):
            kw_text = " ".join(str(k).strip() for k in keywords if str(k).strip())
        else:
            kw_text = str(keywords or "").strip()
        when_text = (
            str(when_to_use).strip()
            if when_to_use is not None
            else f"需要复用项目制品 {artifact_name} ({norm_ver}) 时使用"
        )
        cat_origin = _map_catalog_origin(rec.get("origin") or "system")

        with _catalog._connect(self.root) as conn:
            existing = conn.execute(
                "SELECT * FROM tools WHERE name=?", (artifact_name,)
            ).fetchone()
        if existing:
            state = {
                "id": existing["id"],
                "name": artifact_name,
                "kind": "script",
                "title": str(title or artifact_name),
                "summary": summary_text,
                "when_to_use": when_text,
                "keywords": kw_text,
                "source": source,
                "project": str(self.root),
                "requires": [],
                "command": str(rec.get("path") or ""),
                "enabled": True,
            }
            with _catalog._connect(self.root) as conn:
                with conn:
                    row = _catalog._update_tool_row(conn, existing["id"], state)
            tool_rec = _catalog._tool_dict(row, with_availability=True)
        else:
            tool_rec = _catalog.register_tool(
                self.root,
                name=artifact_name,
                kind="script",
                title=str(title or artifact_name),
                summary=summary_text,
                when_to_use=when_text,
                keywords=kw_text,
                source=source,
                project=str(self.root),
                command=str(rec.get("path") or ""),
                origin=cat_origin,
            )

        schemas = self._read_json_file(self._tool_schemas_path)
        schemas[artifact_name] = {
            "artifact": artifact_name,
            "version": norm_ver,
            "source": source,
            "path": rec.get("path"),
            "digest": rec.get("digest"),
            "source_refs": list(rec.get("source_refs") or []),
            "input_schema": input_schema or {},
            "promoted_at": _now(),
        }
        self._write_json_file(self._tool_schemas_path, schemas)

        result = dict(tool_rec)
        result.update(
            {
                "artifact": artifact_name,
                "version": norm_ver,
                "path": rec.get("path"),
                "digest": rec.get("digest"),
                "source_refs": list(rec.get("source_refs") or []),
                "input_schema": input_schema or {},
            }
        )
        return result

    def get_tool_schema(self, tool_name: str) -> dict[str, Any] | None:
        """Return stored schema metadata for a promoted artifact tool."""
        schemas = self._read_json_file(self._tool_schemas_path)
        return schemas.get(tool_name)

    def auto_index_turn(
        self, session_id: str, role: str, text: str, origin: str = "model"
    ) -> dict[str, Any] | None:
        """Index a conversation turn into the project catalog history."""
        content = str(text or "").strip()
        if not content:
            return None
        return _catalog.add_history(
            self.root,
            content=content,
            session_id=str(session_id or ""),
            role=str(role or "assistant"),
            source=f"auto:{origin}",
            project=str(self.root),
        )

    def taint_source(self, source_ref: str) -> dict[str, Any]:
        """Mark all global and project memories referencing ``source_ref`` as tainted."""
        ref = str(source_ref or "").strip()
        if not ref:
            raise ValueError("source_ref must be a non-empty string")
        now = _now()
        global_tainted: list[str] = []
        with self._connect_global() as conn:
            with conn:
                rows = conn.execute("SELECT id, source_refs FROM memories").fetchall()
                for r in rows:
                    if ref in _norm_refs(r["source_refs"]):
                        conn.execute(
                            "UPDATE memories SET tainted=1, updated_at=? WHERE id=?",
                            (now, r["id"]),
                        )
                        global_tainted.append(f"gmem:{r['id']}")

        project_tainted: list[str] = []
        meta = self._read_json_file(self._trust_meta_path)
        changed = False
        for mem_id, info in meta.items():
            if not isinstance(info, dict):
                continue
            if ref in _norm_refs(info.get("source_refs")):
                info["tainted"] = True
                info["tainted_at"] = now
                tainted_by = info.setdefault("tainted_by", [])
                if ref not in tainted_by:
                    tainted_by.append(ref)
                project_tainted.append(mem_id)
                changed = True
        if changed:
            self._write_json_file(self._trust_meta_path, meta)

        return {
            "source_ref": ref,
            "global_tainted": global_tainted,
            "project_tainted": project_tainted,
            "total": len(global_tainted) + len(project_tainted),
        }
