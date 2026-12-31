"""Multi-turn native AgentLoop with steering, in-flight approval, budget & doom-loop breakers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable

from fom import catalog
from fom.engine.context import STATIC_SYSTEM_PROMPT, ContextManager
from fom.engine.hooks import HookManager
from fom.engine.providers import ProviderClient
from fom.engine.store import SessionStore
from fom.engine.tools import STATIC_TOOLS, StaticToolRouter
from fom.protocol.trust import TrustLevel
from fom.runtime.budget import (
    BudgetExceededError,
    BudgetTracker,
    DoomLoopDetector,
    DoomLoopError,
)
from fom.runtime.guard import DEFAULT_LOCAL_PREFIXES, is_local_model


_READONLY_CONTEXT_ACTIONS = frozenset({"meter", "read_spill", "checkpoints", "side_effects"})
_READONLY_DELEGATE_ACTIONS = frozenset({"task_list", "handoff_list"})
_ACTIVE_SESSIONS_LOCK = threading.Lock()
_ACTIVE_SESSION_COUNTS: dict[str, int] = {}


def get_active_session_ids() -> set[str]:
    """Return session IDs with an actively executing :class:`AgentLoop`."""
    with _ACTIVE_SESSIONS_LOCK:
        return {sid for sid, cnt in _ACTIVE_SESSION_COUNTS.items() if cnt > 0}


def _register_active_session(session_id: str | None) -> None:
    if not session_id:
        return
    with _ACTIVE_SESSIONS_LOCK:
        _ACTIVE_SESSION_COUNTS[session_id] = _ACTIVE_SESSION_COUNTS.get(session_id, 0) + 1


def _unregister_active_session(session_id: str | None) -> None:
    if not session_id:
        return
    with _ACTIVE_SESSIONS_LOCK:
        cnt = _ACTIVE_SESSION_COUNTS.get(session_id, 0) - 1
        if cnt <= 0:
            _ACTIVE_SESSION_COUNTS.pop(session_id, None)
        else:
            _ACTIVE_SESSION_COUNTS[session_id] = cnt


def _accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == kwarg_name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _restore_escaped_tool_calls(resp: Any, red_sess: Any, *, unmasked: bool = False) -> None:
    """Restore JSON-escaped ``\\u27e6FOM:...\\u27e7`` tokens inside tool call arguments."""
    if unmasked or red_sess is None:
        return
    cfg = getattr(red_sess, "config", None)
    if not getattr(cfg, "reversible", False):
        return
    for tc in getattr(resp, "tool_calls", None) or []:
        if not isinstance(tc, dict):
            continue
        raw_a = tc.get("arguments_json") or ""
        if "\\u27e6FOM:" in raw_a or "\\u27E6FOM:" in raw_a:
            try:
                tc["arguments_json"] = json.dumps(
                    red_sess.restore_payload(json.loads(raw_a)),
                    ensure_ascii=False,
                )
            except ValueError:
                pass


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    if raw_args is None or raw_args == "":
        return {}
    try:
        parsed = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (TypeError, ValueError):
        return {}


def _is_pure_readonly_call(name: str, args: dict[str, Any]) -> bool:
    if name == "fom_discover":
        return True
    action = str(args.get("action") or "")
    if name == "fom_context":
        if action == "checkpoints":
            return not bool(args.get("snapshot"))
        return action in _READONLY_CONTEXT_ACTIONS
    if name == "fom_delegate":
        return action in _READONLY_DELEGATE_ACTIONS
    return False


def _merge_usage(acc: dict[str, Any], delta: dict[str, Any] | None) -> None:
    if not isinstance(delta, dict):
        acc["cost_usd"] = None
        return
    acc["model_calls"] += int(delta.get("model_calls") or 0)
    acc["tool_calls"] += int(delta.get("tool_calls") or 0)
    for key in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens"):
        val = delta.get(key)
        if val is not None:
            acc[key] = (acc[key] or 0) + int(val)
    cost = delta.get("cost_usd")
    if cost is None:
        acc["_cost_missing"] = True
        acc["cost_usd"] = None
    elif not acc.get("_cost_missing"):
        acc["cost_usd"] = float(acc["cost_usd"] or 0.0) + float(cost)


def _public_usage(acc: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_calls": acc["model_calls"],
        "tool_calls": acc["tool_calls"],
        "input_tokens": acc["input_tokens"],
        "cached_tokens": acc["cached_tokens"],
        "cache_write_tokens": acc["cache_write_tokens"],
        "output_tokens": acc["output_tokens"],
        "cost_usd": None if acc.get("_cost_missing") else acc["cost_usd"],
    }


class AgentLoop:
    """Executes a multi-turn native agent session with full observability and guardrails."""

    def __init__(
        self,
        *,
        root: Path | str,
        store: SessionStore,
        context_mgr: ContextManager,
        provider_client: ProviderClient,
        router: StaticToolRouter,
        hooks: HookManager | None = None,
        budget_tracker: BudgetTracker | None = None,
        doom_detector: DoomLoopDetector | None = None,
        memory: Any = None,
        steering_queue: queue.Queue | None = None,
        cancel: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], Any] | None = None,
        approval_mode: str = "manual",
        auto_approve_tools: bool = False,
        max_turns: int = 24,
        approval_timeout: float = 300.0,
        interactive_approval: bool = True,
        sensor: Any = None,
        redaction_session: Any = None,
        redaction_config: Any = None,
        redaction_locked: bool = False,
        model_router: Any = None,
        usage_ledger: Any = None,
        use_model_router: bool = False,
        route_source: str = "native",
        read_only: bool = False,
        ephemeral: bool = False,
        on_reasoning_delta: Callable[[str], Any] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.store = store
        self.context_mgr = context_mgr
        self.provider_client = provider_client
        self.router = router
        self.hooks = hooks or HookManager()
        self.budget_tracker = budget_tracker or BudgetTracker()
        self.doom_detector = doom_detector or DoomLoopDetector(window=4)
        self.memory = memory
        self.steering_queue = steering_queue if steering_queue is not None else queue.Queue()
        self.cancel = cancel
        self.on_event = on_event
        self.approval_mode = str(approval_mode or "manual").lower()
        self.auto_approve_tools = bool(auto_approve_tools)
        self.max_turns = max(1, int(max_turns))
        self.approval_timeout = float(approval_timeout)
        self.interactive_approval = bool(interactive_approval)
        self.sensor = sensor
        self.redaction_session = redaction_session
        self.redaction_config = redaction_config
        self.redaction_locked = bool(redaction_locked)
        self.model_router = model_router
        self.usage_ledger = usage_ledger
        self.use_model_router = bool(use_model_router)
        self.route_source = str(route_source or "native")
        self.read_only = bool(read_only)
        self.ephemeral = bool(ephemeral)
        self.on_reasoning_delta = on_reasoning_delta
        self.last_route_ids: list[str] = []
        self.total_redactions: int = 0
        self._run_deadline: float | None = None

        # Wire redaction & read_only settings down into StaticToolRouter cleanly.
        if self.redaction_session is not None and getattr(self.router, "redaction_session", None) is None:
            self.router.redaction_session = self.redaction_session
        if self.redaction_config is not None and getattr(self.router, "redaction_config", None) is None:
            self.router.redaction_config = self.redaction_config
        if self.read_only:
            self.router.read_only = True

        # Wire approval callback into router if not already customized.
        # In non-interactive mode (unless auto-approved or full mode), leave
        # approval_fn as None so gated tools fail closed immediately.
        if self.router.approval_fn is None:
            if self.interactive_approval or self.auto_approve_tools or self.approval_mode == "full":
                self.router.approval_fn = self._request_approval

    def _emit(self, session_id: str, event_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        ev = self.store.emit_event(session_id, event_type, payload or {})
        if self.on_event is not None:
            try:
                self.on_event(
                    {
                        "type": event_type,
                        "seq": ev["seq"],
                        "session_id": session_id,
                        **(ev.get("payload") or {}),
                    }
                )
            except Exception:
                pass
        return ev

    def approve(self, approval_id: str, decision: str) -> dict[str, Any]:
        return self.store.resolve_approval(approval_id, decision)

    def _request_approval(self, tool_name: str, summary: str, command_preview: str) -> bool:
        sid = self.router.session_id or ""
        if self.auto_approve_tools or self.approval_mode == "full":
            self._emit(
                sid,
                "approval_auto",
                {"tool_name": tool_name, "summary": summary, "command_preview": command_preview},
            )
            return True
        rec = self.store.create_approval(
            session_id=sid,
            tool_name=tool_name,
            summary=summary,
            command_preview=command_preview,
        )
        self._emit(
            sid,
            "approval_requested",
            {
                "approval_id": rec["id"],
                "tool_name": tool_name,
                "summary": summary,
                "command_preview": command_preview,
            },
        )
        eff_timeout = self.approval_timeout
        if self._run_deadline is not None:
            remaining_s = self._run_deadline - time.monotonic()
            eff_timeout = min(eff_timeout, max(0.5, remaining_s))
        elif self.budget_tracker.max_seconds is not None:
            remaining_s = self.budget_tracker.max_seconds - (
                self.budget_tracker._clock() - self.budget_tracker._start
            )
            eff_timeout = min(eff_timeout, max(0.5, remaining_s))
        resolved = self.store.wait_approval(
            rec["id"],
            timeout=eff_timeout,
            cancel=self.cancel,
        )
        approved = resolved.get("status") == "approved"
        self._emit(
            sid,
            "approval_resolved",
            {
                "approval_id": rec["id"],
                "status": resolved.get("status"),
                "decision": resolved.get("decision"),
                "approved": approved,
            },
        )
        return approved

    def _drain_steering(self, session_id: str, turn: int = 0) -> int:
        count = 0
        while True:
            try:
                item = self.steering_queue.get_nowait()
            except queue.Empty:
                break
            images = None
            if isinstance(item, dict):
                text = str(item.get("text") or item.get("content") or "").strip()
                images = item.get("images")
            else:
                text = str(item or "").strip()
            if not text and not images:
                continue
            msg = self.store.append_message(
                session_id,
                role="user",
                content=text,
                images=images,
                origin="user",
                trust_level=int(TrustLevel.USER_EXPLICIT),
            )
            self._emit(
                session_id,
                "steering_injected",
                {"message_seq": msg["seq"], "chars": len(text)},
            )
            if self.sensor is not None and text:
                try:
                    self.sensor.observe_steering(text, turn=turn)
                except Exception:
                    pass
            count += 1
        return count

    def _auto_index(self, session_id: str, role: str, text: str, origin: str) -> None:
        if self.memory is None or not text:
            return
        try:
            self.memory.auto_index_turn(session_id, role, text, origin=origin)
        except Exception:
            pass

    def _prepare_tool(
        self, session_id: str, turn: int, tc: dict[str, Any], parsed_args: dict[str, Any]
    ) -> tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        tc_id = str(tc.get("id") or "")
        tname = str(tc.get("name") or "")
        self._emit(session_id, "tool_start", {"turn": turn, "name": tname, "call_id": tc_id})
        pre = self.hooks.run(
            "PreToolUse",
            {"session_id": session_id, "turn": turn, "name": tname, "arguments": parsed_args},
        )
        if pre.blocked:
            return (
                tc_id,
                tname,
                parsed_args,
                parsed_args,
                {
                    "ok": False,
                    "output": f"[blocked by PreToolUse hook] {pre.reason}",
                    "spill_path": None,
                    "origin": "system",
                    "trust_level": int(TrustLevel.LOCAL_VERIFIED),
                },
            )
        return tc_id, tname, parsed_args, pre.payload.get("arguments", parsed_args), None

    def _apply_post_hook(
        self, session_id: str, turn: int, tname: str, eff_args: dict[str, Any], tool_res: dict[str, Any]
    ) -> dict[str, Any]:
        post = self.hooks.run(
            "PostToolUse",
            {
                "session_id": session_id,
                "turn": turn,
                "name": tname,
                "arguments": eff_args,
                "output": tool_res["output"],
                "ok": tool_res["ok"],
            },
        )
        if post.blocked:
            tool_res["output"] = f"[blocked by PostToolUse hook] {post.reason}"
            tool_res["ok"] = False
        elif "output" in post.payload:
            tool_res["output"] = str(post.payload["output"])
        return tool_res

    def _close_pending_tool_calls(
        self,
        session_id: str,
        pending: list[dict[str, Any]],
        start_idx: int,
        abort_status: str,
    ) -> None:
        for tc in pending[start_idx:]:
            tc_id = str(tc.get("id") or "")
            tname = str(tc.get("name") or "")
            self.store.append_message(
                session_id,
                role="tool",
                content=f"[aborted: {abort_status}]",
                tool_call_id=tc_id,
                tool_name=tname,
                origin="system",
                trust_level=int(TrustLevel.LOCAL_VERIFIED),
            )

    def run(
        self,
        *,
        session_id: str | None,
        prompt: str,
        model: str,
        provider: str = "openai-chat",
        api_base: str = "http://127.0.0.1:3425/v1",
        api_key: str = "",
        pricing: dict[str, Any] | None = None,
        remote_data: bool = True,
        local_prefixes: list[str] | None = None,
        reasoning_effort: str | None = None,
        timeout: float = 180.0,
        images: list[Any] | None = None,
        record_path: str | Path | None = None,
        replay_path: str | Path | None = None,
        context_window: int | None = None,
        reuse_last_user: bool = False,
        read_only: bool | None = None,
        ephemeral: bool | None = None,
        on_reasoning_delta: Callable[[str], Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        eff_ephemeral = self.ephemeral if ephemeral is None else bool(ephemeral)
        eff_read_only = self.read_only if read_only is None else bool(read_only)
        eff_on_reasoning = on_reasoning_delta if on_reasoning_delta is not None else self.on_reasoning_delta
        prev_router_ro = getattr(self.router, "read_only", False)
        if eff_read_only:
            self.router.read_only = True

        run_deadline = t0 + float(timeout) if timeout is not None else None
        if self.budget_tracker.max_seconds is not None:
            budget_left = self.budget_tracker.max_seconds - (
                self.budget_tracker._clock() - self.budget_tracker._start
            )
            budget_deadline = t0 + budget_left
            run_deadline = budget_deadline if run_deadline is None else min(run_deadline, budget_deadline)
        self._run_deadline = run_deadline

        self.router.session_id = session_id
        self.router.model = model
        self.router.approval_mode = self.approval_mode
        self.router.cancel = self.cancel
        self.last_route_ids = []
        self.total_redactions = 0

        usage_acc: dict[str, Any] = {
            "model_calls": 0,
            "tool_calls": 0,
            "input_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "_cost_missing": False,
        }

        injected_memory_ids: list[int] = []
        matched_tool_ids: list[str] = []
        if not eff_ephemeral and prompt:
            try:
                bundle = catalog.context_bundle(self.root, prompt)
                injected_memory_ids = list(bundle.get("injected_memory_ids") or [])
                matched_tool_ids = list(bundle.get("matched_tool_ids") or [])
                if injected_memory_ids:
                    catalog.record_memory_injections(
                        self.root,
                        injected_memory_ids,
                        run_id=str(run_id or ""),
                        session_id=str(session_id or ""),
                    )
            except Exception:
                pass

        # Ephemeral (/btw) fast path: single no-tool pass, zero SessionStore writes.
        if eff_ephemeral:
            try:
                req_messages: list[dict[str, Any]] = []
                if session_id and self.store is not None and self.store.get_session(session_id) is not None:
                    req_messages = self.context_mgr.build_request_messages(session_id)
                else:
                    req_messages = [{"role": "system", "content": STATIC_SYSTEM_PROMPT}]
                user_wire: dict[str, Any] = {"role": "user", "content": prompt}
                if images:
                    user_wire["images"] = images
                req_messages.append(user_wire)

                def _ephem_delta(chunk: str) -> None:
                    if self.on_event is not None:
                        try:
                            self.on_event({"type": "text", "session_id": session_id, "turn": 1, "delta": chunk})
                        except Exception:
                            pass

                def _ephem_reasoning_delta(chunk: str) -> None:
                    if eff_on_reasoning is not None:
                        try:
                            eff_on_reasoning(chunk)
                        except Exception:
                            pass
                    if self.on_event is not None:
                        try:
                            self.on_event(
                                {"type": "reasoning_delta", "session_id": session_id, "turn": 1, "delta": chunk}
                            )
                        except Exception:
                            pass

                est_tokens = self.context_mgr.estimate_tokens(req_messages, "", [])
                resp = None
                if self.use_model_router and self.model_router is not None and replay_path is None:
                    plan = self.model_router.plan_route(
                        model,
                        session_id=session_id,
                        estimated_tokens=est_tokens,
                        require_vision=bool(images),
                        remote_data=remote_data,
                        local_prefixes=local_prefixes,
                        reasoning_effort=reasoning_effort,
                    )
                    if plan.candidates:
                        def _call_ephem_target(target: Any) -> Any:
                            target_prefixes = local_prefixes
                            if remote_data is False and bool(getattr(target, "local", False)):
                                base_p = (
                                    list(local_prefixes)
                                    if local_prefixes is not None
                                    else list(DEFAULT_LOCAL_PREFIXES)
                                )
                                target_prefixes = list(
                                    dict.fromkeys([*base_p, str(target.raw_model), str(target.candidate_id)])
                                )
                            eff_unmasked = bool(getattr(target, "unmasked", False)) and not self.redaction_locked
                            eff_redaction = None if eff_unmasked else self.redaction_session
                            kw: dict[str, Any] = {
                                "messages": req_messages,
                                "tools": [],
                                "model": target.raw_model,
                                "api_base": target.api_base,
                                "api_key": target.api_key,
                                "provider": target.protocol,
                                "on_delta": _ephem_delta,
                                "cancel": self.cancel,
                                "reasoning_effort": reasoning_effort or target.reasoning_effort,
                                "pricing": target.pricing or pricing,
                                "remote_data": remote_data,
                                "local_prefixes": target_prefixes,
                                "timeout": timeout,
                                "record_path": record_path,
                                "replay_path": replay_path,
                            }
                            if _accepts_kwarg(self.provider_client.chat_stream, "extra_headers"):
                                kw["extra_headers"] = target.headers
                            if eff_redaction is not None and _accepts_kwarg(
                                self.provider_client.chat_stream, "redaction"
                            ):
                                kw["redaction"] = eff_redaction
                            if _accepts_kwarg(self.provider_client.chat_stream, "unmasked"):
                                kw["unmasked"] = eff_unmasked
                            if _accepts_kwarg(self.provider_client.chat_stream, "on_reasoning_delta"):
                                kw["on_reasoning_delta"] = _ephem_reasoning_delta
                            return self.provider_client.chat_stream(**kw)

                        resp, _trace = self.model_router.execute_with_failover(
                            plan,
                            _call_ephem_target,
                            session_id=session_id,
                            source=self.route_source,
                            workspace=str(self.root),
                        )
                        self.last_route_ids.append(plan.route_id)
                        self.total_redactions += int(getattr(resp, "redactions_count", 0) or 0)
                    else:
                        skipped_reasons = [str(s.get("reason") or "") for s in plan.skipped]
                        if remote_data is False and "remote_data_blocked" in skipped_reasons:
                            raise PermissionError(f"remote_data=false blocks non-local model {model!r}")

                if resp is None:
                    direct_kw: dict[str, Any] = {
                        "messages": req_messages,
                        "tools": [],
                        "model": model,
                        "api_base": api_base,
                        "api_key": api_key,
                        "provider": provider,
                        "on_delta": _ephem_delta,
                        "cancel": self.cancel,
                        "reasoning_effort": reasoning_effort,
                        "pricing": pricing,
                        "remote_data": remote_data,
                        "local_prefixes": local_prefixes,
                        "timeout": timeout,
                        "record_path": record_path,
                        "replay_path": replay_path,
                    }
                    if self.redaction_session is not None and _accepts_kwarg(
                        self.provider_client.chat_stream, "redaction"
                    ):
                        direct_kw["redaction"] = self.redaction_session
                    if _accepts_kwarg(self.provider_client.chat_stream, "on_reasoning_delta"):
                        direct_kw["on_reasoning_delta"] = _ephem_reasoning_delta
                    resp = self.provider_client.chat_stream(**direct_kw)
                    self.total_redactions += int(getattr(resp, "redactions_count", 0) or 0)

                _merge_usage(usage_acc, resp.usage)
                ephem_status = "cancelled" if (resp.finish_reason == "cancelled" or (self.cancel is not None and self.cancel.is_set())) else "done"
                return {
                    "session_id": session_id,
                    "text": resp.text,
                    "reasoning_text": str(getattr(resp, "reasoning_text", "") or ""),
                    "status": ephem_status,
                    "error": "Cancelled by caller" if ephem_status == "cancelled" else None,
                    "timed_out": False,
                    "duration_s": round(time.monotonic() - t0, 3),
                    "usage": _public_usage(usage_acc),
                    "why_this": [],
                    "route_ids": list(self.last_route_ids),
                    "redactions_count": self.total_redactions,
                    "injected_memory_ids": [],
                    "matched_tool_ids": [],
                    "ephemeral": True,
                }
            finally:
                self._run_deadline = None
                self.router.read_only = prev_router_ro

        assert session_id is not None
        _register_active_session(session_id)

        user_msg = None
        if reuse_last_user:
            active_msgs = self.store.get_active_messages(session_id)
            if active_msgs:
                last_msg = active_msgs[-1]
                if last_msg.get("role") == "user" and last_msg.get("content") == prompt:
                    user_msg = last_msg
        if user_msg is None:
            user_msg = self.store.append_message(
                session_id,
                role="user",
                content=prompt,
                images=images,
                origin="user",
                trust_level=int(TrustLevel.USER_EXPLICIT),
            )
            self._auto_index(session_id, "user", prompt, origin="user")
        self.store.update_session(session_id, status="running")
        self._emit(
            session_id,
            "session_start",
            {"model": model, "provider": provider, "message_seq": user_msg["seq"]},
        )

        final_text = ""
        reasoning_parts: list[str] = []
        status = "done"
        error: str | None = None
        timed_out = False
        stop_blocks = 0
        pending_tool_calls: list[dict[str, Any]] = []
        next_tool_idx = 0

        try:
            for turn in range(1, self.max_turns + 1):
                if self.cancel is not None and self.cancel.is_set():
                    status = "cancelled"
                    error = "Cancelled by caller"
                    self._emit(session_id, "cancelled", {"turn": turn})
                    break

                # Drain any live steering instructions before calling the model.
                self._drain_steering(session_id, turn=turn)

                sess = self.store.get_session(session_id) or {}
                win = context_window or sess.get("context_window")
                sys_prompt = sess.get("system_prompt") or STATIC_SYSTEM_PROMPT
                active_now = self.store.get_active_messages(session_id)
                est_tokens = self.context_mgr.estimate_tokens(
                    active_now, sys_prompt, list(STATIC_TOOLS)
                )

                meter_note: str | None = None
                if win and win > 0:
                    util = est_tokens / float(win)
                    if util >= 0.85:
                        hook_res = self.hooks.run(
                            "PreCompact",
                            {"session_id": session_id, "tokens": est_tokens, "context_window": win, "keep_recent": 6},
                        )
                        if not hook_res.blocked:
                            keep_r = int(hook_res.payload.get("keep_recent", 6))
                            self.context_mgr.compact(session_id, keep_recent=keep_r)
                            active_now = self.store.get_active_messages(session_id)
                            est_tokens = self.context_mgr.estimate_tokens(
                                active_now, sys_prompt, list(STATIC_TOOLS)
                            )
                            util = est_tokens / float(win)
                    if util >= 0.70:
                        meter_note = f"{est_tokens}/{win} tokens ({util * 100:.0f}%). Prefer read_spill or compact."

                req_messages = self.context_mgr.build_request_messages(
                    session_id, meter_note=meter_note
                )
                self._emit(session_id, "model_call", {"turn": turn, "model": model, "context_tokens": est_tokens})

                def _on_delta(chunk: str) -> None:
                    if self.on_event is not None:
                        try:
                            self.on_event(
                                {"type": "text", "session_id": session_id, "turn": turn, "delta": chunk}
                            )
                        except Exception:
                            pass

                def _on_reasoning_delta(chunk: str) -> None:
                    if eff_on_reasoning is not None:
                        try:
                            eff_on_reasoning(chunk)
                        except Exception:
                            pass
                    if self.on_event is not None:
                        try:
                            self.on_event(
                                {"type": "reasoning_delta", "session_id": session_id, "turn": turn, "delta": chunk}
                            )
                        except Exception:
                            pass

                left_timeout = timeout
                if self.budget_tracker.max_seconds is not None:
                    remaining = self.budget_tracker.max_seconds - (time.monotonic() - t0)
                    if remaining <= 0:
                        status = "budget_exceeded"
                        error = "Budget exceeded: seconds"
                        timed_out = True
                        self._emit(session_id, "budget_exceeded", {"reason": "seconds", "message": error})
                        break
                    left_timeout = min(timeout, max(1.0, remaining))

                # Support Spine ModelRouter routing/failover (Case A) and direct ProviderClient (Case B)
                resp = None
                if self.use_model_router and self.model_router is not None and replay_path is None:
                    plan = self.model_router.plan_route(
                        model,
                        session_id=session_id,
                        estimated_tokens=est_tokens,
                        require_vision=bool(images and turn == 1),
                        remote_data=remote_data,
                        local_prefixes=local_prefixes,
                        reasoning_effort=reasoning_effort,
                    )
                    if plan.candidates:
                        def _call_target(target: Any) -> Any:
                            target_prefixes = local_prefixes
                            if remote_data is False and bool(getattr(target, "local", False)):
                                base_p = (
                                    list(local_prefixes)
                                    if local_prefixes is not None
                                    else list(DEFAULT_LOCAL_PREFIXES)
                                )
                                target_prefixes = list(
                                    dict.fromkeys(
                                        [*base_p, str(target.raw_model), str(target.candidate_id)]
                                    )
                                )
                            eff_unmasked = bool(getattr(target, "unmasked", False)) and not self.redaction_locked
                            eff_redaction = None if eff_unmasked else self.redaction_session
                            kw: dict[str, Any] = {
                                "messages": req_messages,
                                "tools": list(STATIC_TOOLS),
                                "model": target.raw_model,
                                "api_base": target.api_base,
                                "api_key": target.api_key,
                                "provider": target.protocol,
                                "on_delta": _on_delta,
                                "cancel": self.cancel,
                                "reasoning_effort": reasoning_effort or target.reasoning_effort,
                                "pricing": target.pricing or pricing,
                                "remote_data": remote_data,
                                "local_prefixes": target_prefixes,
                                "timeout": left_timeout,
                                "record_path": record_path,
                                "replay_path": replay_path,
                            }
                            if _accepts_kwarg(self.provider_client.chat_stream, "extra_headers"):
                                kw["extra_headers"] = target.headers
                            if eff_redaction is not None and _accepts_kwarg(
                                self.provider_client.chat_stream, "redaction"
                            ):
                                kw["redaction"] = eff_redaction
                            if _accepts_kwarg(self.provider_client.chat_stream, "unmasked"):
                                kw["unmasked"] = eff_unmasked
                            if _accepts_kwarg(self.provider_client.chat_stream, "on_reasoning_delta"):
                                kw["on_reasoning_delta"] = _on_reasoning_delta
                            r = self.provider_client.chat_stream(**kw)
                            _restore_escaped_tool_calls(
                                r, eff_redaction, unmasked=eff_unmasked
                            )
                            if getattr(r, "ttft_ms", None) is not None and isinstance(
                                getattr(r, "usage", None), dict
                            ):
                                r.usage["ttft_ms"] = r.ttft_ms
                            return r

                        resp, _trace = self.model_router.execute_with_failover(
                            plan,
                            _call_target,
                            session_id=session_id,
                            source=self.route_source,
                            workspace=str(self.root),
                        )
                        if isinstance(getattr(resp, "usage", None), dict):
                            resp.usage.pop("ttft_ms", None)
                        resp_redactions = int(getattr(resp, "redactions_count", 0) or 0)
                        if resp_redactions > 0 and getattr(self.model_router, "ledger", None) is not None:
                            for row in self.model_router.ledger.recent_requests(window="all", limit=5):
                                if row.get("route_id") == plan.route_id:
                                    row["redactions_count"] = resp_redactions
                                    self.model_router.ledger.record_request(row)
                                    break
                        self.last_route_ids.append(plan.route_id)
                        self.total_redactions += resp_redactions
                    else:
                        skipped_reasons = [str(s.get("reason") or "") for s in plan.skipped]
                        if remote_data is False and "remote_data_blocked" in skipped_reasons:
                            if getattr(self.model_router, "ledger", None) is not None:
                                err_msg = f"remote_data=false blocks non-local model {model!r}"
                                self.model_router.ledger.record_route(
                                    {
                                        "route_id": plan.route_id,
                                        "requested_model": plan.requested_model,
                                        "resolved_group": plan.resolved_group,
                                        "strategy": plan.strategy,
                                        "candidates": [],
                                        "skipped": list(plan.skipped),
                                        "attempts": [],
                                        "winner": None,
                                        "total_ms": 0.0,
                                    }
                                )
                                self.model_router.ledger.record_request(
                                    {
                                        "route_id": plan.route_id,
                                        "source": self.route_source,
                                        "workspace": str(self.root),
                                        "session_id": session_id,
                                        "requested_model": plan.requested_model,
                                        "group_id": plan.resolved_group or "",
                                        "status": "blocked",
                                        "error_text": err_msg,
                                    }
                                )
                                self.last_route_ids.append(plan.route_id)
                            raise PermissionError(f"remote_data=false blocks non-local model {model!r}")
                        is_unconfigured = bool(plan.skipped) and all(
                            r in ("unknown_provider", "unknown_model") for r in skipped_reasons
                        )
                        if plan.resolved_group is not None or (plan.skipped and not is_unconfigured):
                            self.last_route_ids.append(plan.route_id)
                            self.model_router.execute_with_failover(
                                plan,
                                lambda _t: None,
                                session_id=session_id,
                                source=self.route_source,
                                workspace=str(self.root),
                            )

                if resp is None:
                    direct_kw: dict[str, Any] = {
                        "messages": req_messages,
                        "tools": list(STATIC_TOOLS),
                        "model": model,
                        "api_base": api_base,
                        "api_key": api_key,
                        "provider": provider,
                        "on_delta": _on_delta,
                        "cancel": self.cancel,
                        "reasoning_effort": reasoning_effort,
                        "pricing": pricing,
                        "remote_data": remote_data,
                        "local_prefixes": local_prefixes,
                        "timeout": left_timeout,
                        "record_path": record_path,
                        "replay_path": replay_path,
                    }
                    if self.redaction_session is not None and _accepts_kwarg(
                        self.provider_client.chat_stream, "redaction"
                    ):
                        direct_kw["redaction"] = self.redaction_session
                    if _accepts_kwarg(self.provider_client.chat_stream, "on_reasoning_delta"):
                        direct_kw["on_reasoning_delta"] = _on_reasoning_delta
                    call_t0 = time.perf_counter()
                    resp = self.provider_client.chat_stream(**direct_kw)
                    call_ms = round((time.perf_counter() - call_t0) * 1000.0, 2)
                    _restore_escaped_tool_calls(resp, self.redaction_session, unmasked=False)
                    resp_redactions = int(getattr(resp, "redactions_count", 0) or 0)
                    self.total_redactions += resp_redactions
                    if self.usage_ledger is not None and replay_path is None:
                        if "/" in model:
                            sp, sm = model.split("/", 1)
                        else:
                            sp, sm = provider, model
                        u_dict = resp.usage if isinstance(getattr(resp, "usage", None), dict) else {}
                        rid = self.usage_ledger.record_request(
                            {
                                "source": self.route_source,
                                "workspace": str(self.root),
                                "session_id": session_id,
                                "requested_model": model,
                                "served_provider": sp,
                                "served_model": sm,
                                "protocol": provider,
                                "status_code": 200,
                                "status": "ok",
                                "latency_ms": call_ms,
                                "ttft_ms": getattr(resp, "ttft_ms", None),
                                "input_tokens": u_dict.get("input_tokens"),
                                "cached_tokens": u_dict.get("cached_tokens"),
                                "cache_write_tokens": u_dict.get("cache_write_tokens"),
                                "output_tokens": u_dict.get("output_tokens"),
                                "cost_usd": u_dict.get("cost_usd"),
                                "redactions_count": resp_redactions,
                            }
                        )
                        self.last_route_ids.append(rid)

                _merge_usage(usage_acc, resp.usage)
                self.store.update_usage(
                    session_id,
                    input_tokens=resp.usage.get("input_tokens"),
                    cached_tokens=resp.usage.get("cached_tokens"),
                    output_tokens=resp.usage.get("output_tokens"),
                    cost_usd=resp.usage.get("cost_usd"),
                    context_tokens=est_tokens,
                    context_window=win,
                )

                try:
                    self.budget_tracker.record(resp.usage, pricing=None)
                except BudgetExceededError as exc:
                    status = "budget_exceeded"
                    error = str(exc)
                    if exc.reason == "seconds":
                        timed_out = True
                    self._emit(
                        session_id,
                        "budget_exceeded",
                        {"reason": exc.reason, "message": error, "budget": self.budget_tracker.status()},
                    )
                    break

                if resp.finish_reason == "cancelled" or (self.cancel is not None and self.cancel.is_set()):
                    final_text = resp.text
                    status = "cancelled"
                    error = "Cancelled by caller"
                    self._emit(session_id, "cancelled", {"turn": turn})
                    break

                assistant_msg = self.store.append_message(
                    session_id,
                    role="assistant",
                    content=resp.text,
                    tool_calls=resp.tool_calls or None,
                    origin="model",
                    trust_level=int(TrustLevel.MODEL_INFERRED),
                )
                if resp.text:
                    final_text = resp.text
                    self._emit(
                        session_id,
                        "assistant_text",
                        {"turn": turn, "chars": len(resp.text), "message_seq": assistant_msg["seq"]},
                    )
                    self._auto_index(session_id, "assistant", resp.text, origin="model")
                turn_reasoning = str(getattr(resp, "reasoning_text", "") or "")
                if turn_reasoning:
                    reasoning_parts.append(turn_reasoning)
                    self._emit(
                        session_id,
                        "assistant_reasoning",
                        {"turn": turn, "chars": len(turn_reasoning), "message_seq": assistant_msg["seq"]},
                    )

                if not resp.tool_calls:
                    stop_res = self.hooks.run(
                        "Stop",
                        {"session_id": session_id, "turn": turn, "text": final_text},
                    )
                    if stop_res.blocked and stop_blocks < 3:
                        stop_blocks += 1
                        note = stop_res.reason or "Continue until task requirements are satisfied."
                        self.store.append_message(
                            session_id,
                            role="user",
                            content=note,
                            origin="system",
                            trust_level=int(TrustLevel.LOCAL_VERIFIED),
                        )
                        self._emit(session_id, "stop_blocked", {"turn": turn, "reason": note})
                        continue
                    status = "done"
                    break

                # Execute tool calls: parallelize pure read-only batches, else strictly sequential.
                pending_tool_calls = list(resp.tool_calls)
                next_tool_idx = 0
                doom_hit = False
                parsed_batch = [_parse_tool_args(tc.get("arguments_json")) for tc in pending_tool_calls]
                can_parallel = len(pending_tool_calls) > 1 and all(
                    _is_pure_readonly_call(str(tc.get("name") or ""), args)
                    for tc, args in zip(pending_tool_calls, parsed_batch)
                )

                prepared: list[tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any] | None]] | None = None
                exec_results: dict[int, tuple[dict[str, Any] | None, Exception | None]] = {}
                if can_parallel:
                    prepared = []
                    for tc, parsed_args in zip(pending_tool_calls, parsed_batch):
                        if self.cancel is not None and self.cancel.is_set():
                            status, error, doom_hit = "cancelled", "Cancelled by caller", True
                            break
                        prepared.append(self._prepare_tool(session_id, turn, tc, parsed_args))
                    if not doom_hit:
                        runnable = [(i, tn, ea) for i, (_id, tn, _pa, ea, pre_res) in enumerate(prepared) if pre_res is None]
                        if runnable and all(_is_pure_readonly_call(tn, ea) for _i, tn, ea in runnable):
                            def _run_one(name: str, args: dict[str, Any]) -> tuple[dict[str, Any] | None, Exception | None]:
                                try:
                                    return self.router.execute(name, args), None
                                except Exception as exc:
                                    return None, exc

                            with ThreadPoolExecutor(max_workers=min(4, len(runnable))) as pool:
                                futures = [(i, pool.submit(_run_one, tn, ea)) for i, tn, ea in runnable]
                                for i, fut in futures:
                                    exec_results[i] = fut.result()

                if not doom_hit:
                    for idx, tc in enumerate(pending_tool_calls):
                        if prepared is None:
                            if self.cancel is not None and self.cancel.is_set():
                                status, error, doom_hit = "cancelled", "Cancelled by caller", True
                                break
                            tc_id, tname, parsed_args, eff_args, pre_res = self._prepare_tool(
                                session_id, turn, tc, parsed_batch[idx]
                            )
                        else:
                            tc_id, tname, parsed_args, eff_args, pre_res = prepared[idx]

                        if pre_res is not None:
                            tool_res = pre_res
                        else:
                            if idx in exec_results:
                                res_val, res_exc = exec_results[idx]
                                if res_exc is not None:
                                    raise res_exc
                                tool_res = res_val  # type: ignore[assignment]
                            else:
                                if self.cancel is not None and self.cancel.is_set():
                                    status, error, doom_hit = "cancelled", "Cancelled by caller", True
                                    break
                                tool_res = self.router.execute(tname, eff_args)
                            tool_res = self._apply_post_hook(session_id, turn, tname, eff_args, tool_res)

                        self.store.append_message(
                            session_id,
                            role="tool",
                            content=tool_res["output"],
                            tool_call_id=tc_id,
                            tool_name=tname,
                            spill_path=tool_res.get("spill_path"),
                            origin=tool_res.get("origin", "tool"),
                            trust_level=tool_res.get("trust_level", int(TrustLevel.EXTERNAL_DATA)),
                        )
                        next_tool_idx = idx + 1
                        self._emit(
                            session_id,
                            "tool_end",
                            {
                                "turn": turn,
                                "name": tname,
                                "call_id": tc_id,
                                "ok": bool(tool_res.get("ok")),
                                "spill_path": tool_res.get("spill_path"),
                                "chars": len(tool_res.get("output") or ""),
                            },
                        )

                        try:
                            self.doom_detector.observe(
                                tname,
                                parsed_args,
                                tool_res["output"],
                                failed=not bool(tool_res.get("ok")),
                            )
                        except DoomLoopError as exc:
                            status = "doom_loop"
                            error = str(exc)
                            self._emit(
                                session_id,
                                "doom_loop",
                                {"turn": turn, "signature": exc.signature, "count": exc.count, "message": error},
                            )
                            doom_hit = True
                            break

                        try:
                            self.budget_tracker.check()
                        except BudgetExceededError as exc:
                            status = "budget_exceeded"
                            error = str(exc)
                            if exc.reason == "seconds":
                                timed_out = True
                            self._emit(session_id, "budget_exceeded", {"reason": exc.reason, "message": error})
                            doom_hit = True
                            break

                        if self.cancel is not None and self.cancel.is_set():
                            status = "cancelled"
                            error = "Cancelled by caller"
                            doom_hit = True
                            break

                if doom_hit:
                    if next_tool_idx < len(pending_tool_calls):
                        self._close_pending_tool_calls(
                            session_id, pending_tool_calls, next_tool_idx, status
                        )
                    pending_tool_calls = []
                    next_tool_idx = 0
                    break

                pending_tool_calls = []
                next_tool_idx = 0

                # Allow mid-turn steering right after tools finish before next turn.
                self._drain_steering(session_id, turn=turn)
            else:
                if status == "done":
                    status = "max_turns"
                    error = f"Reached max_turns ({self.max_turns})"
        except PermissionError:
            status = "blocked"
            if next_tool_idx < len(pending_tool_calls):
                try:
                    self._close_pending_tool_calls(
                        session_id, pending_tool_calls, next_tool_idx, status
                    )
                except Exception:
                    pass
            self.store.update_session(session_id, status=status)
            raise
        except Exception as exc:
            status = "error"
            error = str(exc)
            if next_tool_idx < len(pending_tool_calls):
                try:
                    self._close_pending_tool_calls(
                        session_id, pending_tool_calls, next_tool_idx, status
                    )
                except Exception:
                    pass
        finally:
            self._run_deadline = None
            self.router.read_only = prev_router_ro
            _unregister_active_session(session_id)

        self.store.update_session(session_id, status=status)
        self._emit(
            session_id,
            "run_end",
            {"status": status, "error": error, "duration_s": round(time.monotonic() - t0, 3)},
        )
        return {
            "session_id": session_id,
            "text": final_text,
            "reasoning_text": "\n\n".join(reasoning_parts),
            "status": status,
            "error": error,
            "timed_out": timed_out,
            "duration_s": round(time.monotonic() - t0, 3),
            "usage": _public_usage(usage_acc),
            "why_this": list(self.router.why_this_log),
            "route_ids": list(self.last_route_ids),
            "redactions_count": self.total_redactions,
            "injected_memory_ids": injected_memory_ids,
            "matched_tool_ids": matched_tool_ids,
            "ephemeral": False,
        }
