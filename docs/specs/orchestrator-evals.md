# Spec · Orchestrator, Upgraded Blackboard & Evals (`fom/orchestrator/`, `evals/`)

**状态**：FROZEN · v0.5 · Track D & Track E  
**约束原则**：向后兼容 `fom/state.py` 现有 API 与全部 134 项单测；不新增 `fom/` 顶层 `.py` 文件。

## 1. `fom/state.py` 向后兼容增量升级
- 自动迁移 `control.sqlite3`（幂等 `ALTER TABLE tasks ADD COLUMN ...`）：
  - `parent_id TEXT`
  - `depends_on TEXT NOT NULL DEFAULT '[]'`
  - `verifier_spec TEXT NOT NULL DEFAULT '{}'`
  - `budget_usd REAL`
  - `heartbeat_at TEXT`
- `task_new(...)` 新增可选关键字参数：`parent_id=None, depends_on=None, verifier_spec=None, budget_usd=None`。
- `task_claim(...)`：检查 `depends_on` 列表中每个任务均已 `status == 'verified'`，否则抛 `RuntimeError("dependencies not verified: ...")`。
- 新增 `task_renew(root, task_id, token, extend_seconds=300) -> dict`（验证 token 未过期并续期 `lease_until`、更新 `heartbeat_at`）。
- 新增工作区发布指针（`handoff_refs` 表，建在 `private.sqlite3` / `shared.sqlite3`）：
  - 表结构：`handoff_refs(object_name TEXT PRIMARY KEY, read_hint TEXT NOT NULL, input_version TEXT NOT NULL, created_by_model TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'active', source_refs TEXT NOT NULL DEFAULT '[]', updated_at TEXT NOT NULL)`
  - `publish_handoff_ref(root, object_name, read_hint, input_version="1", space="shared", created_by_model="", source_refs=None, status="active") -> dict`
  - `list_handoff_refs(root, space="shared", status=None) -> list[dict]`

## 2. `fom/orchestrator/dag.py`
- `detect_cycle(edges: dict[str, list[str]]) -> list[str] | None`
- `create_task_graph(root, nodes: list[dict]) -> dict`（校验依赖与无环后批量建单，返回 `{created, order}`）
- `ready_tasks(root) -> list[dict]`（状态为 `pending` 或 `needs_revision` 且全部 `depends_on` 已 `verified`）
- `graph_summary(root, parent_id: str | None = None) -> dict`（按状态计数、阻塞边、总预算）

## 3. `fom/orchestrator/verifier.py`
- `VERIFIER_TYPES = ("command", "file_check", "independent_review")`
- `set_verifier_spec(root, task_id, spec: dict, actor: str = "user") -> dict`（若已有锁定 spec 且 `actor == "model"`，抛 `PermissionError` 防止模型改裁判！）
- `run_verifier(root, task_id, verifier_spec: dict | None = None, reviewer_fn=None, timeout: float = 60.0) -> dict`:
  - `command`：子进程绑定 Job Object 运行 `spec["command"]`，校验 `exit_code == spec.get("expect_exit", 0)` 及可选 `contains` / `not_contains`；
  - `file_check`：校验 `path` 存在、`min_bytes`、可选 `sha256`、可选 `required_json_keys`；
  - `independent_review`：调用 `reviewer_fn(task_dict)` 返回 `{passed: bool, evidence: str}`；
  - 结果写入 `state.task_verify(root, task_id, evidence=..., verifier=..., reject=not passed)` 并返回 `{passed, task_id, verifier_type, evidence, detail}`。

## 4. `fom/orchestrator/worktree.py`
- `class WorktreeManager(root: Path)`:
  - `allocate(worker_id: str, mode: str = "auto") -> dict`（Git 仓库尝试创建 `.fom/worktrees/<worker_id>`，非 Git 目录分配 `.fom/runs/<worker_id>/out` 隔离输出目录，返回 `{worker_id, path, mode, is_git}`）。
  - `release(worker_id: str, keep: bool = False) -> dict`

## 5. `fom/orchestrator/subagent.py` & `scheduler.py`
- `class SubagentRunner(root: Path, engine_exec_fn=None)`:
  - `spawn(task_id_or_prompt, model=None, budget_usd=None, timeout=180, isolate_worktree=False, role="worker") -> dict`（支持独立模型/预算/隔离目录，写回 `handoff_refs`）。
- `class AutonomousScheduler(root: Path, engine_exec_fn=None)`:
  - `drain(max_tasks: int = 5, max_usd: float | None = None, model: str | None = None) -> dict`（按 DAG 顺序执行 `ready_tasks`，自动跑 `verifier_spec`，空闲时零调用直接返回）。

## 6. `evals/` 统一报告格式
每次基准运行写入 `evals/reports/<suite>-<timestamp>.json`：
```json
{
  "suite": "reconcile_hard",
  "timestamp": "2026-12-25T15:00:00Z",
  "mode": "offline",
  "passed": true,
  "score": 1.0,
  "cases": [{"id": "...", "passed": true, "detail": {}}],
  "metrics": {
    "input_tokens": null,
    "cached_tokens": null,
    "output_tokens": null,
    "cost_usd": null,
    "elapsed_s": 0.12
  }
}
```
