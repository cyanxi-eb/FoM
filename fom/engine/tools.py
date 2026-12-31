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
from fom.runtime.redact import RedactionConfig, load_redaction_settings, redact_text, redact_tool_output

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
            "Invoke an MCP tool, execute an adopted tool artifact ('tool'), inspect an artifact "
            "('artifact'), load a skill, query/propose Lab adaptations ('lab'), or execute "
            "workspace SQL ('db_sql')."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["mcp", "skill", "artifact", "tool", "lab", "db_sql"],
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
    r"(?:(?<![-=])>>?|\bset-content\b|\badd-content\b|\bout-file\b|\bnew-item\b|\bcopy-item\b|\bmove-item\b|\brename-item\b|\bclear-content\b)"
    r"|\b(?:cp|mv|mkdir|touch|tee|install|pip\s+install|npm\s+install)\b"
    r"|\bsed\s+-i\b"
    r"|\bwrite_text\b|\bwrite_bytes\b"
    r"|\b(?:open\s*\([^)\n]*['\"][wax+]|mode\s*=\s*['\"][wax+])"
    r"|\b(?:os\.(?:remove|unlink|rename|replace|mkdir|makedirs|rmdir)|shutil\.(?:rmtree|copy|copy2|copytree|move))\b"
    r"|\.\s*(?:unlink|rmdir|mkdir|rename|replace|touch)\s*\("
    r"|\bfs\.(?:writeFile|appendFile|unlink|rm|mkdir|rename)"
    r"|\bgit\s+(?:add|init|push|checkout|commit|merge|rebase|stash|apply|reset|clean|rm|mv|cherry-pick|revert)\b"
    r")"
)

_SQL_MUTATING_RE = re.compile(
    r"(?i)\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|VACUUM|ATTACH|DETACH|REINDEX|SAVEPOINT|RELEASE|BEGIN|COMMIT|ROLLBACK)\b"
)
_SQL_COMMENT_RE = re.compile(r"(?:/\*[\s\S]*?\*/|--[^\r\n]*)")
_SQL_PRAGMA_READONLY_RE = re.compile(r"(?i)^PRAGMA\s+[A-Za-z_][A-Za-z0-9_.]*(?:\s*\(\s*['\"]?[A-Za-z0-9_.-]+['\"]?\s*\))?\s*$")


def _is_readonly_sql(sql: str) -> bool:
    cleaned = _SQL_COMMENT_RE.sub(" ", str(sql or "")).strip()
    if not cleaned:
        return False
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned or ";" in cleaned:
        return False
    if _SQL_MUTATING_RE.search(cleaned):
        return False
    first_tok = cleaned.split(None, 1)[0].upper()
    if first_tok == "PRAGMA":
        return "=" not in cleaned and bool(_SQL_PRAGMA_READONLY_RE.fullmatch(cleaned))
    return first_tok in ("SELECT", "EXPLAIN", "WITH")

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


