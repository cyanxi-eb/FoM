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

    def _classify_no_candidate_reason(
        self,
        ready: list[dict[str, Any]],
        failed_ids: set[str],
    ) -> str:
        summary = graph_summary(self.root)
        blocked_edges = summary.get("blocked_edges") or []
        if any(edge.get("dep_status") == "submitted" for edge in blocked_edges):
            return "awaiting_verification"
        if failed_ids or ready or blocked_edges:
            return "blocked"
        return "idle"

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
        else:
            initial_ready = ready_tasks(self.root)
            if not initial_ready:
                stop_reason = self._classify_no_candidate_reason(initial_ready, failed_ids)
            else:
                while len(executed) < max_tasks:
                    ready = ready_tasks(self.root)
                    candidates = [t for t in ready if t["id"] not in failed_ids]
                    if not candidates:
                        stop_reason = self._classify_no_candidate_reason(ready, failed_ids)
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

                    try:
                        run_res = self.runner.spawn(
                            task["id"],
                            model=model,
                            budget_usd=effective_budget,
                        )
                    except Exception as exc:
                        failed.append(
                            {
                                "passed": False,
                                "task_id": task["id"],
                                "stage": "spawn",
                                "error": str(exc),
                            }
                        )
                        failed_ids.add(task["id"])
                        continue

                    spent_usd += float(run_res.get("cost_usd") or 0.0)
                    executed.append(run_res)

                    if task.get("verifier_spec"):
                        try:
                            ver_res = run_verifier(
                                self.root,
                                task["id"],
                                reviewer_fn=self.reviewer_fn,
                            )
                        except Exception as exc:
                            ver_res = {
                                "passed": False,
                                "task_id": task["id"],
                                "stage": "verify",
                                "error": str(exc),
                            }
                            run_res["verification"] = ver_res
                            failed.append(ver_res)
                            failed_ids.add(task["id"])
                        else:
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
