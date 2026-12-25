"""FoM D module: capability catalog, scoped memory, history search and lab.

Everything is stored in ``<root>/.fom/catalog.db`` (SQLite, stdlib only).
Tool/script records are metadata only: this module never executes them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tomllib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ORIGINS = ("user", "model", "tool", "log", "web", "document", "system")
SCOPES = ("user", "device", "project", "session", "task")
MEMORY_KINDS = ("preference", "fact", "decision")
LAB_KINDS = ("tool_note", "tool_new", "preference")

_CJK = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_WORD = re.compile(r"[a-z0-9_]+")
_CJK_RUN = re.compile(f"[{_CJK}]+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tools(
    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
    title TEXT DEFAULT '', summary TEXT DEFAULT '', when_to_use TEXT DEFAULT '',
    keywords TEXT DEFAULT '', source TEXT DEFAULT '', project TEXT DEFAULT '',
    requires TEXT DEFAULT '[]', command TEXT DEFAULT '', enabled INTEGER DEFAULT 1,
    created_at TEXT DEFAULT '', updated_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS memories(
    id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, project TEXT DEFAULT '',
    key TEXT DEFAULT '', content TEXT NOT NULL, kind TEXT NOT NULL,
    origin TEXT NOT NULL, evidence TEXT DEFAULT '', enabled INTEGER DEFAULT 1,
    created_at TEXT DEFAULT '', updated_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS history(
    id INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT UNIQUE NOT NULL,
    session_id TEXT DEFAULT '', role TEXT DEFAULT '', content TEXT NOT NULL,
    source TEXT DEFAULT '', project TEXT DEFAULT '', ts TEXT DEFAULT '',
    created_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS lab_items(
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, target TEXT DEFAULT '',
    title TEXT DEFAULT '', status TEXT NOT NULL, origin TEXT NOT NULL,
    evidence TEXT NOT NULL, spec TEXT NOT NULL, created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS lab_versions(
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL,
    version INTEGER NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL,
    snapshot TEXT NOT NULL, previous TEXT NOT NULL, result_id TEXT DEFAULT '',
    origin TEXT DEFAULT '', evidence TEXT DEFAULT '', note TEXT DEFAULT '',
    created_at TEXT DEFAULT '', UNIQUE(item_id, version)
);
CREATE TABLE IF NOT EXISTS lab_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL,
    action TEXT NOT NULL, origin TEXT DEFAULT '', evidence TEXT DEFAULT '',
    detail TEXT DEFAULT '', created_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS docs(
    doc_id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT DEFAULT '',
    text TEXT DEFAULT '', updated_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS postings(
    doc_id TEXT NOT NULL, term TEXT NOT NULL, weight REAL NOT NULL,
    PRIMARY KEY(doc_id, term)
);
CREATE INDEX IF NOT EXISTS idx_postings_term ON postings(term);
CREATE INDEX IF NOT EXISTS idx_docs_kind ON docs(kind);
CREATE INDEX IF NOT EXISTS idx_mem_kind ON memories(kind);
CREATE INDEX IF NOT EXISTS idx_ver_item ON lab_versions(item_id);
"""

BUILTINS = [
    dict(
        name="everything",
        kind="builtin",
        title="Everything 文件检索",
        summary="按文件名、路径和日期快速查找本机已索引目录中的文件，包括表格、Excel、文档和最近下载的文件",
        when_to_use="适用于本机已索引目录的文件名和日期查找；未索引目录、内容搜索或用户指定其他方法时改用目录遍历或内容检索",
        keywords="everything es.exe 查找 搜索 文件 文件名 路径 日期 下载 表格 excel 本机 索引 文件检索",
        source="builtin",
        command="es.exe",
    ),
    dict(
        name="dir_search",
        kind="builtin",
        title="目录遍历",
        summary="递归列出和遍历本机任意目录中的文件，覆盖 Everything 未索引的路径，可按名称和修改时间筛选",
        when_to_use="适用于未建立索引的目录、网络盘或需要确认目录内容与覆盖范围的文件查找",
        keywords="目录 遍历 文件 查找 未索引 路径 文件夹 列表 递归 覆盖范围",
        source="builtin",
        command="",
    ),
    dict(
        name="content_search",
        kind="builtin",
        title="文件内容搜索",
        summary="搜索文件内容而不只是文件名，例如在文本和表格中查找关键词",
        when_to_use="当查询目标是文件内容、表格内文字而非文件名或路径时使用",
        keywords="内容 搜索 文本 关键词 grep ripgrep select-string 文件内容 查找",
        source="builtin",
        command="",
    ),
    dict(
        name="history_search",
        kind="builtin",
        title="历史会话检索",
        summary="搜索过去的会话、讨论和决策记录，找回此前选择的口径与方案",
        when_to_use="需要回忆以前的讨论、决定、上次使用的规则或会话来源时使用",
        keywords="历史 会话 搜索 讨论 记录 上次 之前 口径 方案 magpie",
        source="builtin",
        command="",
    ),
    dict(
        name="sqlite",
        kind="builtin",
        title="SQLite 工作空间",
        summary="使用项目私有或共享 SQLite 数据库保存表、进度、结果和查询数据",
        when_to_use="需要持久保存结构化数据、查询表格或跨会话交接工作数据时使用",
        keywords="sqlite 数据库 工作空间 表 查询 保存 持久 数据 sql",
        source="builtin",
        command="",
    ),
    dict(
        name="shell",
        kind="builtin",
        title="Shell 命令",
        summary="在项目目录运行命令行程序和管道，处理文件与构建任务",
        when_to_use="需要运行已有命令行程序、批处理或组合多条命令时使用",
        keywords="shell 命令 终端 cmd powershell bash 执行 程序 管道",
        source="builtin",
        command="",
    ),
    dict(
        name="python",
        kind="builtin",
        title="Python 脚本",
        summary="编写和运行本地 Python 程序处理数据、文件和自动化任务",
        when_to_use="需要数据处理、格式转换、计算或编写可复用脚本时使用",
        keywords="python 脚本 编程 数据处理 自动化 转换 计算 运行",
        source="builtin",
        command="",
    ),
    dict(
        name="desktop_ui",
        kind="builtin",
        title="桌面界面操作",
        summary="查看屏幕、查找窗口控件、点击和输入，操作 Windows 桌面应用",
        when_to_use="任务必须通过图形界面完成（如操作 Excel 窗口或受控桌面应用）时使用",
        keywords="桌面 界面 窗口 截图 点击 输入 控件 ui windows 屏幕",
        source="builtin",
        command="",
    ),
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _root(root) -> Path:
    return Path(root).resolve()


def _project(root) -> str:
    return str(_root(root))


def _canon_project(root, project) -> str:
    if not project:
        return ""
    if project == "current":
        return _project(root)
    return str(project)


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _evidence_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(v) for v in value if str(v).strip()]


def _terms(text, include_chars: bool = False) -> dict[str, float]:
    """Multilingual keyword tokenizer: ASCII words + CJK bigrams.

    Documents also index CJK unigrams (low weight) so one-character queries can
    match; multi-character queries use bigrams only to avoid single-char noise.
    """
    s = str(text or "").lower()
    out: dict[str, float] = {}

    def add(term: str, weight: float) -> None:
        if term and weight > out.get(term, 0.0):
            out[term] = weight

    for m in _WORD.finditer(s):
        word = m.group(0)
        add(word, 1.0)
        if "_" in word:
            for part in word.split("_"):
                if len(part) >= 2:
                    add(part, 0.5)
    for run in _CJK_RUN.findall(s):
        if len(run) == 1:
            add(run, 1.0)
        else:
            for i in range(len(run) - 1):
                add(run[i : i + 2], 1.0)
            if include_chars:
                for ch in run:
                    add(ch, 0.25)
    return out


