"""Autonomous DAG scheduler that drains ready tasks within a budget cap."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fom.orchestrator.dag import graph_summary, ready_tasks
from fom.orchestrator.subagent import SubagentRunner
from fom.orchestrator.verifier import run_verifier


class AutonomousScheduler:
    """Drain ready tasks from the durable control board in dependency order."""

    def __init__(
        self,
        root: Path | str,
        engine_exec_fn: Callable[[dict[str, Any]], Any] | None = None,
        reviewer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ):
        self.root = Path(root).resolve()
        self.engine_exec_fn = engine_exec_fn
        self.reviewer_fn = reviewer_fn
        self.runner = SubagentRunner(self.root, engine_exec_fn=engine_exec_fn)

    def drain(
        self,
        max_tasks: int = 5,
        max_usd: float | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Execute ready tasks up to ``max_tasks`` / ``max_usd``.

        When no tasks are ready, returns immediately with zero engine calls.
        """
        executed: list[dict[str, Any]] = []
        verified: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        failed_ids: set[str] = set()
        spent_usd = 0.0
        stop_reason: str | None = None

        if max_tasks <= 0:
            stop_reason = "max_tasks"
        elif not ready_tasks(self.root):
            stop_reason = "idle"
        else:
            while len(executed) < max_tasks:
                ready = ready_tasks(self.root)
                candidates = [t for t in ready if t["id"] not in failed_ids]
                if not candidates:
                    stop_reason = "blocked" if ready else "idle"
                    break
                if max_usd is not None and spent_usd >= max_usd:
                    stop_reason = "budget_exhausted"
                    break

                task = candidates[0]
                task_budget = task.get("budget_usd")
                if max_usd is not None:
                    remaining = max(0.0, float(max_usd) - spent_usd)
                    effective_budget = (
                        min(float(task_budget), remaining) if task_budget is not None else remaining
                    )
                else:
                    effective_budget = task_budget

                run_res = self.runner.spawn(
                    task["id"],
                    model=model,
                    budget_usd=effective_budget,
                )
                spent_usd += float(run_res.get("cost_usd") or 0.0)
                executed.append(run_res)

                if task.get("verifier_spec"):
                    ver_res = run_verifier(
                        self.root,
                        task["id"],
                        reviewer_fn=self.reviewer_fn,
                    )
                    run_res["verification"] = ver_res
                    if ver_res["passed"]:
                        verified.append(ver_res)
                    else:
                        failed.append(ver_res)
                        failed_ids.add(task["id"])

                if max_usd is not None and spent_usd >= max_usd:
                    stop_reason = "budget_exhausted"
                    break

            if stop_reason is None:
                stop_reason = "max_tasks"

        return {
            "executed": executed,
            "verified": verified,
            "failed": failed,
            "spent_usd": round(spent_usd, 6),
            "max_usd": max_usd,
            "stop_reason": stop_reason,
            "remaining_ready": len(ready_tasks(self.root)),
            "summary": graph_summary(self.root),
        }