def _is_verified_readonly_version(rec: dict[str, Any] | None) -> bool:
    if not isinstance(rec, dict):
        return False
    spec = rec.get("tool_spec")
    ver = rec.get("verification")
    return bool(
        isinstance(spec, dict)
        and spec.get("readonly") is True
        and isinstance(ver, dict)
        and ver.get("ok") is True
        and ver.get("digest") == rec.get("digest")
        and ver.get("readonly") is True
        and ver.get("tool_spec_digest") == artifacts._tool_spec_digest(spec)
    )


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
        sensor: Any = None,
        evolution_mode: str | None = None,
        redaction_session: Any = None,
        redaction_config: Any = None,
        read_only: bool = False,
        workflow_runner: Callable[..., Any] | None = None,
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
        self.sensor = sensor
        self.evolution_mode = evolution_mode
        self.redaction_session = redaction_session
        self.redaction_config = redaction_config
        self.read_only = bool(read_only)
        self.workflow_runner = workflow_runner
        self.why_this_log: list[dict[str, Any]] = []

    def _effective_redaction_config(self) -> Any:
        if self.redaction_config is not None:
            return self.redaction_config
        if self.redaction_session is not None:
            return getattr(self.redaction_session, "config", None)
        try:
            eff = load_redaction_settings(root=self.root).get("effective")
            if isinstance(eff, dict):
                return eff
        except Exception:
            pass
        return RedactionConfig(mode="secrets", reversible=False)

    def _session_trust_context(self) -> tuple[TrustLevel, bool]:
        """Return ``(max_trust_level, session_tainted)`` derived strictly from SessionStore."""
        max_trust = TrustLevel.MODEL_INFERRED
        tainted = False
        if self.store is not None and self.session_id:
            try:
                active_msgs = self.store.get_active_messages(self.session_id)
            except Exception:
                active_msgs = []
            for m in active_msgs:
                origin = str(m.get("origin") or "").strip().lower()
                raw_tl = m.get("trust_level")
                role = str(m.get("role") or "").strip().lower()
                if origin in ("tool", "mcp", "external", "external_data", "web", "log", "document"):
                    tainted = True
                    max_trust = TrustLevel.EXTERNAL_DATA
                    break
                if isinstance(raw_tl, int) and not isinstance(raw_tl, bool) and raw_tl <= int(TrustLevel.EXTERNAL_DATA):
                    tainted = True
                    max_trust = TrustLevel.EXTERNAL_DATA
                    break
                if role == "tool" and origin not in ("system", "verified", "local_verified", "user", "user_explicit"):
                    tainted = True
                    max_trust = TrustLevel.EXTERNAL_DATA
                    break
        return max_trust, tainted

    def _active_session_ids(self) -> set[str]:
        active: set[str] = set()
        if self.session_id:
            active.add(str(self.session_id))
        try:
            from fom.engine import loop as loop_mod

            active.update(loop_mod.get_active_session_ids())
        except Exception:
            pass
        try:
            from fom.engine import service as svc_mod

            active.update(svc_mod.get_active_session_ids())
        except Exception:
            pass
        return active

    def _record_tool_sensor(
        self,
        limb_id: str,
        ok: bool,
        duration_ms: float,
        *,
        spilled: bool = False,
        preview: str = "",
        error: str = "",
        command: str = "",
    ) -> None:
        if self.sensor is None:
            return
        try:
            self.sensor.observe_tool_result(
                limb_id,
                ok=ok,
                duration_ms=duration_ms,
                spilled=spilled,
                preview=preview,
                error=error,
                command=command,
            )
        except Exception:
            pass

    def _finish_output(
        self,
        tool_name: str,
        payload: Any,
        *,
        ok: bool = True,
        origin: str = "tool",
        allow_spill: bool = True,
    ) -> dict[str, Any]:
        is_dict_payload = isinstance(payload, dict)
        if isinstance(payload, str):
            raw = payload
        else:
            raw = json.dumps(payload, ensure_ascii=False, default=str)

        eff_cfg = self._effective_redaction_config()
        redacted, masked_count = redact_tool_output(
            raw,
            session=self.redaction_session,
            config=eff_cfg,
        )
        if masked_count > 0:
            if is_dict_payload:
                try:
                    parsed_obj = json.loads(redacted)
                    if isinstance(parsed_obj, dict):
                        parsed_obj["masked_count"] = masked_count
                        redacted = json.dumps(parsed_obj, ensure_ascii=False, default=str)
                    else:
                        redacted = f"{redacted}\n[fom: masked {masked_count} secret(s)]"
                except ValueError:
                    redacted = f"{redacted}\n[fom: masked {masked_count} secret(s)]"
            else:
                redacted = f"{redacted}\n[fom: masked {masked_count} secret(s)]"

        if allow_spill:
            spilled_text, spill_path = self.context_mgr.spill_if_large(tool_name, redacted)
        else:
            spilled_text, spill_path = redacted, None
        return {
            "ok": ok,
            "output": spilled_text,
            "spill_path": spill_path,
            "origin": origin,
            "trust_level": int(origin_to_level(origin)),
            "masked_count": masked_count,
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
        if self.read_only and risk != "low":
            return self._finish_output(
                "shell",
                {
                    "error": f"Read-only mode active: blocked {risk}-risk shell command",
                    "command": command,
                },
                ok=False,
            )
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
                if self.sensor is not None:
                    try:
                        self.sensor.observe_approval_denied("shell", redact_text(command)[:200])
                    except Exception:
                        pass
                self._record_tool_sensor(
                    "shell",
                    ok=False,
                    duration_ms=0.0,
                    preview="",
                    error="Tool execution denied by approval gate",
                    command=command,
                )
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

        t0 = time.perf_counter()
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
        duration_ms = (time.perf_counter() - t0) * 1000.0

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
        res = self._finish_output("shell", header + combined, ok=ok, origin="tool")
        self._record_tool_sensor(
            "shell",
            ok=ok,
            duration_ms=duration_ms,
            spilled=bool(res["spill_path"]),
            preview=combined[:200],
            error=(stderr[:160] if not ok else ""),
            command=command,
        )
        return res

    def _tool_discover(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        kind = str(args.get("kind") or "all").strip().lower()
        limit = max(1, min(30, int(args.get("limit") or 6)))
        items: list[dict[str, Any]] = []

        if kind in ("all", "tools"):
            try:
                for t in catalog.search_tools(self.root, query, limit=limit):
                    item: dict[str, Any] = {
                        "kind": "tool",
                        "name": t.get("name"),
                        "summary": str(t.get("summary") or t.get("title") or "")[:180],
                        "origin": "system",
                        "trust_level": int(TrustLevel.LOCAL_VERIFIED),
                    }
                    source = str(t.get("source") or "")
                    if source.startswith("artifact:") or t.get("kind") == "artifact":
                        tname = str(t.get("name") or "")
                        try:
                            ainfo = artifacts.inspect(self.root, tname)
                            adopted_ver = ainfo.get("adopted")
                            arec = next(
                                (v for v in ainfo.get("versions", []) if v.get("version") == adopted_ver),
                                None,
                            )
                            if ainfo.get("adopted_usable") and isinstance(arec, dict):
                                spec = arec.get("tool_spec") if isinstance(arec.get("tool_spec"), dict) else {}
                                params = spec.get("parameters") if isinstance(spec.get("parameters"), dict) else {}
                                props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
                                item["runnable"] = True
                                item["invoke_target"] = "tool"
                                item["readonly"] = _is_verified_readonly_version(arec)
                                if props:
                                    item["arg_names"] = list(props.keys())
                        except Exception:
                            pass
                    items.append(item)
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

        if kind in ("all", "vectors") and query:
            try:
                from fom.protocol.vectors import DualVectorStore, resolve_global_home

                ws_vdb = self.root / ".fom" / "vectors.sqlite3"
                gl_vdb = resolve_global_home() / "vectors.sqlite3"
                if kind == "vectors" or ws_vdb.is_file() or gl_vdb.is_file():
                    vstore = DualVectorStore(self.root)
                    vtop = limit if kind == "vectors" else min(limit, 5)
                    for hit in vstore.search(query, scope="both", top_k=vtop):
                        items.append(
                            {
                                "kind": "vector",
                                "id": hit.get("id"),
                                "name": hit.get("title") or hit.get("id"),
                                "scope": hit.get("scope"),
                                "summary": str(hit.get("content") or "")[:200],
                                "score": hit.get("score"),
                                "origin": hit.get("origin", "model"),
                                "trust_level": int(
                                    hit.get("trust_level")
                                    or origin_to_level(hit.get("origin", "model"))
                                ),
                                "tainted": bool(hit.get("tainted", False)),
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

        if self.sensor is not None:
            try:
                self.sensor.observe_discover(query=query, kind=kind, items=items)
            except Exception:
                pass

        return self._finish_output(
            "fom_discover",
            {"query": query, "kind": kind, "count": len(items), "items": items},
            ok=True,
            origin="system" if all(i.get("origin") in ("system", "user") for i in items) else "tool",
        )

    def _search_sessions_history(self, query: str, limit: int) -> list[dict[str, Any]]:
        conn = self.store._get_conn()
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

    def _invoke_adopted_tool(self, name: str, call_args: dict[str, Any]) -> dict[str, Any]:
        if not name:
            return self._finish_output(
                "fom_invoke",
                {"error": "Artifact tool name is required"},
                ok=False,
            )
        try:
            info = artifacts.inspect(self.root, name)
        except Exception as exc:
            return self._finish_output(
                "fom_invoke",
                {"error": f"Artifact tool {name!r} is not adopted, stale, or failed integrity check: {exc}"},
                ok=False,
            )
        if info.get("adopted_usable") is not True:
            return self._finish_output(
                "fom_invoke",
                {"error": f"Artifact tool {name!r} is not adopted, stale, or failed integrity check"},
                ok=False,
            )
        adopted_ver = info.get("adopted")
        arec = next(
            (v for v in info.get("versions", []) if v.get("version") == adopted_ver),
            None,
        )
        if not isinstance(arec, dict):
            return self._finish_output(
                "fom_invoke",
                {"error": f"Artifact tool {name!r} is not adopted, stale, or failed integrity check"},
                ok=False,
            )
        verified_readonly = _is_verified_readonly_version(arec)
        if self.read_only and not verified_readonly:
            return self._finish_output(
                "fom_invoke",
                {
                    "error": f"Read-only mode active: blocked mutating artifact tool {name!r}",
                    "name": name,
                },
                ok=False,
            )
        risk = "low" if verified_readonly else "medium"
        limb_id = f"tool:{name}"

        if self._needs_approval(risk):
            preview = redact_text(json.dumps(call_args, ensure_ascii=False, default=str))[:400]
            if self.approval_fn is None:
                return self._finish_output(
                    "fom_invoke",
                    {
                        "error": (
                            f"Tool execution denied: {risk}-risk artifact tool {name!r} requires approval "
                            "(no approval handler configured)"
                        ),
                        "name": name,
                    },
                    ok=False,
                )
            desc = (
                f"Execute {'readonly ' if verified_readonly else 'mutating '}"
                f"artifact {name}@{arec['version']}"
            )
            allowed = self.approval_fn(limb_id, desc, preview)
            if not allowed:
                if self.sensor is not None:
                    try:
                        self.sensor.observe_approval_denied(limb_id, preview[:200])
                    except Exception:
                        pass
                self._record_tool_sensor(
                    limb_id,
                    ok=False,
                    duration_ms=0.0,
                    preview="",
                    error="Tool execution denied by approval gate",
                )
                return self._finish_output(
                    "fom_invoke",
                    {"error": "Tool execution denied by approval gate", "name": name},
                    ok=False,
                )

        if not verified_readonly and self.auto_snapshot and self.checkpoint_mgr is not None:
            try:
                self.checkpoint_mgr.snapshot(label=f"pre-tool:{name}")
            except Exception:
                pass

        res = artifacts.execute_tool(
            self.root,
            name,
            call_args,
            path_guard=self.path_guard,
            cancel=self.cancel,
        )

        if not verified_readonly and self.checkpoint_mgr is not None:
            try:
                self.checkpoint_mgr.record_side_effect(
                    kind="artifact_tool",
                    target=name,
                    reversible=True,
                    detail=redact_text(json.dumps(call_args, ensure_ascii=False, default=str))[:200],
                )
            except Exception:
                pass

        ok = bool(res.get("ok"))
        out = self._finish_output("fom_invoke", res, ok=ok, origin="tool")
        self._record_tool_sensor(
            limb_id,
            ok=ok,
            duration_ms=float(res.get("duration_ms") or 0.0),
            spilled=bool(out["spill_path"]),
            preview=str(res.get("output") or "")[:200],
            error=(str(res.get("stderr") or "")[:160] if not ok else ""),
        )
        return out

    def _invoke_lab(self, name: str, call_args: dict[str, Any]) -> dict[str, Any]:
        action = name.strip().lower()
        from fom.protocol.proprioception import ProprioceptionStore
        from fom.protocol.reflexes import ReflexRegistry

        if action == "status":
            pstore = ProprioceptionStore(self.root)
            reg = ReflexRegistry(self.root)
            compact_arts = [
                {
                    "name": a.get("name"),
                    "kind": a.get("kind"),
                    "adopted": a.get("adopted"),
                    "adopted_usable": a.get("adopted_usable"),
                    "summary": a.get("summary"),
                }
                for a in artifacts.list_artifacts(self.root)[:25]
            ]
            return self._finish_output(
                "fom_invoke",
                {
                    "host_os": os.name,
                    "evolution_mode": self.evolution_mode,
                    "tool_stats": pstore.get_tool_stats(),
                    "frictions": pstore.cluster_frictions()[:10],
                    "reflexes": reg.list_reflexes()[:20],
                    "artifacts": compact_arts,
                    "lab_actions": {
                        "diagnose": {"arguments": {"query": "<str>", "target_tool": "<optional str>"}},
                        "reflect": {"arguments": {"min_sessions": 1}},
                        "forge_tool": {
                            "builtin_structural_template": {"kind": "structural", "name": "table-outline"},
                            "custom_python_tool": {
                                "name": "<kebab-case-name>",
                                "source_code": "<stdlib python reading os.environ['FOM_TOOL_ARGS'] JSON; or omit and pass source_path>",
                                "source_path": "<optional workspace-relative .py file>",
                                "tool_spec": {
                                    "title": "<short title>",
                                    "summary": "<one-line purpose>",
                                    "when_to_use": "<selection boundary>",
                                    "keywords": "<space-separated zh/en search keywords>",
                                    "readonly": True,
                                    "parameters": {
                                        "type": "object",
                                        "properties": {"path": {"type": "string", "format": "path"}},
                                        "required": ["path"],
                                        "additionalProperties": False,
                                    },
                                    "probes": [
                                        {
                                            "name": "smoke",
                                            "args": {"path": "sample.csv"},
                                            "files": {"sample.csv": "a,b\n1,2\n"},
                                            "expect_ok": True,
                                        }
                                    ],
                                },
                            },
                        },
                    },
                },
                ok=True,
                origin="system",
            )

        if action == "diagnose":
            from fom.protocol.limb import LimbWorkshop

            res = LimbWorkshop(self.root).diagnose(
                query=str(call_args.get("query") or ""),
                target_tool=str(call_args.get("target_tool") or ""),
            )
            return self._finish_output("fom_invoke", res, ok=True, origin="system")

        if action == "reflect":
            from fom.protocol.limb import LimbWorkshop

            res = LimbWorkshop(self.root).reflect(
                min_sessions=int(call_args.get("min_sessions") or 1),
                auto_apply=False,
            )
            return self._finish_output("fom_invoke", res, ok=True, origin="system")

        if action == "forge_tool":
            if self.read_only:
                return self._finish_output(
                    "fom_invoke",
                    {"error": "Read-only mode active: blocked lab forge_tool"},
                    ok=False,
                )
            from fom.protocol.limb import LimbWorkshop

            if str(self.evolution_mode or "").lower() == "off":
                return self._finish_output(
                    "fom_invoke",
                    {"error": "forge_tool disabled when autonomy.evolution='off'"},
                    ok=False,
                )
            is_builtin_template = (
                call_args.get("kind") == "structural"
                or call_args.get("template") == "table-outline"
            )
            if not is_builtin_template:
                tool_name = str(call_args.get("name") or "").strip()
                source_code = call_args.get("source_code")
                source_path = call_args.get("source_path")
                if not source_code and source_path:
                    sp = (
                        self.path_guard.assert_read(str(source_path))
                        if self.path_guard is not None
                        else (self.root / str(source_path)).resolve()
                    )
                    if not sp.is_file():
                        return self._finish_output(
                            "fom_invoke",
                            {"error": f"source_path not found: {source_path!r}"},
                            ok=False,
                        )
                    source_code = sp.read_text(encoding="utf-8")
                tool_spec = call_args.get("tool_spec")
                if not tool_name or not source_code or not isinstance(tool_spec, dict):
                    return self._finish_output(
                        "fom_invoke",
                        {"error": "forge_tool requires name, source_code (or source_path), and tool_spec (dict)"},
                        ok=False,
                    )
            forge_risk = "medium" if is_builtin_template else "high"
            if self._needs_approval(forge_risk):
                if self.approval_fn is None:
                    return self._finish_output(
                        "fom_invoke",
                        {
                            "error": (
                                f"Tool execution denied: forge_tool ({forge_risk}-risk) requires approval "
                                "(no approval handler configured)"
                            )
                        },
                        ok=False,
                    )
                label = str(call_args.get("name") or "table-outline")
                preview = (
                    f"template={label}"
                    if is_builtin_template
                    else f"tool={label}\n{redact_text(str(source_code or ''))[:400]}"
                )
                allowed = self.approval_fn(
                    f"lab:forge_tool:{label}",
                    f"Execute verification probes for {'builtin template' if is_builtin_template else 'model-supplied'} tool {label}",
                    preview,
                )
                if not allowed:
                    if self.sensor is not None:
                        try:
                            self.sensor.observe_approval_denied(f"lab:forge_tool:{label}", preview[:200])
                        except Exception:
                            pass
                    return self._finish_output(
                        "fom_invoke",
                        {"error": "forge_tool execution denied by approval gate"},
                        ok=False,
                    )

            can_auto_adopt = str(self.evolution_mode or "") in ("auto-local", "auto")
            ws = LimbWorkshop(self.root)
            if is_builtin_template:
                res = ws.forge_structural_tool(
                    name=str(call_args.get("name") or "table-outline"),
                    adopt_now=False,
                )
            else:
                res = ws.forge_tool(
                    name=tool_name,
                    source_code=str(source_code),
                    tool_spec=tool_spec,
                    adopt_now=False,
                )
            ver_ok = (
                isinstance(res.get("verification"), dict)
                and res["verification"].get("ok") is True
            )
            is_ro = res.get("readonly") is True
            eval_verdict = (res.get("evaluation") or {}).get("verdict")
            out_payload = dict(res)
            if can_auto_adopt and ver_ok and is_ro and eval_verdict == "adopt_recommended":
                adopt_name = str(res.get("name") or call_args.get("name") or "table-outline")
                adopt_res = artifacts.adopt(
                    self.root,
                    adopt_name,
                    version=res.get("version"),
                    note="auto-adopted by lab",
                )
                out_payload["adopted"] = True
                out_payload["pending_confirmation"] = False
                out_payload["adopt_result"] = adopt_res
            else:
                out_payload["adopted"] = False
                out_payload["pending_confirmation"] = True
            return self._finish_output("fom_invoke", out_payload, ok=True, origin="system")

        return self._finish_output(
            "fom_invoke",
            {"error": f"Unknown lab action: {name!r}"},
            ok=False,
        )

    def _tool_invoke(self, args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target") or "").strip().lower()
        name = str(args.get("name") or "").strip()
        call_args = args.get("arguments")
        if not isinstance(call_args, dict):
            call_args = {}

        if target == "mcp":
            if self.read_only:
                return self._finish_output(
                    "fom_invoke",
                    {"error": "Read-only mode active: blocked MCP tool invocation"},
                    ok=False,
                )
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
            if call_args.get("run") is True or call_args.get("action") == "run":
                run_args = {k: v for k, v in call_args.items() if k not in ("run", "action")}
                return self._invoke_adopted_tool(name, run_args)
            ver = call_args.get("version")
            info = artifacts.inspect(self.root, name, version=ver)
            return self._finish_output("fom_invoke", info, ok=True, origin="system")

        if target == "tool":
            return self._invoke_adopted_tool(name, call_args)

        if target == "lab":
            return self._invoke_lab(name, call_args)

        if target == "db_sql":
            sql = str(call_args.get("sql") or call_args.get("query") or name).strip()
            space = str(call_args.get("space") or "private").strip()
            if self.read_only and not _is_readonly_sql(sql):
                return self._finish_output(
                    "fom_invoke",
                    {"error": "Read-only mode active: blocked mutating or non-readonly SQL statement"},
                    ok=False,
                )
            res = state.db_sql(self.root, sql, space=space)
            return self._finish_output("fom_invoke", res, ok=True, origin="tool")

        if target == "vector":
            from fom.protocol.vectors import dispatch_vector_action

            v_action = name.strip().lower()
            readonly_v_actions = frozenset({"search", "list", "history", "stats", "get_config"})
            destructive_v_actions = frozenset({"delete", "promote", "restore", "set_config"})
            if self.read_only and v_action not in readonly_v_actions:
                return self._finish_output(
                    "fom_invoke",
                    {"error": f"Read-only mode active: blocked mutating vector action {v_action!r}"},
                    ok=False,
                )
            if v_action in destructive_v_actions:
                v_risk = "high" if (v_action == "delete" and bool(call_args.get("hard", False))) else "medium"
                if self._needs_approval(v_risk):
                    preview = redact_text(json.dumps(call_args, ensure_ascii=False, default=str))[:400]
                    if self.approval_fn is None:
                        return self._finish_output(
                            "fom_invoke",
                            {
                                "error": (
                                    f"Tool execution denied: vector {v_action!r} ({v_risk}-risk) requires approval "
                                    "(no approval handler configured)"
                                )
                            },
                            ok=False,
                        )
                    allowed = self.approval_fn(
                        f"vector:{v_action}",
                        f"Execute {v_risk}-risk vector KB action {v_action!r}",
                        preview,
                    )
                    if not allowed:
                        return self._finish_output(
                            "fom_invoke",
                            {"error": f"Vector action {v_action!r} denied by approval gate"},
                            ok=False,
                        )
            # Never trust model-supplied actor/origin/trust_level/tainted to escalate authority.
            actor = f"ai:{self.model}" if self.model else "ai"
            session_cap, session_tainted = self._session_trust_context()
            eff_tainted = bool(session_tainted) or bool(call_args.get("tainted", False))
            eff_trust = TrustLevel.EXTERNAL_DATA if eff_tainted else session_cap
            if "trust_level" in call_args and call_args["trust_level"] is not None:
                req_tl = origin_to_level(call_args["trust_level"])
                eff_trust = min(eff_trust, req_tl)

            safe_args = dict(call_args)
            safe_args.pop("actor", None)
            safe_args["author"] = actor
            if eff_tainted:
                safe_args["tainted"] = True
            else:
                safe_args.pop("tainted", None)
            safe_args["trust_level"] = int(eff_trust)
            if "origin" in safe_args and safe_args["origin"] is not None:
                if origin_to_level(safe_args["origin"]) > eff_trust:
                    safe_args["origin"] = "external" if eff_trust <= TrustLevel.EXTERNAL_DATA else "model"
            elif v_action in ("upsert", "import_file"):
                safe_args["origin"] = "external" if eff_trust <= TrustLevel.EXTERNAL_DATA else "model"

            res = dispatch_vector_action(
                self.root,
                v_action,
                safe_args,
                actor=actor,
                trust_level=eff_trust,
                tainted=eff_tainted,
            )
            return self._finish_output(
                "fom_invoke",
                res,
                ok=True,
                origin="system" if v_action in readonly_v_actions else "model",
            )

        if target == "plugin":
            from fom.protocol.plugins import PluginManager

            p_action = name.strip().lower()
            readonly_p_actions = frozenset({"list", "get", "info"})
            if self.read_only and p_action not in readonly_p_actions:
                return self._finish_output(
                    "fom_invoke",
                    {"error": f"Read-only mode active: blocked mutating plugin action {p_action!r}"},
                    ok=False,
                )
            pm = PluginManager(self.root)
            if p_action == "list":
                res_p: dict[str, Any] = {
                    "plugins": pm.list_plugins(
                        scope=str(call_args.get("scope") or "both"),
                        enabled_only=bool(call_args.get("enabled_only", False)),
                    )
                }
            elif p_action in ("get", "info"):
                pname = str(call_args.get("name") or call_args.get("plugin") or "")
                res_p = {"plugin": pm.get_plugin(pname, scope=call_args.get("scope"))}
            elif p_action in ("enable", "disable", "toggle"):
                if self._needs_approval("medium"):
                    if self.approval_fn is None or not self.approval_fn(
                        f"plugin:{p_action}",
                        f"Change plugin state ({p_action})",
                        str(call_args)[:300],
                    ):
                        return self._finish_output(
                            "fom_invoke",
                            {"error": f"Plugin action {p_action!r} denied by approval gate"},
                            ok=False,
                        )
                pname = str(call_args.get("name") or call_args.get("plugin") or "")
                if p_action == "toggle":
                    cur = pm.get_plugin(pname, scope=call_args.get("scope"))
                    if cur is None:
                        raise KeyError(f"Plugin not found: {pname!r}")
                    new_en = not bool(cur.get("enabled"))
                else:
                    new_en = p_action == "enable"
                res_p = {"plugin": pm.set_enabled(pname, new_en, scope=call_args.get("scope"))}
            else:
                return self._finish_output(
                    "fom_invoke",
                    {"error": f"Unknown plugin action: {p_action!r}"},
                    ok=False,
                )
            return self._finish_output("fom_invoke", res_p, ok=True, origin="system")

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
            orphan_runs = 0
            orphan_tool_calls = 0
            try:
                if hasattr(self.store, "reconcile_orphans"):
                    orep = self.store.reconcile_orphans(
                        active_session_ids=self._active_session_ids(),
                        apply=False,
                    )
                    orphan_runs = int(orep.get("orphaned_runs", 0))
                    orphan_tool_calls = int(orep.get("orphaned_tool_calls", 0))
            except Exception:
                pass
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
                    "orphan_runs": orphan_runs,
                    "orphan_tool_calls": orphan_tool_calls,
                },
                ok=True,
                origin="system",
            )

        if action == "read_spill":
            spill_path = str(args.get("spill_path") or "")
            off = int(args.get("offset") or 0)
            lim = int(args.get("limit") or 8_192)
            raw_mode = bool(args.get("raw", False))
            rkw: dict[str, Any] = {"offset": off, "limit": lim, "raw": raw_mode}
            if args.get("max_bytes") is not None:
                rkw["max_bytes"] = int(args["max_bytes"])
            res = self.context_mgr.read_spill(spill_path, **rkw)
            return self._finish_output("fom_context", res, ok=True, origin="tool", allow_spill=False)

        if action == "orphans":
            do_apply = bool(args.get("apply", False))
            if do_apply and self.read_only:
                return self._finish_output(
                    "fom_context",
                    {"error": "Read-only mode active: blocked orphans(apply=True)"},
                    ok=False,
                )
            active_ids = self._active_session_ids()
            if self.store is not None and hasattr(self.store, "reconcile_orphans"):
                report = self.store.reconcile_orphans(active_session_ids=active_ids, apply=do_apply)
            else:
                from fom.engine.store import SessionStore

                with SessionStore(self.root) as tmp_store:
                    report = tmp_store.reconcile_orphans(active_session_ids=active_ids, apply=do_apply)
            return self._finish_output("fom_context", report, ok=True, origin="system")

        if action == "evict":
            if self.read_only:
                return self._finish_output(
                    "fom_context",
                    {"error": "Read-only mode active: blocked context evict"},
                    ok=False,
                )
            seq = int(args.get("message_seq"))
            ok = self.context_mgr.evict_message(sid, seq)
            return self._finish_output("fom_context", {"evicted": ok, "message_seq": seq}, ok=ok, origin="system")

        if action == "compact":
            if self.read_only:
                return self._finish_output(
                    "fom_context",
                    {"error": "Read-only mode active: blocked context compact"},
                    ok=False,
                )
            keep_recent = int(args.get("keep_recent") if args.get("keep_recent") is not None else 6)
            res = self.context_mgr.compact(sid, keep_recent=keep_recent)
            return self._finish_output("fom_context", res, ok=True, origin="system")

        if action == "fork":
            if self.read_only:
                return self._finish_output(
                    "fom_context",
                    {"error": "Read-only mode active: blocked session fork"},
                    ok=False,
                )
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
                if self.read_only:
                    return self._finish_output(
                        "fom_context",
                        {"error": "Read-only mode active: blocked checkpoint snapshot"},
                        ok=False,
                    )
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
            if self.read_only:
                return self._finish_output(
                    "fom_context",
                    {"error": "Read-only mode active: blocked checkpoint rollback"},
                    ok=False,
                )
            if self.checkpoint_mgr is None:
                return self._finish_output("fom_context", {"error": "CheckpointManager unavailable"}, ok=False)
            cp_id = str(args.get("checkpoint_id") or "")
            res = self.checkpoint_mgr.rollback(cp_id)
            if self.sensor is not None:
                try:
                    self.sensor.observe_rollback(checkpoint_id=cp_id)
                except Exception:
                    pass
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
        if self.read_only and action in (
            "spawn",
            "task_new",
            "task_claim",
            "task_submit",
            "task_renew",
            "verify",
            "handoff_publish",
        ):
            return self._finish_output(
                "fom_delegate",
                {"error": f"Read-only mode active: blocked mutating delegate action {action!r}"},
                ok=False,
            )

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

        if action == "run_workflow":
            if self.read_only:
                return self._finish_output(
                    "fom_delegate",
                    {"error": "Read-only mode active: blocked run_workflow"},
                    ok=False,
                )
            if self._needs_approval("medium"):
                preview = str(args.get("script_path") or args.get("script") or "")[:400]
                if self.approval_fn is None or not self.approval_fn(
                    "fom_delegate:run_workflow",
                    "Execute dynamic Python workflow script",
                    redact_text(preview),
                ):
                    return self._finish_output(
                        "fom_delegate",
                        {"error": "run_workflow denied by approval gate"},
                        ok=False,
                    )
            from fom.orchestrator.workflow import run_workflow_script

            def _default_wf_runner(
                prompt_text: str,
                *,
                role: str | None = None,
                model: str | None = None,
                workspace_path: str | None = None,
                schema: Any = None,
            ) -> dict[str, Any]:
                from fom.engine import service as engine_service

                res_sub = engine_service.execute(
                    root=workspace_path or self.root,
                    prompt=str(prompt_text or ""),
                    model=model or self.model,
                    approval_mode=self.approval_mode,
                    auto_approve_tools=(self.approval_mode == "full"),
                    interactive_approval=False,
                    route_source="workflow",
                )
                usage = res_sub.get("usage") or {}
                return {
                    "text": res_sub.get("text") or "",
                    "ok": res_sub.get("returncode", 1) == 0,
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                    "cached_tokens": int(usage.get("cached_tokens") or 0),
                    "error": res_sub.get("error"),
                }

            wf_args = args.get("args") if isinstance(args.get("args"), dict) else None
            wf_res = run_workflow_script(
                self.root,
                script=args.get("script"),
                script_path=args.get("script_path"),
                args=wf_args,
                agent_runner=self.workflow_runner or _default_wf_runner,
            )
            return self._finish_output(
                "fom_delegate",
                wf_res,
                ok=bool(wf_res.get("ok")),
                origin="model",
            )

        if action == "swarm":
            from fom.orchestrator.swarm import SwarmManager

            subaction = str(args.get("subaction") or args.get("op") or "status").strip().lower()
            if self.read_only and subaction not in ("list", "status", "read_board"):
                return self._finish_output(
                    "fom_delegate",
                    {"error": f"Read-only mode active: blocked mutating swarm action {subaction!r}"},
                    ok=False,
                )
            swarm_id = args.get("swarm_id")
            with SwarmManager(self.root, swarm_id=str(swarm_id) if swarm_id else None) as sw:
                if subaction == "list":
                    sw_res: Any = {"swarms": sw.list_swarms()}
                elif subaction == "create":
                    sw_res = sw.create(
                        title=str(args.get("title") or "Swarm"),
                        goal=str(args.get("goal") or args.get("prompt") or ""),
                    )
                elif subaction == "status":
                    sw_res = sw.status()
                elif subaction == "add_worker":
                    sw_res = sw.add_worker(
                        name=str(args.get("name") or "worker"),
                        brief=str(args.get("brief") or args.get("prompt") or ""),
                        model=str(args.get("model") or self.model or ""),
                        workspace=str(args.get("workspace") or "inherit"),
                        n=int(args.get("n") or 1),
                        tasks=args.get("tasks"),
                    )
                elif subaction == "post":
                    sw_res = sw.post(
                        sender=str(args.get("sender") or "coordinator"),
                        text=str(args.get("text") or args.get("prompt") or ""),
                    )
                elif subaction == "read_board":
                    sw_res = {
                        "posts": sw.read_board(
                            since=int(args.get("since") or 0),
                            limit=int(args.get("limit") or 50),
                        )
                    }
                elif subaction == "kill":
                    sw_res = sw.kill_worker(str(args.get("name") or ""))
                elif subaction == "run":
                    def _default_swarm_runner(member: dict[str, Any], unread: list[dict[str, Any]]) -> str:
                        from fom.engine import service as engine_service

                        board_txt = "\n".join(
                            f"#{p['seq']} [{p['sender']}]: {p['text']}" for p in unread
                        )
                        prompt_txt = (
                            f"You are swarm worker @{member['name']}.\n"
                            f"Brief: {member.get('brief') or ''}\n\n"
                            f"Unread board messages:\n{board_txt}"
                        )
                        res_w = engine_service.execute(
                            root=member.get("workspace_path") or self.root,
                            prompt=prompt_txt,
                            model=member.get("model") or self.model,
                            approval_mode=self.approval_mode,
                            auto_approve_tools=(self.approval_mode == "full"),
                            interactive_approval=False,
                            route_source="swarm",
                        )
                        return str(res_w.get("text") or "")

                    sw_res = sw.run_pending_mentions(
                        self.workflow_runner or _default_swarm_runner,
                        max_rounds=int(args.get("max_rounds") or 4),
                    )
                else:
                    return self._finish_output(
                        "fom_delegate",
                        {"error": f"Unknown swarm subaction: {subaction!r}"},
                        ok=False,
                    )
            return self._finish_output("fom_delegate", sw_res, ok=True, origin="model")

        return self._finish_output(
            "fom_delegate",
            {"error": f"Unknown delegate action: {action!r}"},
            ok=False,
        )
