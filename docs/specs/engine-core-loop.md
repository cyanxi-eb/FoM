# Spec · Native Core Engine (`fom/engine/`) & Desktop Bridge Isolation

**状态**：FROZEN · v0.5 · Track A & Track F  
**约束原则**：纯 Python 3.11+ 标准库（`http.client`/`urllib`/`sqlite3`/`threading`）；严格遵守 Append-Only Prefix Cache 纪律；保留 `fom/host.py` 兼容路径。

## 1. 增强 `fom/magpie.py`
- `discover()` 保持原有返回结构 `dict(selected, models, error)`，每条 model dict 新增透出：
  - `context_window`: int | None
  - `max_output_tokens`: int | None
  - `pricing`: dict | None（保留 `prompt`, `completion`, `input_cache_read`, `input_cache_write`）
  - `reasoning`: bool
  - `reasoning_levels`: list[str]
  - `native_endpoints`: list[str]
  - `local`: bool（调用 `fom.runtime.guard.is_local_model`）

## 2. `fom/engine/providers.py`
- 数据结构：
  - `ModelResponse`: `{text, tool_calls: [{id, name, arguments_json}], finish_reason, usage: {model_calls, tool_calls, input_tokens, cached_tokens, cache_write_tokens, output_tokens, cost_usd}, raw_events_count}`
- `class ProviderClient`:
  - `chat_stream(messages, tools, model, api_base, api_key, provider="openai-chat", on_delta=None, cancel=None, reasoning_effort=None, pricing=None, remote_data=True, local_prefixes=None, timeout=180, record_path=None, replay_path=None) -> ModelResponse`
  - 当 `remote_data is False` 且 `not is_local_model(model, api_base, local_prefixes)` 时，**在发起任何网络连接前**直接抛 `PermissionError("remote_data=false blocks non-local model ...")`。
  - 支持 `openai-chat`（SSE `/v1/chat/completions`）、`openai-responses`（SSE `/v1/responses`）、`anthropic`（SSE `/v1/messages` + `cache_control` 断点）。
  - 支持图片消息（`data:` URI / base64）。
  - 支持 VCR 录制（JSONL）与离线回放（零网络）。

## 3. `fom/engine/store.py`
- SQLite WAL 会话与事件溯源库：`<root>/.fom/sessions.sqlite3`
- 表：
  - `sessions(id PRIMARY KEY, title, model, provider, status, system_prompt, created_at, updated_at, total_input_tokens, total_cached_tokens, total_output_tokens, total_cost_usd, context_tokens, context_window, meta_json)`
  - `messages(seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id, role, content_json, tool_call_id, tool_name, evicted INTEGER DEFAULT 0, compacted INTEGER DEFAULT 0, spill_path TEXT, created_at)`
  - `events(seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id, type, payload_json, created_at)`（单调游标）
  - `approvals(id PRIMARY KEY, session_id, tool_name, summary, command_preview, status, decision, created_at, resolved_at)`
- 方法：`create_session`、`get_session`、`list_sessions`、`append_message`、`get_active_messages`、`emit_event`、`events_since(cursor, session_id=None, limit=200)`、`fork_session(session_id, up_to_seq=None)`、`create_approval`、`resolve_approval`、`wait_approval`、`update_usage`。

## 4. `fom/engine/context.py`
- 极简静态 System Prompt（~200 词，**永不随动态发现或轮次修改**，保护 Prefix Cache）。
- `SPILL_THRESHOLD_BYTES = 12_288`（12 KB）：超过阈值的工具输出自动落盘至 `<root>/.fom/spills/<id>.txt`，返回头尾预览与绝对路径指针。
- `ContextManager`:
  - `estimate_tokens(messages, system_prompt, tools) -> int`
  - `spill_if_large(tool_name, output: str) -> tuple[str, str | None]`
  - `build_request_messages(session_id, meter_note: str | None = None) -> list[dict]`（将 `meter_note` 仅追加到**尾部**，绝不改动前缀）
  - `evict_message(session_id, message_seq: int) -> bool`
  - `compact(session_id, summarizer_fn=None, keep_recent: int = 6) -> dict`（保留原始记录，将较早消息压缩为带 Trust Lattice 最低等级标记的摘要消息）

## 5. `fom/engine/tools.py`
- **绝对静态 5 原语 Tool Schemas**（`STATIC_TOOLS`）：
  1. `shell`: `{command, cwd?, timeout?, description?}`（接入 Job Object + PathGuard + Checkpoint 写前快照 + Output Spilling + Redaction）
  2. `fom_discover`: `{query, kind?: "all"|"tools"|"memory"|"mcp"|"skills"|"history"|"aesthetic", limit?}`（返回紧凑候选与 `origin`/`trust_level`，记录 `why_this` 事件）
  3. `fom_invoke`: `{target: "mcp"|"skill"|"artifact"|"db_sql", name, arguments?}`
  4. `fom_context`: `{action: "meter"|"read_spill"|"evict"|"compact"|"fork"|"checkpoints"|"rollback"|"side_effects", ...}`
  5. `fom_delegate`: `{action: "spawn"|"task_list"|"task_new"|"task_claim"|"task_submit"|"task_renew"|"verify"|"handoff_publish"|"handoff_list", ...}`

## 6. `fom/engine/hooks.py`, `loop.py`, `service.py`
- `HookManager`：`PreToolUse` / `PostToolUse` / `PreCompact` / `Stop`（可阻断或改写参数/结果）。
- `AgentLoop`：
  - 支持 `steering_queue: queue.Queue`（运行中实时注入用户新指令，无需杀死会话）；
  - 支持 `approval_mode`（`manual` 高危拦截、`auto` 低危放行、`full` 范围内免批）与异步 `approve(approval_id, decision)`；
  - 集成 `BudgetTracker`、`DoomLoopDetector`、`LayeredMemory.auto_index_turn`、`CheckpointManager`。
- `service.execute(root, prompt, model=None, session_id=None, magpie=True, provider=None, api_base=None, api_key=None, approval_mode="manual", remote_data=True, max_usd=None, max_tokens=None, timeout=360, on_event=None, cancel=None, steering_queue=None, images=None, record_path=None, replay_path=None, auto_approve_tools=False) -> dict`
  - 返回兼容 `host.execute` 的 dict：`{run_id, session_id, text, returncode, host: "native", model, usage, status, timed_out, idle_expired, duration_s, error, why_this}`。

## 7. `desktop/app.py` 信任桥接隔离契约（M0-03）
- 启动时生成随机 `FORGE_NONCE`（不写入 `window` 全局对象）。
- 在 `_page_from()` 注入顺序中，`forge_ui.js` 以 IIFE 闭包捕获 `nonce` 并通过 `window.__fomForgeMount` 或受控私有回调暴露**仅渲染接口**，**绝不**将 `nonce` 挂在 `window` 上。
- `forge_prepare_adopt` / `forge_prepare_rollback` / `forge_start` / `forge_verify` 等管理方法校验 `nonce`。
- `Bridge._start` 保留兼容旧测试调用路径（直接调 Python 方法 `api._start(...)`），但经 WebView `request("start", ...)` 外部 JS 调用时要求 `approved is True` 且校验交互nonce或显式用户事件标志（防止篡改的 `app.js` 静默无感后台执行）。
