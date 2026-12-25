# Track F 交接单：Desktop v0.5 统一原生引擎工作台

- **日期**：2026-12-25
- **仓库**：`C:\Users\test\Desktop\FoM`
- **范围**：严格限定在独占写区内，未修改 `desktop/app.py` / `forge_*` / `fom/`，未执行 `git commit`。

## 修改与新增文件

1. `desktop/bridge.py`
   - 新增 `native` 与 `native:<model_id>` 路由调用 `fom.engine.service.execute(...)`：
     - 保留 `freehand`、`dsh`、`magpie`、`magpie:<id>` 走 `host.execute(...)`，零行为变更。
     - 为每个运行中的原生会话维护 `steering_queue`（`queue.Queue`），记录独立的 `engine_session_id`（不与 Freehand `session` 混淆）。
     - 透传 `images`、`remote_data`、`approval_mode`、`max_usd`、`max_tokens`、`timeout`、`on_event`、`cancel`、`steering_queue`。
     - 持久化 `why_this`、精确 `usage`（含 `cost_usd`、`cached_tokens`）和 `engine_session_id`。
     - `retry_allowed` 排除 `blocked` / `budget_exceeded` / `doom_loop`。
   - 升级 `poll`：
     - 无参时严格保持返回 `{"events": events, "running": self._running}`。
     - 传 `{"cursor": N, ...}` 时额外返回 SQLite WAL 增量事件 `events_wal` 与游标 `cursor`（来自 `SessionStore(self._root).events_since`）。
   - 新增控制与管理动作：
     - `steer`（实时向运行中原生会话注入纠偏指令）
     - `pending_approvals`（查询挂起审批并映射 `chat_id`）
     - `approve_tool`（支持 `allow` / `allow_session` / `deny`；`allow_session` 使用 `status="approved"` 并记录于 `self._session_allow`，对同一 `session_id` 后续审批请求自动放行）
     - `checkpoints` / `checkpoint_create` / `checkpoint_rollback`（复用 `CheckpointManager`，回滚记录至副作用账本）
     - `layered_memory`（复用 `LayeredMemory.search_all` / `remember` / `add_aesthetic_sample` / `search_aesthetic_samples`）
     - `capabilities`（合并 `catalog.search_tools`、`MCPManager.list_servers` / `discover_tools`、`SkillsLoader.list_skills`，并在 `finally` 关闭 MCP 连接）
     - `task_graph` / `new_dag_task` / `set_verifier` / `run_verify`（复用 `fom.orchestrator.dag`、`verifier` 与 `fom.state`）
     - `run_evals`（调用 `evals.runner.run_all(mode="offline")` 或指定 suite）
     - `context_meter`（读取 `SessionStore` 中当前会话上下文占用、缓存命中率与 `cost_usd`）
     - `epoch_gc_status`（读取 `RegretLedger` 列表与分类统计）

2. `desktop/ui/app.js` 与 `desktop/ui/style.css`
   - 模型选择器默认改为 `native`（`FoM 原生 · 跟随 Magpie`），新增 `native:<model_id>` 分组与 `本地` / `视觉` / `推理` 徽标及上下文窗口（如 `1M` / `272K`），保留 `Freehand` / `dsh` 兼容/对照选项。
   - **运行中插话纠偏**：原生引擎运行中保留输入框可用，提供「插话纠偏」按钮与 `Ctrl+Enter` 快捷键调用 `steer`。
   - **工具审批条**：同时监听 `approval_requested` 与 `approval_required` 事件并在轮询中兜底查询 `pending_approvals`，原地渲染 `[允许本次]` `[本会话允许]` `[拒绝]`。
   - **“Why This?” 溯源胶囊**：在助手回复中折叠展示 `why_this` 检索记录与来源；消息头显示 `cost_usd` 与缓存命中率。
   - **轮询游标模式**：`pollJobs()` 传入 `{ cursor: walCursor }` 并推进游标。
   - **右侧面板增强（`usage`）**：保留 6 项累计用量指标，新增当前会话上下文进度条/费用/缓存命中率、一键创建与回滚文件快照、不可逆外部副作用标记、Regret 台账统计及一键「运行离线基准」。
   - **任务板增强（`tasks`）**：显示 DAG 汇总（总计/就绪/已验证/阻塞）、`depends_on` 依赖标签、`verifier_spec` 预览、支持新建时附带依赖/验证命令、绑定验证命令并一键触发 `run_verify`（未处于 `submitted` 状态时按钮禁用并提示原因）。
   - **能力中心增强（`tools`）**：统一展示内置与项目工具、MCP Server 状态与工具、Skills 与预设列表。
   - **分层记忆面板增强（`memory`）**：展示 `global` / `project` 层、`trust_name` 与污染警告、支持选择 `project` / `user` / `device` 作用域添加记忆、展示审美正反例样本。
   - 保持全部 `test_ui_contract.py` 契约标记与 `forge_ui.js` nonce 隔离机制。

3. `desktop/FoM.spec`
   - `datas` 中确认包含 `forge_base/fom`（含 `fom/engine`、`fom/runtime`、`fom/protocol`、`fom/orchestrator`），并追加 `evals` 与 `extensions`（同时复制到 `forge_base/` 与顶层）。
   - `hiddenimports` 显式列出要求的全部 30 个新增子模块（`fom.engine.*`、`fom.runtime.*`、`fom.protocol.*`、`fom.orchestrator.*`、`evals`、`evals.runner`）。

4. `tests/test_desktop05.py`
   - 覆盖 `native` / `native:<model_id>` 路由、`steer` 注入、`pending_approvals` / `approve_tool`（含 `allow_session`）、`poll` 游标与无参兼容、检查点创建与回滚、分层记忆与能力中心、DAG 任务与 `run_verify`、`run_evals`、`context_meter`、`epoch_gc_status`、`FoM.spec` 校验。

## 验证结果

- `node --check desktop/ui/app.js`：通过（exit 0）。
- `python -m unittest tests.test_desktop05 tests.test_desktop tests.test_desktop02 tests.test_desktop03 tests.test_desktop_p0 tests.test_ui_contract -v`：**31 / 31 全部通过**（5.266s）。

## 说明与风险

- `fom.engine.loop` 发射的事件名为 `approval_requested`（非 `approval_required`），已在 `bridge.py` 与 `app.js` 同时兼容两者。
- `fom.engine.store.SessionStore.resolve_approval` 原生只把 `allow/approve/...` 映射为 `approved`，`bridge.py` 对 `allow_session` 显式传 `status="approved"` 避免被误判为 `denied`。
- `fom.state.task_verify` 要求任务处于 `submitted` 状态，`tests/test_desktop05.py` 与 UI 禁用态均已遵循该约束。
- 未改动范围外文件，工作区仅存在原有未跟踪文件 `collab/reviews/20261225-v0.5-review.md`。
