"""FoM batch reconciliation module.

A deterministic, offline synthetic CSV reconciliation demo that lives entirely
under ``<root>/batch-demo``.  It has:

* five-plus synthetic input pairs covering duplicate rows, leading-zero ids,
  cross-month refunds, amount precision/format differences, header changes,
  unmatched records and a missing settlement file;
* durable per-item processing state saved after every completed file;
* a controlled ``--interrupt-after N`` fault that writes the Nth output file
  but stops before persisting its state record (output-before-state);
* idempotent recovery: an uncommitted output that already matches the freshly
  computed bytes is adopted instead of rewritten, so nothing is double counted;
* invalidation by input fingerprint (only changed items are recomputed);
* protection against overwriting foreign or user-modified output files;
* ``batch verify`` which recomputes every item with an independent oracle
  implementation and rejects modified/stale/missing results.

Public API: ``generate``, ``process``, ``verify``, ``status``, ``mutate`` and
``register(subparsers)``.  Standard library only, no global state.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import uuid
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

SCHEMA = "fom-reconcile-v1"
DEMO_DIR = "batch-demo"
INPUT_DIR = "inputs"
OUTPUT_DIR = "output"
STATE_DIR = ".state"
STATE_FILE = "state.json"
MARKER_FILE = ".demo.json"
SEED_DIR = ".seed"

OUTPUT_COLUMNS = [
    "key",
    "txn_id",
    "channel",
    "sale_date",
    "settlement_date",
    "sale_amount",
    "settlement_amount",
    "diff",
    "status",
    "note",
    "sale_file",
    "sale_line",
    "settle_file",
    "settle_line",
]

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

# Status values
MATCHED = "MATCHED"
AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
MISSING_SETTLEMENT = "MISSING_SETTLEMENT"
UNMATCHED_SETTLEMENT = "UNMATCHED_SETTLEMENT"
DUPLICATE_SALE = "DUPLICATE_SALE"
DUPLICATE_SETTLEMENT = "DUPLICATE_SETTLEMENT"

DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d")


# ---------------------------------------------------------------------------
# Small filesystem / hashing helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    return _sha_bytes(path.read_bytes())


def _demo_dir(root: Any) -> Path:
    if root is None:
        raise ValueError("root is required")
    return Path(root) / DEMO_DIR


def _input_dir(demo: Path) -> Path:
    return demo / INPUT_DIR


def _output_dir(demo: Path) -> Path:
    return demo / OUTPUT_DIR


def _state_path(demo: Path) -> Path:
    return demo / STATE_DIR / STATE_FILE


def _marker_path(demo: Path) -> Path:
    return demo / MARKER_FILE


def _rel(demo: Path, path: Path) -> str:
    return path.relative_to(demo).as_posix()


def _require_demo(demo: Path) -> None:
    if not _marker_path(demo).is_file():
        raise ValueError(f"No batch demo at {demo}. Run: fom batch generate")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _load_state(demo: Path) -> dict:
    sp = _state_path(demo)
    if not sp.exists():
        return {"version": 1, "schema": SCHEMA, "items": {}, "runs": []}
    try:
        data = json.loads(sp.read_text(encoding="utf-8"))
    except Exception as exc:  # corrupt state must not be silently discarded
        raise ValueError(f"Invalid batch state file {sp}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        raise ValueError(f"Invalid batch state structure in {sp}")
    data.setdefault("runs", [])
    data.setdefault("version", 1)
    data.setdefault("schema", SCHEMA)
    return data


def _save_state(demo: Path, state: dict) -> None:
    payload = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8")
    _atomic_write_bytes(_state_path(demo), payload + b"\n")


def _discover_inputs(demo: Path) -> dict[str, dict[str, Path | None]]:
    """Return {stem: {'sales': path|None, 'settlement': path|None}}."""
    idir = _input_dir(demo)
    items: dict[str, dict[str, Path | None]] = {}
    if not idir.is_dir():
        return items
    pat = re.compile(r"^(.+)\.(sales|settlement)\.csv$")
    for p in sorted(idir.iterdir(), key=lambda x: x.name):
        if not p.is_file():
            continue
        m = pat.match(p.name)
        if not m:
            continue
        stem, side = m.group(1), m.group(2)
        if not stem or "/" in stem or "\\" in stem:
            continue
        items.setdefault(stem, {"sales": None, "settlement": None})[side] = p
    return items


def _output_path(demo: Path, stem: str) -> Path:
    return _output_dir(demo) / f"{stem}.csv"


def _input_snapshot(demo: Path, stem: str, files: dict[str, Path | None]) -> dict:
    sales_sha = _sha_file(files["sales"]) if files.get("sales") and files["sales"].is_file() else None
    settle_sha = (
        _sha_file(files["settlement"])
        if files.get("settlement") and files["settlement"].is_file()
        else None
    )
    core = json.dumps(
        {"sales": sales_sha, "settlement": settle_sha, "schema": SCHEMA},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "sales_sha256": sales_sha,
        "settlement_sha256": settle_sha,
        "input_sha256": _sha_bytes(core),
    }


# ---------------------------------------------------------------------------
# Fixture generation (deterministic, synthetic, under root/batch-demo only)
# ---------------------------------------------------------------------------


def _csv_bytes(rows: list[list[str]], bom: bool = False) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\n")
    for row in rows:
        w.writerow(row)
    return buf.getvalue().encode("utf-8-sig" if bom else "utf-8")


def _fixture_files() -> dict[str, bytes]:
    files: dict[str, bytes] = {}

    # 2026-01: leading-zero ids, A-prefixed zero ids, precision 19.995 -> 20.00, refund.
    files["inputs/2026-01.sales.csv"] = _csv_bytes(
        [
            ["txn_id", "date", "channel", "amount", "type"],
            ["000101", "2026-01-05", "线上", "120.00", "sale"],
            ["000102", "2026-01-06", "门店", "100.0", "sale"],
            ["A000103", "2026-01-07", "分销", "55.50", "sale"],
            ["000104", "2026-01-08", "线上", "-30.00", "refund"],
            ["000105", "2026-01-09", "门店", "19.995", "sale"],
        ]
    )
    files["inputs/2026-01.settlement.csv"] = _csv_bytes(
        [
            ["transaction_id", "settlement_date", "channel", "settled_amount"],
            ["101", "2026-01-08", "线上", "120.00"],
            ["102", "2026-01-09", "门店", "100.00"],
            ["A103", "2026-01-10", "分销", "55.50"],
            ["000104", "2026-01-10", "线上", "-30.00"],
            ["000105", "2026-01-12", "门店", "20.00"],
        ]
    )

    # 2026-02: duplicates on both sides, missing settlement, amount mismatch, unmatched settlement.
    files["inputs/2026-02.sales.csv"] = _csv_bytes(
        [
            ["txn_id", "date", "channel", "amount", "type"],
            ["2001", "2026-02-01", "线上", "80.00", "sale"],
            ["2002", "2026-02-02", "线上", "40.00", "sale"],
            ["2002", "2026-02-02", "线上", "40.00", "sale"],
            ["2003", "2026-02-03", "门店", "60.00", "sale"],
            ["2004", "2026-02-04", "分销", "25.00", "sale"],
        ]
    )
    files["inputs/2026-02.settlement.csv"] = _csv_bytes(
        [
            ["txn_id", "settlement_date", "channel", "amount"],
            ["2001", "2026-02-05", "线上", "80.00"],
            ["2002", "2026-02-05", "线上", "40.00"],
            ["2002", "2026-02-05", "线上", "40.00"],
            ["2004", "2026-02-06", "分销", "24.00"],
            ["2005", "2026-02-07", "门店", "10.00"],
        ]
    )

    # 2026-03: Chinese headers (BOM, reordered, extra column), cross-month refund,
    # currency/thousand separators, parentheses negative, mismatch.
    files["inputs/2026-03.sales.csv"] = _csv_bytes(
        [
            ["渠道", "交易号", "交易日期", "金额", "类型", "备注"],
            ["线上", "3001", "2026-02-28", "-88.50", "退款", "跨月退款"],
            ["门店", "3002", "2026-03-03", "95.00", "销售", ""],
            ["分销", "3003", "2026-03-04", "¥1,200.00", "销售", ""],
            ["线上", "3004", "2026-03-05", "-45.00", "退款", ""],
        ],
        bom=True,
    )
    files["inputs/2026-03.settlement.csv"] = _csv_bytes(
        [
            ["结算日期", "原始交易号", "结算金额", "渠道"],
            ["2026-03-02", "003001", "-88.50", "线上"],
            ["2026-03-04", "3002", "96.00", "门店"],
            ["2026-03-05", "3003", "1,200.0", "分销"],
            ["2026-03-06", "3004", "(45.00)", "线上"],
        ],
        bom=True,
    )

    # 2026-04: header aliases, slash dates, float noise 0.30000000000000004,
    # channel case difference, cross-month sale.
    files["inputs/2026-04.sales.csv"] = _csv_bytes(
        [
            ["Transaction ID", "Sale Date", "Channel", "Gross"],
            ["4001", "2026/04/01", "store", "0.30000000000000004"],
            ["4002", "2026/04/02", "online", "50.00"],
            ["4003", "2026-04-03", "store", "70.00"],
            ["4004", "2026-04-30", "online", "33.33"],
        ]
    )
    files["inputs/2026-04.settlement.csv"] = _csv_bytes(
        [
            ["reference", "settle_date", "channel", "net_amount"],
            ["4001", "2026-04-03", "STORE", "0.30"],
            ["4002", "2026-04-04", "online", "50.00"],
            ["4003", "2026-04-05", "store", "69.00"],
            ["4004", "2026-05-01", "online", "33.33"],
        ]
    )

    # 2026-05: prefixed zero ids, duplicate sale with differing cent, zero amounts, unmatched.
    files["inputs/2026-05.sales.csv"] = _csv_bytes(
        [
            ["txn_id", "date", "channel", "amount", "type"],
            ["INV-0007", "2026-05-01", "门店", "88.00", "sale"],
            ["000008", "2026-05-02", "线上", "12.34", "sale"],
            ["000008", "2026-05-02", "线上", "12.35", "sale"],
            ["000009", "2026-05-03", "分销", "0.00", "sale"],
        ]
    )
    files["inputs/2026-05.settlement.csv"] = _csv_bytes(
        [
            ["txn_id", "settlement_date", "channel", "amount"],
            ["INV-7", "2026-05-03", "门店", "88.00"],
            ["8", "2026-05-03", "线上", "12.34"],
            ["000010", "2026-05-04", "分销", "0.00"],
        ]
    )

    # 2026-06: sales file without a settlement file.
    files["inputs/2026-06.sales.csv"] = _csv_bytes(
        [
            ["txn_id", "date", "channel", "amount"],
            ["6001", "2026-06-01", "线上", "10.00"],
            ["6002", "2026-06-02", "门店", "20.00"],
        ]
    )
    return files


def generate(root: Any, force: bool = False) -> dict:
    """Create synthetic fixtures under root/batch-demo without clobbering user data."""
    demo = _demo_dir(root)
    marker = _marker_path(demo)
    if demo.exists():
        if marker.is_file():
            if not force:
                inputs = _discover_inputs(demo)
                return {
                    "created": False,
                    "path": str(demo),
                    "items": sorted(inputs),
                    "message": "batch demo already exists (use --force to regenerate)",
                }
            shutil.rmtree(demo)
        else:
            existing = [p for p in demo.rglob("*") if p.is_file()]
            if existing:
                raise ValueError(
                    f"Refusing to overwrite existing directory without batch demo marker: {demo}"
                )
            if demo.is_dir():
                shutil.rmtree(demo)
    demo.mkdir(parents=True, exist_ok=True)
    files = _fixture_files()
    file_hashes: dict[str, str] = {}
    for rel, data in sorted(files.items()):
        path = demo / rel
        _atomic_write_bytes(path, data)
        file_hashes[rel] = _sha_bytes(data)
        seed = demo / SEED_DIR / rel
        _atomic_write_bytes(seed, data)
    manifest = {
        "generator": "fom.reconcile",
        "schema": SCHEMA,
        "files": file_hashes,
    }
    _atomic_write_bytes(
        marker,
        (json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8"),
    )
    _save_state(demo, {"version": 1, "schema": SCHEMA, "items": {}, "runs": []})
    return {
        "created": True,
        "path": str(demo),
        "inputs": str(_input_dir(demo)),
        "output": str(_output_dir(demo)),
        "items": sorted(_discover_inputs(demo)),
        "files": len(file_hashes),
    }


# ---------------------------------------------------------------------------
# Main (pipeline) CSV parsing and reconciliation implementation
# ---------------------------------------------------------------------------


def _norm_header(h: str) -> str:
    return re.sub(r"[\s_\-]+", "", (h or "").strip().lstrip("\ufeff").lower())


_SALES_ALIASES = {
    "id": {
        "txnid",
        "transactionid",
        "id",
        "交易号",
        "交易编号",
        "流水号",
        "订单号",
        "参考号",
        "reference",
    },
    "date": {"date", "saledate", "日期", "交易日期"},
    "channel": {"channel", "渠道"},
    "amount": {"amount", "gross", "grossamount", "金额", "交易金额", "应收金额"},
    "type": {"type", "类型"},
}
_SETTLE_ALIASES = {
    "id": {
        "txnid",
        "transactionid",
        "id",
        "reference",
        "交易号",
        "交易编号",
        "流水号",
        "订单号",
        "参考号",
        "原始交易号",
    },
    "date": {"date", "settlementdate", "settledate", "日期", "结算日期", "入账日期"},
    "channel": {"channel", "渠道"},
    "amount": {
        "amount",
        "settledamount",
        "settlementamount",
        "net",
        "netamount",
        "金额",
        "结算金额",
        "实结金额",
        "入账金额",
    },
    "type": {"type", "类型"},
}


def _norm_id(raw: str) -> str:
    s = (raw or "").strip().upper()
    if not s:
        return ""
    return re.sub(r"\d+", lambda m: m.group(0).lstrip("0") or "0", s)


def _norm_amount(raw: str) -> Decimal:
    s = (raw or "").strip().replace(" ", "").replace("\u3000", "")
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1]
    for ch in ("¥", "￥", "$", "€", "£", ","):
        s = s.replace(ch, "")
    if s.endswith("元"):
        s = s[:-1]
    if not s:
        raise ValueError("empty amount")
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"invalid amount {raw!r}") from exc
    if not d.is_finite():
        raise ValueError(f"invalid amount {raw!r}")
    if neg:
        d = -d
    q = d.quantize(CENT, rounding=ROUND_HALF_UP)
    if q == 0:
        q = ZERO
    return q


def _norm_date(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        raise ValueError("empty date")
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"invalid date {raw!r}")


def _fmt_amount(d: Decimal) -> str:
    if d == 0:
        d = ZERO
    return f"{d:.2f}"


def _note(tags: list[str]) -> str:
    return ";".join(sorted({t for t in tags if t}))


def _addr(demo: Path, path: Path) -> str:
    return path.relative_to(demo).as_posix()


def _read_side(demo: Path, path: Path | None, side: str) -> list[dict]:
    if path is None or not path.is_file():
        return []
    aliases = _SALES_ALIASES if side == "sales" else _SETTLE_ALIASES
    rel = _addr(demo, path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{rel}: not valid UTF-8 ({exc})") from exc
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError(f"{rel}: empty CSV file")
    norm_headers = [_norm_header(h) for h in header]
    col: dict[str, int] = {}
    for logical in ("id", "date", "channel", "amount"):
        for idx, h in enumerate(norm_headers):
            if h in aliases[logical]:
                col[logical] = idx
                break
        if logical not in col and logical != "channel":
            raise ValueError(f"{rel}: missing required column {logical!r} in header {header!r}")
    records: list[dict] = []
    for row in reader:
        if not row or all(not str(c).strip() for c in row):
            continue
        line = reader.line_num

        def cell(name: str) -> str:
            idx = col.get(name)
            if idx is None or idx >= len(row):
                return ""
            return str(row[idx]).strip()

        raw_id = cell("id")
        if not raw_id:
            raise ValueError(f"{rel}:{line}: missing transaction id")
        key = _norm_id(raw_id)
        try:
            date = _norm_date(cell("date"))
            amount = _norm_amount(cell("amount"))
        except ValueError as exc:
            raise ValueError(f"{rel}:{line}: {exc}") from exc
        records.append(
            {
                "side": side,
                "key": key,
                "raw_id": raw_id,
                "date": date,
                "channel": cell("channel"),
                "amount": amount,
                "file": rel,
                "line": line,
            }
        )
    return records


def _base_row(key: str = "") -> dict:
    row = {c: "" for c in OUTPUT_COLUMNS}
    row["key"] = key
    return row


def _pair_note(s: dict | None, t: dict | None) -> str:
    tags: list[str] = []
    if s is not None and s["raw_id"] != s["key"]:
        tags.append("id_normalized")
    if t is not None and t["raw_id"] != t["key"]:
        tags.append("id_normalized")
    if s is not None and t is not None and s["date"][:7] != t["date"][:7]:
        tags.append("cross_month")
    if (s is not None and s["amount"] < 0) or (t is not None and t["amount"] < 0):
        tags.append("refund")
    if (
        s is not None
        and t is not None
        and s["channel"]
        and t["channel"]
        and s["channel"].casefold() != t["channel"].casefold()
    ):
        tags.append("channel_mismatch")
    return _note(tags)


def _reconcile_rows(sales: list[dict], settlements: list[dict]) -> list[dict]:
    by_sale: dict[str, list[dict]] = {}
    by_settle: dict[str, list[dict]] = {}
    for r in sales:
        by_sale.setdefault(r["key"], []).append(r)
    for r in settlements:
        by_settle.setdefault(r["key"], []).append(r)
    keys = sorted(set(by_sale) | set(by_settle))
    out: list[dict] = []
    for key in keys:
        ss = by_sale.get(key, [])
        ts = by_settle.get(key, [])
        if ss:
            s = ss[0]
            t = ts[0] if ts else None
            row = _base_row(key)
            row["txn_id"] = s["raw_id"]
            row["channel"] = s["channel"] or (t["channel"] if t else "")
            row["sale_date"] = s["date"]
            row["sale_amount"] = _fmt_amount(s["amount"])
            row["sale_file"] = s["file"]
            row["sale_line"] = str(s["line"])
            if t is not None:
                row["settlement_date"] = t["date"]
                row["settlement_amount"] = _fmt_amount(t["amount"])
                row["diff"] = _fmt_amount(s["amount"] - t["amount"])
                row["settle_file"] = t["file"]
                row["settle_line"] = str(t["line"])
                row["status"] = MATCHED if s["amount"] == t["amount"] else AMOUNT_MISMATCH
            else:
                row["status"] = MISSING_SETTLEMENT
            row["note"] = _pair_note(s, t)
            out.append(row)
            for extra in ss[1:]:
                r = _base_row(key)
                r["txn_id"] = extra["raw_id"]
                r["channel"] = extra["channel"]
                r["sale_date"] = extra["date"]
                r["sale_amount"] = _fmt_amount(extra["amount"])
                r["sale_file"] = extra["file"]
                r["sale_line"] = str(extra["line"])
                r["status"] = DUPLICATE_SALE
                r["note"] = _pair_note(extra, None)
                out.append(r)
        elif ts:
            t = ts[0]
            row = _base_row(key)
            row["txn_id"] = t["raw_id"]
            row["channel"] = t["channel"]
            row["settlement_date"] = t["date"]
            row["settlement_amount"] = _fmt_amount(t["amount"])
            row["settle_file"] = t["file"]
            row["settle_line"] = str(t["line"])
            row["status"] = UNMATCHED_SETTLEMENT
            row["note"] = _pair_note(None, t)
            out.append(row)
        if ss and ts:
            for extra in ts[1:]:
                r = _base_row(key)
                r["txn_id"] = extra["raw_id"]
                r["channel"] = extra["channel"]
                r["settlement_date"] = extra["date"]
                r["settlement_amount"] = _fmt_amount(extra["amount"])
                r["settle_file"] = extra["file"]
                r["settle_line"] = str(extra["line"])
                r["status"] = DUPLICATE_SETTLEMENT
                r["note"] = _pair_note(None, extra)
                out.append(r)
    return out


def _rows_to_csv_bytes(rows: list[dict]) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(OUTPUT_COLUMNS)
    for r in rows:
        w.writerow([r.get(c, "") for c in OUTPUT_COLUMNS])
    return buf.getvalue().encode("utf-8")


def _summarize_rows(rows: list[dict]) -> dict:
    status_counts = Counter(r["status"] for r in rows)
    sales_total = ZERO
    settle_total = ZERO
    ch: dict[str, dict] = {}
    for r in rows:
        channel = r.get("channel") or "unknown"
        bucket = ch.setdefault(channel, {"rows": 0, "sales": ZERO, "settlement": ZERO})
        bucket["rows"] += 1
        if r.get("sale_amount"):
            amt = Decimal(r["sale_amount"])
            sales_total += amt
            bucket["sales"] += amt
        if r.get("settlement_amount"):
            amt = Decimal(r["settlement_amount"])
            settle_total += amt
            bucket["settlement"] += amt
    channel_totals = {}
    for name in sorted(ch):
        b = ch[name]
        channel_totals[name] = {
            "rows": b["rows"],
            "sales_total": _fmt_amount(b["sales"]),
            "settlement_total": _fmt_amount(b["settlement"]),
            "diff": _fmt_amount(b["sales"] - b["settlement"]),
        }
    return {
        "rows": len(rows),
        "status_counts": {k: status_counts[k] for k in sorted(status_counts)},
        "totals": {
            "sales_total": _fmt_amount(sales_total),
            "settlement_total": _fmt_amount(settle_total),
            "diff_total": _fmt_amount(sales_total - settle_total),
        },
        "channel_totals": channel_totals,
    }


def _compute_item(demo: Path, stem: str, files: dict[str, Path | None]) -> dict:
    sales = _read_side(demo, files.get("sales"), "sales")
    settlements = _read_side(demo, files.get("settlement"), "settlement")
    rows = _reconcile_rows(sales, settlements)
    csv_bytes = _rows_to_csv_bytes(rows)
    summary = _summarize_rows(rows)
    return {"rows": rows, "csv_bytes": csv_bytes, "sha256": _sha_bytes(csv_bytes), **summary}


# ---------------------------------------------------------------------------
# Independent oracle (deliberately re-implemented, shares only the spec)
# ---------------------------------------------------------------------------

_ORACLE_COLUMNS = [
    "key",
    "txn_id",
    "channel",
    "sale_date",
    "settlement_date",
    "sale_amount",
    "settlement_amount",
    "diff",
    "status",
    "note",
    "sale_file",
    "sale_line",
    "settle_file",
    "settle_line",
]

_ORACLE_SALES = {
    "id": {
        "transactionid",
        "txnid",
        "reference",
        "id",
        "交易号",
        "交易编号",
        "流水号",
        "订单号",
        "参考号",
    },
    "date": {"saledate", "date", "交易日期", "日期"},
    "channel": {"channel", "渠道"},
    "amount": {"grossamount", "gross", "amount", "交易金额", "应收金额", "金额"},
}
_ORACLE_SETTLE = {
    "id": {
        "原始交易号",
        "reference",
        "transactionid",
        "txnid",
        "id",
        "交易号",
        "交易编号",
        "流水号",
        "订单号",
        "参考号",
    },
    "date": {"settlementdate", "settledate", "date", "结算日期", "入账日期", "日期"},
    "channel": {"channel", "渠道"},
    "amount": {
        "settledamount",
        "settlementamount",
        "netamount",
        "net",
        "amount",
        "结算金额",
        "实结金额",
        "入账金额",
        "金额",
    },
}


def _o_norm_header(cell: str) -> str:
    s = (cell or "").strip().lstrip("\ufeff").lower()
    return "".join(ch for ch in s if ch not in " \t\r\n_-")


def _o_norm_id(value: str) -> str:
    s = (value or "").strip().upper()
    out = []
    for run in re.findall(r"\d+|\D+", s):
        if run.isdigit():
            out.append(run.lstrip("0") or "0")
        else:
            out.append(run)
    return "".join(out)


def _o_norm_amount(value: str) -> Decimal:
    s = "".join((value or "").split())
    sign = 1
    if len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        sign = -1
        s = s[1:-1]
    s = re.sub(r"[¥￥$€£,]", "", s)
    if s.endswith("元"):
        s = s[:-1]
    if not s:
        raise ValueError("empty amount")
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"bad amount {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"bad amount {value!r}")
    d = d * sign
    d = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return Decimal("0.00") if d == 0 else d


def _o_norm_date(value: str) -> str:
    s = (value or "").strip()
    for pattern in (
        r"^(\d{4})-(\d{2})-(\d{2})$",
        r"^(\d{4})/(\d{2})/(\d{2})$",
        r"^(\d{4})(\d{2})(\d{2})$",
    ):
        m = re.match(pattern, s)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date().isoformat()
            except ValueError:
                continue
    raise ValueError(f"bad date {value!r}")


def _o_read(demo: Path, path: Path | None, side: str) -> list[dict]:
    if path is None or not path.is_file():
        return []
    table = _ORACLE_SALES if side == "sales" else _ORACLE_SETTLE
    rel = path.relative_to(demo).as_posix()
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise ValueError(f"{rel}: empty CSV file")
        mapping: dict[str, str | None] = {"id": None, "date": None, "channel": None, "amount": None}
        for original in reader.fieldnames:
            nh = _o_norm_header(original)
            for logical in mapping:
                if mapping[logical] is None and nh in table[logical]:
                    mapping[logical] = original
        missing = [k for k in ("id", "date", "amount") if mapping[k] is None]
        if missing:
            raise ValueError(f"{rel}: missing required column {missing[0]!r}")
        records = []
        for raw in reader:
            if raw is None:
                continue
            vals = [v for v in raw.values() if v is not None]
            if not any(str(v).strip() for v in vals):
                continue
            line = reader.line_num
            get = lambda logical: (
                str(raw.get(mapping[logical]) or "").strip() if mapping[logical] else ""
            )
            rid = get("id")
            if not rid:
                raise ValueError(f"{rel}:{line}: missing transaction id")
            try:
                dt = _o_norm_date(get("date"))
                amt = _o_norm_amount(get("amount"))
            except ValueError as exc:
                raise ValueError(f"{rel}:{line}: {exc}") from exc
            records.append(
                {
                    "side": side,
                    "key": _o_norm_id(rid),
                    "raw": rid,
                    "date": dt,
                    "channel": get("channel"),
                    "amount": amt,
                    "file": rel,
                    "line": line,
                }
            )
    return records


def _o_amount(d: Decimal) -> str:
    if d == 0:
        d = Decimal("0.00")
    return format(d, ".2f")


def _o_notes(a: dict | None, b: dict | None) -> str:
    notes = set()
    if a and a["raw"] != a["key"]:
        notes.add("id_normalized")
    if b and b["raw"] != b["key"]:
        notes.add("id_normalized")
    if a and b and a["date"][:7] != b["date"][:7]:
        notes.add("cross_month")
    if (a and a["amount"] < 0) or (b and b["amount"] < 0):
        notes.add("refund")
    if a and b and a["channel"] and b["channel"] and a["channel"].lower() != b["channel"].lower():
        notes.add("channel_mismatch")
    return ";".join(sorted(notes))


def _o_oracle_item(demo: Path, stem: str, files: dict[str, Path | None]) -> dict:
    sales = _o_read(demo, files.get("sales"), "sales")
    settles = _o_read(demo, files.get("settlement"), "settlement")
    sale_groups: dict[str, list[dict]] = {}
    settle_groups: dict[str, list[dict]] = {}
    for r in sales:
        sale_groups.setdefault(r["key"], []).append(r)
    for r in settles:
        settle_groups.setdefault(r["key"], []).append(r)

    def blank(key: str = "") -> dict:
        d = {c: "" for c in _ORACLE_COLUMNS}
        d["key"] = key
        return d

    result: list[dict] = []
    for key in sorted(set(sale_groups) | set(settle_groups)):
        s_rows = sale_groups.get(key, [])
        t_rows = settle_groups.get(key, [])
        if s_rows:
            first_s = s_rows[0]
            first_t = t_rows[0] if t_rows else None
            r = blank(key)
            r.update(
                txn_id=first_s["raw"],
                channel=first_s["channel"] or (first_t["channel"] if first_t else ""),
                sale_date=first_s["date"],
                sale_amount=_o_amount(first_s["amount"]),
                sale_file=first_s["file"],
                sale_line=str(first_s["line"]),
                note=_o_notes(first_s, first_t),
            )
            if first_t is not None:
                r.update(
                    settlement_date=first_t["date"],
                    settlement_amount=_o_amount(first_t["amount"]),
                    diff=_o_amount(first_s["amount"] - first_t["amount"]),
                    settle_file=first_t["file"],
                    settle_line=str(first_t["line"]),
                    status="MATCHED" if first_s["amount"] == first_t["amount"] else "AMOUNT_MISMATCH",
                )
            else:
                r["status"] = "MISSING_SETTLEMENT"
            result.append(r)
            for s in s_rows[1:]:
                d = blank(key)
                d.update(
                    txn_id=s["raw"],
                    channel=s["channel"],
                    sale_date=s["date"],
                    sale_amount=_o_amount(s["amount"]),
                    sale_file=s["file"],
                    sale_line=str(s["line"]),
                    status="DUPLICATE_SALE",
                    note=_o_notes(s, None),
                )
                result.append(d)
        else:
            first_t = t_rows[0]
            r = blank(key)
            r.update(
                txn_id=first_t["raw"],
                channel=first_t["channel"],
                settlement_date=first_t["date"],
                settlement_amount=_o_amount(first_t["amount"]),
                settle_file=first_t["file"],
                settle_line=str(first_t["line"]),
                status="UNMATCHED_SETTLEMENT",
                note=_o_notes(None, first_t),
            )
            result.append(r)
        if s_rows:
            for t in t_rows[1:]:
                d = blank(key)
                d.update(
                    txn_id=t["raw"],
                    channel=t["channel"],
                    settlement_date=t["date"],
                    settlement_amount=_o_amount(t["amount"]),
                    settle_file=t["file"],
                    settle_line=str(t["line"]),
                    status="DUPLICATE_SETTLEMENT",
                    note=_o_notes(None, t),
                )
                result.append(d)

    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(_ORACLE_COLUMNS)
    for r in result:
        writer.writerow([r[c] for c in _ORACLE_COLUMNS])
    data = buf.getvalue().encode("utf-8")

    # Independent totals
    statuses = Counter(r["status"] for r in result)
    buckets: dict[str, list[Decimal]] = {}
    for r in result:
        ch = r["channel"] or "unknown"
        b = buckets.setdefault(ch, [Decimal("0.00"), Decimal("0.00"), 0])
        if r["sale_amount"]:
            b[0] += Decimal(r["sale_amount"])
        if r["settlement_amount"]:
            b[1] += Decimal(r["settlement_amount"])
        b[2] += 1
    channel_totals = {
        ch: {
            "rows": buckets[ch][2],
            "sales_total": _o_amount(buckets[ch][0]),
            "settlement_total": _o_amount(buckets[ch][1]),
            "diff": _o_amount(buckets[ch][0] - buckets[ch][1]),
        }
        for ch in sorted(buckets)
    }
    sales_sha = _sha_file(files["sales"]) if files.get("sales") and files["sales"].is_file() else None
    settle_sha = (
        _sha_file(files["settlement"])
        if files.get("settlement") and files["settlement"].is_file()
        else None
    )
    core = json.dumps(
        {"sales": sales_sha, "settlement": settle_sha, "schema": SCHEMA},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "csv_bytes": data,
        "sha256": _sha_bytes(data),
        "rows": len(result),
        "status_counts": {k: statuses[k] for k in sorted(statuses)},
        "totals": {
            "sales_total": _o_amount(
                sum((Decimal(r["sale_amount"]) for r in result if r["sale_amount"]), Decimal("0.00"))
            ),
            "settlement_total": _o_amount(
                sum(
                    (Decimal(r["settlement_amount"]) for r in result if r["settlement_amount"]),
                    Decimal("0.00"),
                )
            ),
            "diff_total": _o_amount(
                sum((Decimal(r["sale_amount"]) for r in result if r["sale_amount"]), Decimal("0.00"))
                - sum(
                    (Decimal(r["settlement_amount"]) for r in result if r["settlement_amount"]),
                    Decimal("0.00"),
                )
            ),
        },
        "channel_totals": channel_totals,
        "input_sha256": _sha_bytes(core),
    }


# ---------------------------------------------------------------------------
# Public operations: process / status / verify / mutate
# ---------------------------------------------------------------------------


def _pending_stems(demo: Path, inputs: dict, state: dict) -> list[str]:
    pending = []
    for stem in sorted(inputs):
        rec = state["items"].get(stem)
        snap = _input_snapshot(demo, stem, inputs[stem])
        out = _output_path(demo, stem)
        current = (
            rec
            and rec.get("status") == "done"
            and rec.get("input_sha256") == snap["input_sha256"]
            and out.is_file()
            and _sha_file(out) == rec.get("output_sha256")
        )
        if not current:
            pending.append(stem)
    return pending


def _save_error_run(
    demo: Path, state: dict, run: dict, processed: list, skipped: list, exc: Exception
) -> None:
    run["finished_at"] = _now()
    run["processed"] = processed
    run["skipped"] = skipped
    run["error"] = str(exc)
    state.setdefault("runs", []).append(run)
    _save_state(demo, state)


def process(root: Any, interrupt_after: int | None = None, repair: bool = False) -> dict:
    """Process input pairs incrementally with durable per-item state."""
    demo = _demo_dir(root)
    _require_demo(demo)
    if interrupt_after is not None:
        if (
            isinstance(interrupt_after, bool)
            or not isinstance(interrupt_after, int)
            or interrupt_after < 0
        ):
            raise ValueError("interrupt_after must be a non-negative integer")
    inputs = _discover_inputs(demo)
    if not inputs:
        raise ValueError(f"No batch input pairs found under {_input_dir(demo)}")
    state = _load_state(demo)
    run = {
        "run_id": uuid.uuid4().hex,
        "started_at": _now(),
        "finished_at": None,
        "interrupted": False,
        "interrupted_at": None,
        "processed": [],
        "skipped": [],
        "error": None,
    }
    processed: list[dict] = []
    skipped: list[dict] = []

    if interrupt_after == 0:
        run["finished_at"] = _now()
        run["interrupted"] = True
        state.setdefault("runs", []).append(run)
        _save_state(demo, state)
        return {
            "ok": True,
            "interrupted": True,
            "interrupted_at": None,
            "processed": [],
            "skipped": [],
            "pending": _pending_stems(demo, inputs, state),
        }

    for stem in sorted(inputs):
        files = inputs[stem]
        snap = _input_snapshot(demo, stem, files)
        out_path = _output_path(demo, stem)
        if out_path.exists() and not out_path.is_file():
            exc = ValueError(f"Output path is not a regular file: {out_path}")
            _save_error_run(demo, state, run, processed, skipped, exc)
            raise exc
        rec = state["items"].get(stem)
        same_input_done = bool(
            rec and rec.get("status") == "done" and rec.get("input_sha256") == snap["input_sha256"]
        )
        if same_input_done:
            actual_sha = _sha_file(out_path) if out_path.is_file() else None
            if actual_sha == rec.get("output_sha256"):
                skipped.append({"stem": stem, "reason": "current"})
                continue
            if out_path.is_file() and not repair:
                exc = ValueError(
                    f"Output for {stem} was modified after processing ({out_path}); "
                    "run 'fom batch verify' and then 'fom batch process --repair'"
                )
                _save_error_run(demo, state, run, processed, skipped, exc)
                raise exc

        item = _compute_item(demo, stem, files)
        new_bytes = item["csv_bytes"]
        new_sha = item["sha256"]

        exists = out_path.is_file()
        actual_bytes = out_path.read_bytes() if exists else None
        actual_sha = _sha_bytes(actual_bytes) if actual_bytes is not None else None
        prev_sha = rec.get("output_sha256") if rec else None

        if exists and actual_bytes == new_bytes:
            action = "adopted"
        else:
            if exists:
                if rec is None:
                    exc = ValueError(
                        f"Refusing to overwrite existing file not created by batch: {out_path}"
                    )
                    _save_error_run(demo, state, run, processed, skipped, exc)
                    raise exc
                owned = actual_sha == prev_sha or repair
                if not owned:
                    exc = ValueError(
                        f"Refusing to overwrite modified output for {stem}: {out_path}; "
                        "use --repair after review"
                    )
                    _save_error_run(demo, state, run, processed, skipped, exc)
                    raise exc
            _atomic_write_bytes(out_path, new_bytes)
            action = "written"

        revision = (int(rec.get("revision", 0)) + 1) if rec else 1
        new_rec = {
            "stem": stem,
            "status": "done",
            "input_sha256": snap["input_sha256"],
            "input_files": {
                "sales_sha256": snap["sales_sha256"],
                "settlement_sha256": snap["settlement_sha256"],
            },
            "output": f"{OUTPUT_DIR}/{stem}.csv",
            "output_sha256": new_sha,
            "rows": item["rows"],
            "counts": item["status_counts"],
            "totals": item["totals"],
            "channel_totals": item["channel_totals"],
            "processed_at": _now(),
            "revision": revision,
            "recovered": action == "adopted",
        }
        if rec and rec.get("input_sha256") and rec["input_sha256"] != snap["input_sha256"]:
            new_rec["invalidated_from"] = rec["input_sha256"]
        entry = {
            "stem": stem,
            "action": action,
            "recovered": action == "adopted",
            "revision": revision,
            "rows": item["rows"],
            "counts": item["status_counts"],
        }
        # Controlled output-before-state fault: output is on disk, state not yet committed.
        if interrupt_after is not None and len(processed) + 1 == interrupt_after:
            run["finished_at"] = _now()
            run["interrupted"] = True
            run["interrupted_at"] = stem
            run["processed"] = processed
            run["skipped"] = skipped
            state.setdefault("runs", []).append(run)
            _save_state(demo, state)
            return {
                "ok": True,
                "interrupted": True,
                "interrupted_at": stem,
                "boundary": {**entry, "committed": False},
                "processed": processed,
                "skipped": skipped,
                "pending": _pending_stems(demo, inputs, state),
            }

        state["items"][stem] = new_rec
        processed.append(entry)
        _save_state(demo, state)  # durable after each item

    run["finished_at"] = _now()
    run["processed"] = processed
    run["skipped"] = skipped
    state.setdefault("runs", []).append(run)
    _save_state(demo, state)
    return {
        "ok": True,
        "interrupted": False,
        "interrupted_at": None,
        "processed": processed,
        "skipped": skipped,
        "pending": _pending_stems(demo, inputs, state),
    }


def status(root: Any) -> dict:
    """Report per-item state without modifying anything."""
    demo = _demo_dir(root)
    _require_demo(demo)
    inputs = _discover_inputs(demo)
    state = _load_state(demo)
    entries = []
    label_counts: Counter = Counter()
    agg_status: Counter = Counter()
    agg_sales = ZERO
    agg_settle = ZERO
    agg_rows = 0
    agg_channel: dict[str, dict] = {}
    for stem in sorted(inputs):
        files = inputs[stem]
        snap = _input_snapshot(demo, stem, files)
        out = _output_path(demo, stem)
        rec = state["items"].get(stem)
        if rec is None or rec.get("status") != "done":
            label = "pending"
            if out.is_file():
                label = "leftover"
            elif rec is not None:
                label = rec.get("status") or "pending"
        else:
            actual_sha = _sha_file(out) if out.is_file() else None
            if rec.get("input_sha256") != snap["input_sha256"]:
                label = "stale"
            elif not out.is_file():
                label = "missing_output"
            elif actual_sha != rec.get("output_sha256"):
                label = "modified"
            else:
                label = "current"
        label_counts[label] += 1
        entry = {
            "stem": stem,
            "state": label,
            "input_sha256": snap["input_sha256"],
            "recorded_input_sha256": rec.get("input_sha256") if rec else None,
            "recorded_output_sha256": rec.get("output_sha256") if rec else None,
            "output": f"{OUTPUT_DIR}/{stem}.csv",
            "output_exists": out.is_file(),
            "rows": rec.get("rows") if rec else None,
            "counts": rec.get("counts") if rec else None,
            "revision": rec.get("revision") if rec else None,
            "processed_at": rec.get("processed_at") if rec else None,
            "recovered": rec.get("recovered") if rec else None,
            "invalidated_from": rec.get("invalidated_from") if rec else None,
            "totals": rec.get("totals") if rec else None,
        }
        if label == "current" and rec:
            agg_rows += int(rec.get("rows", 0))
            for k, v in (rec.get("counts") or {}).items():
                agg_status[k] += int(v)
            t = rec.get("totals") or {}
            agg_sales += Decimal(t.get("sales_total", "0.00"))
            agg_settle += Decimal(t.get("settlement_total", "0.00"))
            for ch, ct in (rec.get("channel_totals") or {}).items():
                b = agg_channel.setdefault(ch, {"rows": 0, "sales": ZERO, "settlement": ZERO})
                b["rows"] += int(ct.get("rows", 0))
                b["sales"] += Decimal(ct.get("sales_total", "0.00"))
                b["settlement"] += Decimal(ct.get("settlement_total", "0.00"))
        entries.append(entry)
    orphan = sorted(set(state["items"]) - set(inputs))
    channel_totals = {
        ch: {
            "rows": agg_channel[ch]["rows"],
            "sales_total": _fmt_amount(agg_channel[ch]["sales"]),
            "settlement_total": _fmt_amount(agg_channel[ch]["settlement"]),
            "diff": _fmt_amount(agg_channel[ch]["sales"] - agg_channel[ch]["settlement"]),
        }
        for ch in sorted(agg_channel)
    }
    runs = state.get("runs", [])
    return {
        "root": str(demo),
        "items": entries,
        "state_counts": dict(sorted(label_counts.items())),
        "current_totals": {
            "items": label_counts.get("current", 0),
            "rows": agg_rows,
            "status_counts": {k: agg_status[k] for k in sorted(agg_status)},
            "totals": {
                "sales_total": _fmt_amount(agg_sales),
                "settlement_total": _fmt_amount(agg_settle),
                "diff_total": _fmt_amount(agg_sales - agg_settle),
            },
            "channel_totals": channel_totals,
        },
        "orphan_state": orphan,
        "last_run": runs[-1] if runs else None,
        "runs": len(runs),
    }


def verify(root: Any) -> dict:
    """Independently recompute every item and reject altered/stale/incomplete results."""
    demo = _demo_dir(root)
    _require_demo(demo)
    inputs = _discover_inputs(demo)
    if not inputs:
        raise ValueError(f"No batch input pairs found under {_input_dir(demo)}")
    state = _load_state(demo)
    failures: list[dict] = []
    oracle_by_stem: dict[str, dict] = {}
    total_status: Counter = Counter()
    total_sales = ZERO
    total_settle = ZERO
    total_rows = 0
    agg_channel: dict[str, dict] = {}
    for stem in sorted(inputs):
        files = inputs[stem]
        try:
            oracle = _o_oracle_item(demo, stem, files)
        except ValueError as exc:
            failures.append({"stem": stem, "reason": "oracle_error", "detail": str(exc)})
            continue
        oracle_by_stem[stem] = oracle
        total_rows += oracle["rows"]
        for k, v in oracle["status_counts"].items():
            total_status[k] += v
        total_sales += Decimal(oracle["totals"]["sales_total"])
        total_settle += Decimal(oracle["totals"]["settlement_total"])
        for ch, ct in oracle["channel_totals"].items():
            b = agg_channel.setdefault(ch, {"rows": 0, "sales": ZERO, "settlement": ZERO})
            b["rows"] += ct["rows"]
            b["sales"] += Decimal(ct["sales_total"])
            b["settlement"] += Decimal(ct["settlement_total"])

        rec = state["items"].get(stem)
        if not rec or rec.get("status") != "done":
            failures.append({"stem": stem, "reason": "not_processed"})
            continue
        if rec.get("input_sha256") != oracle["input_sha256"]:
            failures.append({"stem": stem, "reason": "stale_input"})
            continue
        out = _output_path(demo, stem)
        if not out.is_file():
            failures.append({"stem": stem, "reason": "missing_output"})
            continue
        data = out.read_bytes()
        if _sha_bytes(data) != rec.get("output_sha256"):
            failures.append({"stem": stem, "reason": "output_modified"})
        if data != oracle["csv_bytes"]:
            failures.append({"stem": stem, "reason": "oracle_mismatch"})
        if rec.get("output_sha256") != oracle["sha256"]:
            failures.append({"stem": stem, "reason": "state_hash_mismatch"})
        if (
            rec.get("rows") != oracle["rows"]
            or rec.get("counts") != oracle["status_counts"]
            or rec.get("totals") != oracle["totals"]
            or rec.get("channel_totals") != oracle["channel_totals"]
        ):
            failures.append({"stem": stem, "reason": "state_summary_mismatch"})
    for stem in sorted(set(state["items"]) - set(inputs)):
        failures.append({"stem": stem, "reason": "orphan_state"})
    channel_totals = {
        ch: {
            "rows": agg_channel[ch]["rows"],
            "sales_total": _fmt_amount(agg_channel[ch]["sales"]),
            "settlement_total": _fmt_amount(agg_channel[ch]["settlement"]),
            "diff": _fmt_amount(agg_channel[ch]["sales"] - agg_channel[ch]["settlement"]),
        }
        for ch in sorted(agg_channel)
    }
    return {
        "ok": not failures,
        "checked": len(oracle_by_stem),
        "failures": failures,
        "rows": total_rows,
        "status_counts": {k: total_status[k] for k in sorted(total_status)},
        "totals": {
            "sales_total": _fmt_amount(total_sales),
            "settlement_total": _fmt_amount(total_settle),
            "diff_total": _fmt_amount(total_sales - total_settle),
        },
        "channel_totals": channel_totals,
    }


def mutate(
    root: Any,
    stem: str | None = None,
    kind: str = "input",
    restore: bool = False,
) -> dict:
    """Demo mutation under root/batch-demo only: change an input or tamper an output."""
    demo = _demo_dir(root)
    _require_demo(demo)
    if kind not in ("input", "output"):
        raise ValueError("kind must be 'input' or 'output'")
    inputs = _discover_inputs(demo)
    if not inputs:
        raise ValueError("No batch inputs found")
    stems = sorted(inputs)
    if stem is None:
        stem = stems[0]
    if stem not in inputs:
        raise ValueError(f"Unknown batch stem {stem!r}; available: {stems}")

    if kind == "output":
        if restore:
            raise ValueError(
                "Output restore is not supported by mutate; run 'fom batch process --repair'"
            )
        out = _output_path(demo, stem)
        if not out.is_file():
            raise ValueError(f"Output does not exist for {stem}: {out}")
        old_sha = _sha_file(out)
        with open(out, "r", encoding="utf-8", newline="") as fh:
            rows = list(csv.reader(fh))
        if len(rows) < 2:
            raise ValueError(f"Output has no data rows: {out}")
        header = rows[0]
        try:
            si = header.index("status")
        except ValueError:
            si = len(header) - 1
        rows[1][si] = "TAMPERED" if si < len(rows[1]) else rows[1][si]
        if si >= len(rows[1]):
            rows[1].extend([""] * (si + 1 - len(rows[1])))
            rows[1][si] = "TAMPERED"
        buf = io.StringIO(newline="")
        csv.writer(buf, lineterminator="\n").writerows(rows)
        data = buf.getvalue().encode("utf-8")
        _atomic_write_bytes(out, data)
        return {
            "stem": stem,
            "kind": "output",
            "action": "tampered",
            "file": _addr(demo, out),
            "old_sha256": old_sha,
            "new_sha256": _sha_bytes(data),
        }

    # kind == "input": mutate settlement file (default) so reconciliation result changes.
    rel_side = "settlement" if inputs[stem]["settlement"] is not None else "sales"
    path = inputs[stem][rel_side]
    rel = _addr(demo, path)
    if restore:
        seed = demo / SEED_DIR / rel
        if not seed.is_file():
            raise ValueError(f"Pristine seed not found for {rel}; regenerate the demo with --force")
        old_sha = _sha_file(path) if path.is_file() else None
        data = seed.read_bytes()
        _atomic_write_bytes(path, data)
        return {
            "stem": stem,
            "kind": "input",
            "action": "restored",
            "file": rel,
            "old_sha256": old_sha,
            "new_sha256": _sha_bytes(data),
        }
    old_sha = _sha_file(path)
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    if len(rows) < 2:
        raise ValueError(f"Input has no data rows: {path}")
    header_norm = [_norm_header(h) for h in rows[0]]
    aliases = _SETTLE_ALIASES if rel_side == "settlement" else _SALES_ALIASES
    amount_idx = None
    for idx, h in enumerate(header_norm):
        if h in aliases["amount"]:
            amount_idx = idx
            break
    if amount_idx is None:
        raise ValueError(f"Cannot locate amount column in {rel}")
    target = rows[1]
    if amount_idx >= len(target):
        target.extend([""] * (amount_idx + 1 - len(target)))
    try:
        old_amount = _norm_amount(target[amount_idx])
    except ValueError:
        old_amount = ZERO
    target[amount_idx] = _fmt_amount(old_amount + Decimal("1.00"))
    bom = False
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        bom = True
    buf = io.StringIO(newline="")
    csv.writer(buf, lineterminator="\n").writerows(rows)
    data = buf.getvalue().encode("utf-8-sig" if bom else "utf-8")
    _atomic_write_bytes(path, data)
    return {
        "stem": stem,
        "kind": "input",
        "action": "modified",
        "file": rel,
        "column": "amount",
        "old_amount": _fmt_amount(old_amount),
        "new_amount": target[amount_idx],
        "old_sha256": old_sha,
        "new_sha256": _sha_bytes(data),
    }


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("batch", help="Synthetic CSV reconciliation batch demo (root/batch-demo)")
    bsub = p.add_subparsers(dest="batch_command", required=True)

    g = bsub.add_parser("generate", help="Create deterministic synthetic fixtures")
    g.add_argument(
        "--force", action="store_true", help="Regenerate the demo directory (only if it is a demo)"
    )
    g.set_defaults(func=lambda a: generate(a.root, force=a.force))

    pr = bsub.add_parser("process", help="Process pending/stale input pairs incrementally")
    pr.add_argument(
        "--interrupt-after",
        type=int,
        default=None,
        dest="interrupt_after",
        metavar="N",
        help="After the Nth newly processed file, stop after writing its output but before saving state",
    )
    pr.add_argument("--repair", action="store_true", help="Allow overwriting a tracked modified output")
    pr.set_defaults(func=lambda a: process(a.root, interrupt_after=a.interrupt_after, repair=a.repair))

    v = bsub.add_parser("verify", help="Verify outputs with the independent oracle")
    v.set_defaults(func=lambda a: verify(a.root))

    s = bsub.add_parser("status", help="Show per-item progress, staleness and totals")
    s.set_defaults(func=lambda a: status(a.root))

    m = bsub.add_parser(
        "mutate", help="Demo only: change an input to show invalidation or tamper an output"
    )
    m.add_argument("--stem", default=None, help="Batch stem, e.g. 2026-01 (default: first stem)")
    m.add_argument("--kind", choices=["input", "output"], default="input")
    m.add_argument("--restore", action="store_true", help="Restore the pristine input file from .seed")
    m.set_defaults(func=lambda a: mutate(a.root, stem=a.stem, kind=a.kind, restore=a.restore))
