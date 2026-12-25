# Handoff · Track D · Orchestrator, Upgraded Blackboard & Verifiers

- **时间**：2026-12-25 15:27
- **执行方**：Antigravity (Track D 执行工程师)
- **归属 Track**：Track D
- **对应规格**：`docs/specs/orchestrator-evals.md`

## 1. 完成了什么
1. **向后兼容升级 `fom/state.py`**：
   - 在 `_CONTROL_SCHEMA` 及幂等迁移函数 `_migrate_control(conn)` 中（`init()` 与 `_connect_control()` 均会调用）为 `tasks` 表自动补齐 5 个新列：`parent_id`、`depends_on`、`verifier_spec`、`budget_usd`、`heartbeat_at`，并建立 `idx_tasks_parent` 索引；迁移过程对并发 `"duplicate column name"` 做容错，且不丢旧数据。
   - `task_new(...)` 增加可选参数 `parent_id=None, depends_on=None, verifier_spec=None, budget_usd=None`（CLI `task new` 同步增加 `--parent-id` / `--depends-on` / `--verifier-spec` / `--budget-usd`，保留原位置参数）。仅在传入非默认值时才把对应字段写入 `created` 事件 `detail`，保证原有单测 `detail == {"input_version": ...}` 100% 兼容。
   - `_task_dict` 解码 `depends_on` 为 `list[str]`、`verifier_spec` 为 `dict`。
   - `task_claim(...)` 在确认任务可领取后校验 `depends_on` 中每个任务均存在且 `status == 'verified'`，否则抛 `RuntimeError("dependencies not verified: ...")`；同时写入 `heartbeat_at`。
   - 新增 `task_renew(root, task_id, token, extend_seconds=300)`（及 CLI `task renew`）：校验 token 与租约未过期，按 `max(old_lease, now_ts) + extend` 顺延 `lease_until` 并更新 `heartbeat_at`，记录 `renewed` 事件，返回时隐藏 `claim_token`。
   - 新增工作区发布指针表 `handoff_refs` 及 API `publish_handoff_ref` / `list_handoff_refs`（及 CLI `handoff publish|list`），严格建在 `private.sqlite3` / `shared.sqlite3` 中并沿用 `_workspace_authorizer` 隔离控制库。
2. **新增 `fom/orchestrator/` 编排模块**：
   - `dag.py`：`detect_cycle`（三色 DFS 返回环路径或 `None`）、`create_task_graph`（支持临时 key / 已有 task_id 引用与 `parent_id` 拓扑排序批量建单）、`ready_tasks`、`graph_summary`。
   - `verifier.py`：`VERIFIER_TYPES = ("command", "file_check", "independent_review")`、`set_verifier_spec`（已有非空 spec 时禁止 `actor="model"` 覆写，抛 `PermissionError`，并在 `BEGIN IMMEDIATE` 事务内校验防并发绕过）、`run_verifier`（支持 command / file_check / independent_review 并写回 `state.task_verify(..., reject=not passed)`）。已通过 `try/except ImportError` 与 Track B `fom.runtime.job_object.attach_subprocess` 解耦。
   - `worktree.py`：`WorktreeManager(root)` 支持 Git 仓库 `git worktree add` 与非 Git 目录 `.fom/runs/<worker_id>/out` 隔离输出目录及 `release(worker_id, keep=False)` 清理。
   - `subagent.py`：`SubagentRunner(root, engine_exec_fn=None)` 支持独立模型、预算、超时、可选 worktree 隔离、自动领取/提交任务与回写 `handoff_refs`。
   - `scheduler.py`：`AutonomousScheduler(root, engine_exec_fn=None, reviewer_fn=None)` 实现 `drain(max_tasks=5, max_usd=None, model=None)`：空闲立即零调用退出，按 DAG 就绪队列执行并自动运行 `verifier_spec`，单轮内跳过验证驳回任务避免死循环，受预算上限控制。
   - `__init__.py`：统一导出 Track D 公共接口。
3. **新增测试 `tests/test_orchestrator.py`**：覆盖旧库自动迁移、`depends_on` 门控、`task_renew`、`handoff_refs`、CLI 新参数、DAG 环检测/拓扑建图/就绪推进/汇总、三种 Verifier 及防模型篡改锁、非 Git/真实临时 Git worktree、Subagent 及 Scheduler 端到端 mock DAG 排干与预算终止。

## 2. 修改/新增文件清单
- `fom/state.py` — 增量升级（幂等迁移、`depends_on` 门控、`task_renew`、`handoff_refs`、CLI 扩展）
- `fom/orchestrator/__init__.py` — 导出 Track D 公共接口
- `fom/orchestrator/dag.py` — 新建
- `fom/orchestrator/verifier.py` — 新建
- `fom/orchestrator/worktree.py` — 新建
- `fom/orchestrator/subagent.py` — 新建
- `fom/orchestrator/scheduler.py` — 新建
- `tests/test_orchestrator.py` — 新建
- `collab/handoffs/20261225-track-d-orchestrator.md` — 新建（本交接单）

## 3. 验证证据（必须如实记录真实执行输出）
- 执行命令：`python -m unittest tests.test_orchestrator tests.test_state -v`
- 结果：`Ran 42 tests in 1.975s` / `OK`（16 项新增编排与升级测试 + 26 项原有 `test_state` 测试全部通过）
- 未验证范围：
  - 未与 Track B 尚未落地的真实 `fom/runtime/job_object.py` 联合验证 Windows Job Object 进程树回收路径（当前通过 `try/except ImportError` 优雅回退为 `attach_subprocess = None`）。
  - 未在全仓库运行 `discover`（避免与并行 Track 改动产生耦合噪音）；未执行 `git commit`。
  - `SubagentRunner` / `AutonomousScheduler` 使用 mock `engine_exec_fn` 与 `reviewer_fn` 验证，未接入真实外部 LLM API。

## 4. 遗留风险与下一步建议
- Track B 合入 `fom/runtime/job_object.py` 后，请核对 `attach_subprocess(proc)` 的函数签名；若其为上下文管理器或接收 PID 而非 `Popen` 对象，需在 `fom/orchestrator/verifier.py` 做一处适配并补一条集成测试。
- `AutonomousScheduler.drain()` 当前对单次 `drain` 内 `spent_usd >= max_usd` 采用“任务完成后立即停止”的后置硬停策略；若后续需要严格事前预留预算，可结合引擎 token 估算器增加 pre-flight 检查。
