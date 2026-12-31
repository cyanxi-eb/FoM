"""High-level native engine service entrypoint and active session control helpers."""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fom import magpie as magpie_mod
from fom import policy
from fom.engine.context import STATIC_SYSTEM_PROMPT, ContextManager
from fom.engine.gateway import gateway_status
from fom.engine.hooks import HOOK_EVENTS, HookManager
from fom.engine.loop import AgentLoop, get_active_session_ids as _loop_active_session_ids
from fom.engine.providers import ProviderClient
from fom.engine.registry import ProviderRegistry, read_spine_config
from fom.engine.router import ModelRouter
from fom.engine.slash import resolve_slash_command
from fom.engine.store import SessionStore
from fom.engine.tools import StaticToolRouter
from fom.engine.usage_ledger import UsageLedger
from fom.orchestrator import SubagentRunner
from fom.protocol import LayeredMemory, MCPManager, SkillsLoader
from fom.protocol.proprioception import ProprioceptionStore, SessionSensor
from fom.protocol.reflexes import ReflexRegistry
from fom.runtime.budget import BudgetTracker, DoomLoopDetector
from fom.runtime.checkpoint import CheckpointManager
from fom.runtime.guard import PathGuard, is_local_model
from fom.runtime.redact import RedactionSession, load_redaction_settings

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_QUEUES: dict[str, queue.Queue] = {}
_ACTIVE_LOOPS: dict[str, AgentLoop] = {}


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _write_run_record(root: Path, run_id: str, record: dict[str, Any]) -> str:
    import json

    runs_dir = root / ".fom" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / f"{run_id}.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)
    return f".fom/runs/{run_id}.json"


def get_active_session_ids() -> set[str]:
    """Return session IDs currently executing in this process."""
    with _ACTIVE_LOCK:
        active = set(_ACTIVE_LOOPS.keys())
    active.update(_loop_active_session_ids())
    return active


def reconcile_workspace_orphans(root: Path | str, *, apply: bool = True) -> dict[str, Any]:
    """Reconcile non-active orphaned runs and tool calls for *root*."""
    root_path = Path(root).resolve()
    sessions_db = root_path / ".fom" / "sessions.sqlite3"
    if not sessions_db.is_file():
        return {"orphaned_runs": 0, "orphaned_tool_calls": 0, "repaired": 0, "details": []}
    with SessionStore(root_path) as store:
        return store.reconcile_orphans(active_session_ids=get_active_session_ids(), apply=apply)


def resolve_slash(
    root: Path | str,
    text: str,
    *,
    global_home: Path | str | None = None,
) -> dict[str, Any]:
    """Resolve a ``/command`` input against built-ins and installed workspace/global skills."""
    return resolve_slash_command(
        Path(root).resolve(),
        text,
        global_home=global_home,
    )


def submit_steering(
    session_id: str,
    text: str,
    images: list[Any] | None = None,
) -> bool:
    """Inject a live steering instruction into a running session."""
    with _ACTIVE_LOCK:
        q = _ACTIVE_QUEUES.get(session_id)
    if q is None:
        return False
    if images:
        q.put({"text": text, "images": images})
    else:
        q.put(text)
    return True


def resolve_approval(root: Path | str, approval_id: str, decision: str) -> dict[str, Any]:
    """Resolve an in-flight tool approval request stored in sessions.sqlite3."""
    with SessionStore(root) as store:
        return store.resolve_approval(approval_id, decision)


