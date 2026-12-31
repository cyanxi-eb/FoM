"""Dynamic Python Workflow Orchestrator for FoM v1.0.

Backs ``/run-workflow`` and ``fom_delegate(action="run_workflow")``.
Provides pure-stdlib async orchestration primitives (``log``, ``phase``, ``agent``,
``parallel``, ``pipeline``, ``with_budget``, ``tokens_used``) with pluggable
``agent_runner`` callbacks, git worktree isolation via :class:`WorktreeManager`,
output schema validation, and budget enforcement.
"""

from __future__ import annotations

import ast
import asyncio
import contextvars
import inspect
import io
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from fom.orchestrator.worktree import WorktreeManager
from fom.runtime.db import now_iso

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_FENCE_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_ALLOWED_WORKSPACES = frozenset({"inherit", "branch", "share"})
_JSON_SCHEMA_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object", "null"})
_TYPE_NAME_MAP: dict[str, str] = {
    "str": "string",
    "string": "string",
    "int": "integer",
    "integer": "integer",
    "float": "number",
    "number": "number",
    "bool": "boolean",
    "boolean": "boolean",
    "list": "array",
    "array": "array",
    "dict": "object",
    "object": "object",
    "none": "null",
    "null": "null",
}
_PY_TYPE_MAP: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
    type(None): "null",
}


class BudgetExceeded(RuntimeError):
    """Raised when a workflow or ``with_budget`` scope exceeds its limits."""

    def __init__(self, kind: str, limit: Any, actual: Any, message: str | None = None) -> None:
        self.kind = kind
        self.limit = limit
        self.actual = actual
        super().__init__(message or f"Workflow budget exceeded ({kind}: actual={actual} > limit={limit})")


