"""Multi-turn native AgentLoop with steering, in-flight approval, budget & doom-loop breakers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable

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


_READONLY_CONTEXT_ACTIONS = frozenset({"meter", "read_spill", "checkpoints", "side_effects"})
_READONLY_DELEGATE_ACTIONS = frozenset({"task_list", "handoff_list"})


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
        self._run_deadline: float | None = None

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
        session_id: str,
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
    ) -> dict[str, Any]:
        t0 = time.monotonic()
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
        self._emit(
            session_id,
            "session_start",
            {"model": model, "provider": provider, "message_seq": user_msg["seq"]},
        )

        final_text = ""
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

                # Support per-turn VCR replay suffix if a file isn't single-shot
                resp = self.provider_client.chat_stream(
                    messages=req_messages,
                    tools=list(STATIC_TOOLS),
                    model=model,
                    api_base=api_base,
                    api_key=api_key,
                    provider=provider,
                    on_delta=_on_delta,
                    cancel=self.cancel,
                    reasoning_effort=reasoning_effort,
                    pricing=pricing,
                    remote_data=remote_data,
                    local_prefixes=local_prefixes,
                    timeout=left_timeout,
                    record_path=record_path,
                    replay_path=replay_path,
                )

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

        self.store.update_session(session_id, status=status)
        self._emit(
            session_id,
            "run_end",
            {"status": status, "error": error, "duration_s": round(time.monotonic() - t0, 3)},
        )
        return {
            "session_id": session_id,
            "text": final_text,
            "status": status,
            "error": error,
            "timed_out": timed_out,
            "duration_s": round(time.monotonic() - t0, 3),
            "usage": _public_usage(usage_acc),
            "why_this": list(self.router.why_this_log),
        }
