"""Slash command library, dynamic skill slash discovery, and persistent schedule store."""

from __future__ import annotations

import calendar
import re
import shlex
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fom.runtime.db import atomic_write_json, read_json

# Exact 15 built-in `/` commands for FoM v1.0.
BUILTIN_SLASH_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "name": "btw",
        "icon": "message-square-plus",
        "description": "提出快速问题，而不打扰主对话。",
        "category": "conversation",
        "usage": "/btw <问题>",
    },
    {
        "name": "goal",
        "icon": "timer",
        "description": "持续运行，直到指定的目标完全完成。",
        "category": "autonomy",
        "usage": "/goal <目标描述>",
    },
    {
        "name": "compact",
        "icon": "minimize-2",
        "description": "立即压缩当前对话（总结历史记录以释放上下文窗口）。",
        "category": "conversation",
        "usage": "/compact [重点保留说明]",
    },
    {
        "name": "schedule",
        "icon": "clock",
        "description": "按周期计划或作为一次性定时器运行指令。",
        "category": "automation",
        "usage": "/schedule <in 5m|at 14:30|every 10m|*/5 * * * *> <指令> | list | cancel <id>",
    },
    {
        "name": "browser",
        "icon": "globe",
        "description": "调用浏览器代理执行网页任务。",
        "category": "agent",
        "usage": "/browser <网页任务>",
    },
    {
        "name": "plan",
        "icon": "list-todo",
        "description": "在执行任务前仔细制定计划。",
        "category": "planning",
        "usage": "/plan <任务描述>",
    },
    {
        "name": "grill-me",
        "icon": "messages-square",
        "description": "通过访谈与我对齐方案。",
        "category": "planning",
        "usage": "/grill-me <需求或方案>",
    },
    {
        "name": "teamwork",
        "icon": "network",
        "description": "调用智能体团队自主应对大型项目。",
        "category": "orchestration",
        "usage": "/teamwork <项目目标>",
    },
    {
        "name": "learn",
        "icon": "lightbulb",
        "description": "反思近期成功的解决经验或用户的纠正提示，将其总结为可复用的技能或规则。",
        "category": "evolution",
        "usage": "/learn [反思主题]",
    },
    {
        "name": "boost",
        "icon": "zap",
        "description": "调用 Boost 多智能体编排器以应对复杂任务。",
        "category": "orchestration",
        "usage": "/boost <复杂任务>",
    },
    {
        "name": "migrate-agent-settings",
        "icon": "code-xml",
        "description": "将用户在其他编程助手（Claude Code、Codex、Cursor、Gemini CLI）中的 MCP 服务器、技能、斜杠命令、子智能体和指令迁移为独立 FoM 插件。",
        "category": "plugins",
        "usage": "/migrate-agent-settings [--apply] [--plugin <name>] [--sources claude,codex,cursor,gemini]",
    },
    {
        "name": "migrate-workflows",
        "icon": "code-xml",
        "description": "在全局和工作区配置中自动将旧版工作流（Workflows）迁移为现代技能（Skills）并安全归档。",
        "category": "plugins",
        "usage": "/migrate-workflows [--apply]",
    },
    {
        "name": "plugin",
        "icon": "code-xml",
        "description": "管理和创建插件——将技能、智能体、规则、MCP 服务器和钩子打包为带命名空间的独立单元，支持整体安装、启用和禁用。",
        "category": "plugins",
        "usage": "/plugin <list|create|enable|disable|install|uninstall|info> [args]",
    },
    {
        "name": "run-workflow",
        "icon": "code-xml",
        "description": "使用动态工作流脚本：通过 agent、parallel、pipeline 与 phase 编排多智能体并行与流水线。",
        "category": "orchestration",
        "usage": "/run-workflow <脚本路径或编排任务>",
    },
    {
        "name": "swarm",
        "icon": "bug",
        "description": "（预览版·较高配额消耗）启动 Swarm 协作群：多个智能体在各自会话中并行处理同一任务，并通过共享消息看板协作。",
        "category": "orchestration",
        "usage": "/swarm <任务目标 | status | list | post <msg> | kill <worker>>",
    },
)

