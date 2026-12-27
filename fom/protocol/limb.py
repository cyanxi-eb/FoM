"""Cybernetic Limb Workshop for FoM v0.8.

Provides:
- 5-step root-cause diagnosis aligned with ``docs/design/03-adaptation.md §2``.
- Self-contained stdlib structural table/workbook inspector (``table-outline``)
  for CSV/TSV/JSONL/JSON/SQLite/XLSX (including hidden sheets & merged cells).
- General tool forger (publish -> isolate-verify -> evaluate -> optional adopt).
- Live CPU softmax reranker fitter over the 7 ``catalog.FEATURE_NAMES`` features.
- 3-arm x 2-probe + token-amortization evaluator with negative-control gating.
- Autonomous friction reflection over ``ProprioceptionStore`` clusters.

Pure Python 3.11+ standard library. Explicit UTF-8 I/O for Windows.
"""

from __future__ import annotations

import base64
import io
import json
import math
import re
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Any

from fom import artifacts, catalog, policy
from fom.protocol.proprioception import ProprioceptionStore, classify_steering_scope
from fom.protocol.reflexes import ReflexRegistry
from fom.protocol.skills import SkillsLoader
from fom.runtime import db
from fom.runtime.text_index import tokenize as _tokenize

_TABULAR_EXTS = frozenset({".xlsx", ".csv", ".tsv", ".jsonl", ".json", ".sqlite", ".db"})
_TABULAR_KEYWORDS: tuple[str, ...] = (
    "xlsx",
    "excel",
    "工作簿",
    "工作表",
    "隐藏工作表",
    "合并单元格",
    "table-outline",
    "csv",
    "tsv",
    "表格结构",
    "大表格",
    "sheet",
    "merged cell",
)

_NEGATIVE_CONTROL_QUERIES: tuple[tuple[str, str], ...] = (
    ("文件内容搜索", "content_search"),
    ("未索引目录遍历", "dir_search"),
    ("sqlite 数据库 表 查询", "sqlite"),
)

_STOP_TOKENS = frozenset(
    {
        "the", "a", "an", "and", "or", "for", "to", "in", "of", "on", "with",
        "my", "this", "that", "how", "what", "find", "search", "tool", "please",
        "的", "了", "在", "是", "帮我", "一下", "查找", "搜索", "工具", "请",
    }
)

_SAFE_TOOL_NAME_RE = re.compile(r"^[\w-]+(?:\.[\w-]+)*$", re.UNICODE)


def _build_synthetic_xlsx_bytes() -> bytes:
    """Build a valid multi-sheet OOXML ``.xlsx`` with a hidden sheet and merged cell."""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        '<sheet name="Summary" sheetId="1" r:id="rId1"/>'
        '<sheet name="HiddenAudit" sheetId="2" state="hidden" r:id="rId2"/>'
        "</sheets>"
        "</workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet2.xml"/>'
        '<Relationship Id="rId3" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
        'Target="sharedStrings.xml"/>'
        "</Relationships>"
    )
    shared_strings = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="6" uniqueCount="6">'
        "<si><t>Quarterly Report</t></si>"
        "<si><t>Code</t></si>"
        "<si><t>Amount</t></si>"
        "<si><t>0001</t></si>"
        "<si><t>Note</t></si>"
        "<si><t>AuditOnly</t></si>"
        "</sst>"
    )
    sheet1_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<dimension ref="A1:C3"/>'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c><c r="B2" t="s"><v>2</v></c><c r="C2" t="s"><v>4</v></c></row>'
        '<row r="3"><c r="A3" t="s"><v>3</v></c><c r="B3"><v>123.45</v></c><c r="C3" t="inlineStr"><is><t>ok</t></is></c></row>'
        "</sheetData>"
        '<mergeCells count="1"><mergeCell ref="A1:C1"/></mergeCells>'
        "</worksheet>"
    )
    sheet2_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<dimension ref="A1:B2"/>'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>1</v></c><c r="B1" t="s"><v>4</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>3</v></c><c r="B2" t="s"><v>5</v></c></row>'
        "</sheetData>"
        "</worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels.encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", shared_strings.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml.encode("utf-8"))
    return buf.getvalue()


