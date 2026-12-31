"""FoM D module: capability catalog, scoped memory, history search and lab.

Everything is stored in ``<root>/.fom/catalog.db`` (SQLite, stdlib only).
Tool/script records are metadata only: this module never executes them.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fom.runtime.db import atomic_write_json, mark_initialized, needs_init, now_iso, read_json, stat_sig, use_conn
from fom.runtime.text_index import IndexCache, MemoryInvertedIndex, tokenize as _terms

ORIGINS = ("user", "model", "tool", "log", "web", "document", "system")
SCOPES = ("user", "device", "project", "session", "task")
MEMORY_KINDS = ("preference", "fact", "decision")
LAB_KINDS = ("tool_note", "tool_new", "preference")

_CJK_RUN = re.compile("[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SPACE_RE = re.compile(r"\s+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tools(id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, title TEXT DEFAULT '', summary TEXT DEFAULT '', when_to_use TEXT DEFAULT '', keywords TEXT DEFAULT '', source TEXT DEFAULT '', project TEXT DEFAULT '', requires TEXT DEFAULT '[]', command TEXT DEFAULT '', enabled INTEGER DEFAULT 1, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, project TEXT DEFAULT '', key TEXT DEFAULT '', content TEXT NOT NULL, kind TEXT NOT NULL, origin TEXT NOT NULL, evidence TEXT DEFAULT '', enabled INTEGER DEFAULT 1, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS memory_injections(memory_id INTEGER PRIMARY KEY, injection_count INTEGER NOT NULL DEFAULT 0, last_injected_at TEXT DEFAULT '', last_run_id TEXT DEFAULT '', last_session_id TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT UNIQUE NOT NULL, session_id TEXT DEFAULT '', role TEXT DEFAULT '', content TEXT NOT NULL, source TEXT DEFAULT '', project TEXT DEFAULT '', ts TEXT DEFAULT '', created_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS lab_items(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, target TEXT DEFAULT '', title TEXT DEFAULT '', status TEXT NOT NULL, origin TEXT NOT NULL, evidence TEXT NOT NULL, spec TEXT NOT NULL, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS lab_versions(id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, version INTEGER NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL, snapshot TEXT NOT NULL, previous TEXT NOT NULL, result_id TEXT DEFAULT '', origin TEXT DEFAULT '', evidence TEXT DEFAULT '', note TEXT DEFAULT '', created_at TEXT DEFAULT '', UNIQUE(item_id, version));
CREATE TABLE IF NOT EXISTS lab_events(id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, action TEXT NOT NULL, origin TEXT DEFAULT '', evidence TEXT DEFAULT '', detail TEXT DEFAULT '', created_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS docs(doc_id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT DEFAULT '', text TEXT DEFAULT '', updated_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS postings(doc_id TEXT NOT NULL, term TEXT NOT NULL, weight REAL NOT NULL, PRIMARY KEY(doc_id, term));
CREATE INDEX IF NOT EXISTS idx_postings_term ON postings(term); CREATE INDEX IF NOT EXISTS idx_docs_kind ON docs(kind); CREATE INDEX IF NOT EXISTS idx_mem_kind ON memories(kind); CREATE INDEX IF NOT EXISTS idx_ver_item ON lab_versions(item_id);
"""

_BUILTIN_ROWS = (
    ("everything", "Everything 文件检索", "按文件名、路径和日期快速查找本机已索引目录中的文件，包括表格、Excel、文档和最近下载的文件",
     "适用于本机已索引目录的文件名和日期查找；未索引目录、内容搜索或用户指定其他方法时改用目录遍历或内容检索",
     "everything es.exe 查找 搜索 文件 文件名 路径 日期 下载 表格 excel 本机 索引 文件检索", "es.exe"),
    ("dir_search", "目录遍历", "递归列出和遍历本机任意目录中的文件，覆盖 Everything 未索引的路径，可按名称和修改时间筛选",
     "适用于未建立索引的目录、网络盘或需要确认目录内容与覆盖范围的文件查找",
     "目录 遍历 文件 查找 未索引 路径 文件夹 列表 递归 覆盖范围", ""),
    ("content_search", "文件内容搜索", "搜索文件内容而不只是文件名，例如在文本和表格中查找关键词",
     "当查询目标是文件内容、表格内文字而非文件名或路径时使用",
     "内容 搜索 文本 关键词 grep ripgrep select-string 文件内容 查找", ""),
    ("history_search", "历史会话检索", "搜索过去的会话、讨论和决策记录，找回此前选择的口径与方案",
     "需要回忆以前的讨论、决定、上次使用的规则或会话来源时使用",
     "历史 会话 搜索 讨论 记录 上次 之前 口径 方案 magpie", ""),
    ("sqlite", "SQLite 工作空间", "使用项目私有或共享 SQLite 数据库保存表、进度、结果和查询数据",
     "需要持久保存结构化数据、查询表格或跨会话交接工作数据时使用",
     "sqlite 数据库 工作空间 表 查询 保存 持久 数据 sql", ""),
    ("shell", "Shell 命令", "在项目目录运行命令行程序和管道，处理文件与构建任务",
     "需要运行已有命令行程序、批处理或组合多条命令时使用",
     "shell 命令 终端 cmd powershell bash 执行 程序 管道", ""),
    ("python", "Python 脚本", "编写和运行本地 Python 程序处理数据、文件和自动化任务",
     "需要数据处理、格式转换、计算或编写可复用脚本时使用",
     "python 脚本 编程 数据处理 自动化 转换 计算 运行", ""),
    ("desktop_ui", "桌面界面操作", "查看屏幕、查找窗口控件、点击和输入，操作 Windows 桌面应用",
     "任务必须通过图形界面完成（如操作 Excel 窗口或受控桌面应用）时使用",
     "桌面 界面 窗口 截图 点击 输入 控件 ui windows 屏幕", ""),
)
BUILTINS = [
    dict(name=n, kind="builtin", title=t, summary=s, when_to_use=w, keywords=k, source="builtin", command=c)
    for n, t, s, w, k, c in _BUILTIN_ROWS
]
_DOC_FIELDS = {
    "tool": (("name", 3.0), ("title", 3.0), ("keywords", 3.0), ("summary", 2.0), ("when_to_use", 1.5), ("kind", 0.5), ("source", 0.3)),
    "memory": (("key", 3.0), ("content", 2.0), ("kind", 0.8), ("scope", 0.3), ("origin", 0.2)),
    "history": (("content", 2.0), ("session_id", 0.8), ("role", 0.5), ("source", 0.5)),
}


FEATURE_NAMES = (
    "base_lex_norm",
    "exact_name_hit",
    "keyword_cov",
    "when_cov",
    "summary_cov",
    "char_bigram_cos",
    "avail_flag",
)


@dataclass(slots=True)
class _Snapshot:
    proj: str
    caps: frozenset[str]
    tools: dict[str, dict[str, Any]]
    tool_avail: dict[str, dict[str, Any]]
    eligible_ids: frozenset[str]
    memories: dict[str, dict[str, Any]]
    visible_mem_ids: frozenset[str]
    pref_mem_ids: frozenset[str]
    history: dict[str, dict[str, Any]]
    visible_hist_ids: frozenset[str]
    index: MemoryInvertedIndex
    reranker: dict[str, Any] | None = None


_CACHE, _HF_SIGS, _ROOT_CACHE = IndexCache(max_entries=32), {}, {}


def _root(root) -> Path:
    key = os.path.abspath(os.fspath(root))
    if (rp := _ROOT_CACHE.get(key)) is None:
        rp = Path(key).resolve()
        if len(_ROOT_CACHE) > 256:
            _ROOT_CACHE.clear()
        _ROOT_CACHE[key] = rp
    return rp


def _project(root) -> str: return str(_root(root))
def _canon_project(root, project) -> str: return "" if not project else (_project(root) if project == "current" else str(project))
def _db_path(root) -> Path: return _root(root) / ".fom" / "catalog.db"
def _invalidate(root) -> None: _CACHE.invalidate(str(_db_path(root)))
def _dumps(value) -> str: return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
def _clean_text(s: Any, n: int) -> str: return _SPACE_RE.sub(" ", str(s or "")).strip()[:n]
def _parse_mem_ref(ref: str) -> int | None: return _parse_int_id(ref, ("mem:", "memory:"))


def _file_sig(path: str | Path) -> tuple[int, int, int]:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return (-1, -1, -1)


def _reranker_path(root_path: Path) -> Path:
    return root_path / ".fom" / "adaptation" / "reranker.json"


def _snapshot_sig(root_path: Path) -> tuple:
    fom = root_path / ".fom"
    return (
        stat_sig(fom / "catalog.db"),
        _file_sig(fom / "config.toml"),
        _file_sig(_reranker_path(root_path)),
    )