_BUILTIN_BY_NAME: dict[str, dict[str, Any]] = {c["name"]: c for c in BUILTIN_SLASH_COMMANDS}

_SLASH_INPUT_RE = re.compile(r"^\s*/([A-Za-z0-9][A-Za-z0-9_-]*)(?:\s+(.*))?$", re.DOTALL)
_UNIT_SECONDS: dict[str, int] = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
}
_IN_RE = re.compile(
    r"^in\s+(\d+)\s*([a-zA-Z]+)(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_EVERY_RE = re.compile(
    r"^every\s+(\d+)\s*([a-zA-Z]+)(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_AT_RE = re.compile(
    r"^at\s+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_CRON_TOKEN_RE = re.compile(r"^[0-9*,/-]+$")


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _fmt_iso(dt: datetime) -> str:
    return _utc_now(dt).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return _utc_now(datetime.fromisoformat(raw))
    except ValueError:
        return None


def _parse_cron_field(expr: str, min_val: int, max_val: int, *, is_dow: bool = False) -> set[int]:
    values: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"empty cron segment in {expr!r}")
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"invalid cron step in {part!r}")
            step = int(step_str)
        else:
            base = part

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            if not (s_str.isdigit() and e_str.isdigit()):
                raise ValueError(f"invalid cron range {base!r}")
            start, end = int(s_str), int(e_str)
            if start > end or start < min_val or end > max_val:
                raise ValueError(f"cron range out of bounds: {base!r}")
        else:
            if not base.isdigit():
                raise ValueError(f"invalid cron value {base!r}")
            num = int(base)
            if num < min_val or num > max_val:
                raise ValueError(f"cron value out of bounds: {num}")
            start, end = num, num

        for val in range(start, end + 1, step):
            if is_dow and val == 7:
                values.add(0)
            else:
                values.add(val)

    if not values:
        raise ValueError(f"cron field matched no values: {expr!r}")
    return values


def _parse_cron_expr(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int], bool, bool]:
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"cron expression must have exactly 5 fields, got {len(parts)}")
    minutes = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    dows = _parse_cron_field(parts[4], 0, 7, is_dow=True)
    dom_wild = parts[2].strip() == "*"
    dow_wild = parts[4].strip() == "*"
    return minutes, hours, doms, months, dows, dom_wild, dow_wild


