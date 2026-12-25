# Handoff · Track A（Native Core Agent Engine）

- **日期**：2026-12-25
- **分支/仓库**：`C:\Users\test\Desktop\FoM`
- **规格书**：`docs/specs/engine-core-loop.md`
- **状态**：已完成并通过全部离线单测（28/28 OK）

## 1. 交付文件（严格限于独占写区）

### 修改文件
- `fom/magpie.py`
  - 保留 `base()` 的 loopback 严格校验与 `NoRedirect`
  - `discover()` 新增透出：`context_window`、`max_output_tokens`、`pricing`（`prompt`/`completion`/`input_cache_read`/`input_cache_write`）、`reasoning`、`reasoning_levels`、`native_endpoints`、`local`（调 `fom.runtime.guard.is_local_model`）
  - 支持识别 `openai-responses`、`anthropic`、`openai-chat`
- `fom/work.py`
  - `--host` 增加 `"native"`
  - `args.host == "native"` 路由至 `fom.engine.service.execute(...)`；`args.host in ("freehand", "dsh")` 完整保留 `host.execute(...)` 兼容路径
- `fom/__main__.py`
  - `run`（及 `runs`/`usage`）支持 `--host native`（通过 `_option_string_actions["--host"].choices` 扩展，未触碰 `fom/host.py`）
  - `launch()` 对 `native` 路由至 `fom.engine.service.execute`，且继续执行 `policy.check_launch`（含 `--approve` 门禁）
  - 注册 v0.5 子命令：`mcp`、`skills`、`checkpoint`、`epoch-gc`、`memory`（定义位于 `fom/engine/cli.py`，未在 `fom/` 顶层新增 `.py` 文件）

### 新增/更新模块
- `fom/engine/__init__.py`：统一导出核心类与控制接口
- `fom/engine/providers.py`：纯标准库（`http.client`）多协议 SSE 客户端
  - `ModelResponse` 数据结构与 `ProviderClient.chat_stream(...)`
  - `remote_data=False` 对非本地模型在**任何网络连接前**硬抛 `PermissionError`
  - 支持 `openai-chat`（含 `stream_options.include_usage`、增量 `tool_calls`、`prompt_tokens_details.cached_tokens`）、`openai-responses`（`output_text.delta`、`output_item.added/done`、`function_call_arguments.delta`、`response.completed`）、`anthropic`（`system`/`tools` `cache_control: ephemeral` 断点、`tool_use`、并将 Anthropic `input_tokens` 归一化为含 cache read/write 以对齐 `compute_cost_usd`）
  - 兼容非流式 JSON 响应回退
  - 原生图片输入（`image_url` / `input_image` / `image` block，不依赖 `fom/vision.py`）
  - VCR 录制（JSONL，不含 API key）与零网络确定性回放
  - 支持 `cancel` 事件中断 SSE 读取
- `fom/engine/store.py`：SQLite WAL 会话与事件溯源库 `<root>/.fom/sessions.sqlite3`
  - 冻结表：`sessions`、`messages`、`events`、`approvals`
  - 实现 `create_session`/`get_session`/`list_sessions`/`append_message`/`get_active_messages`/`get_all_messages`/`emit_event`/`events_since`/`fork_session`/`create_approval`/`resolve_approval`/`wait_approval`/`update_usage`
  - `emit_event` 对负载执行 `redact_obj`
- `fom/engine/context.py`：KV Prefix Cache 保护上下文管理
  - 极简静态 `STATIC_SYSTEM_PROMPT`（约 195 词，永不随动态发现或轮次修改）
  - `SPILL_THRESHOLD_BYTES = 12_288`，`spill_if_large` 自动落盘 `<root>/.fom/spills/<id>.txt` 并返回头尾预览与绝对路径指针
  - `ContextManager`：`estimate_tokens`、`read_spill`（防路径穿越）、`build_request_messages`（`meter_note` 仅追加尾部）、`evict_message`、`compact`（保留原始行标记 `compacted=1`，摘要继承 `combine_trust` 最低等级）
