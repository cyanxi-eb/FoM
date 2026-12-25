"""Strictly static 5-primitive tool schemas and runtime router."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from fom import artifacts, catalog, state
from fom.orchestrator import run_verifier
from fom.protocol.trust import TrustLevel, origin_to_level
from fom.runtime.job_object import attach_subprocess
from fom.runtime.redact import redact_text

# Strictly immutable 5-primitive tool surface. NEVER add/remove tools dynamically
# so KV Prefix Cache stays warm across the entire session.
STATIC_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "shell",
        "description": "Execute a shell command inside the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to execute."},
                "cwd": {"type": "string", "description": "Optional working directory inside workspace."},
                "timeout": {"type": "number", "description": "Timeout in seconds (default 60)."},
                "description": {"type": "string", "description": "Brief description of the command."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "fom_discover",
        "description": (
            "Search project tools, layered memory, MCP tools, skills, history, and "
            "aesthetic references on demand. Returns compact summaries with provenance."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "kind": {
                    "type": "string",
                    "enum": ["all", "tools", "memory", "mcp", "skills", "history", "aesthetic"],
                    "description": "Category to search (default 'all').",
                },
                "limit": {"type": "integer", "description": "Max items per category (default 6)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fom_invoke",
        "description": (
            "Invoke an MCP tool, load a skill, inspect an artifact, or execute "
            "workspace SQL (`db_sql`)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["mcp", "skill", "artifact", "db_sql"],
                    "description": "Target type.",
                },
                "name": {
                    "type": "string",
                    "description": "Tool name ('server/tool'), skill name, artifact name, or SQL label.",
                },
                "arguments": {
                    "type": "object",
                    "description": "Target arguments (for db_sql: {'sql': '...', 'space': 'private'|'shared'}).",
                },
            },
            "required": ["target", "name"],
        },
    },
    {
        "name": "fom_context",
        "description": (
            "Manage context window, spilled outputs, session forks, checkpoints, rollbacks, "
            "and side-effect logs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "meter",
                        "read_spill",
                        "evict",
                        "compact",
                        "fork",
                        "checkpoints",
                        "rollback",
                        "side_effects",
                    ],
                },
                "spill_path": {"type": "string"},
                "offset": {"type": "integer"},
                "limit": {"type": "integer"},
                "message_seq": {"type": "integer"},
                "keep_recent": {"type": "integer"},
                "up_to_seq": {"type": "integer"},
                "title": {"type": "string"},
                "checkpoint_id": {"type": "string"},
                "label": {"type": "string"},
                "snapshot": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "fom_delegate",
        "description": (
            "Spawn subagents, manage durable tasks (list/new/claim/submit/renew), "
            "run verifiers, and publish/list workspace handoff refs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "spawn",
                        "task_list",
                        "task_new",
                        "task_claim",
                        "task_submit",
                        "task_renew",
                        "verify",
                        "handoff_publish",
                        "handoff_list",
                    ],
                },
                "task_id": {"type": "string"},
                "prompt": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "status": {"type": "string"},
                "owner": {"type": "string"},
                "token": {"type": "string"},
                "handoff": {"type": "string"},
                "result": {"type": "string"},
                "source_refs": {"type": "array", "items": {"type": "string"}},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "input_version": {"type": "string"},
                "lease_seconds": {"type": "number"},
                "extend_seconds": {"type": "number"},
                "model": {"type": "string"},
                "role": {"type": "string"},
                "budget_usd": {"type": "number"},
                "timeout": {"type": "number"},
                "isolate_worktree": {"type": "boolean"},
                "verifier_spec": {"type": "object"},
                "object_name": {"type": "string"},
                "read_hint": {"type": "string"},
                "space": {"type": "string"},
            },
            "required": ["action"],
        },
    },
)

_HIGH_RISK_RE = re.compile(
    r"(?i)(?:"
    r"\brm\s+-[a-z]*[rf]"
    r"|\brm\s+"
    r"|\bdel\s+"
    r"|\brmdir\s+"
    r"|\bremove-item\b"
    r"|\bgit\s+reset\s+--hard\b"
    r"|\bgit\s+clean\b"
    r"|\bformat\s+[a-z]:"
    r"|\bdrop\s+table\b"
    r"|\btruncate\s+table\b"
    r"|\btaskkill\b"
    r"|\bkill\s+-9\b"
    r"|\bchmod\b"
    r"|\bchown\b"
    r"|\bcurl\b[^|\n]*\|\s*(?:sh|bash|pwsh|powershell)"
    r"|\biwr\b[^|\n]*\|\s*iex"
    r"|\binvoke-expression\b"
    r")"
)

_MUTATING_RE = re.compile(
    r"(?i)(?:"
    r"(?:>>?|\bset-content\b|\badd-content\b|\bout-file\b|\bnew-item\b|\bcopy-item\b|\bmove-item\b)"
    r"|\b(?:cp|mv|mkdir|touch|tee|install|pip\s+install|npm\s+install)\b"
    r"|\bsed\s+-i\b"
    r"|\bwrite_text\b|\bwrite_bytes\b"
    r"|\bgit\s+(?:checkout|commit|merge|rebase|stash|apply)\b"
    r")"
)

_EXT_PATH_RE = re.compile(r"(?i)(?:[a-z]:\\[^\s'\";|&>]+|(?<!\w)/(?:etc|usr|var|root|home|tmp)/[^\s'\";|&>]+)")


def classify_command_risk(command: str) -> str:
    if _HIGH_RISK_RE.search(command):
        return "high"
    if _MUTATING_RE.search(command):
        return "medium"
    return "low"


def _kill_process_tree(proc: subprocess.Popen[Any], job: Any) -> None:
    if job is not None:
        try:
            job.terminate(1)
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


class StaticToolRouter:
    """Routes the 5 static FoM tool primitives to Wave 1 subsystems."""

    def __init__(
        self,
        root: Path | str,
        store: Any,
        context_mgr: Any,
        *,
        path_guard: Any = None,
        checkpoint_mgr: Any = None,
        memory: Any = None,
        mcp: Any = None,
        skills: Any = None,
        subagent_runner: Any = None,
        session_id: str | None = None,
        approval_fn: Callable[[str, str, str], bool] | None = None,
        approval_mode: str = "manual",
        cancel: threading.Event | None = None,
        model: str | None = None,
        auto_snapshot: bool = False,
    ) -> None:
        self.root = Path(root).resolve()
        self.store = store
        self.context_mgr = context_mgr
        self.path_guard = path_guard
        self.checkpoint_mgr = checkpoint_mgr
        self.memory = memory
        self.mcp = mcp
        self.skills = skills
        self.subagent_runner = subagent_runner
        self.session_id = session_id
        self.approval_fn = approval_fn
        self.approval_mode = str(approval_mode or "manual").lower()
        self.cancel = cancel
        self.model = model
        self.auto_snapshot = bool(auto_snapshot)
        self.why_this_log: list[dict[str, Any]] = []

    def _finish_output(
        self,
        tool_name: str,
        payload: Any,
        *,
        ok: bool = True,
        origin: str = "tool",
    ) -> dict[str, Any]:
        if isinstance(payload, str):
            raw = payload
        else:
            raw = json.dumps(payload, ensure_ascii=False, default=str)
        redacted = redact_text(raw)
        spilled_text, spill_path = self.context_mgr.spill_if_large(tool_name, redacted)
        return {
            "ok": ok,
            "output": spilled_text,
            "spill_path": spill_path,
            "origin": origin,
            "trust_level": int(origin_to_level(origin)),
        }

    def execute(self, tool_name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = dict(arguments or {})
        try:
            if tool_name == "shell":
                return self._tool_shell(args)
            if tool_name == "fom_discover":
                return self._tool_discover(args)
            if tool_name == "fom_invoke":
                return self._tool_invoke(args)
            if tool_name == "fom_context":
                return self._tool_context(args)
            if tool_name == "fom_delegate":
                return self._tool_delegate(args)
            return self._finish_output(
                tool_name,
                {"error": f"Unknown tool: {tool_name}"},
                ok=False,
            )
        except Exception as exc:
            return self._finish_output(
                tool_name,
                {"error": f"{type(exc).__name__}: {exc}"},
                ok=False,
            )

    def _needs_approval(self, risk: str) -> bool:
        if self.approval_mode == "full":
            return False
        if self.approval_mode == "auto":
            return risk == "high"
        # manual mode requires approval for both medium- and high-risk commands
        return risk in ("medium", "high")

    def _tool_shell(self, args: dict[str, Any]) -> dict[str, Any]:
        command = str(args.get("command") or "").strip()
        if not command:
            return self._finish_output("shell", {"error": "command is required"}, ok=False)

        raw_cwd = args.get("cwd")
        if raw_cwd:
            if self.path_guard is not None:
                cwd_path = self.path_guard.assert_read(str(raw_cwd))
            else:
                cwd_path = Path(str(raw_cwd))
                if not cwd_path.is_absolute():
                    cwd_path = (self.root / cwd_path).resolve()
        else:
            cwd_path = self.root

        risk = classify_command_risk(command)
        path_notes: list[str] = []
        if self.path_guard is not None:
            for match in _EXT_PATH_RE.findall(command):
                if not self.path_guard.check_read(match):
                    path_notes.append(f"external path referenced: {match}")

        if self._needs_approval(risk):
            if self.approval_fn is None:
                return self._finish_output(
                    "shell",
                    {
                        "error": (
                            f"Tool execution denied: {risk}-risk command requires approval "
                            "(no approval handler configured)"
                        ),
                        "command": command,
                    },
                    ok=False,
                )
            desc = str(args.get("description") or f"Execute {risk}-risk shell command")
            if path_notes:
                desc += f" ({'; '.join(path_notes[:2])})"
            allowed = self.approval_fn("shell", desc, redact_text(command)[:500])
            if not allowed:
                return self._finish_output(
                    "shell",
                    {"error": "Tool execution denied by approval gate", "command": command},
                    ok=False,
                )

        if self.auto_snapshot and risk in ("medium", "high") and self.checkpoint_mgr is not None:
            try:
                self.checkpoint_mgr.snapshot(label=f"pre-shell:{command[:40]}")
            except Exception:
                pass

        timeout = float(args.get("timeout") or 60.0)
        if timeout <= 0:
            timeout = 60.0
        env = os.environ.copy()
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")

        popen_kwargs: dict[str, Any] = {
            "shell": True,
            "cwd": str(cwd_path),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(command, **popen_kwargs)
        job = attach_subprocess(proc)
        timed_out = False
        cancelled = False
        stdout = ""
        stderr = ""
        try:
            deadline = time.monotonic() + timeout
            while True:
                if self.cancel is not None and self.cancel.is_set():
                    cancelled = True
                    _kill_process_tree(proc, job)
                    stdout, stderr = proc.communicate(timeout=5)
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    timed_out = True
                    _kill_process_tree(proc, job)
                    stdout, stderr = proc.communicate(timeout=5)
                    break
                try:
                    stdout, stderr = proc.communicate(timeout=min(0.15, left))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except Exception:
            _kill_process_tree(proc, job)
            try:
                stdout, stderr = proc.communicate(timeout=3)
            except Exception:
                pass
        finally:
            if job is not None:
                job.close()

        if risk in ("medium", "high") and self.checkpoint_mgr is not None:
            try:
                self.checkpoint_mgr.record_side_effect(
                    kind="shell",
                    target=str(cwd_path),
                    reversible=(risk != "high"),
                    detail=redact_text(command)[:200],
                )
            except Exception:
                pass

        combined = (stdout or "") + (f"\n[stderr]\n{stderr}" if stderr else "")
        rc = proc.returncode if proc.returncode is not None else -1
        ok = (rc == 0) and not timed_out and not cancelled
        if timed_out:
            header = f"[exit={rc} timed_out=true]\n"
        elif cancelled:
            header = f"[exit={rc} cancelled=true]\n"
        else:
            header = f"[exit={rc}]\n"
        if path_notes:
            header += f"[path_guard_advisory: {'; '.join(path_notes)}]\n"
        return self._finish_output("shell", header + combined, ok=ok, origin="tool")

    def _tool_discover(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        kind = str(args.get("kind") or "all").strip().lower()
        limit = max(1, min(30, int(args.get("limit") or 6)))
        items: list[dict[str, Any]] = []

        if kind in ("all", "tools"):
            try:
                for t in catalog.search_tools(self.root, query, limit=limit):
                    items.append(
                        {
                            "kind": "tool",
                            "name": t.get("name"),
                            "summary": str(t.get("summary") or t.get("title") or "")[:180],
                            "origin": "system",
                            "trust_level": int(TrustLevel.LOCAL_VERIFIED),
                        }
                    )
            except Exception:
                pass

        if kind in ("all", "memory") and self.memory is not None:
            try:
                for m in self.memory.search_all(query, limit=limit):
                    items.append(
                        {
                            "kind": "memory",
                            "name": f"{m.get('scope')}:{m.get('key') or m.get('id')}",
                            "summary": str(m.get("content") or "")[:200],
                            "origin": m.get("origin", "model"),
                            "trust_level": int(m.get("trust_level") or origin_to_level(m.get("origin", "model"))),
                            "tainted": bool(m.get("tainted", False)),
                        }
                    )
            except Exception:
                pass

        if kind in ("all", "mcp") and self.mcp is not None:
            try:
                for mt in self.mcp.discover_tools(query, limit=limit):
                    items.append(
                        {
                            "kind": "mcp",
                            "name": f"{mt.get('server')}/{mt.get('name')}",
                            "summary": str(mt.get("description") or "")[:180],
                            "arg_names": mt.get("arg_names", []),
                            "origin": "tool",
                            "trust_level": int(TrustLevel.EXTERNAL_DATA),
                        }
                    )
            except Exception:
                pass

        if kind in ("all", "skills") and self.skills is not None:
            try:
                for sk in self.skills.search_skills(query, limit=limit):
                    items.append(
                        {
                            "kind": "skill",
                            "name": sk.get("name"),
                            "summary": str(sk.get("description") or "")[:180],
                            "scope": sk.get("scope"),
                            "origin": "system",
                            "trust_level": int(TrustLevel.LOCAL_VERIFIED),
                        }
                    )
            except Exception:
                pass

        if kind in ("all", "history"):
            try:
                for h in catalog.search_history(self.root, query, limit=limit):
                    items.append(
                        {
                            "kind": "history",
                            "name": f"history:{h.get('session_id') or h.get('id')}",
                            "summary": str(h.get("content") or "")[:180],
                            "origin": "log",
                            "trust_level": int(TrustLevel.EXTERNAL_DATA),
                        }
                    )
            except Exception:
                pass
            if query and self.store is not None:
                try:
                    hits = self._search_sessions_history(query, limit=limit)
                    items.extend(hits)
                except Exception:
                    pass

        if kind in ("all", "aesthetic") and self.memory is not None:
            try:
                for aes in self.memory.search_aesthetic_samples(query, limit=limit):
                    items.append(
                        {
                            "kind": "aesthetic",
                            "name": aes.get("title"),
                            "summary": f"[{aes.get('polarity')}] {aes.get('reason') or aes.get('context') or ''}"[:180],
                            "asset_ref": aes.get("asset_ref"),
                            "origin": aes.get("origin", "user"),
                            "trust_level": int(origin_to_level(aes.get("origin", "user"))),
                        }
                    )
            except Exception:
                pass

        why = {
            "query": query,
            "kind": kind,
            "matched": len(items),
            "selected": [
                {"kind": it.get("kind"), "name": it.get("name"), "origin": it.get("origin")}
                for it in items[:8]
            ],
        }
        self.why_this_log.append(why)
        if self.store is not None and self.session_id is not None:
            self.store.emit_event(self.session_id, "why_this", why)

        return self._finish_output(
            "fom_discover",
            {"query": query, "kind": kind, "count": len(items), "items": items},
            ok=True,
            origin="system" if all(i.get("origin") in ("system", "user") for i in items) else "tool",
        )

    def _search_sessions_history(self, query: str, limit: int) -> list[dict[str, Any]]:
        conn = self.store._connect()
        try:
            rows = conn.execute(
                "SELECT session_id, seq, role, content_json FROM messages "
                "WHERE content_json LIKE ? ORDER BY seq DESC LIMIT ?",
                (f"%{query}%", int(limit)),
            ).fetchall()
            out = []
            for r in rows:
                out.append(
                    {
                        "kind": "history",
                        "name": f"session:{r['session_id']}#{r['seq']}",
                        "summary": str(r["content_json"])[:180],
                        "origin": "log",
                        "trust_level": int(TrustLevel.EXTERNAL_DATA),
                    }
                )
            return out
        finally:
            conn.close()

    def _tool_invoke(self, args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target") or "").strip().lower()
        name = str(args.get("name") or "").strip()
        call_args = args.get("arguments")
        if not isinstance(call_args, dict):
            call_args = {}

        if target == "mcp":
            if self.mcp is None:
                return self._finish_output("fom_invoke", {"error": "MCPManager unavailable"}, ok=False)
            server = call_args.pop("server", None)
            tool_name = name
            if server is None:
                if "/" in name:
                    server, tool_name = name.split("/", 1)
                elif ":" in name:
                    server, tool_name = name.split(":", 1)
                else:
                    return self._finish_output(
                        "fom_invoke",
                        {"error": "Specify MCP tool as 'server/tool' or pass arguments.server"},
                        ok=False,
                    )
            res = self.mcp.call_tool(str(server), str(tool_name), call_args)
            return self._finish_output("fom_invoke", res, ok=True, origin="tool")

        if target == "skill":
            if self.skills is None:
                return self._finish_output("fom_invoke", {"error": "SkillsLoader unavailable"}, ok=False)
            sk = self.skills.load_skill(name)
            return self._finish_output("fom_invoke", sk, ok=True, origin="system")

        if target == "artifact":
            ver = call_args.get("version")
            info = artifacts.inspect(self.root, name, version=ver)
            return self._finish_output("fom_invoke", info, ok=True, origin="system")

        if target == "db_sql":
            sql = str(call_args.get("sql") or call_args.get("query") or name).strip()
            space = str(call_args.get("space") or "private").strip()
            res = state.db_sql(self.root, sql, space=space)
            return self._finish_output("fom_invoke", res, ok=True, origin="tool")

        return self._finish_output(
            "fom_invoke",
            {"error": f"Unknown invoke target: {target!r}"},
            ok=False,
        )

    def _tool_context(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        sid = self.session_id

        if action == "meter":
            if not sid:
                return self._finish_output("fom_context", {"error": "No active session"}, ok=False)
            sess = self.store.get_session(sid) or {}
            all_msgs = self.store.get_all_messages(sid)
            active = [m for m in all_msgs if not m.get("evicted") and not m.get("compacted")]
            evicted = sum(1 for m in all_msgs if m.get("evicted"))
            compacted = sum(1 for m in all_msgs if m.get("compacted"))
            est = self.context_mgr.estimate_tokens(active, sess.get("system_prompt") or "")
            win = sess.get("context_window")
            util = round(est / win, 4) if win else None
            return self._finish_output(
                "fom_context",
                {
                    "session_id": sid,
                    "context_tokens": est,
                    "context_window": win,
                    "utilization": util,
                    "active_messages": len(active),
                    "evicted_messages": evicted,
                    "compacted_messages": compacted,
                    "spills": len(self.context_mgr.list_spills()),
                },
                ok=True,
                origin="system",
            )

        if action == "read_spill":
            spill_path = str(args.get("spill_path") or "")
            off = int(args.get("offset") or 0)
            lim = int(args.get("limit") or 8_192)
            res = self.context_mgr.read_spill(spill_path, offset=off, limit=lim)
            return self._finish_output("fom_context", res, ok=True, origin="tool")

        if action == "evict":
            seq = int(args.get("message_seq"))
            ok = self.context_mgr.evict_message(sid, seq)
            return self._finish_output("fom_context", {"evicted": ok, "message_seq": seq}, ok=ok, origin="system")

        if action == "compact":
            keep_recent = int(args.get("keep_recent") if args.get("keep_recent") is not None else 6)
            res = self.context_mgr.compact(sid, keep_recent=keep_recent)
            return self._finish_output("fom_context", res, ok=True, origin="system")

        if action == "fork":
            up_to = args.get("up_to_seq")
            new_sess = self.store.fork_session(
                sid,
                up_to_seq=int(up_to) if up_to is not None else None,
                title=args.get("title"),
            )
            return self._finish_output("fom_context", new_sess, ok=True, origin="system")

        if action == "checkpoints":
            if self.checkpoint_mgr is None:
                return self._finish_output("fom_context", {"error": "CheckpointManager unavailable"}, ok=False)
            if args.get("snapshot"):
                snap = self.checkpoint_mgr.snapshot(str(args.get("label") or "manual"))
                return self._finish_output("fom_context", snap, ok=True, origin="system")
            if args.get("checkpoint_id"):
                diff = self.checkpoint_mgr.diff(str(args["checkpoint_id"]))
                return self._finish_output("fom_context", diff, ok=True, origin="system")
            return self._finish_output(
                "fom_context",
                {"checkpoints": self.checkpoint_mgr.list_checkpoints()},
                ok=True,
                origin="system",
            )

        if action == "rollback":
            if self.checkpoint_mgr is None:
                return self._finish_output("fom_context", {"error": "CheckpointManager unavailable"}, ok=False)
            cp_id = str(args.get("checkpoint_id") or "")
            res = self.checkpoint_mgr.rollback(cp_id)
            return self._finish_output("fom_context", res, ok=True, origin="system")

        if action == "side_effects":
            if self.checkpoint_mgr is None:
                return self._finish_output("fom_context", {"error": "CheckpointManager unavailable"}, ok=False)
            lim = int(args.get("limit") or 100)
            return self._finish_output(
                "fom_context",
                {"side_effects": self.checkpoint_mgr.list_side_effects(limit=lim)},
                ok=True,
                origin="system",
            )

        return self._finish_output(
            "fom_context",
            {"error": f"Unknown context action: {action!r}"},
            ok=False,
        )

    def _tool_delegate(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()

        if action == "spawn":
            if self.subagent_runner is None:
                return self._finish_output("fom_delegate", {"error": "SubagentRunner unavailable"}, ok=False)
            target = str(args.get("task_id") or args.get("prompt") or "").strip()
            res = self.subagent_runner.spawn(
                target,
                model=args.get("model"),
                budget_usd=args.get("budget_usd"),
                timeout=float(args.get("timeout") or 180.0),
                isolate_worktree=bool(args.get("isolate_worktree", False)),
                role=str(args.get("role") or "worker"),
            )
            return self._finish_output("fom_delegate", res, ok=True, origin="model")

        if action == "task_list":
            tasks = state.task_list(self.root, status=args.get("status"))
            return self._finish_output("fom_delegate", {"tasks": tasks}, ok=True, origin="system")

        if action == "task_new":
            t = state.task_new(
                self.root,
                title=str(args.get("title") or ""),
                description=str(args.get("description") or ""),
                source_refs=args.get("source_refs"),
                input_version=str(args.get("input_version") or "1"),
                depends_on=args.get("depends_on"),
                verifier_spec=args.get("verifier_spec"),
                budget_usd=args.get("budget_usd"),
            )
            return self._finish_output("fom_delegate", t, ok=True, origin="system")

        if action == "task_claim":
            res = state.task_claim(
                self.root,
                task_id=str(args.get("task_id") or ""),
                owner=args.get("owner"),
                lease_seconds=float(args.get("lease_seconds") or 3600.0),
            )
            return self._finish_output("fom_delegate", res, ok=True, origin="system")

        if action == "task_submit":
            res = state.task_submit(
                self.root,
                task_id=str(args.get("task_id") or ""),
                token=str(args.get("token") or ""),
                handoff=str(args.get("handoff") or ""),
                result=args.get("result"),
                source_refs=args.get("source_refs"),
                input_version=args.get("input_version"),
            )
            return self._finish_output("fom_delegate", res, ok=True, origin="system")

        if action == "task_renew":
            res = state.task_renew(
                self.root,
                task_id=str(args.get("task_id") or ""),
                token=str(args.get("token") or ""),
                extend_seconds=float(args.get("extend_seconds") or 300.0),
            )
            return self._finish_output("fom_delegate", res, ok=True, origin="system")

        if action == "verify":
            if args.get("verifier_spec") is not None:
                return self._finish_output(
                    "fom_delegate",
                    {"error": "model cannot override or inject verifier_spec"},
                    ok=False,
                )
            res = run_verifier(
                self.root,
                task_id=str(args.get("task_id") or ""),
                verifier_spec=None,
                timeout=float(args.get("timeout") or 60.0),
                actor="model",
            )
            return self._finish_output("fom_delegate", res, ok=bool(res.get("passed")), origin="system")

        if action == "handoff_publish":
            res = state.publish_handoff_ref(
                self.root,
                object_name=str(args.get("object_name") or ""),
                read_hint=str(args.get("read_hint") or ""),
                input_version=str(args.get("input_version") or "1"),
                space=str(args.get("space") or "shared"),
                created_by_model=str(args.get("model") or self.model or ""),
                source_refs=args.get("source_refs"),
                status=str(args.get("status") or "active"),
            )
            return self._finish_output("fom_delegate", res, ok=True, origin="system")

        if action == "handoff_list":
            items = state.list_handoff_refs(
                self.root,
                space=str(args.get("space") or "shared"),
                status=args.get("status"),
            )
            return self._finish_output("fom_delegate", {"handoffs": items}, ok=True, origin="system")

        return self._finish_output(
            "fom_delegate",
            {"error": f"Unknown delegate action: {action!r}"},
            ok=False,
        )
