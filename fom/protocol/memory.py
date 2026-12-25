"""Layered Memory for FoM v0.5 (Track C).

Combines a global layer (``<global_dir>/global.sqlite3`` with WAL + FTS5 / CJK bigram
index: ``user``/``device`` memories, ``aesthetic_samples``, ``device_facts``) with the
project layer (``fom.catalog`` + ``fom.artifacts``) without altering their schemas.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fom import artifacts as _artifacts
from fom import catalog as _catalog
from fom.protocol.trust import TrustLevel, assert_can_promote, origin_to_level
from fom.runtime.db import atomic_write_json, mark_initialized, needs_init, now_iso, read_json, stat_sig, use_conn
from fom.runtime.text_index import IndexCache, MemoryInvertedIndex, tokenize

_SPACE_RE = re.compile(r"\s+")
_GLOBAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, kind TEXT NOT NULL, key TEXT DEFAULT '',
    content TEXT NOT NULL, origin TEXT NOT NULL, trust_level INTEGER NOT NULL, source_refs TEXT DEFAULT '[]',
    enabled INTEGER DEFAULT 1, tainted INTEGER DEFAULT 0, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS memories_postings (
    doc_id TEXT NOT NULL, term TEXT NOT NULL, weight REAL NOT NULL, PRIMARY KEY (doc_id, term));
CREATE INDEX IF NOT EXISTS idx_gmem_postings_term ON memories_postings(term);
CREATE INDEX IF NOT EXISTS idx_gmem_scope ON memories(scope);
CREATE TABLE IF NOT EXISTS aesthetic_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, asset_ref TEXT DEFAULT '',
    polarity TEXT NOT NULL CHECK (polarity IN ('positive', 'negative')),
    context TEXT DEFAULT '', reason TEXT DEFAULT '', origin TEXT NOT NULL, created_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS device_facts (
    key TEXT PRIMARY KEY, value TEXT NOT NULL, source TEXT NOT NULL, verified_at TEXT NOT NULL);
"""
_FTS_SCHEMA = "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(doc_id UNINDEXED, content, tokenize='unicode61');"

_GLOBAL_SCOPES = frozenset({"user", "device"})
_ALL_SCOPES = frozenset({"user", "device", "project", "session", "task"})
_CATALOG_ORIGINS = frozenset(_catalog.ORIGINS)
_CATALOG_KINDS = frozenset(_catalog.MEMORY_KINDS)
_ORIGIN_MAP = {"user_explicit": "user", "local_verified": "system", "verified": "system",
               "model_inferred": "model", "external_data": "web", "external": "web"}
_FTS_FLAGS: dict[str, bool] = {}
_GLOBAL_CACHE = IndexCache(max_entries=16)


@dataclass(slots=True)
class _GlobalSnapshot:
    memories: dict[str, dict[str, Any]]
    mem_order: list[str]
    device_facts: dict[str, dict[str, Any]]
    index: MemoryInvertedIndex


def global_home() -> Path:
    """Return FoM's global config/data directory (``FOM_GLOBAL_HOME`` wins)."""
    override = os.environ.get("FOM_GLOBAL_HOME", "").strip()
    return (Path(override).expanduser() if override else Path.home() / ".config" / "fom").resolve()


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
    return list(dict.fromkeys(s for r in source_refs if (s := str(r).strip())))


def _score_text_pair(query: str, text: str) -> float:
    q, t = str(query or "").strip().lower(), str(text or "").lower()
    if not q:
        return 0.0
    qt, dt = tokenize(q, include_chars=False), tokenize(t, include_chars=True)
    qn = _SPACE_RE.sub(" ", q)
    return sum(qw * dt[term] for term, qw in qt.items() if term in dt) + (4.0 if len(qn) >= 2 and qn in t else 0.0)


def _map_catalog_origin(origin: str) -> str:
    low = str(origin or "").strip().lower()
    return low if low in _CATALOG_ORIGINS else _ORIGIN_MAP.get(low, "model")


def _map_catalog_kind(kind: str) -> str:
    low = str(kind or "").strip().lower()
    return low if low in _CATALOG_KINDS else ("preference" if low in ("policy", "instruction", "system_rule") else "fact")