def next_cron_time(expr: str, after: datetime | None = None) -> datetime:
    """Compute the next UTC fire time strictly after *after* for a 5-field cron expression."""
    minutes, hours, doms, months, dows, dom_wild, dow_wild = _parse_cron_expr(expr)
    base = _utc_now(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit_year = base.year + 5

    cur = base
    while cur.year <= limit_year:
        if cur.month not in months:
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue

        max_day = calendar.monthrange(cur.year, cur.month)[1]
        if cur.day > max_day:
            cur = cur.replace(day=1, hour=0, minute=0) + timedelta(days=max_day)
            continue

        cron_dow = (cur.weekday() + 1) % 7  # Sun=0, Mon=1 .. Sat=6
        dom_ok = cur.day in doms
        dow_ok = cron_dow in dows
        if dom_wild and dow_wild:
            day_match = True
        elif dom_wild:
            day_match = dow_ok
        elif dow_wild:
            day_match = dom_ok
        else:
            day_match = dom_ok or dow_ok

        if not day_match:
            cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        if cur.hour not in hours:
            next_hours = [h for h in sorted(hours) if h > cur.hour]
            if next_hours:
                cur = cur.replace(hour=next_hours[0], minute=0)
            else:
                cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        if cur.minute not in minutes:
            next_mins = [m for m in sorted(minutes) if m > cur.minute]
            if next_mins:
                cur = cur.replace(minute=next_mins[0])
            else:
                cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue

        return cur

    raise ValueError(f"no upcoming fire time found within 5 years for cron {expr!r}")


def parse_schedule_spec(spec_text: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Parse one-shot (``in 30s``, ``in 5m``, ``in 2h``, ``at HH:MM``) or recurring
    (``every 10m``, ``every 1h``, 5-field cron) schedule expressions.

    Supports both bare specs (``"every 10m"``) and spec + trailing prompt
    (``"every 10m run pytest"``).
    """
    raw = str(spec_text or "").strip()
    if not raw:
        raise ValueError("schedule spec is required")
    ref = _utc_now(now)

    # 1. One-shot relative: in <N><unit> [prompt]
    m_in = _IN_RE.match(raw)
    if m_in:
        amount = int(m_in.group(1))
        unit_key = m_in.group(2).lower()
        if amount <= 0 or unit_key not in _UNIT_SECONDS:
            raise ValueError(f"invalid relative duration in {raw!r}")
        seconds = amount * _UNIT_SECONDS[unit_key]
        fire_at = ref + timedelta(seconds=seconds)
        spec_norm = f"in {amount}{m_in.group(2).lower()}"
        return {
            "spec": spec_norm,
            "kind": "once",
            "delay_seconds": seconds,
            "interval_seconds": None,
            "cron": None,
            "next_run_at": _fmt_iso(fire_at),
            "prompt": (m_in.group(3) or "").strip(),
        }

    # 2. One-shot wall-clock: at HH:MM[:SS] [prompt]
    m_at = _AT_RE.match(raw)
    if m_at:
        hh = int(m_at.group(1))
        mm = int(m_at.group(2))
        ss = int(m_at.group(3) or 0)
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            raise ValueError(f"invalid time in {raw!r}")
        target = ref.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if target <= ref:
            target = target + timedelta(days=1)
        spec_norm = f"at {hh:02d}:{mm:02d}" + (f":{ss:02d}" if m_at.group(3) else "")
        return {
            "spec": spec_norm,
            "kind": "once",
            "delay_seconds": int((target - ref).total_seconds()),
            "interval_seconds": None,
            "cron": None,
            "next_run_at": _fmt_iso(target),
            "prompt": (m_at.group(4) or "").strip(),
        }

    # 3. Recurring interval: every <N><unit> [prompt]
    m_ev = _EVERY_RE.match(raw)
    if m_ev:
        amount = int(m_ev.group(1))
        unit_key = m_ev.group(2).lower()
        if amount <= 0 or unit_key not in _UNIT_SECONDS:
            raise ValueError(f"invalid recurring interval in {raw!r}")
        seconds = amount * _UNIT_SECONDS[unit_key]
        fire_at = ref + timedelta(seconds=seconds)
        spec_norm = f"every {amount}{m_ev.group(2).lower()}"
        return {
            "spec": spec_norm,
            "kind": "interval",
            "delay_seconds": None,
            "interval_seconds": seconds,
            "cron": None,
            "next_run_at": _fmt_iso(fire_at),
            "prompt": (m_ev.group(3) or "").strip(),
        }

    # 4. Recurring 5-field cron: <f1> <f2> <f3> <f4> <f5> [prompt]
    tokens = raw.split(None, 5)
    if len(tokens) >= 5 and all(_CRON_TOKEN_RE.match(t) for t in tokens[:5]):
        cron_expr = " ".join(tokens[:5])
        fire_at = next_cron_time(cron_expr, after=ref)
        trailing = tokens[5].strip() if len(tokens) == 6 else ""
        return {
            "spec": cron_expr,
            "kind": "cron",
            "delay_seconds": None,
            "interval_seconds": None,
            "cron": cron_expr,
            "next_run_at": _fmt_iso(fire_at),
            "prompt": trailing,
        }

    raise ValueError(
        f"unsupported schedule spec {raw!r}; expected 'in <N>s/m/h', 'at HH:MM', 'every <N>m/h', or 5-field cron"
    )


class ScheduleStore:
    """Persistent JSON schedule store at ``<workspace>/.fom/schedules.json``."""

    parse_schedule_spec = staticmethod(parse_schedule_spec)

    def __init__(self, workspace_root: Path | str) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.path = self.workspace_root / ".fom" / "schedules.json"

    def _load(self) -> dict[str, Any]:
        data = read_json(self.path, default=None)
        if isinstance(data, dict) and isinstance(data.get("jobs"), list):
            return data
        return {"version": 1, "jobs": []}

    def _save(self, data: dict[str, Any]) -> None:
        atomic_write_json(self.path, data, indent=2)

    def add(
        self,
        spec: str,
        prompt: str = "",
        *,
        session_id: str = "",
        now: datetime | None = None,
        max_runs: int | None = None,
    ) -> dict[str, Any]:
        """Add a one-shot or recurring scheduled job."""
        ref = _utc_now(now)
        parsed = parse_schedule_spec(spec, now=ref)
        effective_prompt = str(prompt or "").strip() or str(parsed.get("prompt") or "").strip()
        if not effective_prompt:
            raise ValueError("schedule prompt is required")

        ts = _fmt_iso(ref)
        job: dict[str, Any] = {
            "id": f"sched-{uuid.uuid4().hex[:10]}",
            "spec": parsed["spec"],
            "kind": parsed["kind"],
            "prompt": effective_prompt,
            "session_id": str(session_id or ""),
            "status": "active",
            "interval_seconds": parsed["interval_seconds"],
            "cron": parsed["cron"],
            "next_run_at": parsed["next_run_at"],
            "last_run_at": None,
            "last_result": "",
            "run_count": 0,
            "max_runs": int(max_runs) if max_runs is not None else None,
            "created_at": ts,
            "updated_at": ts,
        }
        data = self._load()
        data["jobs"].append(job)
        self._save(data)
        return dict(job)

    def list_jobs(self, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        """List scheduled jobs (active only unless *include_inactive* is True)."""
        data = self._load()
        jobs = data.get("jobs") or []
        if include_inactive:
            return [dict(j) for j in jobs]
        return [dict(j) for j in jobs if j.get("status") == "active"]

    def cancel(self, job_id: str, *, now: datetime | None = None) -> dict[str, Any] | None:
        """Cancel a scheduled job by ID."""
        target = str(job_id or "").strip()
        if not target:
            return None
        data = self._load()
        ts = _fmt_iso(_utc_now(now))
        for job in data["jobs"]:
            if job.get("id") == target:
                job["status"] = "cancelled"
                job["next_run_at"] = None
                job["updated_at"] = ts
                self._save(data)
                return dict(job)
        return None

    def due_jobs(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Return all active jobs whose ``next_run_at`` is <= *now*."""
        ref = _utc_now(now)
        data = self._load()
        due: list[dict[str, Any]] = []
        for job in data.get("jobs") or []:
            if job.get("status") != "active":
                continue
            nxt = _parse_iso(job.get("next_run_at"))
            if nxt is not None and nxt <= ref:
                due.append(dict(job))
        return due

    def mark_run(
        self,
        job_id: str,
        *,
        now: datetime | None = None,
        result: str = "",
    ) -> dict[str, Any] | None:
        """Record a job execution and advance (or complete) its next fire time."""
        target = str(job_id or "").strip()
        if not target:
            return None
        ref = _utc_now(now)
        ts = _fmt_iso(ref)
        data = self._load()
        for job in data["jobs"]:
            if job.get("id") != target:
                continue
            job["run_count"] = int(job.get("run_count") or 0) + 1
            job["last_run_at"] = ts
            job["last_result"] = str(result or "")[:500]
            job["updated_at"] = ts

            max_runs = job.get("max_runs")
            reached_cap = max_runs is not None and job["run_count"] >= int(max_runs)
            kind = job.get("kind")
            if kind == "once" or reached_cap:
                job["status"] = "completed"
                job["next_run_at"] = None
            elif kind == "interval":
                sec = int(job.get("interval_seconds") or 60)
                job["next_run_at"] = _fmt_iso(ref + timedelta(seconds=sec))
            elif kind == "cron" and job.get("cron"):
                job["next_run_at"] = _fmt_iso(next_cron_time(str(job["cron"]), after=ref))
            else:
                job["status"] = "completed"
                job["next_run_at"] = None
            self._save(data)
            return dict(job)
        return None


def _discover_skill_entries(
    workspace_root: Path | str | None,
    global_home: Path | str | None = None,
) -> list[dict[str, Any]]:
    if workspace_root is None and global_home is None:
        return []
    try:
        from fom.protocol.skills import SkillsLoader
    except Exception:
        return []

    root = Path(workspace_root).resolve() if workspace_root is not None else Path.cwd().resolve()
    try:
        loader = SkillsLoader(root, global_dir=global_home)
        raw_skills = loader.list_skills()
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    seen_names: set[str] = set(_BUILTIN_BY_NAME.keys())
    for item in raw_skills:
        path_str = str(item.get("path") or "")
        # Only expose SKILL.md skills as slash commands (not .toml policy presets).
        if not path_str.lower().endswith("skill.md"):
            continue
        name = str(item.get("name") or "").strip()
        key = name.lower()
        if not name or key in seen_names:
            continue
        seen_names.add(key)
        out.append(
            {
                "name": name,
                "command": f"/{name}",
                "icon": "code-xml",
                "description": str(item.get("description") or "").strip(),
                "source": "skill",
                "category": "skill",
                "scope": str(item.get("scope") or "project"),
                "path": path_str,
                "usage": f"/{name} [任务说明]",
            }
        )
    return out


def list_slash_commands(
    workspace_root: Path | str | None = None,
    global_home: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return the 15 built-in slash commands plus dynamically discovered ``SKILL.md`` skills."""
    commands: list[dict[str, Any]] = []
    for item in BUILTIN_SLASH_COMMANDS:
        commands.append(
            {
                "name": item["name"],
                "command": f"/{item['name']}",
                "icon": item["icon"],
                "description": item["description"],
                "source": "builtin",
                "category": item["category"],
                "usage": item["usage"],
            }
        )
    commands.extend(_discover_skill_entries(workspace_root, global_home=global_home))
    return commands


def parse_slash_input(text: str) -> tuple[str | None, str]:
    """Parse ``/command args...`` input into ``(command_name | None, args_text)``."""
    raw = str(text or "")
    m = _SLASH_INPUT_RE.match(raw)
    if not m:
        return None, raw
    cmd = m.group(1).lower()
    args_text = (m.group(2) or "").strip()
    return cmd, args_text


def _safe_split_tokens(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _parse_migrate_args(args_text: str) -> dict[str, Any]:
    tokens = _safe_split_tokens(args_text)
    apply = False
    plugin_name = "migrated-settings"
    sources: list[str] | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--apply", "-a", "apply"):
            apply = True
        elif tok == "--plugin" and i + 1 < len(tokens):
            plugin_name = tokens[i + 1]
            i += 1
        elif tok == "--sources" and i + 1 < len(tokens):
            sources = [s.strip() for s in tokens[i + 1].split(",") if s.strip()]
            i += 1
        i += 1
    return {"apply": apply, "plugin_name": plugin_name, "sources": sources}


def _parse_plugin_args(args_text: str) -> dict[str, Any]:
    tokens = _safe_split_tokens(args_text)
    if not tokens:
        return {"subaction": "list"}
    sub = tokens[0].lower()
    rest = tokens[1:]
    if sub in ("list", "ls"):
        return {"subaction": "list"}
    if sub in ("enable", "disable", "uninstall", "remove", "info", "create"):
        return {
            "subaction": "uninstall" if sub == "remove" else sub,
            "name": rest[0] if rest else "",
            "extra": rest[1:],
        }
    if sub == "install":
        return {"subaction": "install", "source_dir": rest[0] if rest else "", "extra": rest[1:]}
    return {"subaction": "unknown", "raw": args_text}


def _parse_schedule_args(args_text: str) -> dict[str, Any]:
    raw = str(args_text or "").strip()
    if not raw or raw.lower() in ("list", "ls"):
        return {"subaction": "list"}
    parts = raw.split(None, 1)
    head = parts[0].lower()
    if head in ("cancel", "delete", "rm", "remove"):
        return {"subaction": "cancel", "job_id": parts[1].strip() if len(parts) > 1 else ""}
    try:
        parsed = parse_schedule_spec(raw)
        return {"subaction": "add", **parsed}
    except ValueError as exc:
        return {"subaction": "invalid", "error": str(exc), "raw": raw}


def _parse_swarm_args(args_text: str) -> dict[str, Any]:
    raw = str(args_text or "").strip()
    if not raw:
        return {"subaction": "status"}
    parts = raw.split(None, 1)
    head = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if head in ("status", "list"):
        return {"subaction": head}
    if head == "post":
        return {"subaction": "post", "text": rest}
    if head == "kill":
        return {"subaction": "kill", "name": rest}
    if head == "create":
        return {"subaction": "create", "title": rest}
    return {"subaction": "start", "goal": raw}


def _parse_workflow_args(args_text: str) -> dict[str, Any]:
    raw = str(args_text or "").strip()
    if not raw:
        return {"mode": "interactive"}
    first = raw.split(None, 1)[0]
    if first.endswith(".py"):
        return {"script_path": first, "extra": raw[len(first) :].strip()}
    return {"goal": raw}


def resolve_slash_command(
    workspace_root: Path | str | None,
    raw_text: str,
    *,
    global_home: Path | str | None = None,
) -> dict[str, Any]:
    """Resolve a user message or ``/<command>`` into execution directives and metadata."""
    cmd, args_text = parse_slash_input(raw_text)
    if cmd is None:
        return {
            "command": None,
            "args_text": raw_text,
            "mode": "normal",
            "read_only": False,
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": "",
            "effective_prompt": raw_text,
            "immediate_action": None,
            "parsed_args": {},
        }

    if cmd == "btw":
        return {
            "command": "btw",
            "args_text": args_text,
            "mode": "btw",
            "read_only": True,
            "ephemeral": True,
            "max_turns_override": 3,
            "system_directive": (
                "Mode: /btw quick side-question. Answer concisely and directly without modifying "
                "workspace files or altering the main task thread."
            ),
            "effective_prompt": args_text or "请直接回答我的快速问题。",
            "immediate_action": None,
            "parsed_args": {"question": args_text},
        }

    if cmd == "goal":
        return {
            "command": "goal",
            "args_text": args_text,
            "mode": "goal",
            "read_only": False,
            "ephemeral": False,
            "max_turns_override": 40,
            "system_directive": (
                "Mode: /goal continuous execution. Keep iterating, implementing, and running "
                "empirical verifications until the stated goal is completely satisfied or "
                "explicitly BLOCKED."
            ),
            "effective_prompt": args_text,
            "immediate_action": None,
            "parsed_args": {"goal": args_text},
        }

    if cmd == "compact":
        parsed_compact: dict[str, Any] = {"focus": args_text}
        m_keep = re.search(r"--keep\s+(\d+)", args_text)
        if m_keep:
            parsed_compact["keep_recent"] = int(m_keep.group(1))
        return {
            "command": "compact",
            "args_text": args_text,
            "mode": "compact",
            "read_only": True,
            "ephemeral": True,
            "max_turns_override": 0,
            "system_directive": "",
            "effective_prompt": "",
            "immediate_action": "compact",
            "parsed_args": parsed_compact,
        }

    if cmd == "schedule":
        return {
            "command": "schedule",
            "args_text": args_text,
            "mode": "schedule",
            "read_only": False,
            "ephemeral": True,
            "max_turns_override": 0,
            "system_directive": "",
            "effective_prompt": "",
            "immediate_action": "schedule",
            "parsed_args": _parse_schedule_args(args_text),
        }

    if cmd == "browser":
        return {
            "command": "browser",
            "args_text": args_text,
            "mode": "browser",
            "read_only": False,
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": (
                "Mode: /browser web task. Discover and invoke available browser automation/MCP "
                "tools to complete the requested web task safely; stop and report if blocked by "
                "authentication or CAPTCHA."
            ),
            "effective_prompt": args_text,
            "immediate_action": None,
            "parsed_args": {"task": args_text},
        }

    if cmd == "plan":
        return {
            "command": "plan",
            "args_text": args_text,
            "mode": "plan",
            "read_only": True,
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": (
                "Mode: /plan (read-only). Inspect the codebase thoroughly without modifying files, "
                "and produce a clear, step-by-step implementation and verification plan."
            ),
            "effective_prompt": args_text,
            "immediate_action": None,
            "parsed_args": {"task": args_text},
        }

    if cmd == "grill-me":
        return {
            "command": "grill-me",
            "args_text": args_text,
            "mode": "grill-me",
            "read_only": True,
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": (
                "Mode: /grill-me design interview (read-only). Ask concise, high-impact clarifying "
                "questions to uncover hidden constraints, trade-offs, and acceptance criteria "
                "before proposing or writing code."
            ),
            "effective_prompt": args_text or "请通过访谈帮我梳理并对齐方案细节。",
            "immediate_action": None,
            "parsed_args": {"topic": args_text},
        }

    if cmd == "teamwork":
        return {
            "command": "teamwork",
            "args_text": args_text,
            "mode": "teamwork",
            "read_only": False,
            "ephemeral": False,
            "max_turns_override": 32,
            "system_directive": (
                "Mode: /teamwork autonomous agent team. Decompose the project into durable DAG "
                "tasks with clear file ownership and verification criteria, delegate subtasks via "
                "fom_delegate, and integrate verified outputs."
            ),
            "effective_prompt": args_text,
            "immediate_action": None,
            "parsed_args": {"project": args_text},
        }

    if cmd == "learn":
        return {
            "command": "learn",
            "args_text": args_text,
            "mode": "learn",
            "read_only": False,
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": (
                "Mode: /learn reflection. Analyze recent solved problems or user corrections in "
                "this conversation and distill them into a concise, reusable SKILL.md skill, "
                "workspace rule, or verified memory entry."
            ),
            "effective_prompt": args_text or "反思近期成功的解决经验与用户纠正，总结为可复用的技能或规则。",
            "immediate_action": None,
            "parsed_args": {"topic": args_text},
        }

    if cmd == "boost":
        return {
            "command": "boost",
            "args_text": args_text,
            "mode": "boost",
            "read_only": False,
            "ephemeral": False,
            "max_turns_override": 36,
            "system_directive": (
                "Mode: /boost multi-agent orchestrator. Plan parallelizable workstreams, spawn "
                "specialized worker and verifier subagents via fom_delegate or dynamic workflows, "
                "cross-check outputs, and deliver a verified final result."
            ),
            "effective_prompt": args_text,
            "immediate_action": None,
            "parsed_args": {"task": args_text},
        }

    if cmd == "migrate-agent-settings":
        parsed_mig = _parse_migrate_args(args_text)
        return {
            "command": "migrate-agent-settings",
            "args_text": args_text,
            "mode": "migrate-agent-settings",
            "read_only": not parsed_mig["apply"],
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": (
                "Mode: /migrate-agent-settings. Discover MCP servers, skills, slash commands, "
                "subagents, and instructions from Claude Code, Codex, Cursor, and Gemini CLI, "
                "redacting all secrets into placeholders before creating a standalone FoM plugin."
            ),
            "effective_prompt": args_text or "扫描其他编程助手配置并预览迁移为独立 FoM 插件。",
            "immediate_action": "migrate_agent_settings",
            "parsed_args": parsed_mig,
        }

    if cmd == "migrate-workflows":
        parsed_wf_mig = _parse_migrate_args(args_text)
        return {
            "command": "migrate-workflows",
            "args_text": args_text,
            "mode": "migrate-workflows",
            "read_only": not parsed_wf_mig["apply"],
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": (
                "Mode: /migrate-workflows. Scan global and workspace legacy workflows, generate "
                "modern SKILL.md skills without overwriting existing ones, and archive originals safely."
            ),
            "effective_prompt": args_text or "扫描全局和工作区旧版工作流并迁移为现代技能。",
            "immediate_action": "migrate_workflows",
            "parsed_args": {"apply": parsed_wf_mig["apply"]},
        }

    if cmd == "plugin":
        parsed_plugin = _parse_plugin_args(args_text)
        return {
            "command": "plugin",
            "args_text": args_text,
            "mode": "plugin",
            "read_only": parsed_plugin.get("subaction") in ("list", "info"),
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": (
                "Mode: /plugin manager. Manage namespaced FoM plugins bundling skills, agents, "
                "rules, MCP servers, and hooks."
            ),
            "effective_prompt": args_text or "列出当前已安装的 FoM 插件及其状态。",
            "immediate_action": "plugin",
            "parsed_args": parsed_plugin,
        }

    if cmd == "run-workflow":
        parsed_rw = _parse_workflow_args(args_text)
        return {
            "command": "run-workflow",
            "args_text": args_text,
            "mode": "run-workflow",
            "read_only": False,
            "ephemeral": False,
            "max_turns_override": None,
            "system_directive": (
                "Mode: /run-workflow dynamic script orchestrator. Use agent, parallel, pipeline, "
                "phase, with_budget, and tokens_used primitives via fom_delegate(action='run_workflow')."
            ),
            "effective_prompt": args_text,
            "immediate_action": "run_workflow",
            "parsed_args": parsed_rw,
        }

    if cmd == "swarm":
        parsed_sw = _parse_swarm_args(args_text)
        return {
            "command": "swarm",
            "args_text": args_text,
            "mode": "swarm",
            "read_only": parsed_sw.get("subaction") in ("status", "list"),
            "ephemeral": False,
            "max_turns_override": 32,
            "system_directive": (
                "Mode: /swarm collaboration board. Spawn parallel worker agents with clear "
                "exclusive file ownership and coordinate via shared SwarmManager board @mentions."
            ),
            "effective_prompt": args_text,
            "immediate_action": "swarm",
            "parsed_args": parsed_sw,
        }

    # Fallback: check dynamically discovered SKILL.md skills
    skill_matches = _discover_skill_entries(workspace_root, global_home=global_home)
    for skill in skill_matches:
        if skill["name"].lower() == cmd:
            skill_body = ""
            try:
                from fom.protocol.skills import SkillsLoader

                root = (
                    Path(workspace_root).resolve()
                    if workspace_root is not None
                    else Path.cwd().resolve()
                )
                loaded = SkillsLoader(root, global_dir=global_home).load_skill(skill["name"])
                skill_body = str(loaded.get("content") or "")
            except Exception:
                try:
                    skill_body = Path(skill["path"]).read_text(encoding="utf-8-sig")
                except OSError:
                    skill_body = ""
            return {
                "command": skill["name"],
                "args_text": args_text,
                "mode": "skill",
                "read_only": False,
                "ephemeral": False,
                "max_turns_override": None,
                "system_directive": f"[Active Skill: {skill['name']}]\n{skill_body}".strip(),
                "effective_prompt": args_text or f"请按照技能 /{skill['name']} 执行任务。",
                "immediate_action": None,
                "parsed_args": {
                    "skill_name": skill["name"],
                    "skill_path": skill["path"],
                    "scope": skill["scope"],
                },
            }

    return {
        "command": cmd,
        "args_text": args_text,
        "mode": "unknown",
        "read_only": False,
        "ephemeral": False,
        "max_turns_override": None,
        "system_directive": "",
        "effective_prompt": raw_text,
        "immediate_action": None,
        "parsed_args": {"unknown": True},
    }


__all__ = [
    "BUILTIN_SLASH_COMMANDS",
    "ScheduleStore",
    "list_slash_commands",
    "next_cron_time",
    "parse_schedule_spec",
    "parse_slash_input",
    "resolve_slash_command",
]