_TABLE_OUTLINE_SCRIPT = r'''"""Read-only structural summary tool for CSV, TSV, JSONL, JSON, SQLite, and XLSX."""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

_MAX_BYTES = 1150
_MAX_CELL_LEN = 36


def _load_args() -> dict:
    argv = sys.argv[1:]
    for i, tok in enumerate(argv):
        if tok == "--fom-args" and i + 1 < len(argv):
            return json.loads(argv[i + 1])
    env_raw = os.environ.get("FOM_TOOL_ARGS", "").strip()
    if env_raw:
        return json.loads(env_raw)
    if not sys.stdin.isatty():
        raw = sys.stdin.read().strip()
        if raw:
            return json.loads(raw)
    return {}


def _clip(val: object, limit: int = _MAX_CELL_LEN) -> str:
    s = str(val)
    return s if len(s) <= limit else (s[: max(1, limit - 1)] + "…")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _inspect_delimited(path: Path, delimiter: str, max_rows: int) -> dict:
    raw_head = path.read_bytes()[:4]
    has_bom = raw_head.startswith(b"\xef\xbb\xbf")
    enc = "utf-8-sig" if has_bom else "utf-8"
    header: list[str] = []
    samples: list[list[str]] = []
    row_count = 0
    with path.open("r", encoding=enc, errors="replace", newline="") as fh:
        reader = csv.reader(fh, delimiter=delimiter)
        for idx, row in enumerate(reader):
            if idx == 0:
                header = [_clip(c, 28) for c in row[:20]]
            else:
                row_count += 1
                if len(samples) < max_rows:
                    samples.append([_clip(c, 28) for c in row[:12]])
    return {
        "format": "tsv" if delimiter == "\t" else "csv",
        "path": path.name,
        "size_bytes": path.stat().st_size,
        "utf8_bom": has_bom,
        "columns": len(header),
        "header": header,
        "data_rows": row_count,
        "sample_rows": samples,
    }


def _inspect_jsonl(path: Path, max_rows: int) -> dict:
    lines = 0
    keys: list[str] = []
    seen_keys: set[str] = set()
    samples: list[object] = []
    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        for raw in fh:
            s = raw.strip()
            if not s:
                continue
            lines += 1
            if lines <= max_rows:
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        for k in obj.keys():
                            ks = str(k)
                            if ks not in seen_keys and len(keys) < 20:
                                seen_keys.add(ks)
                                keys.append(ks)
                        samples.append({str(k): _clip(v, 24) for k, v in list(obj.items())[:6]})
                    else:
                        samples.append(_clip(obj, 40))
                except json.JSONDecodeError:
                    samples.append(_clip(s, 40))
    return {
        "format": "jsonl",
        "path": path.name,
        "size_bytes": path.stat().st_size,
        "records": lines,
        "keys": keys,
        "sample_rows": samples,
    }


def _inspect_json(path: Path, max_rows: int) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    out: dict = {
        "format": "json",
        "path": path.name,
        "size_bytes": path.stat().st_size,
        "root_type": type(data).__name__,
    }
    if isinstance(data, list):
        out["length"] = len(data)
        out["sample_items"] = [
            ({str(k): _clip(v, 24) for k, v in list(x.items())[:6]} if isinstance(x, dict) else _clip(x, 32))
            for x in data[:max_rows]
        ]
    elif isinstance(data, dict):
        out["key_count"] = len(data)
        out["keys"] = [_clip(k, 28) for k in list(data.keys())[:20]]
    else:
        out["preview"] = _clip(data, 80)
    return out


def _inspect_sqlite(path: Path, max_rows: int) -> dict:
    wal_exists = Path(str(path) + "-wal").exists()
    uri = f"file:{path.resolve().as_posix()}?mode=ro" + ("" if wal_exists else "&immutable=1")
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        tables = []
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for (tname,) in rows[:12]:
            quoted = '"' + str(tname).replace('"', '""') + '"'
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({quoted})").fetchall()][:12]
            cnt = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
            tables.append({"name": str(tname), "rows": int(cnt), "columns": cols})
        return {
            "format": "sqlite",
            "path": path.name,
            "size_bytes": path.stat().st_size,
            "table_count": len(rows),
            "tables": tables,
        }
    finally:
        conn.close()


def _parse_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    strings: list[str] = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        texts = [el.text or "" for el in si.iter() if _local(el.tag) == "t"]
        strings.append("".join(texts))
    return strings


def _inspect_xlsx(path: Path, max_rows: int) -> dict:
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        shared = _parse_shared_strings(zf)
        rels: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rel_root:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    t = target.lstrip("/")
                    if not t.startswith("xl/"):
                        t = "xl/" + t
                    rels[rid] = t

        sheets_out = []
        if "xl/workbook.xml" in names:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            for el in wb_root.iter():
                if _local(el.tag) != "sheet":
                    continue
                sname = el.attrib.get("name", "")
                state = el.attrib.get("state", "visible")
                rid = ""
                for ak, av in el.attrib.items():
                    if _local(ak) == "id":
                        rid = av
                        break
                target = rels.get(rid, "")
                entry: dict = {
                    "name": _clip(sname, 30),
                    "state": state,
                    "hidden": state in ("hidden", "veryHidden"),
                }
                if target and target in names:
                    ws = ET.fromstring(zf.read(target))
                    merged = []
                    dim = ""
                    rows_preview = []
                    row_count = 0
                    for node in ws:
                        ln = _local(node.tag)
                        if ln == "dimension":
                            dim = node.attrib.get("ref", "")
                        elif ln == "mergeCells":
                            for mc in node:
                                if _local(mc.tag) == "mergeCell":
                                    ref = mc.attrib.get("ref", "")
                                    if ref:
                                        merged.append(ref)
                        elif ln == "sheetData":
                            for rnode in node:
                                if _local(rnode.tag) != "row":
                                    continue
                                row_count += 1
                                if len(rows_preview) < max_rows:
                                    vals = []
                                    for cnode in rnode:
                                        if _local(cnode.tag) != "c":
                                            continue
                                        ctype = cnode.attrib.get("t", "")
                                        vtext = ""
                                        if ctype == "inlineStr":
                                            vtext = "".join(t.text or "" for t in cnode.iter() if _local(t.tag) == "t")
                                        else:
                                            vel = next((ch for ch in cnode if _local(ch.tag) == "v"), None)
                                            if vel is not None and vel.text is not None:
                                                if ctype == "s":
                                                    try:
                                                        vtext = shared[int(vel.text)]
                                                    except (ValueError, IndexError):
                                                        vtext = vel.text
                                                else:
                                                    vtext = vel.text
                                        vals.append(_clip(vtext, 24))
                                    rows_preview.append(vals[:8])
                    entry["dimension"] = dim
                    entry["rows"] = row_count
                    entry["merged_cells"] = merged[:8]
                    entry["merged_count"] = len(merged)
                    entry["sample_rows"] = rows_preview
                sheets_out.append(entry)
                if len(sheets_out) >= 12:
                    break

    return {
        "format": "xlsx",
        "path": path.name,
        "size_bytes": path.stat().st_size,
        "sheet_count": len(sheets_out),
        "hidden_sheets": [s["name"] for s in sheets_out if s.get("hidden")],
        "sheets": sheets_out,
    }


def _compact_dump(payload: dict) -> str:
    txt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(txt.encode("utf-8")) <= _MAX_BYTES:
        return txt
    # Progressively trim sample rows per sheet (keep 3 -> 2 -> 1 -> 0) before dropping them!
    trimmed = dict(payload)
    if isinstance(trimmed.get("sheets"), list):
        for row_cap in (3, 2, 1, 0):
            new_sheets = []
            for s in trimmed["sheets"][:8]:
                ns = dict(s)
                if row_cap == 0:
                    ns.pop("sample_rows", None)
                elif isinstance(ns.get("sample_rows"), list):
                    ns["sample_rows"] = ns["sample_rows"][:row_cap]
                if isinstance(ns.get("merged_cells"), list):
                    ns["merged_cells"] = ns["merged_cells"][:4]
                new_sheets.append(ns)
            trimmed["sheets"] = new_sheets
            trimmed["truncated"] = True
            txt = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
            if len(txt.encode("utf-8")) <= _MAX_BYTES:
                return txt
    for key in ("sample_rows", "sample_items", "tables", "header", "keys"):
        if key in trimmed and isinstance(trimmed[key], list):
            trimmed[key] = trimmed[key][:2]
            trimmed["truncated"] = True
            txt = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
            if len(txt.encode("utf-8")) <= _MAX_BYTES:
                return txt
    return txt[: _MAX_BYTES - 16] + '..."}'


def main() -> int:
    args = _load_args()
    raw_path = str(args.get("path") or "").strip()
    if not raw_path:
        print(json.dumps({"error": "missing required argument: path"}, ensure_ascii=False), file=sys.stderr)
        return 2
    path = Path(raw_path)
    if not path.is_file():
        print(json.dumps({"error": f"file not found: {raw_path}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    max_rows = args.get("max_sample_rows", 3)
    try:
        max_rows = max(1, min(10, int(max_rows)))
    except (TypeError, ValueError):
        max_rows = 3
    ext = path.suffix.lower()
    if ext == ".csv":
        out = _inspect_delimited(path, ",", max_rows)
    elif ext == ".tsv":
        out = _inspect_delimited(path, "\t", max_rows)
    elif ext == ".jsonl":
        out = _inspect_jsonl(path, max_rows)
    elif ext == ".json":
        out = _inspect_json(path, max_rows)
    elif ext in (".sqlite", ".db"):
        out = _inspect_sqlite(path, max_rows)
    elif ext == ".xlsx":
        out = _inspect_xlsx(path, max_rows)
    else:
        print(json.dumps({"error": f"unsupported extension: {ext}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(_compact_dump(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _clone_fom_dir(src_root: Path, dst_root: Path) -> None:
    """Clone ``<src_root>/.fom`` into ``<dst_root>/.fom`` using WAL-safe SQLite backup."""
    src_fom = src_root / ".fom"
    dst_fom = dst_root / ".fom"
    dst_fom.mkdir(parents=True, exist_ok=True)
    if not src_fom.is_dir():
        return

    cfg = src_fom / "config.toml"
    if cfg.is_file():
        shutil.copy2(cfg, dst_fom / "config.toml")

    for subdir in ("adaptation", "artifacts", "skills"):
        sdir = src_fom / subdir
        if sdir.is_dir():
            shutil.copytree(sdir, dst_fom / subdir, dirs_exist_ok=True)

    src_db = src_fom / "catalog.db"
    if src_db.is_file():
        dst_db = dst_fom / "catalog.db"
        with (
            closing(sqlite3.connect(str(src_db), timeout=10.0)) as sconn,
            closing(sqlite3.connect(str(dst_db), timeout=10.0)) as dconn,
        ):
            sconn.backup(dconn)
            src_proj = str(src_root.resolve())
            dst_proj = str(dst_root.resolve())
            dconn.execute("UPDATE tools SET project=? WHERE project=?", (dst_proj, src_proj))
            dconn.execute("UPDATE memories SET project=? WHERE project=?", (dst_proj, src_proj))
            dconn.commit()
    catalog._invalidate(dst_root)


def _cleanup_clone(tmp_root: Path) -> None:
    catalog._invalidate(tmp_root)
    db.reset_init_cache(tmp_root / ".fom" / "catalog.db")


def _extract_novel_tokens(text: str, existing_text: str = "", limit: int = 8) -> list[str]:
    existing = set(_tokenize(existing_text, include_chars=True))
    out: list[str] = []
    seen: set[str] = set()
    for tok in _tokenize(text, include_chars=False):
        t = tok.strip().lower()
        if not t or len(t) < 2 or t in _STOP_TOKENS or t in existing or t in seen:
            continue
        seen.add(t)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def _has_tabular_cue(text: str) -> bool:
    low = str(text or "").lower()
    if any(kw in low for kw in _TABULAR_KEYWORDS):
        return True
    return any(ext in low for ext in _TABULAR_EXTS)


def _cluster_extensions(cluster: dict[str, Any]) -> set[str]:
    exts: set[str] = set()
    for sample in cluster.get("samples") or []:
        if isinstance(sample, dict):
            payload = sample.get("payload")
            if isinstance(payload, dict):
                raw_exts = payload.get("extensions")
                if isinstance(raw_exts, list):
                    for e in raw_exts:
                        if isinstance(e, str) and e.strip():
                            exts.add(e.strip().lower())
    key = str(cluster.get("key") or "").lower()
    for ext in _TABULAR_EXTS:
        if ext in key:
            exts.add(ext)
    return exts


def _softmax(scores: list[float]) -> list[float]:
    if not scores:
        return []
    m = max(scores)
    exps = [math.exp(s - m) for s in scores]
    total = sum(exps) or 1.0
    return [e / total for e in exps]


def _estimate_probe_raw_bytes(probe: dict[str, Any]) -> int:
    if isinstance(probe.get("raw_baseline_bytes"), (int, float)) and probe["raw_baseline_bytes"] > 0:
        return int(probe["raw_baseline_bytes"])
    total = 0
    files = probe.get("files")
    if isinstance(files, dict):
        for content in files.values():
            if isinstance(content, (bytes, bytearray)):
                total += len(content)
            elif isinstance(content, str):
                total += len(content.encode("utf-8"))
            elif isinstance(content, dict) and isinstance(content.get("base64"), str):
                try:
                    total += len(base64.b64decode(content["base64"], validate=False))
                except Exception:
                    total += len(content["base64"])
    return total


class LimbWorkshop:
    """High-level coordinator for diagnosing, forging, evaluating, and reflecting on limbs."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.proprio = ProprioceptionStore(self.root)
        self.reflexes = ReflexRegistry(self.root)

    def _find_tool_presence(self, name: str) -> tuple[dict[str, Any] | None, bool]:
        """Return ``(catalog_info_or_none, exists_anywhere)`` for *name*."""
        if not name:
            return None, False
        cat_info: dict[str, Any] | None = None
        try:
            info = catalog.inspect(self.root, name)
            if info.get("type") == "tool":
                cat_info = info
        except ValueError:
            pass
        if cat_info is not None:
            return cat_info, True
        for art in artifacts.list_artifacts(self.root):
            if art.get("name") == name:
                return None, True
        for sk in SkillsLoader(self.root).list_skills():
            if sk.get("name") == name:
                return None, True
        return None, False

    def _match_clusters(self, query: str, target_tool: str) -> list[dict[str, Any]]:
        clusters = self.proprio.cluster_frictions(min_sessions=1)
        q_low = str(query or "").strip().lower()
        t_low = str(target_tool or "").strip().lower()
        if not q_low and not t_low:
            return clusters[:5]
        matched: list[dict[str, Any]] = []
        for cl in clusters:
            blob = json.dumps(
                {"key": cl.get("key", ""), "samples": [s.get("payload", {}) for s in (cl.get("samples") or [])]},
                ensure_ascii=False,
            ).lower()
            hit = False
            if t_low and t_low in blob:
                hit = True
            elif q_low and (q_low in blob or (cl.get("key") and str(cl["key"]).lower() in q_low)):
                hit = True
            if not hit and q_low and cl.get("signal_type") in ("repeated_inline_script", "spill_churn"):
                if _has_tabular_cue(q_low) and (_cluster_extensions(cl) & _TABULAR_EXTS):
                    hit = True
            if hit:
                matched.append(cl)
        return matched

    def _has_structural_tool_for_query(self, query: str) -> bool:
        for art in artifacts.list_artifacts(self.root):
            if art.get("kind") == "tool" and art.get("adopted_usable"):
                if art.get("name") == "table-outline":
                    return True
                vers = art.get("versions") or []
                adopted = art.get("adopted")
                for v in vers:
                    if v.get("version") == adopted:
                        spec = v.get("tool_spec") or {}
                        kw = f"{art.get('name', '')} {spec.get('keywords', '')} {spec.get('summary', '')}".lower()
                        if _has_tabular_cue(kw) and _has_tabular_cue(query):
                            return True
        return False

    def diagnose(self, query: str = "", target_tool: str = "") -> dict[str, Any]:
        """Run 5-step root-cause diagnosis for a retrieval or execution friction."""
        q_str = str(query or "").strip()
        t_str = str(target_tool or "").strip()
        matched_clusters = self._match_clusters(q_str, t_str)

        # Step 1: missing_capability -> artifact_tool
        if t_str:
            cat_info, exists_anywhere = self._find_tool_presence(t_str)
            if not exists_anywhere:
                return {
                    "stage": "missing_capability",
                    "recommended_limb": "artifact_tool",
                    "query": q_str,
                    "target_tool": t_str,
                    "rank": None,
                    "top_candidates": [],
                    "evidence_clusters": matched_clusters,
                    "explanation": f"Target capability {t_str!r} is absent from catalog, artifacts, and skills.",
                }
            # Step 2: unavailable_env -> env_fact
            if cat_info is not None and not bool((cat_info.get("availability") or {}).get("available", True)):
                return {
                    "stage": "unavailable_env",
                    "recommended_limb": "env_fact",
                    "query": q_str,
                    "target_tool": t_str,
                    "rank": None,
                    "top_candidates": [],
                    "evidence_clusters": matched_clusters,
                    "explanation": f"Tool {t_str!r} exists in catalog but is currently unavailable in this environment.",
                }
        else:
            has_script_or_spill_cluster = any(
                cl.get("signal_type") in ("repeated_inline_script", "spill_churn")
                for cl in matched_clusters
            )
            if (_has_tabular_cue(q_str) or has_script_or_spill_cluster) and not self._has_structural_tool_for_query(q_str):
                hits = catalog.search_tools(self.root, q_str, limit=15) if q_str else []
                return {
                    "stage": "missing_capability",
                    "recommended_limb": "artifact_tool",
                    "query": q_str,
                    "target_tool": t_str,
                    "rank": None,
                    "top_candidates": hits[:5],
                    "evidence_clusters": matched_clusters,
                    "explanation": "Query or friction cluster indicates a missing read-only structural tool capability.",
                }

        # Steps 3–5: catalog retrieval & selection boundary
        hits = catalog.search_tools(self.root, q_str, limit=15) if q_str else []
        eff_target = t_str
        if not eff_target:
            for cl in matched_clusters:
                if cl.get("signal_type") == "discover_reformulation":
                    for s in reversed(cl.get("samples") or []):
                        rec_items = (s.get("payload") or {}).get("recovered_items") or []
                        if rec_items:
                            eff_target = str(rec_items[0])
                            break
                if eff_target:
                    break

        if eff_target:
            # Re-check availability for inferred target
            if not t_str:
                inferred_info, _ = self._find_tool_presence(eff_target)
                if inferred_info is not None and not bool((inferred_info.get("availability") or {}).get("available", True)):
                    return {
                        "stage": "unavailable_env",
                        "recommended_limb": "env_fact",
                        "query": q_str,
                        "target_tool": eff_target,
                        "rank": None,
                        "top_candidates": hits[:5],
                        "evidence_clusters": matched_clusters,
                        "explanation": f"Recovered tool {eff_target!r} is registered but unavailable in this environment.",
                    }
            names = [h["name"] for h in hits]
            if eff_target not in names:
                return {
                    "stage": "recall_miss",
                    "recommended_limb": "tool_note",
                    "query": q_str,
                    "target_tool": eff_target,
                    "rank": None,
                    "top_candidates": hits[:5],
                    "evidence_clusters": matched_clusters,
                    "explanation": f"Tool {eff_target!r} did not appear in top-15 catalog search results for query.",
                }
            rank = names.index(eff_target) + 1
            if rank > 1:
                return {
                    "stage": "rank_miss",
                    "recommended_limb": "reranker",
                    "query": q_str,
                    "target_tool": eff_target,
                    "rank": rank,
                    "top_candidates": hits[:5],
                    "evidence_clusters": matched_clusters,
                    "explanation": f"Tool {eff_target!r} was recalled at rank {rank} instead of rank 1.",
                }
            has_boundary_signal = any(
                cl.get("signal_type") in ("exec_failure", "approval_denied")
                for cl in matched_clusters
            )
            limb = "reflex" if has_boundary_signal else "when_to_use_note"
            return {
                "stage": "selection_or_env_boundary",
                "recommended_limb": limb,
                "query": q_str,
                "target_tool": eff_target,
                "rank": 1,
                "top_candidates": hits[:5],
                "evidence_clusters": matched_clusters,
                "explanation": (
                    f"Tool {eff_target!r} is rank 1; friction stems from execution/approval boundary."
                    if has_boundary_signal
                    else f"Tool {eff_target!r} is already rank 1; clarify selection boundary via when_to_use_note."
                ),
            }

        # No explicit or inferred target
        if hits and not bool((hits[0].get("availability") or {}).get("available", True)):
            return {
                "stage": "unavailable_env",
                "recommended_limb": "env_fact",
                "query": q_str,
                "target_tool": hits[0]["name"],
                "rank": 1,
                "top_candidates": hits[:5],
                "evidence_clusters": matched_clusters,
                "explanation": f"Top candidate {hits[0]['name']!r} is currently unavailable in this environment.",
            }
        has_boundary_signal = any(
            cl.get("signal_type") in ("exec_failure", "approval_denied")
            for cl in matched_clusters
        )
        if has_boundary_signal:
            return {
                "stage": "selection_or_env_boundary",
                "recommended_limb": "reflex",
                "query": q_str,
                "target_tool": t_str,
                "rank": None,
                "top_candidates": hits[:5],
                "evidence_clusters": matched_clusters,
                "explanation": "Matched execution failure or approval denial cluster warrants a declarative reflex.",
            }
        if not hits:
            return {
                "stage": "recall_miss",
                "recommended_limb": "tool_note",
                "query": q_str,
                "target_tool": t_str,
                "rank": None,
                "top_candidates": [],
                "evidence_clusters": matched_clusters,
                "explanation": "No catalog tools matched the query.",
            }
        return {
            "stage": "selection_or_env_boundary",
            "recommended_limb": "when_to_use_note",
            "query": q_str,
            "target_tool": t_str,
            "rank": 1,
            "top_candidates": hits[:5],
            "evidence_clusters": matched_clusters,
            "explanation": "Candidate tools were retrieved; refine selection boundary with when_to_use_note.",
        }

    def _run_probe_in_arm(
        self,
        tmp_root: Path,
        probe: dict[str, Any],
        arm: str,
        candidate: dict[str, Any],
    ) -> dict[str, Any]:
        # Retrieval probe
        if "query" in probe:
            q = str(probe["query"])
            hits = catalog.search_tools(tmp_root, q, limit=10)
            names = [h["name"] for h in hits]
            if "expect_top1" in probe:
                exp = str(probe["expect_top1"])
                rank = (names.index(exp) + 1) if exp in names else None
                passed = rank == 1
                score = 1.0 if rank == 1 else (round(0.5 / rank, 4) if rank else 0.0)
            elif "expect_in_top3" in probe:
                exp = str(probe["expect_in_top3"])
                rank = (names.index(exp) + 1) if exp in names else None
                passed = rank is not None and rank <= 3
                score = round(1.0 / rank, 4) if (rank is not None and rank <= 3) else (round(0.25 / rank, 4) if rank else 0.0)
            else:
                passed = bool(hits)
                score = 1.0 if hits else 0.0
            return {
                "type": "retrieval",
                "query": q,
                "top3": names[:3],
                "passed": bool(passed),
                "score": float(score),
                "output_bytes": 0,
                "saving_tokens": 0,
            }

        # Tool execution / token-saving probe
        tool_name = str(probe.get("tool") or "")
        version = probe.get("version")
        raw_bytes = int(probe.get("raw_baseline_bytes") or _estimate_probe_raw_bytes(probe))
        if arm != "candidate":
            # In baseline arms, only run if already adopted in the cloned workspace.
            try:
                art_info = artifacts.inspect(tmp_root, tool_name)
                if not art_info.get("adopted_usable"):
                    return {
                        "type": "execution",
                        "tool": tool_name,
                        "passed": False,
                        "score": 0.0,
                        "output_bytes": raw_bytes,
                        "saving_tokens": 0,
                    }
            except ValueError:
                return {
                    "type": "execution",
                    "tool": tool_name,
                    "passed": False,
                    "score": 0.0,
                    "output_bytes": raw_bytes,
                    "saving_tokens": 0,
                }

        work_dir = tmp_root / "__probe_work__"
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        files = probe.get("files")
        if files:
            artifacts._materialize_probe_files(work_dir, files)
        args_in = dict(probe.get("arguments") or probe.get("args") or {})
        if isinstance(files, dict):
            for k, v in list(args_in.items()):
                if isinstance(v, str) and v in files:
                    args_in[k] = str((work_dir / v).resolve())
        try:
            res = artifacts.execute_tool(
                tmp_root,
                tool_name,
                args_in,
                version=version,
                allow_candidate=(arm == "candidate"),
            )
            ok = bool(res.get("ok"))
            out_str = str(res.get("output") or "")
            out_bytes = len(out_str.encode("utf-8"))
            if ok:
                for needle in probe.get("expect_contains") or []:
                    if str(needle) not in out_str:
                        ok = False
                        break
            saving_tokens = max(0, (raw_bytes - out_bytes) // 4) if (ok and raw_bytes > 0) else 0
            score = (1.0 if (ok and out_bytes < raw_bytes) else 0.85) if ok else 0.0
            return {
                "type": "execution",
                "tool": tool_name,
                "passed": bool(ok),
                "score": float(score),
                "output_bytes": out_bytes,
                "raw_baseline_bytes": raw_bytes,
                "saving_tokens": int(saving_tokens),
            }
        except Exception as exc:
            return {
                "type": "execution",
                "tool": tool_name,
                "passed": False,
                "score": 0.0,
                "output_bytes": raw_bytes,
                "saving_tokens": 0,
                "error": str(exc),
            }
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _apply_prompt_baseline(self, tmp_root: Path, candidate: dict[str, Any]) -> None:
        pb = candidate.get("prompt_baseline")
        entries: list[dict[str, Any]] = []
        if isinstance(pb, dict):
            entries = [pb]
        elif isinstance(pb, list):
            entries = [e for e in pb if isinstance(e, dict)]
        for entry in entries:
            target = str(entry.get("target") or "").strip()
            keywords = str(entry.get("keywords") or entry.get("change") or "").strip()
            if not target or not keywords:
                continue
            try:
                cand = catalog.propose(
                    tmp_root,
                    "tool_note",
                    target=target,
                    change=keywords,
                    origin="model",
                    evidence=["one_line_prompt_baseline"],
                    field=str(entry.get("field") or "keywords"),
                    append=True,
                )
                catalog.apply(tmp_root, cand["id"])
            except Exception:
                continue

    def _apply_candidate_to_clone(self, tmp_root: Path, candidate: dict[str, Any]) -> None:
        kind = str(candidate.get("kind") or "")
        if kind == "tool_note":
            cand = catalog.propose(
                tmp_root,
                "tool_note",
                target=str(candidate["target"]),
                change=str(candidate["change"]),
                origin=str(candidate.get("origin") or "model"),
                evidence=list(candidate.get("evidence") or ["limb_workshop_eval"]),
                field=str(candidate.get("field") or "keywords"),
                append=bool(candidate.get("append", True)),
            )
            catalog.apply(tmp_root, cand["id"])
        elif kind == "reranker":
            catalog.save_reranker(tmp_root, dict(candidate["overlay"]))
        elif kind == "artifact_tool":
            name = str(candidate["name"])
            version = candidate.get("version")
            if candidate.get("source_code") and candidate.get("tool_spec"):
                with tempfile.TemporaryDirectory(prefix="fom-eval-src-") as td:
                    src = Path(td) / f"{name}.py"
                    src.write_text(str(candidate["source_code"]), encoding="utf-8")
                    pub = artifacts.publish(
                        tmp_root,
                        name,
                        src,
                        summary=str(candidate["tool_spec"].get("summary") or ""),
                        origin=str(candidate.get("origin") or "model"),
                        kind="tool",
                        tool_spec=candidate["tool_spec"],
                    )
                    version = pub["version"]
            artifacts.adopt(tmp_root, name, version=version, note="limb_workshop_eval")
        elif kind == "reflex":
            reg = ReflexRegistry(tmp_root)
            reg.add_reflex(
                title=str(candidate.get("title") or "eval-reflex"),
                event=str(candidate.get("event") or "PreToolUse"),
                match=dict(candidate.get("match") or {}),
                effect=str(candidate.get("effect") or "advisory_note"),
                message=str(candidate.get("message") or ""),
                category=str(candidate.get("category") or "env_fact"),
                origin=str(candidate.get("origin") or "user"),
            )
        elif kind == "skill":
            sname = str(candidate.get("name") or "candidate-skill")
            content = str(candidate.get("content") or "")
            sdir = tmp_root / ".fom" / "skills" / sname
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "SKILL.md").write_text(content, encoding="utf-8")
        else:
            raise ValueError(f"Unsupported candidate kind: {kind!r}")

    def evaluate_candidate(
        self,
        candidate: dict[str, Any],
        *,
        target_probes: list[dict[str, Any]],
        negative_controls: list[dict[str, Any]] | None = None,
        creation_cost_tokens: int = 400,
    ) -> dict[str, Any]:
        """Evaluate *candidate* across ``noop``, ``one_line_prompt``, and ``candidate`` arms."""
        kind = str(candidate.get("kind") or "")
        if kind not in ("tool_note", "reranker", "artifact_tool", "reflex", "skill"):
            raise ValueError(f"Unsupported candidate kind: {kind!r}")
        t_probes = list(target_probes or [])
        n_probes = list(negative_controls or [])

        arms_out: dict[str, dict[str, Any]] = {}
        for arm in ("noop", "one_line_prompt", "candidate"):
            with tempfile.TemporaryDirectory(prefix=f"fom-eval-{arm}-") as td:
                tmp_root = Path(td).resolve()
                try:
                    _clone_fom_dir(self.root, tmp_root)
                    if arm == "one_line_prompt":
                        self._apply_prompt_baseline(tmp_root, candidate)
                    elif arm == "candidate":
                        self._apply_candidate_to_clone(tmp_root, candidate)
                    t_res = [self._run_probe_in_arm(tmp_root, p, arm, candidate) for p in t_probes]
                    n_res = [self._run_probe_in_arm(tmp_root, p, arm, candidate) for p in n_probes]
                finally:
                    _cleanup_clone(tmp_root)

            t_avg = (sum(r["score"] for r in t_res) / len(t_res)) if t_res else 0.0
            n_avg = (sum(r["score"] for r in n_res) / len(n_res)) if n_res else 1.0
            saving_avg = (sum(r["saving_tokens"] for r in t_res) / len(t_res)) if t_res else 0.0
            arms_out[arm] = {
                "target": t_res,
                "negative": n_res,
                "target_avg_score": round(t_avg, 4),
                "target_pass_rate": round(
                    (sum(1 for r in t_res if r["passed"]) / len(t_res)) if t_res else 0.0, 4
                ),
                "negative_avg_score": round(n_avg, 4),
                "negative_pass_rate": round(
                    (sum(1 for r in n_res if r["passed"]) / len(n_res)) if n_res else 1.0, 4
                ),
                "avg_saving_tokens": round(saving_avg, 2),
            }

        noop_target = arms_out["noop"]["target_avg_score"]
        prompt_target = arms_out["one_line_prompt"]["target_avg_score"]
        cand_target = arms_out["candidate"]["target_avg_score"]

        neg_regressed = False
        for noop_r, cand_r in zip(arms_out["noop"]["negative"], arms_out["candidate"]["negative"]):
            if (cand_r["passed"] < noop_r["passed"]) or (cand_r["score"] < noop_r["score"] - 1e-9):
                neg_regressed = True
                break

        per_use_saving = max(
            0,
            int(round(arms_out["candidate"]["avg_saving_tokens"] - arms_out["noop"]["avg_saving_tokens"])),
        )
        cost = max(0, int(creation_cost_tokens))
        break_even = math.ceil(cost / per_use_saving) if per_use_saving > 0 else None

        if neg_regressed:
            verdict = "reject_negative_regression"
        elif cand_target <= noop_target + 1e-9:
            verdict = "keep_noop"
        elif kind in ("reranker", "artifact_tool") and prompt_target >= cand_target - 1e-9 and per_use_saving <= 0:
            verdict = "keep_one_line_prompt"
        else:
            verdict = "adopt_recommended"

        return {
            "verdict": verdict,
            "candidate_kind": kind,
            "negative_regression": neg_regressed,
            "arms": arms_out,
            "amortization": {
                "creation_cost_tokens": cost,
                "per_use_saving_tokens": per_use_saving,
                "break_even_uses": break_even,
            },
        }

    def forge_tool(
        self,
        name: str,
        source_code: str,
        tool_spec: dict[str, Any],
        *,
        target_probes: list[dict[str, Any]] | None = None,
        negative_controls: list[dict[str, Any]] | None = None,
        adopt_now: bool = False,
        origin: str = "model",
        source_refs: list[str] | None = None,
        creation_cost_tokens: int = 400,
    ) -> dict[str, Any]:
        """Publish, verify in isolation, evaluate, and optionally adopt a Python tool artifact."""
        if not _SAFE_TOOL_NAME_RE.fullmatch(str(name or "")):
            raise ValueError(f"Invalid tool name: {name!r}")
        with tempfile.TemporaryDirectory(prefix="fom-forge-") as td:
            src_file = Path(td) / f"{name}.py"
            src_file.write_text(source_code, encoding="utf-8")
            pub = artifacts.publish(
                self.root,
                name,
                src_file,
                summary=str(tool_spec.get("summary") or ""),
                origin=origin,
                source_refs=source_refs,
                kind="tool",
                tool_spec=tool_spec,
            )

        ver = artifacts.verify_tool(self.root, name, version=pub["version"])
        eval_res: dict[str, Any] | None = None
        if ver.get("ok"):
            eff_probes: list[dict[str, Any]] = list(target_probes) if target_probes else []
            if not eff_probes:
                raw_probes = [p for p in (tool_spec.get("probes") or []) if isinstance(p, dict)]
                chosen_p = next(
                    (p for p in raw_probes if p.get("files")),
                    raw_probes[0] if raw_probes else None,
                )
                if chosen_p is not None:
                    raw_bytes = _estimate_probe_raw_bytes(chosen_p)
                    eff_probes.append(
                        {
                            "tool": name,
                            "version": pub["version"],
                            "arguments": chosen_p.get("args") or {},
                            "files": chosen_p.get("files") or {},
                            "raw_baseline_bytes": max(raw_bytes, 1600),
                            "expect_contains": list(chosen_p.get("expect_contains") or []),
                        }
                    )
            eff_neg = (
                negative_controls
                if negative_controls is not None
                else [{"query": q, "expect_top1": t} for q, t in _NEGATIVE_CONTROL_QUERIES]
            )
            if eff_probes:
                eval_res = self.evaluate_candidate(
                    {"kind": "artifact_tool", "name": name, "version": pub["version"]},
                    target_probes=eff_probes,
                    negative_controls=eff_neg,
                    creation_cost_tokens=creation_cost_tokens,
                )

        adopted = False
        if adopt_now and ver.get("ok"):
            if eval_res is None or eval_res.get("verdict") == "adopt_recommended":
                artifacts.adopt(
                    self.root,
                    name,
                    version=pub["version"],
                    note="forged and verified by LimbWorkshop",
                )
                adopted = True

        return {
            "name": name,
            "version": pub["version"],
            "artifact": pub,
            "verification": ver,
            "evaluation": eval_res,
            "adopted": adopted,
            "readonly": bool(tool_spec.get("readonly") is True and ver.get("ok")),
        }

    def forge_structural_tool(
        self,
        name: str = "table-outline",
        adopt_now: bool = False,
    ) -> dict[str, Any]:
        """Forge the built-in stdlib read-only structural table/workbook inspector."""
        xlsx_b64 = base64.b64encode(_build_synthetic_xlsx_bytes()).decode("ascii")
        csv_bom = "\ufeffid,amount,note\n0001,100.50,alpha\n0002,200.75,beta\n"
        large_csv = "\ufeffid,amount,desc\n" + "".join(
            f"{i:04d},{i * 10}.00,row-description-payload-{i}\n" for i in range(1, 161)
        )
        tool_spec: dict[str, Any] = {
            "title": "表格与工作簿结构摘要",
            "summary": "只读解析 CSV/TSV/JSONL/JSON/SQLite/XLSX 的工作表、隐藏表、合并单元格与表头摘要",
            "when_to_use": "在读取大表格或 Excel 工作簿前先查看结构，避免整表读入上下文导致 spill",
            "keywords": "表格 excel xlsx csv tsv jsonl sqlite 隐藏工作表 合并单元格 结构 摘要 工作簿 table-outline",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "format": "path"},
                    "max_sample_rows": {"type": "integer"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "readonly": True,
            "timeout_s": 30.0,
            "category": "env_fact",
            "probes": [
                {
                    "name": "xlsx_hidden_and_merged",
                    "args": {"path": "sample.xlsx", "max_sample_rows": 3},
                    "files": {"sample.xlsx": {"base64": xlsx_b64}},
                    "expect_ok": True,
                    "expect_contains": ["HiddenAudit", "A1:C1", "0001"],
                    "expect_json": {"format": "xlsx", "sheet_count": 2},
                },
                {
                    "name": "csv_bom_leading_zero",
                    "args": {"path": "sample.csv", "max_sample_rows": 2},
                    "files": {"sample.csv": csv_bom},
                    "expect_ok": True,
                    "expect_contains": ["0001", "utf8_bom"],
                    "expect_json": {"format": "csv", "utf8_bom": True},
                },
            ],
        }
        target_probes = [
            {
                "tool": name,
                "arguments": {"path": "large.csv", "max_sample_rows": 2},
                "files": {"large.csv": large_csv},
                "raw_baseline_bytes": len(large_csv.encode("utf-8")),
                "expect_contains": ["0001", "160"],
            },
            {
                "tool": name,
                "arguments": {"path": "sample.xlsx", "max_sample_rows": 3},
                "files": {"sample.xlsx": {"base64": xlsx_b64}},
                "raw_baseline_bytes": max(len(base64.b64decode(xlsx_b64)), 2400),
                "expect_contains": ["HiddenAudit", "A1:C1", "0001"],
            },
        ]
        return self.forge_tool(
            name=name,
            source_code=_TABLE_OUTLINE_SCRIPT,
            tool_spec=tool_spec,
            target_probes=target_probes,
            adopt_now=adopt_now,
            origin="model",
            source_refs=["builtin:table-outline"],
            creation_cost_tokens=600,
        )

    def fit_reranker(
        self,
        train_pairs: list[tuple[str, str]],
        holdout_pairs: list[tuple[str, str]] | None = None,
        negative_pairs: list[tuple[str, str]] | None = None,
        *,
        epochs: int = 160,
        lr: float = 0.5,
        l2: float = 0.005,
        apply_if_better: bool = False,
    ) -> dict[str, Any]:
        """Fit a 7-feature + bias softmax reranker on live eligible catalog tools."""
        if not train_pairs:
            raise ValueError("train_pairs must be non-empty")
        snap = catalog._get_snapshot(self.root)
        eligible_list = [
            (doc_id, snap.tools[doc_id], bool(snap.tool_avail[doc_id].get("available")))
            for doc_id in sorted(snap.eligible_ids)
            if doc_id in snap.tools
        ]
        if not eligible_list:
            raise ValueError("No eligible tools found in catalog")
        tool_names = [t["name"] for _, t, _ in eligible_list]
        name_to_idx = {nm: i for i, nm in enumerate(tool_names)}
        n_feats = len(catalog.FEATURE_NAMES)
        n_tools = len(eligible_list)

        examples: list[tuple[list[tuple[float, ...]], int]] = []
        for q, expected in train_pairs:
            if expected not in name_to_idx:
                continue
            pool_scores = dict(snap.index.score(q, kind="tool", allowed_ids=snap.eligible_ids, limit=n_tools + 10))
            max_base = max(pool_scores.values(), default=0.0)
            mat = [
                catalog.extract_tool_features(q, t, pool_scores.get(did, 0.0), max_base, av_ok)
                for did, t, av_ok in eligible_list
            ]
            examples.append((mat, name_to_idx[expected]))

        if not examples:
            raise ValueError("None of the expected tools in train_pairs are eligible in catalog")

        weights = [1.0, 1.0, 0.8, 0.5, 0.4, 0.6, 0.3]
        biases = [0.0] * n_tools
        inv_n = 1.0 / len(examples)

        for _ in range(max(1, int(epochs))):
            gw = [0.0] * n_feats
            gb = [0.0] * n_tools
            for mat, target_idx in examples:
                logits = [
                    sum(weights[j] * mat[i][j] for j in range(n_feats)) + biases[i]
                    for i in range(n_tools)
                ]
                probs = _softmax(logits)
                for i in range(n_tools):
                    diff = probs[i] - (1.0 if i == target_idx else 0.0)
                    gb[i] += diff
                    feats = mat[i]
                    for j in range(n_feats):
                        gw[j] += diff * feats[j]
            for j in range(n_feats):
                weights[j] -= lr * (gw[j] * inv_n + l2 * weights[j])
            for i in range(n_tools):
                biases[i] -= lr * (gb[i] * inv_n + l2 * biases[i])

        # Compute training top-1 accuracy
        train_hits = 0
        for mat, target_idx in examples:
            logits = [
                sum(weights[j] * mat[i][j] for j in range(n_feats)) + biases[i]
                for i in range(n_tools)
            ]
            best_i = max(range(n_tools), key=lambda i: logits[i])
            if best_i == target_idx:
                train_hits += 1

        biases_map = {
            tool_names[i]: round(biases[i], 6)
            for i in range(n_tools)
            if abs(biases[i]) >= 1e-6
        }
        overlay: dict[str, Any] = {
            "schema": 1,
            "enabled": True,
            "category": "model_workaround",
            "feature_names": list(catalog.FEATURE_NAMES),
            "weights": [round(w, 6) for w in weights],
            "biases": biases_map,
            "trained_at": db.now_iso(),
            "metrics": {
                "train_pairs": len(examples),
                "train_top1": round(train_hits / len(examples), 4),
                "holdout_pairs": len(holdout_pairs or []),
                "epochs": int(epochs),
                "lr": float(lr),
                "l2": float(l2),
            },
        }

        eval_pairs = holdout_pairs if holdout_pairs else train_pairs
        target_probes = [{"query": q, "expect_top1": t} for q, t in eval_pairs]
        neg_probes = [{"query": q, "expect_top1": t} for q, t in (negative_pairs or [])]

        # Build one-line keyword prompt baseline from train_pairs
        by_tool: dict[str, list[str]] = {}
        for q, expected in train_pairs:
            t_obj = next((t for _, t, _ in eligible_list if t["name"] == expected), None)
            existing = " ".join(
                str((t_obj or {}).get(k) or "") for k in ("name", "title", "keywords", "summary", "when_to_use")
            )
            toks = _extract_novel_tokens(q, existing)
            if toks:
                by_tool.setdefault(expected, []).extend(toks)
        prompt_baseline = [
            {"target": tname, "keywords": " ".join(dict.fromkeys(toks))}
            for tname, toks in by_tool.items()
        ]

        eval_res = self.evaluate_candidate(
            {"kind": "reranker", "overlay": overlay, "prompt_baseline": prompt_baseline},
            target_probes=target_probes,
            negative_controls=neg_probes,
            creation_cost_tokens=300,
        )

        applied = False
        if apply_if_better and eval_res.get("verdict") == "adopt_recommended":
            catalog.save_reranker(self.root, overlay)
            applied = True

        return {
            "overlay": overlay,
            "evaluation": eval_res,
            "applied": applied,
            "metrics": overlay["metrics"],
        }

    def _auto_negative_controls(self, exclude_tool: str = "") -> list[dict[str, Any]]:
        controls: list[dict[str, Any]] = []
        for q, expected in _NEGATIVE_CONTROL_QUERIES:
            if expected == exclude_tool:
                continue
            hits = catalog.search_tools(self.root, q, limit=3)
            names = [h["name"] for h in hits]
            if expected in names:
                key = "expect_top1" if names[0] == expected else "expect_in_top3"
                controls.append({"query": q, key: expected})
        return controls

    def reflect(self, *, min_sessions: int = 1, auto_apply: bool = False) -> dict[str, Any]:
        """Inspect clustered proprioception signals and propose/apply safe adaptations."""
        clusters = self.proprio.cluster_frictions(min_sessions=min_sessions)
        stats = self.proprio.get_tool_stats()
        cfg = policy.resolve(self.root)
        evo_mode = cfg.get("evolution")
        can_auto = bool(auto_apply and evo_mode in ("auto-local", "auto"))

        proposals: list[dict[str, Any]] = []
        applied: list[dict[str, Any]] = []
        ignored: list[dict[str, Any]] = []
        seen_table_proposal = False

        for cl in clusters:
            stype = str(cl.get("signal_type") or "")
            samples = cl.get("samples") or []
            latest_payload = (samples[-1].get("payload") or {}) if samples else {}

            if stype in ("spill_churn", "repeated_inline_script"):
                exts = _cluster_extensions(cl)
                tab_exts = exts & _TABULAR_EXTS
                if tab_exts and not seen_table_proposal:
                    seen_table_proposal = True
                    q = f"table outline {' '.join(sorted(tab_exts))}"
                    diag = self.diagnose(query=q)
                    prop: dict[str, Any] = {
                        "action": "forge_structural_tool",
                        "tool_name": "table-outline",
                        "signal_type": stype,
                        "extensions": sorted(tab_exts),
                        "diagnosis": diag,
                        "verdict": "adopt_recommended" if diag["stage"] == "missing_capability" else "keep_noop",
                    }
                    if can_auto and diag["stage"] == "missing_capability":
                        res = self.forge_structural_tool("table-outline", adopt_now=True)
                        prop["result"] = {
                            "version": res["version"],
                            "adopted": res["adopted"],
                            "evaluation": res["evaluation"],
                        }
                        if res["adopted"]:
                            applied.append({"kind": "artifact_tool", "name": "table-outline", "version": res["version"]})
                    proposals.append(prop)
                continue

            if stype == "discover_reformulation":
                init_q = str(latest_payload.get("initial_query") or "").strip()
                rec_items = latest_payload.get("recovered_items") or []
                target = str(rec_items[0]).strip() if rec_items else ""
                if not init_q or not target:
                    ignored.append({"signal_type": stype, "reason": "missing initial_query or recovered item"})
                    continue
                cat_info, _ = self._find_tool_presence(target)
                if cat_info is None:
                    ignored.append({"signal_type": stype, "target": target, "reason": "target tool not in catalog"})
                    continue
                existing_text = " ".join(
                    str(cat_info.get(k) or "") for k in ("name", "title", "keywords", "summary", "when_to_use")
                )
                novel = _extract_novel_tokens(init_q, existing_text)
                if not novel:
                    ignored.append({"signal_type": stype, "target": target, "reason": "no novel tokens to add"})
                    continue
                kw_patch = " ".join(novel)
                diag = self.diagnose(query=init_q, target_tool=target)
                neg_controls = self._auto_negative_controls(exclude_tool=target)
                eval_res = self.evaluate_candidate(
                    {
                        "kind": "tool_note",
                        "target": target,
                        "change": kw_patch,
                        "field": "keywords",
                        "append": True,
                        "origin": "model",
                        "evidence": [f"discover_reformulation:{init_q}"],
                    },
                    target_probes=[{"query": init_q, "expect_in_top3": target}],
                    negative_controls=neg_controls,
                    creation_cost_tokens=120,
                )
                prop = {
                    "action": "tool_note",
                    "target": target,
                    "field": "keywords",
                    "change": kw_patch,
                    "signal_type": stype,
                    "diagnosis": diag,
                    "evaluation": eval_res,
                    "verdict": eval_res["verdict"],
                }
                if can_auto and eval_res["verdict"] == "adopt_recommended":
                    lab = catalog.propose(
                        self.root,
                        "tool_note",
                        target=target,
                        change=kw_patch,
                        origin="model",
                        evidence=[f"discover_reformulation:{init_q}"],
                        field="keywords",
                        append=True,
                    )
                    catalog.apply(self.root, lab["id"])
                    applied.append({"kind": "tool_note", "id": lab["id"], "target": target, "change": kw_patch})
                    prop["applied_id"] = lab["id"]
                proposals.append(prop)
                continue

            if stype == "user_steering":
                text = str(latest_payload.get("text") or "").strip()
                scope = str(latest_payload.get("scope") or classify_steering_scope(text))
                if scope != "persistent":
                    ignored.append(
                        {
                            "signal_type": stype,
                            "scope": scope,
                            "reason": f"steering scope {scope!r} is not persistent; skipping adaptation",
                        }
                    )
                    continue
                diag = self.diagnose(query=text)
                proposals.append(
                    {
                        "action": "env_fact" if diag["recommended_limb"] == "env_fact" else "tool_note",
                        "signal_type": stype,
                        "scope": scope,
                        "text": text,
                        "diagnosis": diag,
                        "verdict": "proposal_only",
                    }
                )
                continue

            if stype in ("exec_failure", "exec_recovery", "approval_denied"):
                target = str(
                    latest_payload.get("limb_id")
                    or latest_payload.get("failed_limb")
                    or latest_payload.get("tool_name")
                    or ""
                ).strip()
                diag = self.diagnose(target_tool=target)
                proposals.append(
                    {
                        "action": "reflex",
                        "signal_type": stype,
                        "target": target,
                        "origin": str(samples[-1].get("origin") or "tool") if samples else "tool",
                        "diagnosis": diag,
                        "verdict": "proposal_only",
                        "provenance_note": (
                            "Declarative reflexes require untainted LOCAL_VERIFIED/USER_EXPLICIT provenance "
                            "for blocking effects; external data is rejected by Trust Lattice."
                        ),
                    }
                )
                continue

        if not proposals:
            return {
                "status": "noop",
                "reason": "No recurring friction or explicit correction requires adaptation; preserving current environment.",
                "policy_evolution": evo_mode,
                "proposals": [],
                "applied": [],
                "ignored": ignored,
                "tool_stats": stats,
            }

        return {
            "status": "applied" if applied else "proposals_ready",
            "reason": f"Generated {len(proposals)} adaptation proposal(s) from proprioception clusters.",
            "policy_evolution": evo_mode,
            "proposals": proposals,
            "applied": applied,
            "ignored": ignored,
            "tool_stats": stats,
        }


__all__ = ["LimbWorkshop"]