class SchemaValidationError(ValueError):
    """Raised when an agent result does not conform to its declared schema."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        self.errors = list(errors or [message])
        super().__init__(message)


@dataclass
class BudgetScope:
    """Tracks token, agent-call, and wall-clock consumption within a scope."""

    max_tokens: int | None = None
    max_agents: int | None = None
    max_seconds: float | None = None
    started_at: float = field(default_factory=time.monotonic)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    total_tokens: int = 0
    agents_used: int = 0

    def tokens_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "total_tokens": self.total_tokens,
        }


def _check_json_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _normalize_expected_types(spec: Any) -> list[str]:
    if isinstance(spec, str):
        mapped = _TYPE_NAME_MAP.get(spec.strip().lower())
        return [mapped] if mapped else []
    if isinstance(spec, type):
        mapped = _PY_TYPE_MAP.get(spec)
        return [mapped] if mapped else []
    if isinstance(spec, (tuple, list)):
        out: list[str] = []
        for item in spec:
            out.extend(_normalize_expected_types(item))
        return out
    return []


def _is_json_schema_dict(schema: dict[str, Any]) -> bool:
    if not isinstance(schema, dict):
        return False
    if "type" in schema and isinstance(schema["type"], (str, list)):
        t = schema["type"]
        if isinstance(t, str) and t.lower() in _JSON_SCHEMA_TYPES:
            return True
        if isinstance(t, list) and all(isinstance(x, str) and x.lower() in _JSON_SCHEMA_TYPES for x in t):
            return True
    if "properties" in schema and isinstance(schema["properties"], dict):
        return True
    if "required" in schema and isinstance(schema["required"], list):
        return True
    return False


def _validate_value(value: Any, schema: Any, path: str = "$") -> list[str]:
    errors: list[str] = []
    if schema is None:
        return errors

    if isinstance(schema, (str, type, tuple)):
        expected = _normalize_expected_types(schema)
        if expected and not any(_check_json_type(value, t) for t in expected):
            errors.append(f"{path}: expected {'|'.join(expected)}, got {type(value).__name__}")
        return errors

    if not isinstance(schema, dict):
        return errors

    if _is_json_schema_dict(schema):
        raw_type = schema.get("type")
        if raw_type is not None:
            expected = _normalize_expected_types(raw_type)
            if expected and not any(_check_json_type(value, t) for t in expected):
                errors.append(f"{path}: expected {'|'.join(expected)}, got {type(value).__name__}")
                return errors

        if "enum" in schema and isinstance(schema["enum"], list):
            if value not in schema["enum"]:
                errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")

        if isinstance(value, dict):
            req = schema.get("required") or []
            for key in req:
                if key not in value:
                    errors.append(f"{path}.{key}: missing required key")
            props = schema.get("properties") or {}
            if isinstance(props, dict):
                for key, sub_schema in props.items():
                    if key in value:
                        errors.extend(_validate_value(value[key], sub_schema, f"{path}.{key}"))
            if schema.get("additionalProperties") is False and isinstance(props, dict):
                for key in value:
                    if key not in props:
                        errors.append(f"{path}.{key}: unexpected additional property")
        elif isinstance(value, list) and "items" in schema:
            item_schema = schema["items"]
            for idx, item in enumerate(value):
                errors.extend(_validate_value(item, item_schema, f"{path}[{idx}]"))
        return errors

    # Shorthand dict schema: {"key": int, "name": str, ...}
    if not isinstance(value, dict):
        errors.append(f"{path}: expected object, got {type(value).__name__}")
        return errors
    for key, sub_spec in schema.items():
        if key not in value:
            # Allow missing key only if None is explicitly permitted in a tuple spec
            allowed = _normalize_expected_types(sub_spec)
            if "null" not in allowed:
                errors.append(f"{path}.{key}: missing required key")
            continue
        errors.extend(_validate_value(value[key], sub_spec, f"{path}.{key}"))
    return errors


def _try_parse_json_text(text: str) -> tuple[bool, Any]:
    raw = str(text or "").strip()
    if not raw:
        return False, None
    candidates = [raw]
    m = _FENCE_JSON_RE.search(raw)
    if m:
        candidates.insert(0, m.group(1).strip())
    for cand in candidates:
        try:
            return True, json.loads(cand)
        except ValueError:
            continue
    return False, None


def validate_against_schema(result: Any, schema: Any) -> Any:
    """Validate an agent result against *schema* (JSON Schema or shorthand mapping).

    Supports envelope dicts returned by ``agent_runner`` (e.g. ``{"data": {...}, "tokens": 50}``
    or ``{"text": "{...}", "tokens": 50}``) as well as direct payloads.
    Raises :class:`SchemaValidationError` on failure.
    """
    if schema is None:
        return result

    schema_obj: Any = schema
    if isinstance(schema, str) and schema.strip().startswith("{"):
        try:
            schema_obj = json.loads(schema)
        except ValueError:
            schema_obj = schema

    # If the schema expects a non-object primitive (e.g. {"type": "string"}) and result is a runner dict
    expected_top = (
        _normalize_expected_types(schema_obj.get("type"))
        if isinstance(schema_obj, dict) and _is_json_schema_dict(schema_obj)
        else _normalize_expected_types(schema_obj)
    )
    if expected_top and "object" not in expected_top and isinstance(result, dict):
        if "data" in result:
            errs = _validate_value(result["data"], schema_obj)
            if not errs:
                return result
        if "text" in result:
            errs = _validate_value(result["text"], schema_obj)
            if not errs:
                return result

    # Direct validation first
    direct_errs = _validate_value(result, schema_obj)
    if not direct_errs:
        return result

    # Check common envelope keys ("data", "output") if result is a dict
    if isinstance(result, dict):
        for env_key in ("data", "output"):
            if env_key in result and result[env_key] is not None:
                env_errs = _validate_value(result[env_key], schema_obj)
                if not env_errs:
                    return result
        if isinstance(result.get("text"), str):
            ok_json, parsed = _try_parse_json_text(result["text"])
            if ok_json:
                parsed_errs = _validate_value(parsed, schema_obj)
                if not parsed_errs:
                    result["data"] = parsed
                    return result
                direct_errs = parsed_errs

    raise SchemaValidationError(
        "Agent output failed schema validation: " + "; ".join(direct_errs),
        errors=direct_errs,
    )


def _extract_token_counts(result: Any) -> tuple[int, int, int, int]:
    if not isinstance(result, dict):
        return (0, 0, 0, 0)
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    in_tok = int(
        result.get("input_tokens")
        or usage.get("input_tokens")
        or usage.get("prompt_tokens")
        or 0
    )
    out_tok = int(
        result.get("output_tokens")
        or usage.get("output_tokens")
        or usage.get("completion_tokens")
        or 0
    )
    cache_tok = int(
        result.get("cache_read_tokens")
        or usage.get("cache_read_tokens")
        or 0
    )
    total_tok = int(
        result.get("tokens")
        or result.get("total_tokens")
        or usage.get("total_tokens")
        or 0
    )
    if total_tok == 0 and (in_tok + out_tok) > 0:
        total_tok = in_tok + out_tok
    elif total_tok > 0 and in_tok == 0 and out_tok == 0:
        out_tok = total_tok
    return (in_tok, out_tok, cache_tok, total_tok)


class _PhaseHandle:
    """Dual sync/async context manager (also works as a standalone ``phase(name)`` call)."""

    def __init__(self, ctx: "WorkflowContext", name: str) -> None:
        self._ctx = ctx
        self.name = str(name or "phase")
        self._started_at = time.monotonic()
        self._entry: dict[str, Any] = {
            "name": self.name,
            "started_at": now_iso(),
            "ended_at": None,
            "duration_ms": None,
            "status": "active",
        }
        self._prev_phase: str | None = ctx._current_phase
        self._closed = False
        ctx._start_phase(self)

    def _finish(self, exc_type: Any = None) -> None:
        if self._closed:
            return
        self._closed = True
        dur_ms = round((time.monotonic() - self._started_at) * 1000.0, 2)
        self._entry["ended_at"] = now_iso()
        self._entry["duration_ms"] = dur_ms
        self._entry["status"] = "error" if exc_type is not None else "ok"
        self._ctx._end_phase(self)

    def __enter__(self) -> "_PhaseHandle":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self._finish(exc_type)
        return False

    async def __aenter__(self) -> "_PhaseHandle":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self._finish(exc_type)
        return False


class _AgentHandle:
    """Lazy awaitable agent handle supporting one-shot ``await agent(...)`` and multi-turn ``await a(prompt)``."""

    def __init__(
        self,
        ctx: "WorkflowContext",
        prompt: str | None,
        *,
        schema: Any = None,
        role: str | None = None,
        workspace: str = "inherit",
        model: str | None = None,
    ) -> None:
        self._ctx = ctx
        self.prompt = prompt
        self.schema = schema
        self.role = role
        self.workspace = workspace
        self.model = model
        self._ran_once = False
        self._cached_result: Any = None
        self._history: list[dict[str, Any]] = []
        self._tokens = BudgetScope()

    def tokens_dict(self) -> dict[str, int]:
        return self._tokens.tokens_dict()

    async def _run_once(self) -> Any:
        if self._ran_once:
            return self._cached_result
        res = await self._ctx._execute_agent(
            str(self.prompt or ""),
            schema=self.schema,
            role=self.role,
            workspace=self.workspace,
            model=self.model,
            token_sink=self._tokens,
        )
        self._ran_once = True
        self._cached_result = res
        return res

    def __await__(self):
        return self._run_once().__await__()

    def __call__(self, prompt: str, *, schema: Any = None) -> Awaitable[Any]:
        effective_schema = schema if schema is not None else self.schema
        prefix = f"{self.prompt}\n\n" if (self.prompt and not self._history) else ""
        full_prompt = f"{prefix}{prompt}"

        async def _turn() -> Any:
            res = await self._ctx._execute_agent(
                full_prompt,
                schema=effective_schema,
                role=self.role,
                workspace=self.workspace,
                model=self.model,
                token_sink=self._tokens,
            )
            self._history.append({"prompt": prompt, "result": res})
            return res

        return _turn()


class WorkflowContext:
    """Execution context and primitive provider for dynamic Python workflows."""

    def __init__(
        self,
        workspace_root: Path | str,
        *,
        agent_runner: Callable[..., Any] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        args: dict[str, Any] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.agent_runner = agent_runner
        self.on_event = on_event
        self.args: dict[str, Any] = dict(args or {})
        self.worktrees = WorktreeManager(self.workspace_root)

        self.logs: list[str] = []
        self.phases: list[dict[str, Any]] = []
        self.agent_runs: list[dict[str, Any]] = []
        self._current_phase: str | None = None
        self._active_phase_handles: list[_PhaseHandle] = []
        self._lock = threading.Lock()
        self._root_scope = BudgetScope()
        self._budget_scopes: contextvars.ContextVar[tuple[BudgetScope, ...]] = contextvars.ContextVar(
            f"fom_workflow_scopes_{uuid.uuid4().hex[:8]}",
            default=(),
        )

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                pass

    def _start_phase(self, handle: _PhaseHandle) -> None:
        with self._lock:
            self.phases.append(handle._entry)
            self._current_phase = handle.name
            self._active_phase_handles.append(handle)
        self._emit({"type": "phase_start", "phase": handle.name, "at": handle._entry["started_at"]})

    def _end_phase(self, handle: _PhaseHandle) -> None:
        with self._lock:
            if handle in self._active_phase_handles:
                self._active_phase_handles.remove(handle)
            self._current_phase = (
                self._active_phase_handles[-1].name
                if self._active_phase_handles
                else handle._prev_phase
            )
        self._emit(
            {
                "type": "phase_end",
                "phase": handle.name,
                "duration_ms": handle._entry["duration_ms"],
                "status": handle._entry["status"],
                "at": handle._entry["ended_at"],
            }
        )

    def _close_open_phases(self) -> None:
        with self._lock:
            remaining = list(reversed(self._active_phase_handles))
        for handle in remaining:
            handle._finish()

    def log(self, *args: Any) -> str:
        """Append a formatted log line to the workflow log buffer."""
        line = " ".join(str(a) for a in args)
        with self._lock:
            self.logs.append(line)
            cur_phase = self._current_phase
        self._emit({"type": "log", "message": line, "phase": cur_phase, "at": now_iso()})
        return line

    def phase(self, name: str) -> _PhaseHandle:
        """Start a named phase (usable standalone or via ``with`` / ``async with``)."""
        return _PhaseHandle(self, name)

    def agent(
        self,
        prompt: str | None = None,
        *,
        schema: Any = None,
        role: str | None = None,
        workspace: str = "inherit",
        model: str | None = None,
    ) -> _AgentHandle:
        """Define a lazy awaitable agent call."""
        ws = str(workspace or "inherit").strip().lower()
        if ws not in _ALLOWED_WORKSPACES:
            raise ValueError(
                f"invalid workspace mode {workspace!r}; expected one of {sorted(_ALLOWED_WORKSPACES)}"
            )
        return _AgentHandle(
            self,
            prompt,
            schema=schema,
            role=role,
            workspace=ws,
            model=model,
        )

    def tokens_used(self, target: Any = None) -> dict[str, int]:
        """Return token usage dict for the workflow, an agent handle, or a budget scope."""
        if isinstance(target, BudgetScope):
            return target.tokens_dict()
        if isinstance(target, _AgentHandle):
            return target.tokens_dict()
        with self._lock:
            return self._root_scope.tokens_dict()

    @property
    def total_tokens(self) -> int:
        with self._lock:
            return self._root_scope.total_tokens

    @property
    def agents_used(self) -> int:
        with self._lock:
            return self._root_scope.agents_used

    def _check_and_reserve_budgets(self, scopes: tuple[BudgetScope, ...]) -> None:
        now_m = time.monotonic()
        with self._lock:
            for scope in scopes:
                if scope.max_seconds is not None:
                    elapsed = now_m - scope.started_at
                    if elapsed >= scope.max_seconds:
                        raise BudgetExceeded("max_seconds", scope.max_seconds, round(elapsed, 4))
                if scope.max_agents is not None and (scope.agents_used + 1) > scope.max_agents:
                    raise BudgetExceeded("max_agents", scope.max_agents, scope.agents_used + 1)
                if scope.max_tokens is not None and scope.total_tokens >= scope.max_tokens:
                    raise BudgetExceeded("max_tokens", scope.max_tokens, scope.total_tokens)
            self._root_scope.agents_used += 1
            for scope in scopes:
                scope.agents_used += 1

    def _record_tokens(
        self,
        scopes: tuple[BudgetScope, ...],
        token_sink: BudgetScope | None,
        counts: tuple[int, int, int, int],
    ) -> None:
        in_tok, out_tok, cache_tok, total_tok = counts
        with self._lock:
            targets = [self._root_scope, *scopes]
            if token_sink is not None:
                targets.append(token_sink)
            for sc in targets:
                sc.input_tokens += in_tok
                sc.output_tokens += out_tok
                sc.cache_read_tokens += cache_tok
                sc.total_tokens += total_tok
            for scope in scopes:
                if scope.max_tokens is not None and scope.total_tokens > scope.max_tokens:
                    raise BudgetExceeded("max_tokens", scope.max_tokens, scope.total_tokens)

    async def _execute_agent(
        self,
        prompt: str,
        *,
        schema: Any = None,
        role: str | None = None,
        workspace: str = "inherit",
        model: str | None = None,
        token_sink: BudgetScope | None = None,
    ) -> Any:
        if self.agent_runner is None:
            raise RuntimeError("agent_runner is not configured")

        scopes = self._budget_scopes.get()
        self._check_and_reserve_budgets(scopes)

        started_m = time.monotonic()
        safe_role = _SAFE_ID_RE.sub("-", str(role or "agent")).strip("-")[:24] or "agent"
        worker_id = f"wf-{safe_role}-{uuid.uuid4().hex[:8]}"

        worktree_info: dict[str, Any] | None = None
        workspace_path = str(self.workspace_root)
        if workspace in ("branch", "share"):
            if self.worktrees._is_git_repo():
                worktree_info = self.worktrees.allocate(worker_id, mode="auto")
                workspace_path = worktree_info["path"]

        run_record: dict[str, Any] = {
            "worker_id": worker_id,
            "role": role,
            "model": model,
            "workspace": workspace,
            "workspace_path": workspace_path,
            "phase": self._current_phase,
            "started_at": now_iso(),
            "status": "running",
        }
        self._emit({"type": "agent_start", **run_record})

        try:
            if inspect.iscoroutinefunction(self.agent_runner):
                raw_result = await self.agent_runner(
                    prompt,
                    role=role,
                    model=model,
                    workspace_path=workspace_path,
                    schema=schema,
                )
            else:
                raw_result = await asyncio.to_thread(
                    self.agent_runner,
                    prompt,
                    role=role,
                    model=model,
                    workspace_path=workspace_path,
                    schema=schema,
                )
                if inspect.isawaitable(raw_result):
                    raw_result = await raw_result

            counts = _extract_token_counts(raw_result)
            self._record_tokens(scopes, token_sink, counts)

            validated = validate_against_schema(raw_result, schema)

            run_record["status"] = "ok"
            run_record["tokens"] = counts[3]
            run_record["duration_ms"] = round((time.monotonic() - started_m) * 1000.0, 2)
            run_record["ended_at"] = now_iso()
            with self._lock:
                self.agent_runs.append(run_record)
            self._emit({"type": "agent_end", **run_record})
            return validated
        except Exception as exc:
            run_record["status"] = "error"
            run_record["error"] = str(exc)
            run_record["duration_ms"] = round((time.monotonic() - started_m) * 1000.0, 2)
            run_record["ended_at"] = now_iso()
            with self._lock:
                self.agent_runs.append(run_record)
            self._emit({"type": "agent_end", **run_record})
            raise
        finally:
            if worktree_info is not None:
                try:
                    self.worktrees.release(worker_id, keep=False)
                except Exception:
                    pass

    async def parallel(
        self,
        items: Any,
        fn: Callable[[Any], Any],
        *,
        max_concurrency: int = 4,
    ) -> list[Any]:
        """Execute ``fn(item)`` concurrently up to *max_concurrency*, preserving order."""
        item_list = list(items)
        if not item_list:
            return []
        limit = max(1, int(max_concurrency))
        sem = asyncio.Semaphore(limit)
        results: list[Any] = [None] * len(item_list)

        async def _worker(idx: int, item: Any) -> None:
            async with sem:
                out = fn(item)
                if inspect.isawaitable(out):
                    out = await out
                results[idx] = out

        tasks = [asyncio.create_task(_worker(i, item)) for i, item in enumerate(item_list)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return results

    async def pipeline(
        self,
        items: Any,
        fn: Callable[[Any], Any],
    ) -> list[Any]:
        """Execute ``fn(item)`` sequentially in item order."""
        results: list[Any] = []
        for item in items:
            out = fn(item)
            if inspect.isawaitable(out):
                out = await out
            results.append(out)
        return results

    async def with_budget(
        self,
        awaitable: Any,
        *,
        max_tokens: int | None = None,
        max_agents: int | None = None,
        max_seconds: float | None = None,
    ) -> Any:
        """Run an awaitable (or callable returning an awaitable) under budget constraints."""
        scope = BudgetScope(
            max_tokens=int(max_tokens) if max_tokens is not None else None,
            max_agents=int(max_agents) if max_agents is not None else None,
            max_seconds=float(max_seconds) if max_seconds is not None else None,
        )
        prev = self._budget_scopes.get()
        token = self._budget_scopes.set(prev + (scope,))
        try:
            target = awaitable
            if callable(target) and not inspect.isawaitable(target):
                sig = inspect.signature(target)
                pos_params = [
                    p
                    for p in sig.parameters.values()
                    if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
                ]
                has_varargs = any(p.kind == p.VAR_POSITIONAL for p in sig.parameters.values())
                if len(pos_params) >= 1 or has_varargs:
                    target = target(scope)
                else:
                    target = target()

            if not inspect.isawaitable(target):
                return target

            if scope.max_seconds is not None:
                try:
                    return await asyncio.wait_for(target, timeout=scope.max_seconds)
                except (asyncio.TimeoutError, TimeoutError):
                    elapsed = round(time.monotonic() - scope.started_at, 4)
                    raise BudgetExceeded("max_seconds", scope.max_seconds, elapsed) from None
            return await target
        finally:
            self._budget_scopes.reset(token)

    def build_globals(self, stdout_buf: io.StringIO | None = None) -> dict[str, Any]:
        """Build the script execution namespace exposing all workflow primitives."""
        ns: dict[str, Any] = {
            "__name__": "__fom_workflow__",
            "ctx": self,
            "args": dict(self.args),
            "WORKSPACE": str(self.workspace_root),
            "WORKSPACES": (str(self.workspace_root),),
            "log": self.log,
            "phase": self.phase,
            "agent": self.agent,
            "parallel": self.parallel,
            "pipeline": self.pipeline,
            "with_budget": self.with_budget,
            "tokens_used": self.tokens_used,
            "BudgetExceeded": BudgetExceeded,
            "SchemaValidationError": SchemaValidationError,
        }
        if stdout_buf is not None:
            def _wf_print(*p_args: Any, sep: str = " ", end: str = "\n", **_: Any) -> None:
                text = sep.join(str(a) for a in p_args) + end
                stdout_buf.write(text)
                self._emit({"type": "stdout", "text": text, "at": now_iso()})

            ns["print"] = _wf_print
        return ns


async def _exec_workflow_async(
    ctx: WorkflowContext,
    source: str,
    filename: str,
) -> tuple[Any, str]:
    stdout_buf = io.StringIO()
    ns = ctx.build_globals(stdout_buf=stdout_buf)
    code = compile(source, filename, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    top_res = eval(code, ns)  # noqa: S307 - intentional workflow script execution
    if inspect.isawaitable(top_res):
        await top_res

    result: Any = None
    main_fn = ns.get("main")
    if callable(main_fn):
        sig = inspect.signature(main_fn)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        if len(pos_params) >= 1:
            result = main_fn(ns["args"])
        else:
            result = main_fn()
        if inspect.isawaitable(result):
            result = await result
    elif "result" in ns:
        result = ns["result"]
    return result, stdout_buf.getvalue()


def _run_coro_sync(coro: Awaitable[Any]) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    # Already inside a running event loop; run in a dedicated thread cleanly.
    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def run_workflow_script(
    workspace_root: Path | str,
    *,
    script: str | None = None,
    script_path: str | None = None,
    args: dict[str, Any] | None = None,
    agent_runner: Callable[..., Any] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Execute a dynamic Python workflow script inside *workspace_root*."""
    if bool(script is not None) == bool(script_path is not None):
        raise ValueError("Specify exactly one of 'script' or 'script_path'")

    root = Path(workspace_root).resolve()
    if script_path is not None:
        p = Path(script_path)
        if not p.is_absolute():
            p = (root / p).resolve()
        source = p.read_text(encoding="utf-8")
        filename = str(p)
    else:
        source = str(script or "")
        filename = "<fom-workflow>"

    ctx = WorkflowContext(
        root,
        agent_runner=agent_runner,
        on_event=on_event,
        args=args,
    )
    started = time.monotonic()
    ok = True
    result: Any = None
    output = ""
    error: str | None = None
    error_type: str | None = None

    try:
        result, output = _run_coro_sync(_exec_workflow_async(ctx, source, filename))
    except Exception as exc:
        ok = False
        error = str(exc)
        error_type = type(exc).__name__
        if raise_on_error:
            raise
    finally:
        ctx._close_open_phases()

    tokens = ctx.tokens_used()
    return {
        "ok": ok,
        "result": result,
        "logs": list(ctx.logs),
        "output": output,
        "phases": list(ctx.phases),
        "agents": list(ctx.agent_runs),
        "tokens": tokens,
        "tokens_used": tokens["total_tokens"],
        "agents_used": ctx.agents_used,
        "duration_ms": round((time.monotonic() - started) * 1000.0, 2),
        "error": error,
        "error_type": error_type,
    }


__all__ = [
    "BudgetExceeded",
    "BudgetScope",
    "SchemaValidationError",
    "WorkflowContext",
    "run_workflow_script",
    "validate_against_schema",
]