def _index_doc(
    conn: sqlite3.Connection, doc_id: str, kind: str, title: str, fields: list[tuple[str, float]]
) -> None:
    conn.execute("DELETE FROM postings WHERE doc_id=?", (doc_id,))
    conn.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))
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
    text = " ".join(parts).lower()
    conn.execute(
        "INSERT INTO docs(doc_id,kind,title,text,updated_at) VALUES(?,?,?,?,?)",
        (doc_id, kind, str(title or ""), text, _now()),
    )
    if terms:
        conn.executemany(
            "INSERT INTO postings(doc_id,term,weight) VALUES(?,?,?)",
            [(doc_id, t, w) for t, w in terms.items()],
        )


def _delete_doc(conn: sqlite3.Connection, doc_id: str) -> None:
    conn.execute("DELETE FROM postings WHERE doc_id=?", (doc_id,))
    conn.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))


@contextmanager
def _connect(root):
    r = _root(root)
    (r / ".fom").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(r / ".fom" / "catalog.db", timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        _seed(conn)
        conn.commit()
        yield conn
    finally:
        conn.close()


def _seed(conn: sqlite3.Connection) -> None:
    for b in BUILTINS:
        row = conn.execute("SELECT id FROM tools WHERE name=?", (b["name"],)).fetchone()
        if row:
            continue
        now = _now()
        tid = "tool:" + b["name"]
        conn.execute(
            "INSERT INTO tools(id,name,kind,title,summary,when_to_use,keywords,source,"
            "project,requires,command,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                tid,
                b["name"],
                b["kind"],
                b["title"],
                b["summary"],
                b["when_to_use"],
                b["keywords"],
                b["source"],
                "",
                "[]",
                b["command"],
                1,
                now,
                now,
            ),
        )
        _index_tool_doc(conn, conn.execute("SELECT * FROM tools WHERE id=?", (tid,)).fetchone())


def _config(root) -> dict:
    path = _root(root) / ".fom" / "config.toml"
    if not path.exists():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def _capabilities(root) -> set[str]:
    cfg = _config(root)
    caps = cfg.get("environment", {}).get("capabilities", []) if isinstance(cfg, dict) else []
    return {str(c) for c in caps} if isinstance(caps, list) else set()