def _row_to_global_dict(row: sqlite3.Row) -> dict[str, Any]:
    level = TrustLevel(int(row["trust_level"]))
    return {
        "id": f"gmem:{row['id']}", "layer": "global", "scope": row["scope"], "kind": row["kind"],
        "key": row["key"], "content": row["content"], "origin": row["origin"],
        "trust_level": int(level), "trust_name": level.name, "source_refs": _norm_refs(row["source_refs"]),
        "enabled": bool(row["enabled"]), "tainted": bool(row["tainted"]),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _mem_fields(m: dict[str, Any] | sqlite3.Row) -> list[tuple[str, float]]:
    return [(m["key"], 3.0), (m["content"], 2.0), (m["kind"], 0.8), (m["scope"], 0.3), (m["origin"], 0.2)]


class LayeredMemory:
    """Unified global + project layered memory with Trust Lattice enforcement."""

    def __init__(self, root: str | Path, global_dir: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.global_dir = Path(global_dir).expanduser().resolve() if global_dir is not None else global_home()
        self.global_db = self.global_dir / "global.sqlite3"
        self._db_key = str(self.global_db)
        self._trust_meta_path = self.root / ".fom" / "trust_meta.json"
        self._tool_schemas_path = self.root / ".fom" / "tool_schemas.json"
        self._fts_available = False
        self.global_dir.mkdir(parents=True, exist_ok=True)
        with self._connect_global():
            pass

    def close(self) -> None:
        """Release cached in-memory state associated with this instance."""
        _GLOBAL_CACHE.invalidate(self._db_key)

    @contextmanager
    def _connect_global(self):
        with use_conn(self.global_db, wal=True, synchronous="NORMAL") as conn:
            if needs_init(self.global_db, tag="global_memory"):
                conn.executescript(_GLOBAL_SCHEMA)
                try:
                    conn.executescript(_FTS_SCHEMA)
                    fts_ok = True
                except sqlite3.OperationalError:
                    fts_ok = False
                conn.commit()
                _FTS_FLAGS[self._db_key] = fts_ok
                mark_initialized(self.global_db, tag="global_memory")
            self._fts_available = _FTS_FLAGS.get(self._db_key, False)
            yield conn

    def _read_json(self, path: Path) -> dict[str, Any]:
        data = read_json(path, {})
        return data if isinstance(data, dict) else {}

    def _index_global_memory(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        doc_id = f"gmem:{row['id']}"
        conn.execute("DELETE FROM memories_postings WHERE doc_id=?", (doc_id,))
        terms, parts = {}, []
        for text, fw in _mem_fields(row):
            if not (s := str(text or "")):
                continue
            parts.append(s)
            for term, tw in tokenize(s, include_chars=True).items():
                if (sc := tw * fw) > terms.get(term, 0.0):
                    terms[term] = sc
        if terms:
            conn.executemany("INSERT INTO memories_postings(doc_id, term, weight) VALUES(?, ?, ?)",
                             [(doc_id, t, w) for t, w in terms.items()])
        if self._fts_available:
            conn.execute("DELETE FROM memories_fts WHERE doc_id=?", (doc_id,))
            joined = " ".join(parts)
            tokens = " ".join(sorted(tokenize(joined, include_chars=True)))
            conn.execute("INSERT INTO memories_fts(doc_id, content) VALUES(?, ?)", (doc_id, f"{joined} {tokens}".strip()))

    def _get_global_snapshot(self) -> _GlobalSnapshot:
        sig = stat_sig(self.global_db)
        if sig[0] != -1 and (cached := _GLOBAL_CACHE.get(self._db_key, sig)) is not None:
            return cached  # type: ignore[return-value]
        with self._connect_global() as conn:
            memories, mem_order, idx, device_facts = {}, [], MemoryInvertedIndex(), {}
            for r in conn.execute("SELECT * FROM memories WHERE enabled=1 ORDER BY id DESC"):
                md = _row_to_global_dict(r)
                memories[md["id"]] = md
                mem_order.append(md["id"])
                idx.add(md["id"], "gmem", _mem_fields(md))
            for r in conn.execute("SELECT * FROM device_facts ORDER BY key"):
                did = f"device:{r['key']}"
                device_facts[did] = {"id": did, "key": r["key"], "value": r["value"],
                                     "source": r["source"], "verified_at": r["verified_at"]}
                idx.add(did, "device", [(r["key"], 2.0), (r["value"], 1.5), (r["source"], 0.5)])
        snap = _GlobalSnapshot(memories, mem_order, device_facts, idx)
        _GLOBAL_CACHE.put(self._db_key, stat_sig(self.global_db), snap)  # type: ignore[arg-type]
        return snap

    def remember(
        self, content: str, scope: str = "project", kind: str = "fact", key: str = "",
        origin: str = "user", source_refs: list[str] | tuple[str, ...] | str | None = None,
    ) -> dict[str, Any]:
        """Store a memory in global (``user``/``device``) or project layer."""
        text, sc = str(content or "").strip(), str(scope or "project").strip().lower()
        kd, orig, k = str(kind or "fact").strip().lower(), str(origin or "").strip(), str(key or "").strip()
        if not text:
            raise ValueError("content must be non-empty")
        if sc not in _ALL_SCOPES:
            raise ValueError(f"scope must be one of: {', '.join(sorted(_ALL_SCOPES))}")
        if not orig:
            raise ValueError("origin must be non-empty")
        assert_can_promote(orig, kd)
        level, refs = origin_to_level(orig), _norm_refs(source_refs)

        if sc in _GLOBAL_SCOPES:
            now, refs_json = now_iso(), json.dumps(refs, ensure_ascii=False)
            with self._connect_global() as conn:
                with conn:
                    existing = conn.execute(
                        "SELECT * FROM memories WHERE scope=? AND key=? ORDER BY id DESC LIMIT 1", (sc, k)
                    ).fetchone() if k else None
                    if existing:
                        ex_lv = TrustLevel(int(existing["trust_level"]))
                        if level < ex_lv:
                            raise PermissionError(
                                f"cannot overwrite higher-trust memory ({sc!r}, {k!r}): "
                                f"existing={ex_lv.name}({int(ex_lv)}), new={level.name}({int(level)})")
                        keep_tainted = 1 if int(existing["tainted"]) == 1 and level < TrustLevel.USER_EXPLICIT else 0
                        conn.execute(
                            "UPDATE memories SET content=?,kind=?,origin=?,trust_level=?,source_refs=?,"
                            "enabled=1,tainted=?,updated_at=? WHERE id=?",
                            (text, kd, orig, int(level), refs_json, keep_tainted, now, existing["id"]))
                        mid = existing["id"]
                    else:
                        mid = conn.execute(
                            "INSERT INTO memories(scope,kind,key,content,origin,trust_level,source_refs,"
                            "enabled,tainted,created_at,updated_at) VALUES(?,?,?,?,?,?,?,1,0,?,?)",
                            (sc, kd, k, text, orig, int(level), refs_json, now, now)).lastrowid
                    row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
                    self._index_global_memory(conn, row)
            _GLOBAL_CACHE.invalidate(self._db_key)
            return _row_to_global_dict(row)

        rec = _catalog.remember(self.root, content=text, scope=sc, kind=_map_catalog_kind(kd),
                                key=k, origin=_map_catalog_origin(orig), evidence="; ".join(refs))
        meta = self._read_json(self._trust_meta_path)
        meta[rec["id"]] = {"origin": orig, "kind": kd, "trust_level": int(level), "trust_name": level.name,
                           "source_refs": refs, "tainted": False, "updated_at": now_iso()}
        atomic_write_json(self._trust_meta_path, meta, indent=2)
        return {"id": rec["id"], "layer": "project", "scope": rec["scope"], "kind": kd, "key": rec["key"],
                "content": rec["content"], "origin": orig, "trust_level": int(level), "trust_name": level.name,
                "source_refs": refs, "enabled": bool(rec["enabled"]), "tainted": False,
                "created_at": rec["created_at"], "updated_at": rec["updated_at"]}

    def search_all(self, query: str, scope: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        """Search global and project memories together with provenance metadata."""
        lim = int(limit)
        if lim <= 0:
            raise ValueError("limit must be a positive integer")
        sc, q, results = (str(scope).strip().lower() if scope else None), str(query or "").strip(), []

        if sc is None or sc in _GLOBAL_SCOPES:
            snap = self._get_global_snapshot()
            allowed = {mid for mid in snap.mem_order if not sc or snap.memories[mid]["scope"] == sc}
            ranked = snap.index.score(q, kind="gmem", allowed_ids=allowed, limit=lim) if (q and allowed) else (
                [(m, 0.0) for m in snap.mem_order if m in allowed][:lim])
            for mid, score in ranked:
                src = snap.memories[mid]
                d = dict(src, source_refs=list(src.get("source_refs") or []), score=round(float(score), 3))
                tag = " [TAINTED]" if d["tainted"] else ""
                match = f"matched {q!r} " if q else ""
                d["why_this"] = f"global {d['scope']} memory {match}(origin={d['origin']}, trust={d['trust_name']}){tag}"
                results.append(d)
            if (sc is None or sc == "device") and snap.device_facts:
                dev = []
                for did, r in snap.device_facts.items():
                    score = _score_text_pair(q, f"{r['key']} {r['value']} {r['source']}") if q else 0.0
                    if q and score <= 0:
                        continue
                    lv = TrustLevel.LOCAL_VERIFIED
                    dev.append({"id": did, "layer": "global", "scope": "device", "kind": "device_fact",
                                "key": r["key"], "content": f"{r['key']}={r['value']}", "origin": r["source"],
                                "trust_level": int(lv), "trust_name": lv.name, "source_refs": [did],
                                "enabled": True, "tainted": False, "score": round(float(score), 3),
                                "why_this": f"verified device fact {r['key']!r} (verified_at={r['verified_at']})"})
                dev.sort(key=lambda x: (-x["score"], x["key"]))
                results.extend(dev[:lim])

        if sc is None or sc not in _GLOBAL_SCOPES:
            try:
                proj_hits = _catalog.search_memory(self.root, query, limit=lim * 2)
            except Exception:
                proj_hits = []
            meta = self._read_json(self._trust_meta_path)
            for hit in proj_hits:
                if not hit.get("enabled", True) or (sc and hit.get("scope") != sc):
                    continue
                m = meta.get(hit["id"], {})
                orig = m.get("origin") or hit.get("origin", "model")
                lv = TrustLevel(int(m.get("trust_level") or origin_to_level(orig)))
                tainted = bool(m.get("tainted", False))
                tag, match = (" [TAINTED]" if tainted else ""), (f"matched {query!r} " if q else "")
                results.append({
                    "id": hit["id"], "layer": "project", "scope": hit.get("scope", "project"),
                    "kind": m.get("kind") or hit.get("kind", "fact"), "key": hit.get("key", ""),
                    "content": hit.get("content", ""), "origin": orig, "trust_level": int(lv), "trust_name": lv.name,
                    "source_refs": _norm_refs(m.get("source_refs") or hit.get("evidence")), "enabled": True,
                    "tainted": tainted, "score": round(float(hit.get("score", 0.0)), 3),
                    "why_this": f"project {hit.get('scope', 'project')} memory {match}(origin={orig}, trust={lv.name}){tag}"})

        results.sort(key=lambda it: (-float(it.get("score", 0.0)), int(it.get("tainted", False)),
                                     -int(it.get("trust_level", 0)), it.get("layer", ""), it.get("id", "")))
        return results[:lim]

    def add_aesthetic_sample(
        self, title: str, asset_ref: str = "", polarity: str = "positive",
        context: str = "", reason: str = "", origin: str = "user",
    ) -> dict[str, Any]:
        """Store a positive or negative aesthetic reference sample globally."""
        t, pol = str(title or "").strip(), str(polarity or "positive").strip().lower()
        if not t:
            raise ValueError("title must be non-empty")
        if pol not in ("positive", "negative"):
            raise ValueError("polarity must be 'positive' or 'negative'")
        with self._connect_global() as conn:
            with conn:
                rid = conn.execute(
                    "INSERT INTO aesthetic_samples(title,asset_ref,polarity,context,reason,origin,created_at) VALUES(?,?,?,?,?,?,?)",
                    (t, str(asset_ref or ""), pol, str(context or ""), str(reason or ""), str(origin or "user"), now_iso())).lastrowid
                row = conn.execute("SELECT * FROM aesthetic_samples WHERE id=?", (rid,)).fetchone()
        return {"id": f"aes:{row['id']}", "title": row["title"], "asset_ref": row["asset_ref"], "polarity": row["polarity"],
                "context": row["context"], "reason": row["reason"], "origin": row["origin"], "created_at": row["created_at"]}

    def search_aesthetic_samples(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        """Retrieve relevant positive/negative aesthetic samples."""
        lim = int(limit)
        if lim <= 0:
            raise ValueError("limit must be a positive integer")
        with self._connect_global() as conn:
            rows = conn.execute("SELECT * FROM aesthetic_samples ORDER BY id DESC").fetchall()
        q, out = str(query or "").strip(), []
        for r in rows:
            sc = _score_text_pair(q, f"{r['title']} {r['context']} {r['reason']} {r['asset_ref']} {r['polarity']}") if q else 0.0
            if not q or sc > 0:
                out.append({"id": f"aes:{r['id']}", "title": r["title"], "asset_ref": r["asset_ref"],
                            "polarity": r["polarity"], "context": r["context"], "reason": r["reason"],
                            "origin": r["origin"], "created_at": r["created_at"], "score": round(float(sc), 3)})
        out.sort(key=lambda x: (-x["score"], x["id"]))
        return out[:lim]

    def detect_device_facts(self) -> list[dict[str, Any]]:
        """Probe local environment tools and persist verified facts globally."""
        es_cands = (os.environ.get("FOM_ES_PATH", r"D:\Everything\es.exe"), shutil.which("es.exe") or "",
                    shutil.which("es") or "", str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Everything" / "es.exe"))
        probes = {"everything_es": next((p for p in es_cands if p and Path(p).exists()), ""),
                  "git": shutil.which("git") or "", "node": shutil.which("node") or "",
                  "uv": shutil.which("uv") or "", "rg": shutil.which("rg") or "",
                  "python": sys.executable or "", "os": platform.platform()}
        now, results = now_iso(), []
        with self._connect_global() as conn:
            with conn:
                for key, val in probes.items():
                    stored = val or "not_detected"
                    conn.execute(
                        "INSERT INTO device_facts(key,value,source,verified_at) VALUES(?,?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,source=excluded.source,verified_at=excluded.verified_at",
                        (key, stored, "probe", now))
                    results.append({"key": key, "value": stored, "source": "probe", "verified_at": now, "available": bool(val)})
        _GLOBAL_CACHE.invalidate(self._db_key)
        return results

    def promote_artifact(
        self, artifact_name: str, version: str | None = None, summary: str | None = None,
        keywords: str | list[str] | tuple[str, ...] | None = None,
        input_schema: dict[str, Any] | None = None, title: str | None = None, when_to_use: str | None = None,
    ) -> dict[str, Any]:
        """Promote an adopted (or explicit) artifact into ``catalog.db`` as a tool."""
        info = _artifacts.inspect(self.root, artifact_name, version=version)
        target_ver = version if version is not None else info.get("adopted")
        if not target_ver:
            raise ValueError(f"artifact {artifact_name!r} has no adopted version; adopt one or pass version=")
        norm_ver = ("v" + str(target_ver).strip()) if str(target_ver).strip().isdigit() else str(target_ver).strip()
        rec = next((v for v in info["versions"] if v["version"] == norm_ver), None)
        if rec is None:
            raise ValueError(f"unknown version {norm_ver!r} for artifact {artifact_name!r}")
        if rec.get("stale"):
            raise ValueError(f"cannot promote stale artifact {artifact_name}@{norm_ver}: {rec.get('stale_reason') or 'stale'}")
        if not rec.get("verified"):
            raise ValueError(f"integrity check failed for artifact {artifact_name}@{norm_ver}: {rec.get('integrity')}")

        source = f"artifact:{artifact_name}@{norm_ver}"
        summary_text = str(summary).strip() if summary and str(summary).strip() else (rec.get("summary") or f"Artifact tool {artifact_name} ({norm_ver})")
        kw_text = " ".join(str(k).strip() for k in keywords if str(k).strip()) if isinstance(keywords, (list, tuple)) else str(keywords or "").strip()
        when_text = str(when_to_use).strip() if when_to_use is not None else f"需要复用项目制品 {artifact_name} ({norm_ver}) 时使用"
        tool_rec = None
        with _catalog._connect(self.root) as conn:
            if existing := conn.execute("SELECT * FROM tools WHERE name=?", (artifact_name,)).fetchone():
                state = {"id": existing["id"], "name": artifact_name, "kind": "script", "title": str(title or artifact_name),
                         "summary": summary_text, "when_to_use": when_text, "keywords": kw_text, "source": source,
                         "project": str(self.root), "requires": [], "command": str(rec.get("path") or ""), "enabled": True}
                with conn:
                    row = _catalog._update_tool_row(conn, existing["id"], state)
                tool_rec = _catalog._tool_dict(row, with_availability=True)
        if tool_rec is None:
            tool_rec = _catalog.register_tool(
                self.root, name=artifact_name, kind="script", title=str(title or artifact_name),
                summary=summary_text, when_to_use=when_text, keywords=kw_text, source=source,
                project=str(self.root), command=str(rec.get("path") or ""),
                origin=_map_catalog_origin(rec.get("origin") or "system"))
        else:
            _catalog._invalidate(self.root)

        schemas = self._read_json(self._tool_schemas_path)
        schemas[artifact_name] = {"artifact": artifact_name, "version": norm_ver, "source": source,
                                  "path": rec.get("path"), "digest": rec.get("digest"),
                                  "source_refs": list(rec.get("source_refs") or []),
                                  "input_schema": input_schema or {}, "promoted_at": now_iso()}
        atomic_write_json(self._tool_schemas_path, schemas, indent=2)
        return dict(tool_rec, artifact=artifact_name, version=norm_ver, path=rec.get("path"),
                    digest=rec.get("digest"), source_refs=list(rec.get("source_refs") or []), input_schema=input_schema or {})

    def get_tool_schema(self, tool_name: str) -> dict[str, Any] | None:
        """Return stored schema metadata for a promoted artifact tool."""
        return self._read_json(self._tool_schemas_path).get(tool_name)

    def auto_index_turn(self, session_id: str, role: str, text: str, origin: str = "model") -> dict[str, Any] | None:
        """Index a conversation turn into the project catalog history."""
        if not (content := str(text or "").strip()):
            return None
        return _catalog.add_history(self.root, content=content, session_id=str(session_id or ""),
                                    role=str(role or "assistant"), source=f"auto:{origin}", project=str(self.root))

    def taint_source(self, source_ref: str) -> dict[str, Any]:
        """Mark all global and project memories referencing ``source_ref`` as tainted."""
        ref = str(source_ref or "").strip()
        if not ref:
            raise ValueError("source_ref must be a non-empty string")
        now, global_tainted, project_tainted = now_iso(), [], []
        with self._connect_global() as conn:
            with conn:
                for r in conn.execute("SELECT id, source_refs FROM memories").fetchall():
                    if ref in _norm_refs(r["source_refs"]):
                        conn.execute("UPDATE memories SET tainted=1, updated_at=? WHERE id=?", (now, r["id"]))
                        global_tainted.append(f"gmem:{r['id']}")
        if global_tainted:
            _GLOBAL_CACHE.invalidate(self._db_key)
        meta, changed = self._read_json(self._trust_meta_path), False
        for mem_id, info in meta.items():
            if isinstance(info, dict) and ref in _norm_refs(info.get("source_refs")):
                info["tainted"], info["tainted_at"] = True, now
                tainted_by = info.setdefault("tainted_by", [])
                if ref not in tainted_by:
                    tainted_by.append(ref)
                project_tainted.append(mem_id)
                changed = True
        if changed:
            atomic_write_json(self._trust_meta_path, meta, indent=2)
        return {"source_ref": ref, "global_tainted": global_tainted,
                "project_tainted": project_tainted, "total": len(global_tainted) + len(project_tainted)}
