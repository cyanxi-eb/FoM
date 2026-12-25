"""First-class subagent spawning primitive with model/budget/worktree isolation."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Callable

from fom import state
from fom.orchestrator.worktree import WorktreeManager


def _looks_like_existing_task(root: Path, value: str) -> dict[str, Any] | None:
    if not value or not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate.startswith("task-"):
        return None
    try:
        return state.task_show(root, candidate)
    except ValueError:
        return None


class SubagentRunner:
    """Spawn a worker subagent bound to a durable task, budget, and optional worktree."""

    def __init__(
        self,
        root: Path | str,
        engine_exec_fn: Callable[[dict[str, Any]], Any] | None = None,
    ):
        self.root = Path(root).resolve()
        self.engine_exec_fn = engine_exec_fn
        self.worktrees = WorktreeManager(self.root)

    def spawn(
        self,
        task_id_or_prompt: str,
        model: str | None = None,
        budget_usd: float | None = None,
        timeout: float = 180,
        isolate_worktree: bool = False,
        role: str = "worker",
    ) -> dict[str, Any]:
        if self.engine_exec_fn is None:
            raise RuntimeError("engine_exec_fn is not configured")
        raw_input = str(task_id_or_prompt or "").strip()
        if not raw_input:
            raise ValueError("task_id_or_prompt is required")

        task = _looks_like_existing_task(self.root, raw_input)
        if task is None:
            title = raw_input.splitlines()[0][:80]
            task = state.task_new(
                self.root,
                title=title,
                description=raw_input,
                source_refs=["subagent:prompt"],
                budget_usd=budget_usd,
            )
        task_id = task["id"]
        safe_role = "".join(ch for ch in str(role or "worker") if ch.isalnum() or ch in "-_") or "worker"
        worker_id = f"{safe_role}-{uuid.uuid4().hex[:8]}"

        lease_seconds = max(60.0, float(timeout) + 60.0)
        claimed = state.task_claim(
            self.root,
            task_id,
            owner=worker_id,
            lease_seconds=lease_seconds,
        )
        token = claimed["token"]
        effective_budget = budget_usd if budget_usd is not None else task.get("budget_usd")

        workdir_info: dict[str, Any] | None = None
        keep_worktree = False
        try:
            if isolate_worktree:
                workdir_info = self.worktrees.allocate(worker_id, mode="auto")

            context: dict[str, Any] = {
                "task_id": task_id,
                "task": task,
                "prompt": task.get("description") or task.get("title") or "",
                "model": model,
                "budget_usd": effective_budget,
                "timeout": timeout,
                "role": safe_role,
                "worker_id": worker_id,
                "workdir": workdir_info["path"] if workdir_info else str(self.root),
                "root": str(self.root),
            }
            raw_out = self.engine_exec_fn(context)
            if isinstance(raw_out, dict):
                exec_out = raw_out
            else:
                text = str(raw_out)
                exec_out = {"handoff": text, "result": text}

            if exec_out.get("ok") is False or int(exec_out.get("returncode") or 0) != 0:
                raise RuntimeError(str(exec_out.get("error") or "subagent execution failed"))

            handoff = str(exec_out.get("handoff") or exec_out.get("result") or "completed").strip()
            if not handoff:
                handoff = "completed"
            result_text = str(exec_out.get("result") if exec_out.get("result") is not None else handoff)
            extra_refs = exec_out.get("source_refs") or []
            if not isinstance(extra_refs, list):
                extra_refs = [str(extra_refs)]
            if not task.get("source_refs") and not extra_refs:
                extra_refs = [f"subagent:{worker_id}"]
            cost_usd = float(exec_out.get("cost_usd") or 0.0)
            keep_worktree = bool(exec_out.get("keep_worktree", False))

            submitted = state.task_submit(
                self.root,
                task_id,
                token,
                handoff=handoff,
                result=result_text,
                source_refs=extra_refs,
            )

            object_name = str(exec_out.get("object_name") or f"task:{task_id}").strip()
            read_hint = str(exec_out.get("read_hint") or handoff[:200]).strip()
            handoff_ref = state.publish_handoff_ref(
                self.root,
                object_name=object_name,
                read_hint=read_hint,
                input_version=submitted["input_version"],
                space="shared",
                created_by_model=model or "",
                source_refs=submitted["source_refs"],
                status="active",
            )

            return {
                "task_id": task_id,
                "worker_id": worker_id,
                "role": safe_role,
                "model": model,
                "status": submitted["status"],
                "handoff": handoff,
                "result": result_text,
                "cost_usd": cost_usd,
                "budget_usd": effective_budget,
                "handoff_ref": handoff_ref,
                "worktree": workdir_info,
            }
        except Exception as exc:
            try:
                state.task_pause(
                    self.root,
                    task_id,
                    f"Subagent failed: {str(exc)[:300]}",
                    token=token,
                )
            except (RuntimeError, ValueError):
                pass
            raise
        finally:
            if workdir_info is not None:
                self.worktrees.release(worker_id, keep=keep_worktree)