def _index_tool_doc(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    _index_doc(
        conn,
        row["id"],
        "tool",
        row["title"] or row["name"],
        [
            (row["name"], 3.0),
            (row["title"], 3.0),
            (row["keywords"], 3.0),
            (row["summary"], 2.0),
            (row["when_to_use"], 1.5),
            (row["kind"], 0.5),
            (row["source"], 0.3),
        ],
    )


def _index_memory_doc(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    _index_doc(
        conn,
        f"mem:{row['id']}",
        "memory",
        row["key"] or row["content"][:40],
        [
            (row["key"], 3.0),
            (row["content"], 2.0),
            (row["kind"], 0.8),
            (row["scope"], 0.3),
            (row["origin"], 0.2),
        ],
    )


def _index_history_doc(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    _index_doc(
        conn,
        f"hist:{row['id']}",
        "history",
        row["session_id"] or row["role"] or "history",
        [
            (row["content"], 2.0),
            (row["session_id"], 0.8),
            (row["role"], 0.5),
            (row["source"], 0.5),
        ],
    )


def _availability(row: sqlite3.Row) -> dict:
    cmd = row["command"] or ""
    if row["kind"] == "builtin" and not cmd:
        return {"status": "builtin", "available": True, "command": ""}
    if not cmd:
        return {"status": "registered", "available": True, "command": ""}
    candidates: list[str] = []
    w = shutil.which(cmd)
    if w:
        candidates.append(w)
    if cmd.lower() in ("es.exe", "es"):
        w2 = shutil.which("es") or shutil.which("es.exe")
        if w2:
            candidates.append(w2)
        candidates.append(os.environ.get("FOM_ES_PATH", r"D:\Everything\es.exe"))
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        candidates.append(str(Path(pf) / "Everything" / "es.exe"))
    found = next((p for p in candidates if p and Path(p).exists()), "")
    return {
        "available": bool(found),
        "status": "available" if found else "not_detected",
        "command": cmd,
        "path": found,
    }


def _tool_state(row: sqlite3.Row) -> dict:
    try:
        req = json.loads(row["requires"] or "[]")
    except Exception:
        req = []
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "title": row["title"],
        "summary": row["summary"],
        "when_to_use": row["when_to_use"],
        "keywords": row["keywords"],
        "source": row["source"],
        "project": row["project"],
        "requires": req,
        "command": row["command"],
        "enabled": bool(row["enabled"]),
    }


def _tool_dict(row: sqlite3.Row, with_availability: bool = False) -> dict:
    d = _tool_state(row)
    d["created_at"] = row["created_at"]
    d["updated_at"] = row["updated_at"]
    if with_availability:
        d["availability"] = _availability(row)
    return d


def _memory_state(row: sqlite3.Row) -> dict:
    return {
        "id": int(row["id"]),
        "scope": row["scope"],
        "project": row["project"],
        "key": row["key"],
        "content": row["content"],
        "kind": row["kind"],
        "origin": row["origin"],
        "evidence": row["evidence"],
        "enabled": bool(row["enabled"]),
    }


def _memory_dict(row: sqlite3.Row) -> dict:
    d = _memory_state(row)
    d["id"] = f"mem:{row['id']}"
    d["created_at"] = row["created_at"]
    d["updated_at"] = row["updated_at"]
    return d


def _find_tool(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    ref = str(ref or "").strip()
    if not ref:
        raise ValueError("Tool target is required")
    row = conn.execute("SELECT * FROM tools WHERE id=? OR name=?", (ref, ref)).fetchone()
    if not row:
        raise ValueError(f"Unknown tool: {ref}")
    return row


def _score_docs(
    conn: sqlite3.Connection, kind: str, query: str, allowed: set[str] | None = None
) -> dict[str, float] | None:
    q = str(query or "").strip().lower()
    if not q:
        return None
    qt = _terms(q)
    if not qt:
        return {}
    rows = conn.execute(
        "SELECT p.doc_id, p.term, p.weight FROM postings p JOIN docs d ON d.doc_id=p.doc_id "
        "WHERE d.kind=?",
        (kind,),
    ).fetchall()
    scores: dict[str, float] = {}
    for r in rows:
        qw = qt.get(r["term"])
        if qw:
            scores[r["doc_id"]] = scores.get(r["doc_id"], 0.0) + qw * r["weight"]
    qn = re.sub(r"\s+", " ", q)
    if len(qn) >= 2:
        docs = conn.execute("SELECT doc_id, text FROM docs WHERE kind=?", (kind,)).fetchall()
        for d in docs:
            if qn in (d["text"] or ""):
                scores[d["doc_id"]] = scores.get(d["doc_id"], 0.0) + 6.0
    if allowed is not None:
        scores = {k: v for k, v in scores.items() if k in allowed}
    return {k: v for k, v in scores.items() if v > 0}


def _ranked(
    conn: sqlite3.Connection, kind: str, query: str, allowed: set[str], limit: int
) -> list[tuple[str, float]]:
    scores = _score_docs(conn, kind, query, allowed)
    if scores is None:
        rows = conn.execute("SELECT doc_id, title FROM docs WHERE kind=?", (kind,)).fetchall()
        items = [(r["doc_id"], 0.0) for r in rows if r["doc_id"] in allowed]
        items.sort(key=lambda x: x[0])
        return items[:limit]
    items = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return items[:limit]


def _eligible_tools(conn: sqlite3.Connection, root) -> list[sqlite3.Row]:
    caps = _capabilities(root)
    proj = _project(root)
    out = []
    for row in conn.execute("SELECT * FROM tools ORDER BY name"):
        if not row["enabled"]:
            continue
        if row["project"] and row["project"] != proj:
            continue
        try:
            req = json.loads(row["requires"] or "[]")
        except Exception:
            req = []
        if req and not set(req) <= caps:
            continue
        out.append(row)
    return out


def _visible_memories(conn: sqlite3.Connection, root) -> list[sqlite3.Row]:
    proj = _project(root)
    out = []
    for row in conn.execute("SELECT * FROM memories ORDER BY id DESC"):
        if row["project"] and row["project"] != proj:
            continue
        if row["scope"] == "project" and row["project"] != proj:
            continue
        out.append(row)
    return out


def _visible_history(conn: sqlite3.Connection, root) -> list[sqlite3.Row]:
    proj = _project(root)
    return [
        r
        for r in conn.execute("SELECT * FROM history ORDER BY id DESC")
        if not r["project"] or r["project"] == proj
    ]


def search_tools(root, query: str, limit: int = 10) -> list[dict]:
    limit = _check_limit(limit)
    with _connect(root) as conn:
        rows = {r["id"]: r for r in _eligible_tools(conn, root)}
        ranked = _ranked(conn, "tool", query, set(rows), limit)
        out = []
        for doc_id, score in ranked:
            row = rows.get(doc_id)
            if not row:
                continue
            d = {
                "id": row["id"],
                "name": row["name"],
                "kind": row["kind"],
                "title": row["title"],
                "summary": row["summary"],
                "when_to_use": row["when_to_use"],
                "source": row["source"],
                "score": round(float(score), 3),
                "availability": _availability(row),
            }
            out.append(d)
        return out


def _search_memory_rows(conn, root, query, limit, only_preferences=False, only_enabled=False):
    rows = {f"mem:{r['id']}": r for r in _visible_memories(conn, root)}
    if only_preferences:
        rows = {k: r for k, r in rows.items() if r["kind"] == "preference"}
    if only_enabled:
        rows = {k: r for k, r in rows.items() if r["enabled"]}
    ranked = _ranked(conn, "memory", query, set(rows), limit)
    out = []
    for doc_id, score in ranked:
        row = rows.get(doc_id)
        if not row:
            continue
        d = _memory_dict(row)
        d["score"] = round(float(score), 3)
        out.append(d)
    return out


def search_memory(root, query: str, limit: int = 10) -> list[dict]:
    limit = _check_limit(limit)
    with _connect(root) as conn:
        return _search_memory_rows(conn, root, query, limit)


def _import_history_file(conn: sqlite3.Connection, path: Path, default_project: str = "") -> dict:
    stats = {"file": str(path), "total": 0, "indexed": 0, "skipped": 0}
    if not path.is_file():
        return stats
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return stats
    for line in lines:
        line = line.strip()
        if not line:
            continue
        stats["total"] += 1
        try:
            obj = json.loads(line)
        except Exception:
            stats["skipped"] += 1
            continue
        if not isinstance(obj, dict):
            stats["skipped"] += 1
            continue
        content = obj.get("content") or obj.get("text") or obj.get("message") or obj.get("prompt")
        if not content or not str(content).strip():
            stats["skipped"] += 1
            continue
        _, inserted = _insert_history(
            conn,
            str(content),
            session_id=str(obj.get("session_id") or obj.get("session") or ""),
            role=str(obj.get("role") or obj.get("speaker") or "unknown"),
            source=str(obj.get("source") or path.name),
            project=str(obj.get("project") or default_project),
            timestamp=str(obj.get("timestamp") or obj.get("ts") or ""),
        )
        if inserted:
            stats["indexed"] += 1
        else:
            stats["skipped"] += 1
    return stats


def search_history(root, query: str, limit: int = 10) -> list[dict]:
    limit = _check_limit(limit)
    with _connect(root) as conn:
        hf = _root(root) / ".fom" / "history.jsonl"
        if hf.is_file():
            stats = _import_history_file(conn, hf)
            if stats["indexed"]:
                conn.commit()
        rows = {f"hist:{r['id']}": r for r in _visible_history(conn, root)}
        ranked = _ranked(conn, "history", query, set(rows), limit)
        out = []
        for doc_id, score in ranked:
            row = rows.get(doc_id)
            if not row:
                continue
            out.append(
                {
                    "id": f"hist:{row['id']}",
                    "session_id": row["session_id"],
                    "role": row["role"],
                    "content": row["content"],
                    "source": row["source"],
                    "project": row["project"],
                    "timestamp": row["ts"],
                    "score": round(float(score), 3),
                }
            )
        return out


def search(root, kind: str, query: str, limit: int = 10) -> dict:
    kind = (kind or "").strip().lower()
    if kind not in ("tools", "history", "memory"):
        raise ValueError("search kind must be tools, history or memory")
    limit = _check_limit(limit)
    if kind == "tools":
        results = search_tools(root, query, limit)
    elif kind == "memory":
        results = search_memory(root, query, limit)
    else:
        results = search_history(root, query, limit)
    return {"kind": kind, "query": query, "count": len(results), "results": results}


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


def _parse_mem_ref(ref: str) -> int | None:
    s = str(ref or "").strip().lower()
    if s.startswith("mem:"):
        s = s[4:]
    elif s.startswith("memory:"):
        s = s[7:]
    try:
        n = int(s)
    except ValueError:
        return None
    return n if n > 0 else None


def remember(
    root,
    content: str,
    scope: str | None = None,
    kind: str = "preference",
    key: str = "",
    origin: str = "user",
    evidence: str = "",
    project: str | None = None,
    session: str = "",
) -> dict:
    text = str(content or "").strip()
    if not text:
        raise ValueError("remember requires non-empty text")
    scope = scope or "project"
    if scope not in SCOPES:
        raise ValueError("scope must be one of: " + ", ".join(SCOPES))
    if kind not in MEMORY_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(MEMORY_KINDS))
    origin = _check_origin(origin)
    key = str(key or "").strip()
    note = str(evidence or "").strip()
    if session:
        note = (note + " " if note else "") + f"session={session}"
    if scope == "project":
        proj = _canon_project(root, project) if project is not None else _project(root)
        proj = proj or _project(root)
    else:
        proj = _canon_project(root, project) if project else ""
    with _connect(root) as conn:
        with conn:
            existing = None
            if key:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE scope=? AND project=? AND key=? ORDER BY enabled DESC, id DESC LIMIT 1",
                    (scope, proj, key),
                ).fetchone()
            now = _now()
            if existing:
                conn.execute(
                    "UPDATE memories SET content=?, kind=?, origin=?, evidence=?, enabled=1, updated_at=? WHERE id=?",
                    (text, kind, origin, note, now, existing["id"]),
                )
                mid = existing["id"]
                updated = True
            else:
                cur = conn.execute(
                    "INSERT INTO memories(scope,project,key,content,kind,origin,evidence,enabled,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (scope, proj, key, text, kind, origin, note, 1, now, now),
                )
                mid = cur.lastrowid
                updated = False
            row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
            _index_memory_doc(conn, row)
    d = _memory_dict(row)
    d["updated"] = updated
    return d


def _memory_ref_id(ref) -> int:
    n = _parse_mem_ref(str(ref))
    if n is None:
        raise ValueError(f"Expected memory ID like mem:1, got: {ref}")
    return n


def set_memory_enabled(root, ref, enabled: bool) -> dict:
    mid = _memory_ref_id(ref)
    with _connect(root) as conn:
        with conn:
            row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
            if not row:
                raise ValueError(f"Unknown memory: {ref}")
            conn.execute(
                "UPDATE memories SET enabled=?, updated_at=? WHERE id=?",
                (1 if enabled else 0, _now(), mid),
            )
            row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
    d = _memory_dict(row)
    d["operation"] = "enabled" if enabled else "disabled"
    return d


def delete_memory(root, ref) -> dict:
    mid = _memory_ref_id(ref)
    with _connect(root) as conn:
        with conn:
            row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
            if not row:
                raise ValueError(f"Unknown memory: {ref}")
            d = _memory_dict(row)
            conn.execute("DELETE FROM memories WHERE id=?", (mid,))
            _delete_doc(conn, f"mem:{mid}")
    d["operation"] = "deleted"
    return d


def _insert_history(
    conn: sqlite3.Connection,
    content: str,
    session_id: str = "",
    role: str = "user",
    source: str = "manual",
    project: str = "",
    timestamp: str = "",
) -> tuple[sqlite3.Row, bool]:
    text = str(content or "").strip()
    if not text:
        raise ValueError("history content is required")
    h = hashlib.sha1(f"{session_id}\0{role}\0{text}".encode("utf-8")).hexdigest()
    existing = conn.execute("SELECT * FROM history WHERE hash=?", (h,)).fetchone()
    if existing:
        return existing, False
    now = _now()
    cur = conn.execute(
        "INSERT INTO history(hash,session_id,role,content,source,project,ts,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (h, session_id, role, text, source, project, timestamp or now, now),
    )
    row = conn.execute("SELECT * FROM history WHERE id=?", (cur.lastrowid,)).fetchone()
    _index_history_doc(conn, row)
    return row, True


def _history_dict(row: sqlite3.Row) -> dict:
    return {
        "id": f"hist:{row['id']}",
        "session_id": row["session_id"],
        "role": row["role"],
        "content": row["content"],
        "source": row["source"],
        "project": row["project"],
        "timestamp": row["ts"],
        "created_at": row["created_at"],
    }


def add_history(
    root,
    content: str,
    session_id: str = "",
    role: str = "user",
    source: str = "manual",
    project: str = "",
    timestamp: str = "",
) -> dict:
    with _connect(root) as conn:
        with conn:
            row, inserted = _insert_history(conn, content, session_id, role, source, project, timestamp)
    d = _history_dict(row)
    d["inserted"] = inserted
    return d


def index_history(root, path: str = "", project: str = "") -> dict:
    p = Path(path) if path else _root(root) / ".fom" / "history.jsonl"
    with _connect(root) as conn:
        with conn:
            stats = _import_history_file(conn, p, project)
    return stats


def _normalize_lab_kind(kind: str) -> str:
    k = (kind or "").strip().lower().replace("-", "_")
    if k in ("tool_note", "tool_description", "description", "note"):
        return "tool_note"
    if k in ("tool", "tool_new", "register"):
        return "tool_new"
    if k in ("preference", "pref"):
        return "preference"
    raise ValueError("lab kind must be one of: tool_note, tool_new, preference")


def _spec_to_tool_state(spec: dict, tool_id: str = "") -> dict:
    name = spec["name"]
    return {
        "id": tool_id or ("tool:" + name),
        "name": name,
        "kind": spec.get("kind", "registered"),
        "title": spec.get("title") or name,
        "summary": spec.get("summary", ""),
        "when_to_use": spec.get("when_to_use", ""),
        "keywords": spec.get("keywords", ""),
        "source": spec.get("source", "lab"),
        "project": spec.get("project", ""),
        "requires": list(spec.get("requires") or []),
        "command": spec.get("command", ""),
        "enabled": True,
    }


def _proposed_state(
    conn: sqlite3.Connection, item: sqlite3.Row, root
) -> tuple[dict | None, dict | None]:
    kind = item["kind"]
    spec = json.loads(item["spec"])
    if kind == "tool_note":
        row = conn.execute("SELECT * FROM tools WHERE id=?", (item["target"],)).fetchone()
        if not row:
            raise ValueError(f"Target tool no longer exists: {item['target']}")
        current = _tool_state(row)
        proposed = dict(current)
        field = spec.get("field", "when_to_use")
        value = str(spec.get("value", ""))
        if spec.get("append"):
            old = str(proposed.get(field, "") or "").strip()
            proposed[field] = (old + " " + value).strip() if old else value
        else:
            proposed[field] = value
        return current, proposed
    if kind == "tool_new":
        row = conn.execute("SELECT * FROM tools WHERE name=?", (spec["name"],)).fetchone()
        current = _tool_state(row) if row else None
        return current, _spec_to_tool_state(spec)
    if kind == "preference":
        row = _find_pref(conn, spec)
        current = _memory_state(row) if row else None
        proposed = (
            dict(current)
            if current
            else {
                "id": None,
                "scope": spec["scope"],
                "project": spec["project"],
                "key": spec["key"],
                "kind": "preference",
                "origin": item["origin"],
                "evidence": "; ".join(json.loads(item["evidence"])),
                "enabled": True,
            }
        )
        proposed.update(
            {
                "content": spec["content"],
                "origin": item["origin"],
                "evidence": "; ".join(json.loads(item["evidence"])),
                "kind": "preference",
                "enabled": True,
            }
        )
        return current, proposed
    raise ValueError("Unknown lab item kind")


def _find_pref(conn: sqlite3.Connection, spec: dict) -> sqlite3.Row | None:
    mid = spec.get("target_memory_id")
    if mid:
        return conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
    return conn.execute(
        "SELECT * FROM memories WHERE kind='preference' AND scope=? AND project=? AND key=? "
        "ORDER BY enabled DESC, id DESC LIMIT 1",
        (spec.get("scope", "project"), spec.get("project", ""), spec.get("key", "")),
    ).fetchone()


def propose(
    root,
    kind: str,
    target: str = "",
    change: str = "",
    origin: str = "",
    evidence=(),
    title: str = "",
    field: str = "when_to_use",
    append: bool = False,
    scope: str | None = None,
    key: str = "",
    project: str | None = None,
    summary: str = "",
    when_to_use: str = "",
    keywords: str = "",
    tool_kind: str = "registered",
    source: str = "",
    requires=(),
    command: str = "",
) -> dict:
    kind = _normalize_lab_kind(kind)
    origin = _check_origin(origin)
    ev = _evidence_list(evidence)
    if not ev:
        raise ValueError("At least one non-empty evidence item is required")
    change = str(change or "").strip()
    target = str(target or "").strip()
    title = str(title or "").strip()
    if kind == "tool_note":
        if not target:
            raise ValueError("tool_note requires --target (tool name or tool:ID)")
        if field not in ("summary", "when_to_use", "keywords", "title"):
            raise ValueError("field must be summary, when_to_use, keywords or title")
        if not change:
            raise ValueError("tool_note requires --change")
        with _connect(root) as conn:
            row = _find_tool(conn, target)
            canonical = row["id"]
            base_title = row["title"] or row["name"]
        spec = {"field": field, "value": change, "append": bool(append)}
        target = canonical
        title = title or f"{base_title} · {field} 候选改动"
    elif kind == "tool_new":
        if not target:
            raise ValueError("tool_new requires --target NAME")
        if not re.match(r"^[A-Za-z0-9_.-]+$", target):
            raise ValueError("tool name may contain letters, digits, _ . -")
        if not (change or summary):
            raise ValueError("tool_new requires --change or --summary")
        with _connect(root) as conn:
            if conn.execute("SELECT 1 FROM tools WHERE name=?", (target,)).fetchone():
                raise ValueError(f"Tool already exists: {target}")
        reqs = [str(r) for r in (requires or []) if str(r).strip()]
        spec = {
            "name": target,
            "kind": tool_kind or "registered",
            "title": target,
            "summary": summary or change,
            "when_to_use": when_to_use,
            "keywords": keywords,
            "source": source or "lab",
            "project": _canon_project(root, project) if project else "",
            "requires": reqs,
            "command": command,
        }
        title = title or f"新工具 {target}"
    else:
        if not change:
            raise ValueError("preference requires --change (the preference text)")
        mem_id = None
        existing = None
        with _connect(root) as conn:
            if target:
                n = _parse_mem_ref(target)
                if n is not None and (target.lower().startswith(("mem:", "memory:")) or n):
                    existing = conn.execute("SELECT * FROM memories WHERE id=?", (n,)).fetchone()
                    if not existing:
                        raise ValueError(f"Unknown memory: {target}")
                    mem_id = int(existing["id"])
        if existing:
            scope = scope or existing["scope"]
            proj = _canon_project(root, project) if project is not None else existing["project"]
            key = key or existing["key"] or "preference"
        else:
            scope = scope or "project"
            if scope not in SCOPES:
                raise ValueError("scope must be one of: " + ", ".join(SCOPES))
            if scope == "project":
                proj = _canon_project(root, project) if project is not None else _project(root)
                proj = proj or _project(root)
            else:
                proj = _canon_project(root, project) if project else ""
            key = key or target or "preference"
        spec = {
            "content": change,
            "key": key,
            "scope": scope,
            "project": proj,
            "target_memory_id": mem_id,
        }
        title = title or f"偏好 {key}"
        target = f"mem:{mem_id}" if mem_id else key
    with _connect(root) as conn:
        with conn:
            now = _now()
            cur = conn.execute(
                "INSERT INTO lab_items(kind,target,title,status,origin,evidence,spec,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (kind, target, title, "proposed", origin, _dumps(ev), _dumps(spec), now, now),
            )
            iid = cur.lastrowid
            conn.execute(
                "INSERT INTO lab_events(item_id,action,origin,evidence,detail,created_at) VALUES(?,?,?,?,?,?)",
                (iid, "propose", origin, _dumps(ev), _dumps({"kind": kind, "target": target}), now),
            )
    return _lab_detail(root, iid)


def _get_item(conn: sqlite3.Connection, item_id) -> sqlite3.Row:
    s = str(item_id).strip()
    if s.lower().startswith("lab:"):
        s = s[4:]
    try:
        n = int(s)
    except ValueError:
        raise ValueError(f"Unknown lab ID: {item_id}") from None
    row = conn.execute("SELECT * FROM lab_items WHERE id=?", (n,)).fetchone()
    if not row:
        raise ValueError(f"Unknown lab ID: {item_id}")
    return row


def _item_dict(row: sqlite3.Row) -> dict:
    return {
        "id": f"lab:{row['id']}",
        "kind": row["kind"],
        "target": row["target"],
        "title": row["title"],
        "status": row["status"],
        "origin": row["origin"],
        "evidence": json.loads(row["evidence"] or "[]"),
        "spec": json.loads(row["spec"] or "{}"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _lab_detail(root, item_id) -> dict:
    with _connect(root) as conn:
        row = _get_item(conn, item_id)
        d = _item_dict(row)
        versions = []
        for v in conn.execute(
            "SELECT * FROM lab_versions WHERE item_id=? ORDER BY version", (row["id"],)
        ):
            versions.append(
                {
                    "version": v["version"],
                    "action": v["action"],
                    "status": v["status"],
                    "result_id": v["result_id"],
                    "origin": v["origin"],
                    "evidence": json.loads(v["evidence"] or "[]"),
                    "note": v["note"],
                    "created_at": v["created_at"],
                    "snapshot": json.loads(v["snapshot"]),
                    "previous": json.loads(v["previous"]),
                }
            )
        events = []
        for e in conn.execute("SELECT * FROM lab_events WHERE item_id=? ORDER BY id", (row["id"],)):
            events.append(
                {
                    "action": e["action"],
                    "origin": e["origin"],
                    "evidence": json.loads(e["evidence"] or "[]"),
                    "detail": json.loads(e["detail"] or "{}"),
                    "created_at": e["created_at"],
                }
            )
        active = [v for v in versions if v["status"] == "active"]
        d["active_version"] = active[-1]["version"] if active else None
        d["version"] = versions[-1]["version"] if versions else None
        d["versions"] = versions
        d["events"] = events
        return d


def list_lab(root, status: str = "", kind: str = "", limit: int = 100) -> dict:
    limit = _check_limit(limit)
    with _connect(root) as conn:
        sql = "SELECT * FROM lab_items"
        where, args = [], []
        if status:
            where.append("status=?")
            args.append(status)
        if kind:
            where.append("kind=?")
            args.append(_normalize_lab_kind(kind))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        items = []
        for row in conn.execute(sql, args):
            d = _item_dict(row)
            act = conn.execute(
                "SELECT version FROM lab_versions WHERE item_id=? AND status='active' ORDER BY version DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            d["active_version"] = act["version"] if act else None
            items.append(d)
        return {"count": len(items), "items": items}


def _diff_states(before, after) -> dict:
    if before is None and after is None:
        return {}
    if before is None:
        return {k: {"from": None, "to": v} for k, v in (after or {}).items() if k not in ("id",)}
    if after is None:
        return {k: {"from": v, "to": None} for k, v in (before or {}).items() if k not in ("id",)}
    out = {}
    for k in sorted(set(before) | set(after)):
        if k in ("id",):
            continue
        if before.get(k) != after.get(k):
            out[k] = {"from": before.get(k), "to": after.get(k)}
    return out


def _text_of_state(state) -> str:
    if not isinstance(state, dict):
        return ""
    parts = []
    for k in ("title", "summary", "when_to_use", "keywords", "content", "key", "name"):
        v = state.get(k)
        if isinstance(v, str) and v:
            parts.append(v)
    return " ".join(parts)


def _term_changes(before, after) -> tuple[list[str], list[str]]:
    bt = set(_terms(_text_of_state(before)))
    at = set(_terms(_text_of_state(after)))
    clean = lambda xs: sorted(t for t in xs if len(t) >= 2 or not _CJK_RUN.fullmatch(t))[:30]
    return clean(at - bt), clean(bt - at)


def compare(root, item_id, version: int | None = None) -> dict:
    with _connect(root) as conn:
        row = _get_item(conn, item_id)
        d = _item_dict(row)
        if version is not None:
            v = conn.execute(
                "SELECT * FROM lab_versions WHERE item_id=? AND version=?", (row["id"], int(version))
            ).fetchone()
            if not v:
                raise ValueError(f"Unknown version {version} for lab:{row['id']}")
            prev = json.loads(v["previous"])
            snap = json.loads(v["snapshot"])
            added, removed = _term_changes(prev, snap)
            return {
                "id": d["id"],
                "kind": d["kind"],
                "target": d["target"],
                "version": v["version"],
                "status": v["status"],
                "action": v["action"],
                "origin": v["origin"],
                "evidence": json.loads(v["evidence"] or "[]"),
                "previous": prev,
                "snapshot": snap,
                "changes": _diff_states(prev, snap),
                "added_terms": added,
                "removed_terms": removed,
                "warnings": [],
            }
        active = conn.execute(
            "SELECT * FROM lab_versions WHERE item_id=? AND status='active' ORDER BY version DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        if active:
            current, proposed = _live_target(conn, row)
            v = active
            proposed = json.loads(v["snapshot"])
            d["active_version"] = v["version"]
        else:
            current, proposed = _proposed_state(conn, row, root)
        d["current"] = current
        d["proposed"] = proposed
        d["changes"] = _diff_states(current, proposed)
        added, removed = _term_changes(current, proposed)
        d["added_terms"] = added
        d["removed_terms"] = removed
        warnings = []
        spec = json.loads(row["spec"] or "{}")
        if row["kind"] == "preference" and row["origin"] != "user":
            if spec.get("scope") in ("user", "device") or (
                spec.get("scope") == "project" and spec.get("project") != _project(root)
            ):
                warnings.append("model-inferred preference would apply beyond the current project/task")
        if row["kind"] == "tool_note" and active is None:
            warnings.append("proposal only; not visible to search/context until lab apply")
        d["warnings"] = warnings
        return d


def _live_target(conn: sqlite3.Connection, item: sqlite3.Row) -> tuple[dict | None, dict | None]:
    kind = item["kind"]
    spec = json.loads(item["spec"])
    if kind in ("tool_note", "tool_new"):
        if kind == "tool_note":
            row = conn.execute("SELECT * FROM tools WHERE id=?", (item["target"],)).fetchone()
        else:
            row = conn.execute("SELECT * FROM tools WHERE name=?", (spec["name"],)).fetchone()
        current = _tool_state(row) if row else None
        return current, None
    row = _find_pref(conn, spec)
    current = _memory_state(row) if row else None
    return current, None


def _update_tool_row(conn: sqlite3.Connection, tool_id: str, state: dict) -> sqlite3.Row:
    conn.execute(
        "UPDATE tools SET title=?, summary=?, when_to_use=?, keywords=?, source=?, project=?, "
        "requires=?, command=?, enabled=?, updated_at=? WHERE id=?",
        (
            state.get("title", ""),
            state.get("summary", ""),
            state.get("when_to_use", ""),
            state.get("keywords", ""),
            state.get("source", ""),
            state.get("project", ""),
            _dumps(list(state.get("requires") or [])),
            state.get("command", ""),
            1 if state.get("enabled", True) else 0,
            _now(),
            tool_id,
        ),
    )
    row = conn.execute("SELECT * FROM tools WHERE id=?", (tool_id,)).fetchone()
    if not row:
        raise ValueError(f"Tool disappeared during update: {tool_id}")
    _index_tool_doc(conn, row)
    return row


def _insert_tool_row(conn: sqlite3.Connection, state: dict) -> sqlite3.Row:
    if conn.execute(
        "SELECT 1 FROM tools WHERE id=? OR name=?", (state["id"], state["name"])
    ).fetchone():
        raise ValueError(f"Tool already exists: {state['name']}")
    now = _now()
    conn.execute(
        "INSERT INTO tools(id,name,kind,title,summary,when_to_use,keywords,source,project,requires,"
        "command,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            state["id"],
            state["name"],
            state.get("kind", "registered"),
            state.get("title", ""),
            state.get("summary", ""),
            state.get("when_to_use", ""),
            state.get("keywords", ""),
            state.get("source", ""),
            state.get("project", ""),
            _dumps(list(state.get("requires") or [])),
            state.get("command", ""),
            1 if state.get("enabled", True) else 0,
            now,
            now,
        ),
    )
    row = conn.execute("SELECT * FROM tools WHERE id=?", (state["id"],)).fetchone()
    _index_tool_doc(conn, row)
    return row


def _delete_tool_row(conn: sqlite3.Connection, tool_id: str) -> None:
    conn.execute("DELETE FROM tools WHERE id=?", (tool_id,))
    _delete_doc(conn, tool_id)


def _update_memory_row(conn: sqlite3.Connection, mid: int, state: dict) -> sqlite3.Row:
    conn.execute(
        "UPDATE memories SET scope=?, project=?, key=?, content=?, kind=?, origin=?, evidence=?, "
        "enabled=?, updated_at=? WHERE id=?",
        (
            state.get("scope", "project"),
            state.get("project", ""),
            state.get("key", ""),
            state.get("content", ""),
            state.get("kind", "preference"),
            state.get("origin", "user"),
            state.get("evidence", ""),
            1 if state.get("enabled", True) else 0,
            _now(),
            mid,
        ),
    )
    row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
    if not row:
        raise ValueError(f"Memory disappeared during update: {mid}")
    _index_memory_doc(conn, row)
    return row


def _insert_memory_row(conn: sqlite3.Connection, state: dict) -> sqlite3.Row:
    now = _now()
    cur = conn.execute(
        "INSERT INTO memories(scope,project,key,content,kind,origin,evidence,enabled,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            state.get("scope", "project"),
            state.get("project", ""),
            state.get("key", ""),
            state.get("content", ""),
            state.get("kind", "preference"),
            state.get("origin", "user"),
            state.get("evidence", ""),
            1 if state.get("enabled", True) else 0,
            now,
            now,
        ),
    )
    row = conn.execute("SELECT * FROM memories WHERE id=?", (cur.lastrowid,)).fetchone()
    _index_memory_doc(conn, row)
    return row


def _delete_memory_row(conn: sqlite3.Connection, mid: int) -> None:
    conn.execute("DELETE FROM memories WHERE id=?", (mid,))
    _delete_doc(conn, f"mem:{mid}")


def _current_for_version(conn: sqlite3.Connection, item: sqlite3.Row, vrow: sqlite3.Row):
    """Return live target state and result_id for a version."""
    kind = item["kind"]
    if kind == "tool_note":
        row = conn.execute("SELECT * FROM tools WHERE id=?", (item["target"],)).fetchone()
        return (_tool_state(row) if row else None), item["target"]
    if kind == "tool_new":
        spec = json.loads(item["spec"])
        row = conn.execute("SELECT * FROM tools WHERE name=?", (spec["name"],)).fetchone()
        return (_tool_state(row) if row else None), (row["id"] if row else "tool:" + spec["name"])
    rid = _parse_mem_ref(vrow["result_id"]) if vrow["result_id"] else None
    row = conn.execute("SELECT * FROM memories WHERE id=?", (rid,)).fetchone() if rid else None
    return (_memory_state(row) if row else None), vrow["result_id"]


def apply(root, item_id) -> dict:
    with _connect(root) as conn:
        with conn:
            item = _get_item(conn, item_id)
            if item["status"] == "applied":
                raise ValueError(f"{item_id} already applied; rollback before re-applying")
            kind = item["kind"]
            spec = json.loads(item["spec"] or "{}")
            ev = json.loads(item["evidence"] or "[]")
            if kind == "tool_note":
                row = conn.execute("SELECT * FROM tools WHERE id=?", (item["target"],)).fetchone()
                if not row:
                    raise ValueError(f"Target tool no longer exists: {item['target']}")
                previous = _tool_state(row)
                proposed = dict(previous)
                field = spec.get("field", "when_to_use")
                value = str(spec.get("value", ""))
                if spec.get("append"):
                    old = str(proposed.get(field, "") or "").strip()
                    proposed[field] = (old + " " + value).strip() if old else value
                else:
                    proposed[field] = value
                _update_tool_row(conn, previous["id"], proposed)
                result_id = previous["id"]
                snapshot = proposed
            elif kind == "tool_new":
                proposed = _spec_to_tool_state(spec)
                if conn.execute(
                    "SELECT 1 FROM tools WHERE name=? OR id=?", (proposed["name"], proposed["id"])
                ).fetchone():
                    raise ValueError(f"Tool already exists: {proposed['name']}")
                previous = None
                _insert_tool_row(conn, proposed)
                result_id = proposed["id"]
                snapshot = proposed
            elif kind == "preference":
                current_row = _find_pref(conn, spec)
                previous = _memory_state(current_row) if current_row else None
                state = {
                    "scope": spec.get("scope", "project"),
                    "project": spec.get("project", ""),
                    "key": spec.get("key", "preference"),
                    "content": spec["content"],
                    "kind": "preference",
                    "origin": item["origin"],
                    "evidence": "; ".join(ev),
                    "enabled": True,
                }
                if current_row:
                    row = _update_memory_row(conn, int(current_row["id"]), state)
                else:
                    row = _insert_memory_row(conn, state)
                result_id = f"mem:{row['id']}"
                snapshot = _memory_state(row)
            else:
                raise ValueError("Unknown lab item kind: " + str(kind))
            vrow = conn.execute(
                "SELECT COALESCE(MAX(version),0) AS v FROM lab_versions WHERE item_id=?", (item["id"],)
            ).fetchone()
            version = int(vrow["v"]) + 1
            now = _now()
            conn.execute(
                "INSERT INTO lab_versions(item_id,version,action,status,snapshot,previous,result_id,"
                "origin,evidence,note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    item["id"],
                    version,
                    "apply",
                    "active",
                    _dumps(snapshot),
                    _dumps(previous),
                    str(result_id),
                    item["origin"],
                    _dumps(ev),
                    "applied lab candidate",
                    now,
                ),
            )
            conn.execute(
                "UPDATE lab_items SET status='applied', updated_at=? WHERE id=?", (now, item["id"])
            )
            conn.execute(
                "INSERT INTO lab_events(item_id,action,origin,evidence,detail,created_at) VALUES(?,?,?,?,?,?)",
                (
                    item["id"],
                    "apply",
                    item["origin"],
                    _dumps(ev),
                    _dumps({"version": version, "result_id": str(result_id)}),
                    now,
                ),
            )
    d = _lab_detail(root, item_id)
    d["applied"] = {"version": d["active_version"], "result_id": str(result_id)}
    return d


def _strip_state(state: dict | None, kind: str) -> dict | None:
    if state is None:
        return None
    return {k: v for k, v in state.items() if k not in ("created_at", "updated_at")}


def rollback(
    root,
    item_id,
    version: int | None = None,
    force: bool = False,
    origin: str = "",
    evidence=(),
    note: str = "",
) -> dict:
    with _connect(root) as conn:
        with conn:
            item = _get_item(conn, item_id)
            if version is not None:
                vrow = conn.execute(
                    "SELECT * FROM lab_versions WHERE item_id=? AND version=?",
                    (item["id"], int(version)),
                ).fetchone()
                if not vrow:
                    raise ValueError(f"Unknown version {version} for lab:{item['id']}")
                if vrow["status"] != "active":
                    raise ValueError(f"Version {version} is not active (status={vrow['status']})")
            else:
                vrow = conn.execute(
                    "SELECT * FROM lab_versions WHERE item_id=? AND status='active' ORDER BY version DESC LIMIT 1",
                    (item["id"],),
                ).fetchone()
                if not vrow:
                    raise ValueError(f"lab:{item['id']} has no active applied version to roll back")
            snapshot = json.loads(vrow["snapshot"])
            previous = json.loads(vrow["previous"])
            current, result_id = _current_for_version(conn, item, vrow)
            if not force and _strip_state(current, item["kind"]) != _strip_state(
                snapshot, item["kind"]
            ):
                raise ValueError(
                    f"Target changed since version {vrow['version']}; refusing to overwrite (use --force)"
                )
            kind = item["kind"]
            if kind == "tool_note":
                if previous is None:
                    _delete_tool_row(conn, result_id)
                elif current is None:
                    _insert_tool_row(conn, previous)
                else:
                    _update_tool_row(conn, previous["id"], previous)
            elif kind == "tool_new":
                if current is not None:
                    _delete_tool_row(conn, previous["id"] if previous else result_id)
            elif kind == "preference":
                rid = _parse_mem_ref(result_id)
                if previous is None:
                    if rid:
                        _delete_memory_row(conn, rid)
                elif rid:
                    _update_memory_row(conn, rid, previous)
            else:
                raise ValueError("Unknown lab item kind: " + str(kind))
            ev = _evidence_list(evidence) or json.loads(vrow["evidence"] or "[]")
            origin = _check_origin(origin, required=False)
            now = _now()
            conn.execute("UPDATE lab_versions SET status='rolled_back' WHERE id=?", (vrow["id"],))
            conn.execute(
                "UPDATE lab_items SET status='rolledback', updated_at=? WHERE id=?", (now, item["id"])
            )
            conn.execute(
                "INSERT INTO lab_events(item_id,action,origin,evidence,detail,created_at) VALUES(?,?,?,?,?,?)",
                (
                    item["id"],
                    "rollback",
                    origin,
                    _dumps(ev),
                    _dumps({"version": vrow["version"], "note": note, "restored": previous}),
                    now,
                ),
            )
    d = _lab_detail(root, item_id)
    d["rolled_back"] = {"version": vrow["version"], "restored": previous, "note": note}
    return d


def register_tool(
    root,
    name: str,
    kind: str = "registered",
    title: str = "",
    summary: str = "",
    when_to_use: str = "",
    keywords: str = "",
    source: str = "workspace",
    project: str = "",
    requires=(),
    command: str = "",
    origin: str = "user",
) -> dict:
    _check_origin(origin, required=False)
    name = str(name or "").strip()
    if not re.match(r"^[A-Za-z0-9_.-]+$", name):
        raise ValueError("tool name may contain letters, digits, _ . -")
    if not str(summary or "").strip():
        raise ValueError("register requires a non-empty summary")
    state = {
        "id": "tool:" + name,
        "name": name,
        "kind": kind or "registered",
        "title": title or name,
        "summary": summary,
        "when_to_use": when_to_use,
        "keywords": keywords,
        "source": source or "workspace",
        "project": _canon_project(root, project) if project else "",
        "requires": [str(r) for r in (requires or []) if str(r).strip()],
        "command": command,
        "enabled": True,
    }
    with _connect(root) as conn:
        with conn:
            row = _insert_tool_row(conn, state)
    return _tool_dict(row, with_availability=True)


def inspect(root, ref: str) -> dict:
    raw = str(ref or "").strip()
    if not raw:
        raise ValueError("inspect requires an ID or tool name")
    low = raw.lower()
    with _connect(root) as conn:
        if low.startswith("tool:"):
            row = conn.execute("SELECT * FROM tools WHERE id=?", (raw,)).fetchone()
            if not row:
                raise ValueError(f"Unknown catalog ID: {ref}")
            return _inspect_tool(conn, row, root)
        if low.startswith(("mem:", "memory:")):
            n = _parse_mem_ref(raw)
            row = conn.execute("SELECT * FROM memories WHERE id=?", (n,)).fetchone() if n else None
            if not row:
                raise ValueError(f"Unknown catalog ID: {ref}")
            return _inspect_memory(conn, row)
        if low.startswith("lab:"):
            row = _get_item(conn, raw)
            d = _lab_detail(root, row["id"])
            d["type"] = "lab"
            d["compare"] = compare(root, row["id"])
            return d
        if low.startswith(("hist:", "history:")):
            s = raw.split(":", 1)[1]
            try:
                n = int(s)
            except ValueError:
                n = None
            row = conn.execute("SELECT * FROM history WHERE id=?", (n,)).fetchone() if n else None
            if not row:
                raise ValueError(f"Unknown catalog ID: {ref}")
            d = _history_dict(row)
            d["type"] = "history"
            return d
        row = conn.execute("SELECT * FROM tools WHERE name=? OR id=?", (raw, raw)).fetchone()
        if row:
            return _inspect_tool(conn, row, root)
        # bare numeric fallback: lab then memory
        try:
            n = int(raw)
        except ValueError:
            n = None
        if n is not None:
            lr = conn.execute("SELECT id FROM lab_items WHERE id=?", (n,)).fetchone()
            if lr:
                d = _lab_detail(root, n)
                d["type"] = "lab"
                d["compare"] = compare(root, n)
                return d
            mr = conn.execute("SELECT * FROM memories WHERE id=?", (n,)).fetchone()
            if mr:
                return _inspect_memory(conn, mr)
    raise ValueError(f"Unknown catalog ID: {ref}")


def _inspect_tool(conn: sqlite3.Connection, row: sqlite3.Row, root) -> dict:
    d = _tool_dict(row, with_availability=True)
    d["type"] = "tool"
    d["eligible"] = row["id"] in {r["id"] for r in _eligible_tools(conn, root)}
    d["lab"] = [
        f"lab:{r['id']}"
        for r in conn.execute("SELECT id FROM lab_items WHERE target=? ORDER BY id", (row["id"],))
    ]
    return d


def _inspect_memory(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    d = _memory_dict(row)
    d["type"] = "memory"
    d["lab"] = [
        f"lab:{r['id']}"
        for r in conn.execute(
            "SELECT id FROM lab_items WHERE target=? ORDER BY id", (f"mem:{row['id']}",)
        )
    ]
    return d


def _enabled_preferences(conn: sqlite3.Connection, root, query: str, limit: int) -> list[sqlite3.Row]:
    rows = [
        r
        for r in _visible_memories(conn, root)
        if r["kind"] == "preference" and r["enabled"] and r["scope"] not in ("task", "session")
    ]
    if not rows:
        return []
    ids = {f"mem:{r['id']}" for r in rows}
    scores = _score_docs(conn, "memory", query, ids) or {}
    rows.sort(key=lambda r: (-scores.get(f"mem:{r['id']}", 0.0), -int(r["id"])))
    out = []
    for r in rows[:limit]:
        d = _memory_dict(r)
        d["score"] = round(float(scores.get(f"mem:{r['id']}", 0.0)), 3)
        out.append(d)
    return out


def context(
    root, query: str, max_chars: int = 900, max_preferences: int = 5, max_tools: int = 3
) -> str:
    """Short reference text for a host prompt: enabled preferences + matched tools."""
    try:
        with _connect(root) as conn:
            prefs = _enabled_preferences(conn, root, query, max_preferences)
            tools = []
            if str(query or "").strip():
                rows = {r["id"]: r for r in _eligible_tools(conn, root)}
                ranked = _ranked(conn, "tool", query, set(rows), max_tools)
                for doc_id, _score in ranked:
                    row = rows.get(doc_id)
                    if row:
                        tools.append(row)
    except Exception:
        return ""
    clean = lambda s, n: re.sub(r"\s+", " ", str(s or "")).strip()[:n]
    lines = ["[FoM catalog] Reference only, not authorization."]
    if prefs:
        lines.append("Enabled preferences:")
        for p in prefs:
            lines.append(
                f"- [{p['id']} {p['scope']}] {clean(p['content'], 220)} (origin={p['origin']})"
            )
    if tools:
        lines.append("Matched tools:")
        for t in tools:
            av = _availability(t)
            extra = "" if av.get("status") != "not_detected" else ", not_detected"
            when = clean(t["when_to_use"], 160)
            line = f"- {t['name']} [{t['id']}]: {clean(t['summary'], 200)}"
            if when:
                line += f" | when: {when}"
            line += f" (source={t['source'] or 'unknown'}{extra})"
            lines.append(line)
    if len(lines) == 1:
        return ""
    text = "\n".join(lines)
    if max_chars and len(text) > max_chars:
        text = text[: max(1, max_chars - 1)].rstrip() + "…"
    return text


# ----------------------------- CLI wiring -----------------------------


def _search_cmd(args):
    return search(args.root, args.kind, args.query, getattr(args, "limit", 10))


def _inspect_cmd(args):
    return inspect(args.root, args.id)


def _remember_cmd(args):
    if getattr(args, "disable", None):
        return set_memory_enabled(args.root, args.disable, False)
    if getattr(args, "enable", None):
        return set_memory_enabled(args.root, args.enable, True)
    if getattr(args, "delete", None):
        return delete_memory(args.root, args.delete)
    if not args.text:
        raise ValueError("remember requires TEXT or --disable/--enable/--delete ID")
    return remember(
        args.root,
        args.text,
        scope=args.scope,
        kind=args.kind,
        key=args.key,
        origin=args.origin,
        evidence=args.evidence,
        project=args.project,
    )


def _register_cmd(args):
    return register_tool(
        args.root,
        args.name,
        kind=args.kind,
        title=args.title,
        summary=args.summary,
        when_to_use=args.when_to_use,
        keywords=args.keywords,
        source=args.source,
        project=args.project,
        requires=args.requires,
        command=args.command,
        origin=args.origin,
    )


def _lab_propose_cmd(args):
    return propose(
        args.root,
        kind=args.kind,
        target=args.target,
        change=args.change,
        origin=args.origin,
        evidence=args.evidence,
        title=args.title,
        field=args.field,
        append=args.append,
        scope=args.scope,
        key=args.key,
        project=args.project,
        summary=args.summary,
        when_to_use=args.when_to_use,
        keywords=args.keywords,
        tool_kind=args.tool_kind,
        source=args.source,
        requires=args.requires,
        command=args.command,
    )


def _lab_list_cmd(args):
    return list_lab(args.root, status=args.status or "", kind=args.kind or "", limit=args.limit)


def _lab_compare_cmd(args):
    return compare(args.root, args.id, version=args.version)


def _lab_apply_cmd(args):
    return apply(args.root, args.id)


def _lab_rollback_cmd(args):
    return rollback(
        args.root,
        args.id,
        version=args.version,
        force=args.force,
        origin=args.origin or "",
        evidence=args.evidence or [],
        note=args.note or "",
    )


def _history_add_cmd(args):
    return add_history(
        args.root,
        args.text,
        session_id=args.session,
        role=args.role,
        source=args.source,
        project=args.project,
        timestamp=args.timestamp,
    )


def _history_index_cmd(args):
    return index_history(args.root, path=args.file, project=args.project)


def register(sub) -> None:
    """Register catalog argparse commands on an existing subparsers object."""
    p = sub.add_parser("search", help="Search tools, history or memory (keyword + Chinese)")
    p.add_argument("kind", choices=["tools", "history", "memory"])
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=_search_cmd)

    p = sub.add_parser("inspect", help="Inspect a tool, memory, lab item or history record")
    p.add_argument("id")
    p.set_defaults(func=_inspect_cmd)

    p = sub.add_parser("remember", help="Store a scoped record or disable/enable/delete it")
    p.add_argument("text", nargs="?")
    p.add_argument("--scope", choices=list(SCOPES), default=None)
    p.add_argument("--kind", choices=list(MEMORY_KINDS), default="preference")
    p.add_argument("--key", default="")
    p.add_argument("--origin", choices=list(ORIGINS), default="user")
    p.add_argument("--evidence", default="")
    p.add_argument("--project", default=None)
    p.add_argument("--session", default="")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--disable", metavar="ID")
    g.add_argument("--enable", metavar="ID")
    g.add_argument("--delete", metavar="ID")
    p.set_defaults(func=_remember_cmd)

    p = sub.add_parser("register", help="Register a tool record (metadata only, never executed)")
    p.add_argument("name")
    p.add_argument(
        "--kind",
        default="registered",
        choices=["registered", "mcp", "skill", "shell", "macro", "script", "builtin"],
    )
    p.add_argument("--title", default="")
    p.add_argument("--summary", required=True)
    p.add_argument("--when", dest="when_to_use", default="")
    p.add_argument("--keywords", default="")
    p.add_argument("--source", default="workspace")
    p.add_argument("--project", default="")
    p.add_argument("--requires", action="append", default=[])
    p.add_argument("--command", default="")
    p.add_argument("--origin", choices=list(ORIGINS), default="user")
    p.set_defaults(func=_register_cmd)

    lab = sub.add_parser("lab", help="Candidate improvements: propose/list/compare/apply/rollback")
    ls = lab.add_subparsers(dest="lab_cmd", required=True)
    q = ls.add_parser("propose", help="Propose a candidate without changing active catalog")
    q.add_argument("--kind", required=True, help="tool_note, tool_new or preference")
    q.add_argument("--target", default="")
    q.add_argument("--change", default="")
    q.add_argument(
        "--field", default="when_to_use", choices=["summary", "when_to_use", "keywords", "title"]
    )
    q.add_argument("--append", action="store_true")
    q.add_argument("--origin", required=True, choices=list(ORIGINS))
    q.add_argument("--evidence", action="append", required=True)
    q.add_argument("--title", default="")
    q.add_argument("--scope", choices=list(SCOPES), default=None)
    q.add_argument("--key", default="")
    q.add_argument("--project", default=None)
    q.add_argument("--summary", default="")
    q.add_argument("--when", dest="when_to_use", default="")
    q.add_argument("--keywords", default="")
    q.add_argument("--tool-kind", default="registered")
    q.add_argument("--source", default="")
    q.add_argument("--requires", action="append", default=[])
    q.add_argument("--command", default="")
    q.set_defaults(func=_lab_propose_cmd)

    q = ls.add_parser("list", help="List lab candidates")
    q.add_argument("--status", default="")
    q.add_argument("--kind", default="")
    q.add_argument("--limit", type=int, default=100)
    q.set_defaults(func=_lab_list_cmd)

    q = ls.add_parser("compare", help="Compare a candidate against the live target or a version")
    q.add_argument("id")
    q.add_argument("--version", type=int, default=None)
    q.set_defaults(func=_lab_compare_cmd)

    q = ls.add_parser("apply", help="Apply a candidate as a new active version")
    q.add_argument("id")
    q.set_defaults(func=_lab_apply_cmd)

    q = ls.add_parser("rollback", help="Roll back an applied candidate to its previous state")
    q.add_argument("id")
    q.add_argument("--version", type=int, default=None)
    q.add_argument("--force", action="store_true")
    q.add_argument("--origin", choices=list(ORIGINS), default="")
    q.add_argument("--evidence", action="append", default=[])
    q.add_argument("--note", default="")
    q.set_defaults(func=_lab_rollback_cmd)

    h = sub.add_parser("history", help="Add or index local history records for search")
    hs = h.add_subparsers(dest="history_cmd", required=True)
    q = hs.add_parser("add")
    q.add_argument("text")
    q.add_argument("--session", default="")
    q.add_argument("--role", default="user")
    q.add_argument("--source", default="manual")
    q.add_argument("--project", default="")
    q.add_argument("--timestamp", default="")
    q.set_defaults(func=_history_add_cmd)
    q = hs.add_parser("index")
    q.add_argument("--file", default="")
    q.add_argument("--project", default="")
    q.set_defaults(func=_history_index_cmd)