def list_events(
    root: Path | str,
    cursor: int = 0,
    session_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    with SessionStore(root) as store:
        return store.events_since(cursor=cursor, session_id=session_id, limit=limit)


def get_session(root: Path | str, session_id: str) -> dict[str, Any] | None:
    with SessionStore(root) as store:
        return store.get_session(session_id)


def list_sessions(root: Path | str, limit: int = 50) -> list[dict[str, Any]]:
    with SessionStore(root) as store:
        return store.list_sessions(limit=limit)


def execute(
    root: Path | str,
    prompt: str,
    model: str | None = None,
    session_id: str | None = None,
    magpie: bool = True,
    provider: str | None = None,
    api_base: str | None = None,
    api_key: str | None = None,
    approval_mode: str = "manual",
    remote_data: bool = True,
    max_usd: float | None = None,
    max_tokens: int | None = None,
    timeout: float = 360,
    on_event: Callable[[dict[str, Any]], Any] | None = None,
    cancel: threading.Event | None = None,
    steering_queue: queue.Queue | None = None,
    images: list[Any] | None = None,
    record_path: str | Path | None = None,
    replay_path: str | Path | None = None,
    auto_approve_tools: bool = False,
    *,
    pricing: dict[str, Any] | None = None,
    context_window: int | None = None,
    local_prefixes: list[str] | None = None,
    reasoning_effort: str | None = None,
    max_turns: int = 24,
    doom_loop_window: int = 4,
    hooks: HookManager | None = None,
    interactive_approval: bool = True,
    reuse_last_user: bool = False,
    route_source: str = "native",
    read_only: bool = False,
    ephemeral: bool = False,
    on_reasoning_delta: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Run a prompt via the native FoM agent loop and return a host-compatible result dict."""
    root_path = Path(root).resolve()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    started = _now_iso()
    t0 = time.monotonic()

    # Load policy to apply hardening ceilings (never loosens caller constraints).
    # Fail-closed: any policy parse or validation error blocks execution immediately.
    try:
        cfg = policy.resolve(root_path)
    except Exception as exc:
        result = {
            "run_id": run_id,
            "session_id": session_id,
            "text": "",
            "returncode": 1,
            "host": "native",
            "model": model or "",
            "usage": None,
            "status": "blocked",
            "timed_out": False,
            "idle_expired": False,
            "duration_s": round(time.monotonic() - t0, 3),
            "error": f"Policy error: {exc}",
            "why_this": [],
            "route_id": None,
            "route_ids": [],
            "redactions_count": 0,
        }
        run_file = _write_run_record(
            root_path,
            run_id,
            {
                **result,
                "started_at": started,
                "finished_at": _now_iso(),
                "magpie": bool(magpie),
                "provider": provider or "",
                "text_chars": 0,
            },
        )
        result["run_file"] = run_file
        return result

    eff_remote_data = bool(remote_data) and bool(cfg.get("remote_data", True))
    eff_local_prefixes = local_prefixes if local_prefixes is not None else cfg.get("local_models")
    eff_max_usd = max_usd
    if cfg.get("task_usd") is not None:
        eff_max_usd = (
            float(cfg["task_usd"]) if eff_max_usd is None else min(float(eff_max_usd), float(cfg["task_usd"]))
        )
    eff_max_tokens = max_tokens
    if cfg.get("max_tokens") is not None:
        eff_max_tokens = (
            int(cfg["max_tokens"]) if eff_max_tokens is None else min(int(eff_max_tokens), int(cfg["max_tokens"]))
        )

    reg = ProviderRegistry()
    ledger = UsageLedger(reg.global_dir)
    mrouter = ModelRouter(reg, ledger)
    use_model_router = api_base is None and replay_path is None

    eff_red_settings = load_redaction_settings(root=root_path, global_dir=reg.global_dir)
    eff_red_cfg = eff_red_settings.get("effective") or {}
    red_locked = bool(eff_red_settings.get("locked_by_policy"))
    red_sess = RedactionSession(eff_red_cfg) if eff_red_cfg.get("mode") != "off" else None

    eff_api_base = api_base
    eff_model = model
    eff_provider = provider
    eff_pricing = pricing
    eff_ctx_win = context_window

    if not eff_api_base:
        try:
            gw_info = gateway_status(reg.global_dir)
            if gw_info.get("running") and gw_info.get("api_base"):
                eff_api_base = str(gw_info["api_base"])
        except Exception:
            pass
    if magpie and (not eff_api_base):
        try:
            eff_api_base = magpie_mod.base()
        except Exception:
            eff_api_base = magpie_mod.DEFAULT
    if not eff_api_base:
        eff_api_base = magpie_mod.DEFAULT

    matched_native = False
    if use_model_router:
        try:
            native_cat = reg.list_models(include_federated_magpie=False)
            native_models = list(native_cat.get("models") or [])
            native_provs = {
                str(p["id"]): p
                for p in (native_cat.get("providers") or [])
                if isinstance(p, dict) and p.get("id")
            }
            groups = mrouter.list_groups()
            if not eff_model:
                raw_explicit = (
                    native_cat.get("explicit_selected")
                    if "explicit_selected" in native_cat
                    else read_spine_config(reg.global_dir).get("selected_model")
                )
                raw_sel = str(raw_explicit or "").strip()
                if raw_sel.startswith("native:"):
                    raw_sel = raw_sel[len("native:") :].strip()
                if raw_sel:
                    eff_model = raw_sel
                elif groups:
                    # Prefer a group that resolves at least one credentialed member, else first group.
                    cred_mids = {
                        str(m["id"])
                        for m in native_models
                        if m.get("id")
                        and native_provs.get(str(m.get("provider_id") or ""), {}).get("has_credentials")
                    }
                    chosen_grp = next(
                        (
                            g
                            for g in groups
                            if g.get("id")
                            and any(
                                str(ref).split("=", 1)[0].strip() in cred_mids
                                for ref in (g.get("models") or [])
                            )
                        ),
                        groups[0],
                    )
                    if chosen_grp.get("id"):
                        eff_model = f"group/{chosen_grp['id']}"
                else:
                    cred_model = next(
                        (
                            m
                            for m in native_models
                            if m.get("id")
                            and native_provs.get(str(m.get("provider_id") or ""), {}).get(
                                "has_credentials"
                            )
                        ),
                        None,
                    )
                    if cred_model is not None:
                        eff_model = str(cred_model["id"])
            if eff_model:
                stripped_m = eff_model[len("native:") :].strip() if eff_model.startswith("native:") else eff_model
                if stripped_m.startswith("group/"):
                    grp = mrouter.get_group(stripped_m)
                    if grp is not None:
                        matched_native = True
                        if eff_ctx_win is None:
                            by_id = {str(m["id"]): m for m in native_models if m.get("id")}
                            cws = [
                                int(by_id[mid]["context_window"])
                                for mid in (
                                    str(x).split("=", 1)[0].strip()
                                    for x in (grp.get("models") or [])
                                )
                                if mid in by_id
                                and isinstance(by_id[mid].get("context_window"), int)
                                and by_id[mid]["context_window"] > 0
                            ]
                            if cws:
                                eff_ctx_win = min(cws)
                else:
                    for m in native_models:
                        if m.get("id") == stripped_m or m.get("raw_model") == stripped_m:
                            matched_native = True
                            if not eff_provider:
                                eff_provider = m.get("provider")
                            if eff_pricing is None and m.get("pricing"):
                                eff_pricing = m["pricing"]
                            if eff_ctx_win is None and m.get("context_window"):
                                eff_ctx_win = m["context_window"]
                            break
        except Exception:
            pass

    if (
        not matched_native
        and magpie
        and replay_path is None
        and (not eff_model or not eff_provider or eff_pricing is None or eff_ctx_win is None)
    ):
        try:
            cat = magpie_mod.discover()
            if not eff_model:
                ext_models = cat.get("models") or []
                eff_model = (
                    cat.get("selected")
                    or (str(ext_models[0]["id"]) if ext_models and ext_models[0].get("id") else None)
                    or "gs-ds/deepseek-flash"
                )
            for m in cat.get("models") or []:
                if m.get("id") == eff_model:
                    if not eff_provider:
                        eff_provider = m.get("provider")
                    if eff_pricing is None and m.get("pricing"):
                        eff_pricing = m["pricing"]
                    if eff_ctx_win is None and m.get("context_window"):
                        eff_ctx_win = m["context_window"]
                    break
        except Exception:
            pass

    if not eff_model:
        eff_model = "gs-ds/deepseek-flash"
    if not eff_provider:
        eff_provider = "openai-chat"

    eff_api_key = api_key if api_key is not None else (os.environ.get("FOM_LOCAL_KEY") or ("local" if magpie else ""))

    store = SessionStore(root_path)
    context_mgr = ContextManager(root_path, store)

    # Reconcile non-active orphaned runs safely on workspace open before starting a new turn.
    if not ephemeral and not read_only:
        try:
            store.reconcile_orphans(active_session_ids=get_active_session_ids(), apply=True)
        except Exception:
            pass

    if ephemeral:
        sid = session_id if (session_id and store.get_session(session_id) is not None) else None
    elif session_id:
        existing = store.get_session(session_id)
        if existing is None:
            sess = store.create_session(
                title=prompt.splitlines()[0][:80] if prompt else "",
                model=eff_model,
                provider=eff_provider,
                system_prompt=STATIC_SYSTEM_PROMPT,
                context_window=eff_ctx_win,
                session_id=session_id,
            )
        else:
            sess = existing
            if eff_ctx_win and not sess.get("context_window"):
                store.update_session(session_id, context_window=eff_ctx_win)
        sid = sess["id"]
    else:
        sess = store.create_session(
            title=prompt.splitlines()[0][:80] if prompt else "",
            model=eff_model,
            provider=eff_provider,
            system_prompt=STATIC_SYSTEM_PROMPT,
            context_window=eff_ctx_win,
        )
        sid = sess["id"]

    # Initialize Wave 1 subsystems safely.
    path_guard = PathGuard(
        root_path,
        read_paths=cfg.get("read"),
        write_paths=cfg.get("write"),
    )
    checkpoint_mgr = CheckpointManager(root_path)
    try:
        memory = LayeredMemory(root_path)
    except Exception:
        memory = None
    try:
        mcp_mgr = MCPManager(root_path)
    except Exception:
        mcp_mgr = None
    try:
        skills_loader = SkillsLoader(root_path)
    except Exception:
        skills_loader = None

    def _subagent_exec(ctx: dict[str, Any]) -> dict[str, Any]:
        sub_res = execute(
            root=ctx.get("workdir") or root_path,
            prompt=str(ctx.get("prompt") or ""),
            model=ctx.get("model") or eff_model,
            magpie=magpie,
            provider=eff_provider if api_base is not None else provider,
            api_base=api_base,
            api_key=api_key if api_base is None else eff_api_key,
            approval_mode=approval_mode,
            remote_data=eff_remote_data,
            max_usd=ctx.get("budget_usd") if ctx.get("budget_usd") is not None else eff_max_usd,
            max_tokens=eff_max_tokens,
            timeout=float(ctx.get("timeout") or timeout),
            auto_approve_tools=auto_approve_tools,
            pricing=eff_pricing,
            context_window=eff_ctx_win,
            local_prefixes=eff_local_prefixes,
            replay_path=replay_path,
            interactive_approval=interactive_approval,
            route_source="subagent",
        )
        if sub_res.get("returncode", 1) != 0:
            raise RuntimeError(
                sub_res.get("error") or f"Subagent failed (status={sub_res.get('status')})"
            )
        return {
            "handoff": sub_res.get("text") or "",
            "result": sub_res.get("text") or "",
            "cost_usd": (sub_res.get("usage") or {}).get("cost_usd") or 0.0,
            "source_refs": [f"run:{sub_res.get('run_id')}"],
        }

    subagent_runner = SubagentRunner(root_path, engine_exec_fn=_subagent_exec)

    raw_evolution = cfg.get("evolution")
    eff_evolution = "observe" if raw_evolution is None else str(raw_evolution).strip().lower()
    sensor: SessionSensor | None = None
    if eff_evolution != "off":
        try:
            prop_store = ProprioceptionStore(root_path)
            sensor = SessionSensor(prop_store, session_id=sid, enabled=True)
        except Exception:
            sensor = None
        eff_hooks = HookManager()
        if hooks is not None:
            for ev_name in HOOK_EVENTS:
                for fn in list(hooks._hooks.get(ev_name, ())):
                    eff_hooks.register(ev_name, fn)
        try:
            ReflexRegistry(root_path).attach_to_hooks(eff_hooks)
        except Exception:
            pass
    else:
        eff_hooks = hooks

    router = StaticToolRouter(
        root=root_path,
        store=store,
        context_mgr=context_mgr,
        path_guard=path_guard,
        checkpoint_mgr=checkpoint_mgr,
        memory=memory,
        mcp=mcp_mgr,
        skills=skills_loader,
        subagent_runner=subagent_runner,
        session_id=sid,
        approval_mode=approval_mode,
        cancel=cancel,
        model=eff_model,
        sensor=sensor,
        evolution_mode=eff_evolution,
        redaction_session=red_sess,
        redaction_config=eff_red_cfg,
        read_only=read_only,
    )

    sq = steering_queue if steering_queue is not None else queue.Queue()
    budget = BudgetTracker(
        max_usd=eff_max_usd,
        max_tokens=eff_max_tokens,
        max_seconds=float(timeout) if timeout else None,
    )
    doom = DoomLoopDetector(window=doom_loop_window)
    provider_client = ProviderClient()
    loop = AgentLoop(
        root=root_path,
        store=store,
        context_mgr=context_mgr,
        provider_client=provider_client,
        router=router,
        hooks=eff_hooks,
        budget_tracker=budget,
        doom_detector=doom,
        memory=memory,
        steering_queue=sq,
        cancel=cancel,
        on_event=on_event,
        approval_mode=approval_mode,
        auto_approve_tools=auto_approve_tools,
        max_turns=max_turns,
        interactive_approval=interactive_approval,
        sensor=sensor,
        redaction_session=red_sess,
        redaction_config=eff_red_cfg,
        redaction_locked=red_locked,
        model_router=mrouter,
        usage_ledger=ledger,
        use_model_router=use_model_router,
        route_source=route_source,
        read_only=read_only,
        ephemeral=ephemeral,
        on_reasoning_delta=on_reasoning_delta,
    )

    if sid is not None and not ephemeral:
        with _ACTIVE_LOCK:
            _ACTIVE_QUEUES[sid] = sq
            _ACTIVE_LOOPS[sid] = loop

    try:
        # Early guard check for direct/explicit api_base or replay calls before loop runs.
        if (
            not use_model_router
            and eff_remote_data is False
            and not is_local_model(eff_model, eff_api_base, eff_local_prefixes)
        ):
            raise PermissionError(
                f"remote_data=false blocks non-local model {eff_model!r} (api_base={eff_api_base!r})"
            )

        out = loop.run(
            session_id=sid,
            prompt=prompt,
            model=eff_model,
            provider=eff_provider,
            api_base=eff_api_base,
            api_key=eff_api_key,
            pricing=eff_pricing,
            remote_data=eff_remote_data,
            local_prefixes=eff_local_prefixes,
            reasoning_effort=reasoning_effort,
            timeout=float(timeout),
            images=images,
            record_path=record_path,
            replay_path=replay_path,
            context_window=eff_ctx_win,
            reuse_last_user=reuse_last_user,
            read_only=read_only,
            ephemeral=ephemeral,
            on_reasoning_delta=on_reasoning_delta,
            run_id=run_id,
        )
        status = out["status"]
        returncode = 0 if status == "done" else 1
        route_ids = list(out.get("route_ids") or [])
        result = {
            "run_id": run_id,
            "session_id": sid,
            "text": out["text"],
            "reasoning_text": out.get("reasoning_text", ""),
            "returncode": returncode,
            "host": "native",
            "model": eff_model,
            "usage": out["usage"],
            "status": status,
            "timed_out": out["timed_out"],
            "idle_expired": False,
            "duration_s": out["duration_s"],
            "error": out["error"],
            "why_this": out["why_this"],
            "route_id": (route_ids or [None])[-1],
            "route_ids": route_ids,
            "redactions_count": int(out.get("redactions_count", 0) or 0),
            "injected_memory_ids": list(out.get("injected_memory_ids") or []),
            "matched_tool_ids": list(out.get("matched_tool_ids") or []),
            "ephemeral": bool(ephemeral),
            "read_only": bool(read_only),
        }
    except PermissionError as exc:
        if sid is not None and not ephemeral:
            store.update_session(sid, status="blocked")
            store.emit_event(sid, "policy_blocked", {"error": str(exc)})
        route_ids = list(loop.last_route_ids)
        result = {
            "run_id": run_id,
            "session_id": sid,
            "text": "",
            "reasoning_text": "",
            "returncode": 1,
            "host": "native",
            "model": eff_model,
            "usage": None,
            "status": "blocked",
            "timed_out": False,
            "idle_expired": False,
            "duration_s": round(time.monotonic() - t0, 3),
            "error": str(exc),
            "why_this": list(router.why_this_log),
            "route_id": (route_ids or [None])[-1],
            "route_ids": route_ids,
            "redactions_count": int(loop.total_redactions),
            "injected_memory_ids": [],
            "matched_tool_ids": [],
            "ephemeral": bool(ephemeral),
            "read_only": bool(read_only),
        }
    except Exception as exc:
        if sid is not None and not ephemeral:
            store.update_session(sid, status="error")
            store.emit_event(sid, "run_error", {"error": str(exc)})
        route_ids = list(loop.last_route_ids)
        result = {
            "run_id": run_id,
            "session_id": sid,
            "text": "",
            "reasoning_text": "",
            "returncode": 1,
            "host": "native",
            "model": eff_model,
            "usage": None,
            "status": "error",
            "timed_out": False,
            "idle_expired": False,
            "duration_s": round(time.monotonic() - t0, 3),
            "error": str(exc),
            "why_this": list(router.why_this_log),
            "route_id": (route_ids or [None])[-1],
            "route_ids": route_ids,
            "redactions_count": int(loop.total_redactions),
            "injected_memory_ids": [],
            "matched_tool_ids": [],
            "ephemeral": bool(ephemeral),
            "read_only": bool(read_only),
        }
    finally:
        if sid is not None and not ephemeral:
            with _ACTIVE_LOCK:
                _ACTIVE_QUEUES.pop(sid, None)
                _ACTIVE_LOOPS.pop(sid, None)
        if mcp_mgr is not None:
            try:
                mcp_mgr.close_all()
            except Exception:
                pass
        if memory is not None and hasattr(memory, "close"):
            try:
                memory.close()
            except Exception:
                pass
        try:
            ledger.close()
        except Exception:
            pass
        try:
            store.close()
        except Exception:
            pass

    if not ephemeral:
        run_file = _write_run_record(
            root_path,
            run_id,
            {
                **result,
                "started_at": started,
                "finished_at": _now_iso(),
                "magpie": bool(magpie),
                "provider": eff_provider,
                "text_chars": len(result.get("text") or ""),
            },
        )
        result["run_file"] = run_file
    else:
        result["run_file"] = None
    return result


def run_btw(
    root: Path | str,
    question: str,
    *,
    session_id: str | None = None,
    model: str | None = None,
    magpie: bool = True,
    provider: str | None = None,
    api_base: str | None = None,
    api_key: str | None = None,
    remote_data: bool = True,
    timeout: float = 120,
    on_event: Callable[[dict[str, Any]], Any] | None = None,
    on_reasoning_delta: Callable[[str], Any] | None = None,
    cancel: threading.Event | None = None,
    local_prefixes: list[str] | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Run an ephemeral single-pass ``/btw`` side question without mutating SessionStore."""
    return execute(
        root=root,
        prompt=str(question or "").strip(),
        model=model,
        session_id=session_id,
        magpie=magpie,
        provider=provider,
        api_base=api_base,
        api_key=api_key,
        approval_mode="manual",
        remote_data=remote_data,
        timeout=timeout,
        on_event=on_event,
        on_reasoning_delta=on_reasoning_delta,
        cancel=cancel,
        local_prefixes=local_prefixes,
        reasoning_effort=reasoning_effort,
        max_turns=1,
        interactive_approval=False,
        route_source="btw",
        read_only=True,
        ephemeral=True,
    )