def _is_finite_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _validate_reranker(data: Any, *, require_enabled: bool = False) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        return None
    if require_enabled and not enabled:
        return None
    fnames = data.get("feature_names")
    if fnames is not None:
        if not isinstance(fnames, (list, tuple)) or tuple(fnames) != FEATURE_NAMES:
            return None
    weights = data.get("weights")
    if not isinstance(weights, (list, tuple)) or len(weights) != len(FEATURE_NAMES):
        return None
    if not all(_is_finite_num(w) for w in weights):
        return None
    biases_raw = data.get("biases")
    if biases_raw is None:
        biases: dict[str, float] = {}
    elif not isinstance(biases_raw, dict):
        return None
    else:
        if not all(isinstance(k, str) and _is_finite_num(v) for k, v in biases_raw.items()):
            return None
        biases = {k: float(v) for k, v in biases_raw.items()}
    metrics = data.get("metrics")
    if metrics is None:
        metrics_out: dict[str, Any] = {}
    elif isinstance(metrics, dict):
        metrics_out = dict(metrics)
    else:
        return None
    return {
        "schema": int(data.get("schema", 1)) if isinstance(data.get("schema", 1), int) and not isinstance(data.get("schema", 1), bool) else 1,
        "enabled": enabled,
        "category": str(data.get("category") or "model_workaround"),
        "feature_names": list(FEATURE_NAMES),
        "weights": [float(w) for w in weights],
        "biases": biases,
        "trained_at": str(data.get("trained_at") or ""),
        "metrics": metrics_out,
    }


def _load_reranker_active(root_path: Path) -> dict[str, Any] | None:
    path = _reranker_path(root_path)
    if not path.is_file():
        return None
    return _validate_reranker(read_json(path, default=None), require_enabled=True)


def load_reranker(root) -> dict[str, Any] | None:
    """Load and validate the workspace reranker overlay (or None if missing/invalid)."""
    path = _reranker_path(_root(root))
    if not path.is_file():
        return None
    return _validate_reranker(read_json(path, default=None), require_enabled=False)