- `fom/engine/tools.py`：绝对静态 5 原语 `STATIC_TOOLS` 与 `StaticToolRouter`
  - `shell`（Job Object `attach_subprocess` + `PathGuard` 校验/提示 + 可选写前 `CheckpointManager.snapshot` + `redact_text` + `spill_if_large` + 副作用登记）
  - `fom_discover`（统一查 `catalog`/`LayeredMemory`/`MCPManager`/`SkillsLoader`/`history`+`sessions.sqlite3`/`aesthetic_samples`，记录 `why_this` 事件与汇总）
  - `fom_invoke`（`mcp` / `skill` / `artifact` / `db_sql`）
  - `fom_context`（`meter` / `read_spill` / `evict` / `compact` / `fork` / `checkpoints` / `rollback` / `side_effects`）
  - `fom_delegate`（`spawn` / `task_list` / `task_new` / `task_claim` / `task_submit` / `task_renew` / `verify` / `handoff_publish` / `handoff_list`）
- `fom/engine/hooks.py`：`HookManager`（`PreToolUse` / `PostToolUse` / `PreCompact` / `Stop`，支持阻断与参数/输出改写，异常 fail-closed）
- `fom/engine/loop.py`：`AgentLoop`（多轮执行、`steering_queue` 实时插话、`approval_mode` 与异步挂起审批、`BudgetTracker` + `DoomLoopDetector` 硬熔断、>=70% 尾部 meter 提示、>=85% 自动 compact、`LayeredMemory.auto_index_turn`、事件全程落盘）
- `fom/engine/service.py`：兼容 `host.execute` 返回契约的 `execute(...)` 入口，以及 `submit_steering`、`resolve_approval`、`list_events`、`get_session`、`list_sessions` 控制接口；运行摘要同步写入 `.fom/runs/<run_id>.json`
- `fom/engine/cli.py`：`mcp` / `skills` / `checkpoint` / `epoch-gc` / `memory` CLI 注册
- `tests/test_engine.py`：12 个离线单测用例覆盖全部规格要求

## 2. 验证结果

执行命令：
```powershell
python -m unittest tests.test_engine tests.test_integration tests.test_policy -v
```
结果：`Ran 28 tests in 10.733s` → **OK**。

覆盖验证项：
1. `magpie.discover()` 新字段透出（含本地/远程判定与 `openai-responses` 识别）
2. `openai-chat` SSE 文本 + 增量 `tool_calls` + cached token 精确计费 + 原生图片输入
3. `openai-responses` SSE 文本 + `function_call` + cached usage + 原生图片输入
4. `anthropic` SSE 文本 + `tool_use` + `cache_control` 断点 + cache read/creation 归一化计费 + 原生图片输入
5. `remote_data=False` 零网络硬拦截 `gs-ds/deepseek-flash`、放行 `200/qwen3.8`
6. VCR 录制（JSONL）与零网络回放完全一致
7. Output Spilling（>12 KB 落盘 + `read_spill` 读回）、尾部 `meter_note`、Context Compaction（保留原始记录 + Trust 降级至 `EXTERNAL_DATA`）
8. Mid-turn Steering 实时插话生效
9. In-flight Tool Approval 挂起与允许/拒绝（Windows `cmd.exe` 与 POSIX 分支兼容）
10. `BudgetExceededError`（token 限额）与 `DoomLoopError`（重复失败）硬熔断
11. `fom_discover` → `why_this`、`fom_invoke(db_sql)`、`fom_delegate(handoff_publish/list)` 闭环
12. CLI `checkpoint`/`mcp`/`skills`/`memory`/`epoch-gc` 及 `fom run --host native` `--approve` 门禁

## 3. 备注与后续对接建议（给 Track F / Desktop）
- Desktop 侧可通过 `fom.engine.service.execute(..., on_event=..., steering_queue=...)` 启动原生引擎；
- 实时事件流支持 `fom.engine.service.list_events(root, cursor=..., session_id=...)` 基于单调 `seq` 游标增量拉取；
- 运行中插话调用 `fom.engine.service.submit_steering(session_id, text, images=...)`；
- 审批决策调用 `fom.engine.service.resolve_approval(root, approval_id, decision)`。
- 未执行 `git commit`，待总控统一审查与合并。
