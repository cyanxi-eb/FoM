"""Bounded public tool observations, separate from model text and the usage ledger."""

import json
import re
from pathlib import Path
from datetime import datetime
import os
import time


def clean(text, limit):
    text = str(text or "")
    if re.search(
        r'(?i)BEGIN [A-Z ]*PRIVATE KEY|data:image/|"(?:reasoning_content|thinking|reasoning)"\s*:',
        text,
    ):
        return "已隐藏可能包含敏感数据的内容"
    text = re.sub(
        r'(?i)((?:authorization|cookie|password|api[_-]?key|token|secret|passwd|access[_-]?key)[\w-]*[\s\'"=:]+)(?:bearer\s+)?[^\s,;]+',
        r"\1•••",
        text,
    )
    text = re.sub(r"(?i)(?:sk-|ghp_|github_pat_|bearer\s+)[a-z0-9_.-]{8,}", "•••", text)
    text = re.sub(r"(?i)(https?://)[^/\s]+@", r"\1•••@", text)
    return text[:limit] + ("…" if len(text) > limit else "")


def details(event):
    kind = event.get("type") or event.get("kind")
    if kind in ("tool_call", "tool_start"):
        args = event.get("args") or event.get("input") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"command": args}
        if not isinstance(args, dict):
            args = {}
        explicit = args.get("file_path") or args.get("path")
        command = clean(
            args.get("command") or args.get("cmd") or explicit or args.get("query"),
            2200,
        )
        name = event.get("tool") or event.get("name") or "工具"
        line = command.splitlines()[0] if command else ""
        label = (
            clean(args.get("description"), 150)
            or line[:150]
            or clean(event.get("tool") or (name if name != "工具" else "工具调用"), 60)
        )
        paths = (
            [explicit]
            if explicit
            else re.findall(
                r"""(?:[A-Za-z]:[\\/]|(?:\.{0,2}/)?[\w.\-]+[\\/])?[^\s"'`<>|;]*?\.[a-zA-Z0-9]{1,8}(?=[\s"'`,;:()\]]|$)""",
                command,
            )
        )
        return dict(
            label=label,
            command=command,
            paths=[x for x in dict.fromkeys(paths) if x][:12],
        )
    if kind in ("tool_end", "tool_result"):
        raw = event.get("result", event.get("output", ""))
        if isinstance(raw, (list, dict)):
            raw = json.dumps(raw, ensure_ascii=False)
        text = str(raw or "")
        rc = event.get("exit_code")
        match = re.search(r"\[exit (-?\d+)[,\]]", text[-180:])
        if rc is None and match:
            rc = int(match[1])
        failed = bool(
            event.get("killed")
            or event.get("status") in ("failed", "error")
            or rc not in (None, 0)
        )
        return dict(
            output=clean(text, 1500),
            size=event.get("chars", len(text)),
            code=rc,
            failed=failed,
        )
    return {}


def update(trace, e, elapsed):
    e = {**details(e), **e}
    kind = e["type"]
    if kind in ("tool_call", "tool_start"):
        trace.append(
            {
                "label": e.get("label")
                or e.get("description")
                or e.get("name")
                or e.get("tool")
                or "工具",
                "command": e.get("command", ""),
                "paths": e.get("paths", []),
                "at": round(elapsed, 1),
                "state": "执行中",
            }
        )
    elif kind in ("tool_end", "tool_result"):
        for item in reversed(trace):
            if item["state"] == "执行中":
                item.update(
                    state="失败" if e.get("failed") else "已返回",
                    seconds=round(max(0, elapsed - item["at"]), 1),
                    **{k: e[k] for k in ("output", "code", "size") if k in e},
                )
                break
    elif kind in ("retry", "transport_fallback"):
        trace.append(
            {"state": "重试", "label": "正在重连宿主", "at": round(elapsed, 1)}
        )
    else:
        return None
    return [dict(x) for x in trace[-1:]]


def finish(trace):
    for step in trace:
        if step["state"] == "执行中":
            step["state"] = "未收到结果"
    return trace


def _output_file(base, value):
    """Freehand's journal stores result file paths; show a bounded, sanitized preview."""
    if not isinstance(value, str) or not value:
        return value
    try:
        outputs = (base / "log" / "outputs").resolve()
        path = Path(value).resolve()
        if (
            not path.is_relative_to(outputs)
            or not path.is_file()
            or path.stat().st_size > 4 * 1024 * 1024
        ):
            return value
        data = path.read_bytes()[:20000]
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                return data.decode(encoding)
            except UnicodeError:
                pass
        return data.decode("utf-8", "replace")
    except (OSError, ValueError):
        return value


def historical(root, run):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}", run):
        raise ValueError("运行 ID 无效")
    meta = json.loads((root / ".fom/runs" / (run + ".json")).read_text(encoding="utf8"))
    sid = meta.get("session_id", "")
    if not sid or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]+", sid):
        raise ValueError("找不到关联的 Freehand 会话")
    start = datetime.fromisoformat(meta["started_at"]).timestamp()
    end = (
        datetime.fromisoformat(meta["finished_at"]).timestamp()
        if meta.get("finished_at")
        else time.time()
    )
    base = (
        Path(os.environ.get("FREEHAND_HOME", Path.home() / ".freehand"))
        / "sessions"
        / sid
    )
    if (
        Path(
            json.loads((base / "config.json").read_text(encoding="utf8"))["workdir"]
        ).resolve()
        != root.resolve()
    ):
        raise ValueError("宿主记录不属于此工作区")
    trace = []
    with (base / "log/journal.jsonl").open(encoding="utf8") as fp:
        for line in fp:
            if "tool_call" not in line and "tool_result" not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            try:
                ts = float(o.get("ts", ""))
            except (TypeError, ValueError):
                continue
            if (
                o.get("kind") not in ("tool_call", "tool_result")
                or not start <= ts <= end
            ):
                continue
            if o["kind"] == "tool_result" and isinstance(o.get("output"), str):
                o = {**o, "output": _output_file(base, o["output"])}
            update(trace, dict(type=o["kind"], **details(o)), ts - start)
    return finish(trace)