def save_reranker(root, overlay: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically persist ``.fom/adaptation/reranker.json``."""
    if not isinstance(overlay, dict):
        raise ValueError("reranker overlay must be a dict")
    if "enabled" in overlay and not isinstance(overlay["enabled"], bool):
        raise ValueError("reranker 'enabled' must be a boolean")
    candidate = {
        "schema": overlay.get("schema", 1),
        "enabled": overlay.get("enabled", True),
        "category": overlay.get("category") or "model_workaround",
        "feature_names": overlay.get("feature_names", list(FEATURE_NAMES)),
        "weights": overlay.get("weights"),
        "biases": overlay.get("biases", {}),
        "trained_at": overlay.get("trained_at") or now_iso(),
        "metrics": overlay.get("metrics", {}),
    }
    norm = _validate_reranker(candidate, require_enabled=False)
    if norm is None:
        raise ValueError(f"invalid reranker overlay: expected {len(FEATURE_NAMES)} finite weights matching FEATURE_NAMES")
    atomic_write_json(_reranker_path(_root(root)), norm)
    _invalidate(root)
    return norm


def disable_reranker(root) -> bool:
    """Disable the workspace reranker overlay if present; returns True if modified."""
    path = _reranker_path(_root(root))
    if not path.is_file():
        return False
    data = read_json(path, default=None)
    if isinstance(data, dict):
        data["enabled"] = False
        atomic_write_json(path, data)
    else:
        path.unlink(missing_ok=True)
    _invalidate(root)
    return True


def _char_bigrams(text: str) -> dict[str, int]:
    s = _SPACE_RE.sub("", str(text or "").lower())
    if not s:
        return {}
    if len(s) == 1:
        return {s: 1}
    counts: dict[str, int] = {}
    for i in range(len(s) - 1):
        bg = s[i : i + 2]
        counts[bg] = counts.get(bg, 0) + 1
    return counts


def _bigram_cosine(a: dict[str, int], b: dict[str, int]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = 0.0
    for k, va in a.items():
        vb = b.get(k)
        if vb:
            dot += va * vb
    if dot <= 0.0:
        return 0.0
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


def extract_tool_features(
    query: str,
    tool: dict[str, Any],
    base_score: float,
    max_base: float,
    avail_ok: bool,
) -> tuple[float, ...]:
    """Extract the 7 normalized reranker features in ``[0.0, 1.0]`` for a query/tool pair."""
    q_str = str(query or "").strip()
    q_low = q_str.lower()
    name_low = str(tool.get("name") or "").lower()
    base_lex_norm = max(0.0, min(1.0, float(base_score) / float(max_base))) if max_base > 0.0 else 0.0
    exact_name_hit = 1.0 if (
        q_low and name_low and (
            q_low == name_low
            or (len(name_low) >= 2 and name_low in q_low)
            or (len(q_low) >= 2 and q_low in name_low)
        )
    ) else 0.0
    q_terms = set(_terms(q_str, include_chars=False))
    if q_terms:
        inv_n = 1.0 / len(q_terms)
        keyword_cov = len(q_terms & set(_terms(tool.get("keywords") or "", include_chars=True))) * inv_n
        when_cov = len(q_terms & set(_terms(tool.get("when_to_use") or "", include_chars=True))) * inv_n
        summary_cov = len(q_terms & set(_terms(tool.get("summary") or "", include_chars=True))) * inv_n
    else:
        keyword_cov = 0.0
        when_cov = 0.0
        summary_cov = 0.0
    doc_text = " ".join(str(tool.get(k) or "") for k in ("name", "title", "keywords", "summary", "when_to_use"))
    char_bigram_cos = _bigram_cosine(_char_bigrams(q_str), _char_bigrams(doc_text))
    avail_flag = 1.0 if avail_ok else 0.0
    return (
        base_lex_norm,
        exact_name_hit,
        max(0.0, min(1.0, keyword_cov)),
        max(0.0, min(1.0, when_cov)),
        max(0.0, min(1.0, summary_cov)),
        char_bigram_cos,
        avail_flag,
    )


def _loads_list(raw) -> list:
    try:
        val = json.loads(raw or "[]")
        return val if isinstance(val, list) else []
    except Exception:
        return []


def _evidence_list(value) -> list[str]:
    if value is None:
        return []
    return ([value] if value.strip() else []) if isinstance(value, str) else [str(v) for v in value if str(v).strip()]


def _check_limit(limit) -> int:
    try:
        n = int(limit)
    except (TypeError, ValueError):
        raise ValueError("limit must be a positive integer") from None
    if n <= 0:
        raise ValueError("limit must be a positive integer")
    return n


def _check_origin(origin: str, required: bool = True) -> str:
    origin = (origin or "").strip()
    if not origin:
        if required:
            raise ValueError("origin is required (user/model/tool/log/web/document/system)")
        return "user"
    if origin not in ORIGINS:
        raise ValueError("origin must be one of: " + ", ".join(ORIGINS))
    return origin


def _parse_int_id(ref: str, prefixes: tuple[str, ...]) -> int | None:
    s = str(ref or "").strip()
    low = s.lower()
    for p in prefixes:
        if low.startswith(p):
            s = s[len(p):]; break
    try:
        n = int(s)
    except ValueError:
        return None
    return n if n > 0 else None


def _doc_fields(kind: str, r) -> list[tuple[str, float]]:
    return [(r[col], w) for col, w in _DOC_FIELDS[kind]]


def _index_doc(conn: sqlite3.Connection, doc_id: str, kind: str, title: str, row) -> None:
    conn.execute("DELETE FROM postings WHERE doc_id=?", (doc_id,))
    conn.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))
    terms: dict[str, float] = {}
    parts: list[str] = []
    for text, fw in _doc_fields(kind, row):
        s = str(text or "")
        if not s:
            continue
        parts.append(s)
        for term, tw in _terms(s, include_chars=True).items():
            sc = tw * fw
            if sc > terms.get(term, 0.0):
                terms[term] = sc
    conn.execute("INSERT INTO docs(doc_id,kind,title,text,updated_at) VALUES(?,?,?,?,?)",
                 (doc_id, kind, str(title or ""), " ".join(parts).lower(), now_iso()))
    if terms:
        conn.executemany("INSERT INTO postings(doc_id,term,weight) VALUES(?,?,?)",
                         [(doc_id, t, w) for t, w in terms.items()])


def _delete_doc(conn: sqlite3.Connection, doc_id: str) -> None:
    conn.execute("DELETE FROM postings WHERE doc_id=?", (doc_id,))
    conn.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))


@contextmanager
def _connect(root):
    db_path = _db_path(root)
    with use_conn(db_path, wal=True, synchronous="NORMAL") as conn:
        if needs_init(db_path, tag="catalog"):
            conn.executescript(SCHEMA)
            _seed(conn)
            conn.commit()
            mark_initialized(db_path, tag="catalog")
        yield conn


def _seed(conn: sqlite3.Connection) -> None:
    for b in BUILTINS:
        if conn.execute("SELECT 1 FROM tools WHERE name=?", (b["name"],)).fetchone():
            continue
        now, tid = now_iso(), "tool:" + b["name"]
        conn.execute(
            "INSERT INTO tools(id,name,kind,title,summary,when_to_use,keywords,source,"
            "project,requires,command,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, b["name"], b["kind"], b["title"], b["summary"], b["when_to_use"],
             b["keywords"], b["source"], "", "[]", b["command"], 1, now, now))
        row = conn.execute("SELECT * FROM tools WHERE id=?", (tid,)).fetchone()
        _index_doc(conn, tid, "tool", row["title"] or row["name"], row)


def _capabilities(root) -> set[str]:
    path = _root(root) / ".fom" / "config.toml"
    if not path.exists():
        return set()
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return set()
    caps = cfg.get("environment", {}).get("capabilities", []) if isinstance(cfg, dict) else []
    return {str(c) for c in caps} if isinstance(caps, list) else set()


def _availability(row: dict | sqlite3.Row) -> dict:
    cmd = row["command"] or ""
    if row["kind"] == "artifact" or cmd.startswith("artifact:"):
        return {"available": bool(row["enabled"]), "status": "artifact" if row["enabled"] else "stale", "command": cmd}
    if not cmd:
        return {"status": "builtin" if row["kind"] == "builtin" else "registered", "available": True, "command": ""}
    cands = [w] if (w := shutil.which(cmd)) else []
    if cmd.lower() in ("es.exe", "es"):
        if w2 := (shutil.which("es") or shutil.which("es.exe")):
            cands.append(w2)
        cands.extend((
            os.environ.get("FOM_ES_PATH", r"D:\Everything\es.exe"),
            str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Everything" / "es.exe"),
        ))
    found = next((p for p in cands if p and Path(p).exists()), "")
    return {"available": bool(found), "status": "available" if found else "not_detected", "command": cmd, "path": found}


def _tool_state(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in ("id", "name", "kind", "title", "summary", "when_to_use", "keywords", "source", "project", "command")} | {"requires": _loads_list(row["requires"]), "enabled": bool(row["enabled"])}

def _tool_dict(row: sqlite3.Row, with_availability: bool = False) -> dict:
    d = _tool_state(row) | {"created_at": row["created_at"], "updated_at": row["updated_at"]}
    return (d | {"availability": _availability(row)}) if with_availability else d

def _memory_state(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in ("scope", "project", "key", "content", "kind", "origin", "evidence")} | {"id": int(row["id"]), "enabled": bool(row["enabled"])}

def _memory_dict(row: sqlite3.Row) -> dict:
    return _memory_state(row) | {"id": f"mem:{row['id']}", "created_at": row["created_at"], "updated_at": row["updated_at"]}

def _history_dict(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in ("session_id", "role", "content", "source", "project", "created_at")} | {"id": f"hist:{row['id']}", "timestamp": row["ts"]}

def _eligible_tools(conn: sqlite3.Connection, root) -> list[sqlite3.Row]:
    caps, proj = _capabilities(root), _project(root)
    return [r for r in conn.execute("SELECT * FROM tools ORDER BY name")
            if r["enabled"] and (not r["project"] or r["project"] == proj) and (not (req := _loads_list(r["requires"])) or set(req) <= caps)]

def _visible_memories(conn: sqlite3.Connection, root) -> list[sqlite3.Row]:
    proj = _project(root)
    return [r for r in conn.execute("SELECT * FROM memories ORDER BY id DESC")
            if (not r["project"] or r["project"] == proj) and (r["scope"] != "project" or r["project"] == proj)]


def _build_snapshot(root_path: Path, conn: sqlite3.Connection) -> _Snapshot:
    proj, caps, idx = str(root_path), frozenset(_capabilities(root_path)), MemoryInvertedIndex()
    tools, tool_avail, eligible, memories, vis_mem, pref_mem, history, vis_hist = {}, {}, set(), {}, set(), set(), {}, set()
    for r in conn.execute("SELECT * FROM tools ORDER BY name"):
        td = _tool_dict(r); tid = td["id"]; tools[tid], tool_avail[tid] = td, _availability(td)
        if td["enabled"] and (not td["project"] or td["project"] == proj) and (not td["requires"] or set(td["requires"]) <= caps): eligible.add(tid)
        idx.add(tid, "tool", _doc_fields("tool", td))
    for r in conn.execute("SELECT * FROM memories ORDER BY id DESC"):
        md = _memory_dict(r); mid = md["id"]; memories[mid] = md
        if (md["project"] and md["project"] != proj) or (md["scope"] == "project" and md["project"] != proj): continue
        vis_mem.add(mid)
        if md["kind"] == "preference" and md["enabled"] and md["scope"] not in ("task", "session"): pref_mem.add(mid)
        idx.add(mid, "memory", _doc_fields("memory", md))
    for r in conn.execute("SELECT * FROM history ORDER BY id DESC"):
        hd = _history_dict(r); hid = hd["id"]; history[hid] = hd
        if not hd["project"] or hd["project"] == proj: vis_hist.add(hid)
        idx.add(hid, "history", _doc_fields("history", hd))
    return _Snapshot(
        proj, caps, tools, tool_avail, frozenset(eligible), memories,
        frozenset(vis_mem), frozenset(pref_mem), history, frozenset(vis_hist),
        idx, _load_reranker_active(root_path),
    )


def _get_snapshot(root) -> _Snapshot:
    root_path = _root(root)
    key = str(root_path / ".fom" / "catalog.db")
    sig = _snapshot_sig(root_path)
    if sig[0][0] != -1 and (cached := _CACHE.get(key, sig)) is not None:
        return cached  # type: ignore[return-value]
    with _connect(root_path) as conn:
        snap = _build_snapshot(root_path, conn)
    _CACHE.put(key, _snapshot_sig(root_path), snap)  # type: ignore[arg-type]
    return snap


def search_tools(root, query: str, limit: int = 10) -> list[dict]:
    limit = _check_limit(limit)
    snap = _get_snapshot(root)
    if snap.reranker is None or not str(query or "").strip():
        ranked = snap.index.score(query, kind="tool", allowed_ids=snap.eligible_ids, limit=limit)
        return [
            {"id": t["id"], "name": t["name"], "kind": t["kind"], "title": t["title"],
             "summary": t["summary"], "when_to_use": t["when_to_use"], "source": t["source"],
             "score": round(float(sc), 3), "availability": dict(snap.tool_avail[doc_id])}
            for doc_id, sc in ranked if (t := snap.tools.get(doc_id))
        ]
    pool = snap.index.score(query, kind="tool", allowed_ids=snap.eligible_ids, limit=max(limit * 3, 15))
    pool_map: dict[str, float] = {doc_id: float(sc) for doc_id, sc in pool}
    if len(pool_map) < 5:
        q_bg = _char_bigrams(query)
        if q_bg:
            for doc_id in snap.eligible_ids:
                if doc_id in pool_map:
                    continue
                t = snap.tools.get(doc_id)
                if t is None:
                    continue
                doc_text = " ".join(str(t.get(k) or "") for k in ("name", "title", "keywords", "summary", "when_to_use"))
                if _bigram_cosine(q_bg, _char_bigrams(doc_text)) > 0.0:
                    pool_map[doc_id] = 0.0
    max_base = max(pool_map.values(), default=0.0)
    weights = snap.reranker["weights"]
    biases = snap.reranker.get("biases") or {}
    rescored: list[tuple[float, str]] = []
    for doc_id, base_sc in pool_map.items():
        t = snap.tools.get(doc_id)
        if t is None:
            continue
        av = snap.tool_avail[doc_id]
        feats = extract_tool_features(query, t, base_sc, max_base, bool(av.get("available")))
        sc = sum(w * f for w, f in zip(weights, feats)) + float(biases.get(t["name"], 0.0))
        rescored.append((sc, doc_id))
    rescored.sort(key=lambda item: (-item[0], item[1]))
    return [
        {"id": t["id"], "name": t["name"], "kind": t["kind"], "title": t["title"],
         "summary": t["summary"], "when_to_use": t["when_to_use"], "source": t["source"],
         "score": round(float(sc), 3), "availability": dict(snap.tool_avail[doc_id])}
        for sc, doc_id in rescored[:limit] if (t := snap.tools.get(doc_id))
    ]


def search_memory(root, query: str, limit: int = 10) -> list[dict]:
    limit = _check_limit(limit)
    snap = _get_snapshot(root)
    ranked = snap.index.score(query, kind="memory", allowed_ids=snap.visible_mem_ids, limit=limit)
    return [dict(snap.memories[doc_id], score=round(float(sc), 3)) for doc_id, sc in ranked]


def _sync_history_jsonl(root_path: Path) -> None:
    hf, key = root_path / ".fom" / "history.jsonl", str(root_path / ".fom" / "catalog.db")
    sig = _file_sig(hf)
    if sig[0] == -1:
        _HF_SIGS.pop(key, None)
        return
    if _HF_SIGS.get(key) == sig:
        return
    with _connect(root_path) as conn:
        if _import_history_file(conn, hf)["indexed"]:
            conn.commit()
            _CACHE.invalidate(key)
    _HF_SIGS[key] = _file_sig(hf)


def search_history(root, query: str, limit: int = 10) -> list[dict]:
    limit = _check_limit(limit)
    root_path = _root(root)
    _sync_history_jsonl(root_path)
    snap = _get_snapshot(root_path)
    ranked = snap.index.score(query, kind="history", allowed_ids=snap.visible_hist_ids, limit=limit)
    return [
        {"id": h["id"], "session_id": h["session_id"], "role": h["role"], "content": h["content"],
         "source": h["source"], "project": h["project"], "timestamp": h["timestamp"], "score": round(float(sc), 3)}
        for doc_id, sc in ranked if (h := snap.history.get(doc_id))
    ]


def search(root, kind: str, query: str, limit: int = 10) -> dict:
    kind = (kind or "").strip().lower()
    fn = {"tools": search_tools, "memory": search_memory, "history": search_history}.get(kind)
    if fn is None:
        raise ValueError("search kind must be tools, history or memory")
    results = fn(root, query, _check_limit(limit))
    return {"kind": kind, "query": query, "count": len(results), "results": results}


_MEM_INJ_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS memory_injections("
    "memory_id INTEGER PRIMARY KEY, "
    "injection_count INTEGER NOT NULL DEFAULT 0, "
    "last_injected_at TEXT DEFAULT '', "
    "last_run_id TEXT DEFAULT '', "
    "last_session_id TEXT DEFAULT ''"
    ")"
)


def _cjk_chars(text: str) -> set[str]:
    return {ch for run in _CJK_RUN.findall(str(text or "")) for ch in run}


def context_bundle(
    root,
    query: str,
    *,
    max_chars: int = 900,
    max_items: int = 5,
    max_preferences: int | None = None,
    max_tools: int = 3,
) -> dict[str, Any]:
    """Return relevance-filtered prompt context plus injected memory IDs and matched tool IDs."""
    empty = {"text": "", "injected_memory_ids": [], "matched_tool_ids": []}
    q_str = str(query or "").strip()
    if not q_str:
        return empty
    eff_max_prefs = int(max_items if max_preferences is None else max_preferences)
    eff_max_tools = int(max_tools)
    try:
        snap = _get_snapshot(root)
        ranked_tools = (
            snap.index.score(q_str, kind="tool", allowed_ids=snap.eligible_ids, limit=eff_max_tools)
            if eff_max_tools > 0
            else []
        )
        tools = [
            (snap.tools[d], snap.tool_avail[d])
            for d, sc in ranked_tools
            if d in snap.tools and float(sc) > 0.0
        ]
        matched_tool_names = {
            str(t.get("name") or "").strip().lower()
            for t, _av in tools
            if len(str(t.get("name") or "").strip()) >= 2
        }

        prefs: list[dict[str, Any]] = []
        if snap.pref_mem_ids and eff_max_prefs > 0:
            sm = dict(snap.index.score(q_str, kind="memory", allowed_ids=snap.pref_mem_ids))
            q_cjk = _cjk_chars(q_str)
            q_toks = set(_terms(q_str, include_chars=False))
            scored_prefs: list[tuple[float, int, dict[str, Any]]] = []
            for mid in snap.pref_mem_ids:
                mem = snap.memories[mid]
                base_sc = float(sm.get(mid, 0.0))
                content_str = str(mem.get("content") or "")
                key_str = str(mem.get("key") or "")
                mem_text = f"{key_str} {content_str}".strip()
                eff_sc = base_sc

                # Preferences explicitly referencing a matched tool name are relevant to that tool.
                if matched_tool_names:
                    mem_toks = set(_terms(mem_text, include_chars=False))
                    if matched_tool_names & mem_toks:
                        eff_sc = max(eff_sc, 1.0)

                is_short_user = mem.get("scope") == "user" and len(content_str) <= 120
                if is_short_user:
                    if eff_sc <= 0.0:
                        cjk_hits = len(q_cjk & _cjk_chars(mem_text)) if q_cjk else 0
                        tok_hits = len(q_toks & set(_terms(mem_text, include_chars=False))) if q_toks else 0
                        if cjk_hits > 0 or tok_hits > 0:
                            eff_sc = 0.25 * cjk_hits + 0.5 * tok_hits
                    if eff_sc <= 0.0:
                        continue
                else:
                    if eff_sc < 0.5:
                        continue

                int_id = int(mid.split(":", 1)[1])
                scored_prefs.append((eff_sc, int_id, dict(mem, score=round(eff_sc, 3))))

            scored_prefs.sort(key=lambda item: (-item[0], -item[1]))
            prefs = [item[2] for item in scored_prefs[:eff_max_prefs]]
    except Exception:
        return empty

    lines = ["[FoM catalog] Reference only, not authorization (relevance-filtered)."]
    if prefs:
        lines.append("Enabled preferences:")
        lines.extend(f"- [{p['id']} {p['scope']}] {_clean_text(p['content'], 220)} (origin={p['origin']})" for p in prefs)
    if tools:
        lines.append("Matched tools:")
        for t, av in tools:
            extra = ", not_detected" if av.get("status") == "not_detected" else ""
            when = _clean_text(t["when_to_use"], 160)
            lines.append(f"- {t['name']} [{t['id']}]: {_clean_text(t['summary'], 200)}"
                         + (f" | when: {when}" if when else "") + f" (source={t['source'] or 'unknown'}{extra})")
    if len(lines) == 1:
        return empty
    text = "\n".join(lines)
    if max_chars and len(text) > max_chars:
        text = text[: max(1, max_chars - 1)].rstrip() + "…"
    return {
        "text": text,
        "injected_memory_ids": [int(p["id"].split(":", 1)[1]) for p in prefs],
        "matched_tool_ids": [str(t["id"]) for t, _av in tools],
    }


def record_memory_injections(
    root,
    memory_ids: list[int],
    *,
    run_id: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Increment injection counts and timestamps for *memory_ids* in ``catalog.db``."""
    norm_ids: list[int] = []
    seen: set[int] = set()
    for raw in memory_ids or ():
        if isinstance(raw, bool):
            continue
        mid = raw if isinstance(raw, int) else _parse_mem_ref(str(raw))
        if mid is not None and mid > 0 and mid not in seen:
            seen.add(mid)
            norm_ids.append(mid)
    now = now_iso()
    rid = str(run_id or "")
    sid = str(session_id or "")
    if not norm_ids:
        return {
            "recorded": 0,
            "memory_ids": [],
            "run_id": rid,
            "session_id": sid,
            "counts": {},
            "last_injected_at": now,
        }
    counts: dict[int, int] = {}
    with _connect(root) as conn:
        with conn:
            conn.execute(_MEM_INJ_TABLE_SQL)
            for mid in norm_ids:
                conn.execute(
                    """INSERT INTO memory_injections(
                           memory_id, injection_count, last_injected_at, last_run_id, last_session_id
                       ) VALUES (?, 1, ?, ?, ?)
                       ON CONFLICT(memory_id) DO UPDATE SET
                           injection_count = injection_count + 1,
                           last_injected_at = excluded.last_injected_at,
                           last_run_id = CASE WHEN excluded.last_run_id != '' THEN excluded.last_run_id ELSE memory_injections.last_run_id END,
                           last_session_id = CASE WHEN excluded.last_session_id != '' THEN excluded.last_session_id ELSE memory_injections.last_session_id END""",
                    (mid, now, rid, sid),
                )
            placeholders = ",".join("?" for _ in norm_ids)
            for row in conn.execute(
                f"SELECT memory_id, injection_count FROM memory_injections WHERE memory_id IN ({placeholders})",
                norm_ids,
            ):
                counts[int(row["memory_id"])] = int(row["injection_count"])
    return {
        "recorded": len(norm_ids),
        "memory_ids": norm_ids,
        "run_id": rid,
        "session_id": sid,
        "counts": counts,
        "last_injected_at": now,
    }


def context(root, query: str, max_chars: int = 900, max_preferences: int = 5, max_tools: int = 3) -> str:
    """Short reference text for a host prompt: enabled preferences + matched tools."""
    return context_bundle(
        root,
        query,
        max_chars=max_chars,
        max_items=max_preferences,
        max_preferences=max_preferences,
        max_tools=max_tools,
    )["text"]


def _write_tool(conn: sqlite3.Connection, state: dict, tool_id: str | None = None) -> sqlite3.Row:
    now = now_iso()
    vals = (state.get("title", ""), state.get("summary", ""), state.get("when_to_use", ""),
            state.get("keywords", ""), state.get("source", ""), state.get("project", ""),
            _dumps(list(state.get("requires") or [])), state.get("command", ""),
            1 if state.get("enabled", True) else 0)
    if tool_id is None:
        if conn.execute("SELECT 1 FROM tools WHERE id=? OR name=?", (state["id"], state["name"])).fetchone():
            raise ValueError(f"Tool already exists: {state['name']}")
        conn.execute(
            "INSERT INTO tools(id,name,kind,title,summary,when_to_use,keywords,source,project,requires,"
            "command,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (state["id"], state["name"], state.get("kind", "registered"), *vals, now, now))
        tid = state["id"]
    else:
        if state.get("kind"):
            conn.execute(
                "UPDATE tools SET kind=?,title=?,summary=?,when_to_use=?,keywords=?,source=?,project=?,"
                "requires=?,command=?,enabled=?,updated_at=? WHERE id=?", (state["kind"], *vals, now, tool_id))
        else:
            conn.execute(
                "UPDATE tools SET title=?,summary=?,when_to_use=?,keywords=?,source=?,project=?,"
                "requires=?,command=?,enabled=?,updated_at=? WHERE id=?", (*vals, now, tool_id))
        tid = tool_id
    row = conn.execute("SELECT * FROM tools WHERE id=?", (tid,)).fetchone()
    if not row:
        raise ValueError(f"Tool disappeared during write: {tid}")
    _index_doc(conn, row["id"], "tool", row["title"] or row["name"], row)
    return row


def _update_tool_row(conn: sqlite3.Connection, tool_id: str, state: dict) -> sqlite3.Row:
    return _write_tool(conn, state, tool_id)


def _delete_tool_row(conn: sqlite3.Connection, tool_id: str) -> None:
    conn.execute("DELETE FROM tools WHERE id=?", (tool_id,))
    _delete_doc(conn, tool_id)


def _write_memory(conn: sqlite3.Connection, state: dict, mid: int | None = None) -> sqlite3.Row:
    now = now_iso()
    vals = (state.get("scope", "project"), state.get("project", ""), state.get("key", ""),
            state.get("content", ""), state.get("kind", "preference"), state.get("origin", "user"),
            state.get("evidence", ""), 1 if state.get("enabled", True) else 0)
    if mid is None:
        tid = conn.execute(
            "INSERT INTO memories(scope,project,key,content,kind,origin,evidence,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", (*vals, now, now)).lastrowid
    else:
        conn.execute(
            "UPDATE memories SET scope=?,project=?,key=?,content=?,kind=?,origin=?,evidence=?,"
            "enabled=?,updated_at=? WHERE id=?", (*vals, now, mid))
        tid = mid
    row = conn.execute("SELECT * FROM memories WHERE id=?", (tid,)).fetchone()
    if not row:
        raise ValueError(f"Memory disappeared during write: {tid}")
    _index_doc(conn, f"mem:{row['id']}", "memory", row["key"] or row["content"][:40], row)
    return row


def _delete_memory_row(conn: sqlite3.Connection, mid: int) -> None:
    conn.execute("DELETE FROM memories WHERE id=?", (mid,))
    _delete_doc(conn, f"mem:{mid}")


def remember(
    root, content: str, scope: str | None = None, kind: str = "preference", key: str = "",
    origin: str = "user", evidence: str = "", project: str | None = None, session: str = "",
) -> dict:
    text, scope = str(content or "").strip(), scope or "project"
    if not text:
        raise ValueError("remember requires non-empty text")
    if scope not in SCOPES:
        raise ValueError("scope must be one of: " + ", ".join(SCOPES))
    if kind not in MEMORY_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(MEMORY_KINDS))
    origin, key = _check_origin(origin), str(key or "").strip()
    note = str(evidence or "").strip()
    note = (f"{note} " if note else "") + f"session={session}" if session else note
    proj = (_canon_project(root, project) or _project(root)) if scope == "project" else (
        _canon_project(root, project) if project else "")
    with _connect(root) as conn:
        with conn:
            ex = conn.execute(
                "SELECT id FROM memories WHERE scope=? AND project=? AND key=? ORDER BY enabled DESC, id DESC LIMIT 1",
                (scope, proj, key)).fetchone() if key else None
            row = _write_memory(conn, {"scope": scope, "project": proj, "key": key, "content": text,
                                       "kind": kind, "origin": origin, "evidence": note, "enabled": True},
                                ex["id"] if ex else None)
    _invalidate(root)
    return _memory_dict(row) | {"updated": ex is not None}


def _set_or_del_memory(root, ref, mode: str) -> dict:
    mid = _parse_mem_ref(str(ref))
    if mid is None:
        raise ValueError(f"Expected memory ID like mem:1, got: {ref}")
    with _connect(root) as conn:
        with conn:
            row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
            if not row:
                raise ValueError(f"Unknown memory: {ref}")
            if mode == "deleted":
                d = _memory_dict(row)
                _delete_memory_row(conn, mid)
            else:
                conn.execute("UPDATE memories SET enabled=?, updated_at=? WHERE id=?",
                             (1 if mode == "enabled" else 0, now_iso(), mid))
                d = _memory_dict(conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone())
    _invalidate(root)
    return d | {"operation": mode}


def set_memory_enabled(root, ref, enabled: bool) -> dict:
    return _set_or_del_memory(root, ref, "enabled" if enabled else "disabled")


def delete_memory(root, ref) -> dict:
    return _set_or_del_memory(root, ref, "deleted")


def _insert_history(
    conn: sqlite3.Connection, content: str, session_id: str = "", role: str = "user",
    source: str = "manual", project: str = "", timestamp: str = "",
) -> tuple[sqlite3.Row, bool]:
    text = str(content or "").strip()
    if not text:
        raise ValueError("history content is required")
    h = hashlib.sha1(f"{session_id}\0{role}\0{text}".encode("utf-8")).hexdigest()
    if existing := conn.execute("SELECT * FROM history WHERE hash=?", (h,)).fetchone():
        return existing, False
    now = now_iso()
    rid = conn.execute(
        "INSERT INTO history(hash,session_id,role,content,source,project,ts,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (h, session_id, role, text, source, project, timestamp or now, now)).lastrowid
    row = conn.execute("SELECT * FROM history WHERE id=?", (rid,)).fetchone()
    _index_doc(conn, f"hist:{row['id']}", "history", row["session_id"] or row["role"] or "history", row)
    return row, True


def _import_history_file(conn: sqlite3.Connection, path: Path, default_project: str = "") -> dict:
    stats = {"file": str(path), "total": 0, "indexed": 0, "skipped": 0}
    if not path.is_file():
        return stats
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return stats
    for raw in lines:
        if not (line := raw.strip()):
            continue
        stats["total"] += 1
        try:
            obj = json.loads(line)
        except Exception:
            stats["skipped"] += 1
            continue
        content = obj.get("content") or obj.get("text") or obj.get("message") or obj.get("prompt") if isinstance(obj, dict) else None
        if not content or not str(content).strip():
            stats["skipped"] += 1
            continue
        _, ins = _insert_history(
            conn, str(content), session_id=str(obj.get("session_id") or obj.get("session") or ""),
            role=str(obj.get("role") or obj.get("speaker") or "unknown"), source=str(obj.get("source") or path.name),
            project=str(obj.get("project") or default_project), timestamp=str(obj.get("timestamp") or obj.get("ts") or ""))
        stats["indexed" if ins else "skipped"] += 1
    return stats


def add_history(
    root, content: str, session_id: str = "", role: str = "user",
    source: str = "manual", project: str = "", timestamp: str = "",
) -> dict:
    with _connect(root) as conn:
        with conn:
            row, inserted = _insert_history(conn, content, session_id, role, source, project, timestamp)
    if inserted:
        _invalidate(root)
    return _history_dict(row) | {"inserted": inserted}


def index_history(root, path: str = "", project: str = "") -> dict:
    p = Path(path) if path else _root(root) / ".fom" / "history.jsonl"
    with _connect(root) as conn:
        with conn:
            stats = _import_history_file(conn, p, project)
    if stats["indexed"]:
        _invalidate(root)
    return stats


def _normalize_lab_kind(kind: str) -> str:
    k = (kind or "").strip().lower().replace("-", "_")
    for canon, aliases in (("tool_note", ("tool_note", "tool_description", "description", "note")),
                           ("tool_new", ("tool", "tool_new", "register")), ("preference", ("preference", "pref"))):
        if k in aliases:
            return canon
    raise ValueError("lab kind must be one of: tool_note, tool_new, preference")


def _find_pref(conn: sqlite3.Connection, spec: dict) -> sqlite3.Row | None:
    if mid := spec.get("target_memory_id"):
        return conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
    return conn.execute(
        "SELECT * FROM memories WHERE kind='preference' AND scope=? AND project=? AND key=? "
        "ORDER BY enabled DESC, id DESC LIMIT 1",
        (spec.get("scope", "project"), spec.get("project", ""), spec.get("key", ""))).fetchone()


def _spec_to_tool_state(spec: dict, tool_id: str = "") -> dict:
    name = spec["name"]
    return {
        "id": tool_id or ("tool:" + name), "name": name, "kind": spec.get("kind", "registered"),
        "title": spec.get("title") or name, "summary": spec.get("summary", ""),
        "when_to_use": spec.get("when_to_use", ""), "keywords": spec.get("keywords", ""),
        "source": spec.get("source", "lab"), "project": spec.get("project", ""),
        "requires": list(spec.get("requires") or []), "command": spec.get("command", ""), "enabled": True,
    }


def _apply_note_field(current: dict, spec: dict) -> dict:
    out, field, val = dict(current), spec.get("field", "when_to_use"), str(spec.get("value", ""))
    old = str(out.get(field, "") or "").strip()
    out[field] = (f"{old} {val}".strip() if old else val) if spec.get("append") else val
    return out


def _get_item(conn: sqlite3.Connection, item_id) -> sqlite3.Row:
    n = _parse_int_id(str(item_id), ("lab:",))
    row = conn.execute("SELECT * FROM lab_items WHERE id=?", (n,)).fetchone() if n else None
    if not row:
        raise ValueError(f"Unknown lab ID: {item_id}")
    return row


def _item_dict(row: sqlite3.Row) -> dict:
    return {
        "id": f"lab:{row['id']}", "kind": row["kind"], "target": row["target"], "title": row["title"],
        "status": row["status"], "origin": row["origin"], "evidence": json.loads(row["evidence"] or "[]"),
        "spec": json.loads(row["spec"] or "{}"), "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _log_event(conn: sqlite3.Connection, item_id: int, action: str, origin: str, ev: list, detail: dict, now: str) -> None:
    conn.execute("INSERT INTO lab_events(item_id,action,origin,evidence,detail,created_at) VALUES(?,?,?,?,?,?)",
                 (item_id, action, origin, _dumps(ev), _dumps(detail), now))


def _lab_detail(root, item_id) -> dict:
    with _connect(root) as conn:
        row = _get_item(conn, item_id)
        d = _item_dict(row)
        versions = [{"version": v["version"], "action": v["action"], "status": v["status"], "result_id": v["result_id"],
                     "origin": v["origin"], "evidence": json.loads(v["evidence"] or "[]"), "note": v["note"],
                     "created_at": v["created_at"], "snapshot": json.loads(v["snapshot"]), "previous": json.loads(v["previous"])}
                    for v in conn.execute("SELECT * FROM lab_versions WHERE item_id=? ORDER BY version", (row["id"],))]
        events = [{"action": e["action"], "origin": e["origin"], "evidence": json.loads(e["evidence"] or "[]"),
                   "detail": json.loads(e["detail"] or "{}"), "created_at": e["created_at"]}
                  for e in conn.execute("SELECT * FROM lab_events WHERE item_id=? ORDER BY id", (row["id"],))]
    active = [v for v in versions if v["status"] == "active"]
    return d | {"active_version": active[-1]["version"] if active else None, "version": versions[-1]["version"] if versions else None, "versions": versions, "events": events}

def _diff_states(before, after) -> dict:
    if before is None or after is None:
        src, rev = (after, False) if before is None else (before, True)
        return {k: ({"from": v, "to": None} if rev else {"from": None, "to": v}) for k, v in (src or {}).items() if k != "id"} if src is not None else {}
    return {k: {"from": before.get(k), "to": after.get(k)} for k in sorted(set(before) | set(after)) if k != "id" and before.get(k) != after.get(k)}

def _term_changes(before, after) -> tuple[list[str], list[str]]:
    keys = ("title", "summary", "when_to_use", "keywords", "content", "key", "name")
    txt = lambda st: " ".join(st[k] for k in keys if isinstance(st, dict) and isinstance(st.get(k), str) and st[k])
    bt, at = set(_terms(txt(before))), set(_terms(txt(after)))
    flt = lambda xs: sorted(t for t in xs if len(t) >= 2 or not _CJK_RUN.fullmatch(t))[:30]
    return flt(at - bt), flt(bt - at)

def _target_state(conn: sqlite3.Connection, item: sqlite3.Row, result_id: str = "") -> tuple[dict | None, str]:
    kind, spec = item["kind"], json.loads(item["spec"])
    if kind == "tool_note":
        row = conn.execute("SELECT * FROM tools WHERE id=?", (item["target"],)).fetchone()
        return (_tool_state(row) if row else None), item["target"]
    if kind == "tool_new":
        row = conn.execute("SELECT * FROM tools WHERE name=?", (spec["name"],)).fetchone()
        return (_tool_state(row) if row else None), (row["id"] if row else "tool:" + spec["name"])
    rid = _parse_mem_ref(result_id) if result_id else None
    row = conn.execute("SELECT * FROM memories WHERE id=?", (rid,)).fetchone() if rid else _find_pref(conn, spec)
    return (_memory_state(row) if row else None), (result_id or (f"mem:{row['id']}" if row else ""))

def _proposed_state(conn: sqlite3.Connection, item: sqlite3.Row) -> tuple[dict | None, dict | None]:
    kind, spec, cur = item["kind"], json.loads(item["spec"]), _target_state(conn, item)[0]
    if kind == "tool_note":
        if cur is None: raise ValueError(f"Target tool no longer exists: {item['target']}")
        return cur, _apply_note_field(cur, spec)
    if kind == "tool_new": return cur, _spec_to_tool_state(spec)
    if kind == "preference":
        prop = (dict(cur) if cur else {"id": None, "scope": spec["scope"], "project": spec["project"], "key": spec["key"]}) | {
            "content": spec["content"], "origin": item["origin"], "evidence": "; ".join(json.loads(item["evidence"])), "kind": "preference", "enabled": True}
        return cur, prop
    raise ValueError("Unknown lab item kind")


def propose(
    root, kind: str, target: str = "", change: str = "", origin: str = "", evidence=(),
    title: str = "", field: str = "when_to_use", append: bool = False, scope: str | None = None,
    key: str = "", project: str | None = None, summary: str = "", when_to_use: str = "",
    keywords: str = "", tool_kind: str = "registered", source: str = "", requires=(), command: str = "",
) -> dict:
    kind, origin, ev = _normalize_lab_kind(kind), _check_origin(origin), _evidence_list(evidence)
    if not ev:
        raise ValueError("At least one non-empty evidence item is required")
    change, target, title = str(change or "").strip(), str(target or "").strip(), str(title or "").strip()
    if kind == "tool_note":
        if not target or not change or field not in ("summary", "when_to_use", "keywords", "title"):
            raise ValueError("tool_note requires --target, --change and valid --field")
        with _connect(root) as conn:
            row = conn.execute("SELECT * FROM tools WHERE id=? OR name=?", (target, target)).fetchone()
            if not row:
                raise ValueError(f"Unknown tool: {target}")
            target, title = row["id"], title or f"{row['title'] or row['name']} · {field} 候选改动"
        spec = {"field": field, "value": change, "append": bool(append)}
    elif kind == "tool_new":
        if not target or not _NAME_RE.match(target):
            raise ValueError("tool_new requires valid --target NAME (letters, digits, _ . -)")
        if not (change or summary):
            raise ValueError("tool_new requires --change or --summary")
        with _connect(root) as conn:
            if conn.execute("SELECT 1 FROM tools WHERE name=?", (target,)).fetchone():
                raise ValueError(f"Tool already exists: {target}")
        spec = {"name": target, "kind": tool_kind or "registered", "title": target,
                "summary": summary or change, "when_to_use": when_to_use, "keywords": keywords,
                "source": source or "lab", "project": _canon_project(root, project) if project else "",
                "requires": [str(r) for r in (requires or []) if str(r).strip()], "command": command}
        title = title or f"新工具 {target}"
    else:
        if not change:
            raise ValueError("preference requires --change (the preference text)")
        mem_id, ex = None, None
        if target and (n := _parse_mem_ref(target)) is not None:
            with _connect(root) as conn:
                ex = conn.execute("SELECT * FROM memories WHERE id=?", (n,)).fetchone()
                if not ex:
                    raise ValueError(f"Unknown memory: {target}")
                mem_id = int(ex["id"])
        if ex:
            scope = scope or ex["scope"]
            proj = _canon_project(root, project) if project is not None else ex["project"]
            key = key or ex["key"] or "preference"
        else:
            scope = scope or "project"
            if scope not in SCOPES:
                raise ValueError("scope must be one of: " + ", ".join(SCOPES))
            proj = (_canon_project(root, project) or _project(root)) if scope == "project" else (
                _canon_project(root, project) if project else "")
            key = key or target or "preference"
        spec = {"content": change, "key": key, "scope": scope, "project": proj, "target_memory_id": mem_id}
        title, target = title or f"偏好 {key}", (f"mem:{mem_id}" if mem_id else key)
    with _connect(root) as conn:
        with conn:
            now = now_iso()
            iid = conn.execute(
                "INSERT INTO lab_items(kind,target,title,status,origin,evidence,spec,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)", (kind, target, title, "proposed", origin, _dumps(ev), _dumps(spec), now, now)).lastrowid
            _log_event(conn, iid, "propose", origin, ev, {"kind": kind, "target": target}, now)
    return _lab_detail(root, iid)


def list_lab(root, status: str = "", kind: str = "", limit: int = 100) -> dict:
    limit = _check_limit(limit)
    conds = (["status=?"] if status else []) + (["kind=?"] if kind else [])
    args: list[Any] = ([status] if status else []) + ([_normalize_lab_kind(kind)] if kind else []) + [limit]
    sql = "SELECT * FROM lab_items" + (" WHERE " + " AND ".join(conds) if conds else "") + " ORDER BY id DESC LIMIT ?"
    with _connect(root) as conn:
        items = []
        for row in conn.execute(sql, args):
            act = conn.execute("SELECT version FROM lab_versions WHERE item_id=? AND status='active' ORDER BY version DESC LIMIT 1", (row["id"],)).fetchone()
            items.append(_item_dict(row) | {"active_version": act["version"] if act else None})
    return {"count": len(items), "items": items}


def compare(root, item_id, version: int | None = None) -> dict:
    with _connect(root) as conn:
        row = _get_item(conn, item_id)
        d = _item_dict(row)
        if version is not None:
            v = conn.execute("SELECT * FROM lab_versions WHERE item_id=? AND version=?", (row["id"], int(version))).fetchone()
            if not v:
                raise ValueError(f"Unknown version {version} for lab:{row['id']}")
            prev, snap = json.loads(v["previous"]), json.loads(v["snapshot"])
            added, removed = _term_changes(prev, snap)
            return {"id": d["id"], "kind": d["kind"], "target": d["target"], "version": v["version"],
                    "status": v["status"], "action": v["action"], "origin": v["origin"],
                    "evidence": json.loads(v["evidence"] or "[]"), "previous": prev, "snapshot": snap,
                    "changes": _diff_states(prev, snap), "added_terms": added, "removed_terms": removed, "warnings": []}
        active = conn.execute("SELECT * FROM lab_versions WHERE item_id=? AND status='active' ORDER BY version DESC LIMIT 1", (row["id"],)).fetchone()
        if active:
            current, proposed = _target_state(conn, row)[0], json.loads(active["snapshot"])
            d["active_version"] = active["version"]
        else:
            current, proposed = _proposed_state(conn, row)
        added, removed = _term_changes(current, proposed)
        warnings, spec = [], json.loads(row["spec"] or "{}")
        if row["kind"] == "preference" and row["origin"] != "user" and (
            spec.get("scope") in ("user", "device") or (spec.get("scope") == "project" and spec.get("project") != _project(root))
        ):
            warnings.append("model-inferred preference would apply beyond the current project/task")
        if row["kind"] == "tool_note" and active is None:
            warnings.append("proposal only; not visible to search/context until lab apply")
        return d | {"current": current, "proposed": proposed, "changes": _diff_states(current, proposed),
                    "added_terms": added, "removed_terms": removed, "warnings": warnings}


def apply(root, item_id) -> dict:
    with _connect(root) as conn:
        with conn:
            item = _get_item(conn, item_id)
            if item["status"] == "applied":
                raise ValueError(f"{item_id} already applied; rollback before re-applying")
            kind, spec, ev = item["kind"], json.loads(item["spec"] or "{}"), json.loads(item["evidence"] or "[]")
            if kind == "tool_note":
                row = conn.execute("SELECT * FROM tools WHERE id=?", (item["target"],)).fetchone()
                if not row:
                    raise ValueError(f"Target tool no longer exists: {item['target']}")
                previous = _tool_state(row)
                snapshot = _apply_note_field(previous, spec)
                _write_tool(conn, snapshot, previous["id"])
                result_id = previous["id"]
            elif kind == "tool_new":
                snapshot, previous = _spec_to_tool_state(spec), None
                _write_tool(conn, snapshot, None)
                result_id = snapshot["id"]
            elif kind == "preference":
                cur_row = _find_pref(conn, spec)
                previous = _memory_state(cur_row) if cur_row else None
                row = _write_memory(conn, {
                    "scope": spec.get("scope", "project"), "project": spec.get("project", ""),
                    "key": spec.get("key", "preference"), "content": spec["content"],
                    "kind": "preference", "origin": item["origin"], "evidence": "; ".join(ev), "enabled": True,
                }, int(cur_row["id"]) if cur_row else None)
                result_id, snapshot = f"mem:{row['id']}", _memory_state(row)
            else:
                raise ValueError(f"Unknown lab item kind: {kind}")
            v = int(conn.execute("SELECT COALESCE(MAX(version),0) FROM lab_versions WHERE item_id=?", (item["id"],)).fetchone()[0]) + 1
            now = now_iso()
            conn.execute(
                "INSERT INTO lab_versions(item_id,version,action,status,snapshot,previous,result_id,"
                "origin,evidence,note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (item["id"], v, "apply", "active", _dumps(snapshot), _dumps(previous),
                 str(result_id), item["origin"], _dumps(ev), "applied lab candidate", now))
            conn.execute("UPDATE lab_items SET status='applied', updated_at=? WHERE id=?", (now, item["id"]))
            _log_event(conn, item["id"], "apply", item["origin"], ev, {"version": v, "result_id": str(result_id)}, now)
    _invalidate(root)
    return _lab_detail(root, item_id) | {"applied": {"version": v, "result_id": str(result_id)}}


def rollback(
    root, item_id, version: int | None = None, force: bool = False,
    origin: str = "", evidence=(), note: str = "",
) -> dict:
    strip = lambda st: None if st is None else {k: v for k, v in st.items() if k not in ("created_at", "updated_at")}
    with _connect(root) as conn:
        with conn:
            item = _get_item(conn, item_id)
            if version is not None:
                vrow = conn.execute("SELECT * FROM lab_versions WHERE item_id=? AND version=?", (item["id"], int(version))).fetchone()
                if not vrow:
                    raise ValueError(f"Unknown version {version} for lab:{item['id']}")
                if vrow["status"] != "active":
                    raise ValueError(f"Version {version} is not active (status={vrow['status']})")
            else:
                vrow = conn.execute("SELECT * FROM lab_versions WHERE item_id=? AND status='active' ORDER BY version DESC LIMIT 1", (item["id"],)).fetchone()
                if not vrow:
                    raise ValueError(f"lab:{item['id']} has no active applied version to roll back")
            snapshot, previous, kind = json.loads(vrow["snapshot"]), json.loads(vrow["previous"]), item["kind"]
            current, result_id = _target_state(conn, item, vrow["result_id"])
            if not force and strip(current) != strip(snapshot):
                raise ValueError(f"Target changed since version {vrow['version']}; refusing to overwrite (use --force)")
            if kind == "tool_note":
                _delete_tool_row(conn, result_id) if previous is None else _write_tool(conn, previous, None if current is None else previous["id"])
            elif kind == "tool_new":
                if current is not None:
                    _delete_tool_row(conn, previous["id"] if previous else result_id)
            elif kind == "preference":
                if (rid := _parse_mem_ref(result_id)):
                    _delete_memory_row(conn, rid) if previous is None else _write_memory(conn, previous, rid)
            else:
                raise ValueError(f"Unknown lab item kind: {kind}")
            ev, origin, now = _evidence_list(evidence) or json.loads(vrow["evidence"] or "[]"), _check_origin(origin, required=False), now_iso()
            conn.execute("UPDATE lab_versions SET status='rolled_back' WHERE id=?", (vrow["id"],))
            conn.execute("UPDATE lab_items SET status='rolledback', updated_at=? WHERE id=?", (now, item["id"]))
            _log_event(conn, item["id"], "rollback", origin, ev, {"version": vrow["version"], "note": note, "restored": previous}, now)
    _invalidate(root)
    return _lab_detail(root, item_id) | {"rolled_back": {"version": vrow["version"], "restored": previous, "note": note}}


def register_tool(
    root, name: str, kind: str = "registered", title: str = "", summary: str = "",
    when_to_use: str = "", keywords: str = "", source: str = "workspace", project: str = "",
    requires=(), command: str = "", origin: str = "user",
) -> dict:
    _check_origin(origin, required=False)
    name = str(name or "").strip()
    if not _NAME_RE.match(name):
        raise ValueError("tool name may contain letters, digits, _ . -")
    if not str(summary or "").strip():
        raise ValueError("register requires a non-empty summary")
    state = {
        "id": "tool:" + name, "name": name, "kind": kind or "registered", "title": title or name,
        "summary": summary, "when_to_use": when_to_use, "keywords": keywords, "source": source or "workspace",
        "project": _canon_project(root, project) if project else "",
        "requires": [str(r) for r in (requires or []) if str(r).strip()], "command": command, "enabled": True,
    }
    with _connect(root) as conn:
        with conn:
            row = _write_tool(conn, state, None)
    _invalidate(root)
    return _tool_dict(row, with_availability=True)


def sync_artifact_tool(
    root, name: str, *, version: str, rec: dict[str, Any], enabled: bool = True,
) -> dict:
    """Upsert or disable an artifact-backed executable tool record in catalog.db."""
    clean_name = str(name or "").strip()
    if not clean_name or any(ch in clean_name for ch in ("/", "\\", "\x00")):
        raise ValueError(f"invalid artifact tool name: {name!r}")
    ver = str(version or "").strip()
    if not ver:
        raise ValueError("artifact version is required")
    spec = rec.get("tool_spec") if isinstance(rec, dict) and isinstance(rec.get("tool_spec"), dict) else {}
    kw_raw = spec.get("keywords", "")
    if isinstance(kw_raw, (list, tuple)):
        keywords = " ".join(str(x).strip() for x in kw_raw if str(x).strip())
    else:
        keywords = str(kw_raw or "")
    rec_summary = str(rec.get("summary") or "") if isinstance(rec, dict) else ""
    ref = f"artifact:{clean_name}@{ver}"
    tid = f"tool:{clean_name}"
    state = {
        "id": tid,
        "name": clean_name,
        "kind": "artifact",
        "title": str(spec.get("title") or clean_name),
        "summary": str(spec.get("summary") or rec_summary or f"Artifact tool {clean_name}"),
        "when_to_use": str(spec.get("when_to_use") or ""),
        "keywords": keywords,
        "source": ref,
        "project": "",
        "requires": [],
        "command": ref,
        "enabled": bool(enabled),
    }
    with _connect(root) as conn:
        with conn:
            existing = conn.execute("SELECT id FROM tools WHERE id=? OR name=?", (tid, clean_name)).fetchone()
            row = _write_tool(conn, state, existing["id"] if existing else None)
    _invalidate(root)
    return _tool_dict(row, with_availability=True)


def inspect(root, ref: str) -> dict:
    raw = str(ref or "").strip()
    if not raw:
        raise ValueError("inspect requires an ID or tool name")
    low = raw.lower()
    with _connect(root) as conn:
        def _itool(row):
            return _tool_dict(row, with_availability=True) | {
                "type": "tool", "eligible": row["id"] in {r["id"] for r in _eligible_tools(conn, root)},
                "lab": [f"lab:{r['id']}" for r in conn.execute("SELECT id FROM lab_items WHERE target=? ORDER BY id", (row["id"],))]}
        def _imem(row):
            return _memory_dict(row) | {
                "type": "memory", "lab": [f"lab:{r['id']}" for r in conn.execute("SELECT id FROM lab_items WHERE target=? ORDER BY id", (f"mem:{row['id']}",))]}
        if low.startswith("tool:"):
            if row := conn.execute("SELECT * FROM tools WHERE id=?", (raw,)).fetchone():
                return _itool(row)
        elif low.startswith(("mem:", "memory:")):
            if (n := _parse_mem_ref(raw)) and (row := conn.execute("SELECT * FROM memories WHERE id=?", (n,)).fetchone()):
                return _imem(row)
        elif low.startswith("lab:"):
            row = _get_item(conn, raw)
            return _lab_detail(root, row["id"]) | {"type": "lab", "compare": compare(root, row["id"])}
        elif low.startswith(("hist:", "history:")):
            if (n := _parse_int_id(raw, ("hist:", "history:"))) and (row := conn.execute("SELECT * FROM history WHERE id=?", (n,)).fetchone()):
                return _history_dict(row) | {"type": "history"}
        elif row := conn.execute("SELECT * FROM tools WHERE name=? OR id=?", (raw, raw)).fetchone():
            return _itool(row)
        elif (n := _parse_int_id(raw, ())) is not None:
            if conn.execute("SELECT 1 FROM lab_items WHERE id=?", (n,)).fetchone():
                return _lab_detail(root, n) | {"type": "lab", "compare": compare(root, n)}
            if mr := conn.execute("SELECT * FROM memories WHERE id=?", (n,)).fetchone():
                return _imem(mr)
    raise ValueError(f"Unknown catalog ID: {ref}")


def _add_args(parser, specs):
    for spec in specs:
        flags, kw = (spec, {}) if isinstance(spec, str) else spec
        parser.add_argument(*(flags if isinstance(flags, tuple) else (flags,)), **kw)


def _remember_cmd(args):
    for flag, val in (("disable", False), ("enable", True)):
        if (ref := getattr(args, flag, None)):
            return set_memory_enabled(args.root, ref, val)
    if (ref := getattr(args, "delete", None)):
        return delete_memory(args.root, ref)
    if not args.text:
        raise ValueError("remember requires TEXT or --disable/--enable/--delete ID")
    return remember(args.root, args.text, scope=args.scope, kind=args.kind, key=args.key,
                    origin=args.origin, evidence=args.evidence, project=args.project)


_TOOL_COMMON = [
    ("--summary", {"default": ""}), ("--when", {"dest": "when_to_use", "default": ""}),
    ("--keywords", {"default": ""}), ("--source", {"default": ""}),
    ("--requires", {"action": "append", "default": []}), ("--command", {"default": ""}),
]


def register(sub) -> None:
    """Register catalog argparse commands on an existing subparsers object."""
    def add(sp, name, help_text, specs, fn):
        p = sp.add_parser(name, help=help_text)
        _add_args(p, specs)
        p.set_defaults(func=fn)
        return p

    add(sub, "search", "Search tools, history or memory (keyword + Chinese)",
        [("kind", {"choices": ["tools", "history", "memory"]}), "query", ("--limit", {"type": int, "default": 10})],
        lambda a: search(a.root, a.kind, a.query, getattr(a, "limit", 10)))
    add(sub, "inspect", "Inspect a tool, memory, lab item or history record", ["id"], lambda a: inspect(a.root, a.id))

    p = add(sub, "remember", "Store a scoped record or disable/enable/delete it",
            [("text", {"nargs": "?"}), ("--scope", {"choices": list(SCOPES), "default": None}),
             ("--kind", {"choices": list(MEMORY_KINDS), "default": "preference"}), ("--key", {"default": ""}),
             ("--origin", {"choices": list(ORIGINS), "default": "user"}), ("--evidence", {"default": ""}),
             ("--project", {"default": None}), ("--session", {"default": ""})], _remember_cmd)
    g = p.add_mutually_exclusive_group()
    for flag in ("--disable", "--enable", "--delete"):
        g.add_argument(flag, metavar="ID")

    add(sub, "register", "Register a tool record (metadata only, never executed)",
        ["name", ("--kind", {"default": "registered", "choices": ["registered", "mcp", "skill", "shell", "macro", "script", "builtin", "artifact"]}),
         ("--title", {"default": ""}), ("--summary", {"required": True}), ("--when", {"dest": "when_to_use", "default": ""}),
         ("--keywords", {"default": ""}), ("--source", {"default": "workspace"}), ("--project", {"default": ""}),
         ("--requires", {"action": "append", "default": []}), ("--command", {"default": ""}),
         ("--origin", {"choices": list(ORIGINS), "default": "user"})],
        lambda a: register_tool(a.root, a.name, kind=a.kind, title=a.title, summary=a.summary, when_to_use=a.when_to_use,
                                keywords=a.keywords, source=a.source, project=a.project, requires=a.requires, command=a.command, origin=a.origin))

    ls = sub.add_parser("lab", help="Candidate improvements: propose/list/compare/apply/rollback").add_subparsers(dest="lab_cmd", required=True)
    add(ls, "propose", "Propose a candidate without changing active catalog",
        [("--kind", {"required": True, "help": "tool_note, tool_new or preference"}), ("--target", {"default": ""}),
         ("--change", {"default": ""}), ("--field", {"default": "when_to_use", "choices": ["summary", "when_to_use", "keywords", "title"]}),
         ("--append", {"action": "store_true"}), ("--origin", {"required": True, "choices": list(ORIGINS)}),
         ("--evidence", {"action": "append", "required": True}), ("--title", {"default": ""}),
         ("--scope", {"choices": list(SCOPES), "default": None}), ("--key", {"default": ""}), ("--project", {"default": None}),
         ("--tool-kind", {"default": "registered"}), *_TOOL_COMMON],
        lambda a: propose(a.root, kind=a.kind, target=a.target, change=a.change, origin=a.origin, evidence=a.evidence,
                          title=a.title, field=a.field, append=a.append, scope=a.scope, key=a.key, project=a.project,
                          summary=a.summary, when_to_use=a.when_to_use, keywords=a.keywords, tool_kind=a.tool_kind,
                          source=a.source, requires=a.requires, command=a.command))
    add(ls, "list", "List lab candidates",
        [("--status", {"default": ""}), ("--kind", {"default": ""}), ("--limit", {"type": int, "default": 100})],
        lambda a: list_lab(a.root, status=a.status or "", kind=a.kind or "", limit=a.limit))
    add(ls, "compare", "Compare a candidate against the live target or a version",
        ["id", ("--version", {"type": int, "default": None})], lambda a: compare(a.root, a.id, version=a.version))
    add(ls, "apply", "Apply a candidate as a new active version", ["id"], lambda a: apply(a.root, a.id))
    add(ls, "rollback", "Roll back an applied candidate to its previous state",
        ["id", ("--version", {"type": int, "default": None}), ("--force", {"action": "store_true"}),
         ("--origin", {"choices": list(ORIGINS), "default": ""}), ("--evidence", {"action": "append", "default": []}), ("--note", {"default": ""})],
        lambda a: rollback(a.root, a.id, version=a.version, force=a.force, origin=a.origin or "", evidence=a.evidence or [], note=a.note or ""))

    hs = sub.add_parser("history", help="Add or index local history records for search").add_subparsers(dest="history_cmd", required=True)
    add(hs, "add", None, ["text", ("--session", {"default": ""}), ("--role", {"default": "user"}),
                          ("--source", {"default": "manual"}), ("--project", {"default": ""}), ("--timestamp", {"default": ""})],
        lambda a: add_history(a.root, a.text, session_id=a.session, role=a.role, source=a.source, project=a.project, timestamp=a.timestamp))
    add(hs, "index", None, [("--file", {"default": ""}), ("--project", {"default": ""})],
        lambda a: index_history(a.root, path=a.file, project=a.project))
