# Handoff · Track B (Runtime & Enforcement)

- **时间**：2026-12-25
- **执行方**：Track B Runtime & Enforcement Subagent
- **归属 Track**：Track B (`fom/runtime/`)
- **对应规格**：`docs/specs/runtime-enforcement.md`

## 1. 完成了什么
按冻结规格书 `docs/specs/runtime-enforcement.md` 完成全部纯标准库（Python 3.11+，无第三方依赖）运行时隔离与策略执行模块，并接入 `fom/host.py` 与升级 `fom/policy.py`：

1. **`fom/runtime/job_object.py`**：
   - 纯 `ctypes` 封装 Windows Job Object（`CreateJobObjectW`、`SetInformationJobObject(JobObjectExtendedLimitInformation)`、`AssignProcessToJobObject`、`TerminateJobObject`、`OpenProcess`、`CloseHandle`），完整设置 `argtypes`/`restype` 并做 ABI 尺寸校验（x64实测：`BASIC=64`, `IO=48`, `EXT=144`）。
   - 支持 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 与可选 `JOB_OBJECT_LIMIT_JOB_MEMORY`。
   - 提供 `JobObjectHandle`（含 `assign`、`terminate`、`close`、上下文管理与 `last_error`）、`create_job(memory_mb=None, kill_on_close=True)`、`attach_subprocess(proc, memory_mb=None)`。
   - 非 Windows 优雅返回 `None`；权限/嵌套 Job 限制失败时记录 debug 日志并安全返回 `False`/`None`、关闭句柄，绝不阻断启动；对非 `subprocess.Popen` 的 mock/假对象（无 `_handle`）不会误调 `OpenProcess(pid)`。
   - 在 `fom/host.py` 的 `_popen` 中挂载 Job Object（存 `proc._fom_job`），在 `_kill_tree` 中优先调用 `job.terminate(1)`，在 `execute()` 的 `finally` 中安全 `job.close()`。
2. **`fom/runtime/checkpoint.py`**：
   - `CheckpointManager(root)`：存于 `<root>/.fom/checkpoints/`（内容寻址 `objects/<sha256>`、`snapshots/<cp_id>.json`、`side_effects.jsonl`）。
   - 排除目录：`.fom`、`.git`、`releases`、`__pycache__`、`node_modules`、`dist`、`build`。
   - 实现 `snapshot`、`list_checkpoints`、`diff`、`rollback`（仅作用域内恢复与清理，跳过缺失/损坏对象，绝不碰 `.fom/`）、`record_side_effect`、`list_side_effects`。
   - 写入全部原子化（临时文件 + `os.replace`），校验 `cp_id` 与路径逃逸。
3. **`fom/runtime/budget.py`**：
   - `BudgetExceededError(reason)`、`DoomLoopError(signature, count)`。
   - `compute_cost_usd(usage, pricing)`：兼容字符串/浮点价格与 dsh camelCase 字段；按 `uncached = max(0, input_tokens - cached_tokens - cache_write_tokens)` 扣除缓存 Token；缺少定价（含 `cached_tokens > 0` 时缺 `input_cache_read` 或 `cache_write_tokens > 0` 时缺 `input_cache_write`）诚实返回 `None`。
   - `BudgetTracker(max_usd=None, max_tokens=None, max_seconds=None)`（支持注入 `_clock` 便于单测）与 `DoomLoopDetector(window=4)`（连续相同签名或连续失败触发熔断）。
4. **`fom/runtime/guard.py`**：
   - `PathGuard(root, read_paths=None, write_paths=None)`：规范化路径、防 `..` 与 symlink 逃逸、支持子路径前缀与 glob 规则、`resolve_safe/check_read/check_write/assert_read/assert_write`（空列表 `write_paths=[]` 拒绝全部写入）。
   - `is_local_model(model_id, api_base=None, local_prefixes=None)`：显式本地前缀（`200/`、`local/`、`ollama/`、`lmstudio/`、`vllm/` 及自定义 `local_prefixes`）返回 `True`；`gs-ds/*`、`codex/*`、`gemini/*`、`anthropic/*`、`openai/*` 等已知远端前缀及 Magpie 网关（`127.0.0.1:3425` / `localhost:3425` / `[::1]:3425`）下的未知模型均返回 `False`（fail-closed）；非 Magpie 的直连 loopback/RFC1918 且非已知远端前缀返回 `True`。
5. **`fom/runtime/redact.py`**：
   - `redact_text(text, limit=None)` 与 `redact_obj(obj, limit=None)`：精准替换私钥块、Bearer、API Key（`sk-`、`ghp_`、`github_pat_`、`AIza`）、URL userinfo 凭据、敏感键值字段，保留同字符串内正常正文；修复 `Authorization: Bearer ...` 避免双重 `[REDACTED]`。
6. **`fom/policy.py`**：
   - `FIELDS` 增补 `access.local_models`、`budget.max_tokens`、`autonomy.evolution`。
   - 默认 `hosts` 扩展为 `{"native", "freehand", "dsh"}`。
   - 单向收紧求交：`approval`、`max_seconds`、`task_usd`、`max_tokens`、`remote_data`、`hosts`、`read`/`write`、`local_models`。
   - 新增 `enforcement_matrix(cfg, host="freehand") -> {enforced, advisory, unsupported}`：`native` 将 `remote_data=false`、`task_usd`、`max_tokens`、`read/write` 标为 `enforced`（`read/write` 同时在 `advisory` 提醒通用 shell 边界）；`freehand`/`dsh` 保留原有 `unsupported` 项。
   - `check_launch(args, cfg)` 基于 `enforcement_matrix(cfg, args.host)` 判定，保持 `resolve()` 返回结构向后兼容。

## 2. 修改/新增文件清单
- `fom/runtime/__init__.py` — 导出 Track B 公共 API
- `fom/runtime/job_object.py` — 新增 Windows Job Object `ctypes` 封装
- `fom/runtime/checkpoint.py` — 新增内容寻址快照引擎与副作用日志
- `fom/runtime/budget.py` — 新增成本计算、预算跟踪器与空转检测器
- `fom/runtime/guard.py` — 新增 `PathGuard` 与 `is_local_model`
- `fom/runtime/redact.py` — 新增精准脱敏管线
- `fom/policy.py` — 增量升级 `FIELDS`、默认 `hosts`、单向收紧求交、`enforcement_matrix` 与 `check_launch`
- `fom/host.py` — 在 `_popen`、`_kill_tree`、`execute` 的 `finally` 接入 Job Object
- `tests/test_runtime.py` — 新增 Runtime 单元与真实子/孙进程 Job Object 测试
- `tests/test_policy.py` — 追加 v0.5 字段、收紧求交与 `enforcement_matrix` 测试（原有断言全部保留）
- `collab/handoffs/20261225-track-b-runtime.md` — 本交接单

## 3. 验证证据（真实执行输出）
- 执行命令：`python -m unittest tests.test_runtime tests.test_policy tests.test_host -v`
- 结果：
```text
test_budget_tracker_limits (tests.test_runtime.TestBudgetAndLoop.test_budget_tracker_limits) ... ok
test_compute_cost_usd_deducts_cached_tokens (tests.test_runtime.TestBudgetAndLoop.test_compute_cost_usd_deducts_cached_tokens) ... ok
test_compute_cost_usd_missing_pricing_returns_none (tests.test_runtime.TestBudgetAndLoop.test_compute_cost_usd_missing_pricing_returns_none) ... ok
test_doom_loop_detector (tests.test_runtime.TestBudgetAndLoop.test_doom_loop_detector) ... ok
test_corrupt_object_skipped_and_bad_id_rejected (tests.test_runtime.TestCheckpointManager.test_corrupt_object_skipped_and_bad_id_rejected) ... ok
test_diff_and_rollback (tests.test_runtime.TestCheckpointManager.test_diff_and_rollback) ... ok
test_scoped_snapshot_only_touches_scope (tests.test_runtime.TestCheckpointManager.test_scoped_snapshot_only_touches_scope) ... ok
test_side_effects_journal (tests.test_runtime.TestCheckpointManager.test_side_effects_journal) ... ok
test_snapshot_excludes_ignored_dirs_and_deduplicates (tests.test_runtime.TestCheckpointManager.test_snapshot_excludes_ignored_dirs_and_deduplicates) ... ok
test_is_local_model_magpie_distinction (tests.test_runtime.TestGuardAndLocalModel.test_is_local_model_magpie_distinction) ... ok
test_path_guard_containment_and_rw_rules (tests.test_runtime.TestGuardAndLocalModel.test_path_guard_containment_and_rw_rules) ... ok
test_path_guard_symlink_escape (tests.test_runtime.TestGuardAndLocalModel.test_path_guard_symlink_escape) ... skipped 'Symlink privilege not available on this host'
test_context_manager_and_idempotent_close (tests.test_runtime.TestJobObject.test_context_manager_and_idempotent_close) ... ok
test_fake_object_does_not_open_unrelated_pid (tests.test_runtime.TestJobObject.test_fake_object_does_not_open_unrelated_pid) ... ok
test_invalid_memory_mb_rejected (tests.test_runtime.TestJobObject.test_invalid_memory_mb_rejected) ... ok
test_non_windows_returns_none (tests.test_runtime.TestJobObject.test_non_windows_returns_none) ... ok
test_real_child_and_grandchild_killed_on_close (tests.test_runtime.TestJobObject.test_real_child_and_grandchild_killed_on_close) ... ok
test_redact_obj_recursive (tests.test_runtime.TestRedact.test_redact_obj_recursive) ... ok
test_redact_text_preserves_surrounding_content (tests.test_runtime.TestRedact.test_redact_text_preserves_surrounding_content) ... ok
test_bad_key (tests.test_policy.TestPolicy.test_bad_key) ... ok
test_default_hosts_include_native (tests.test_policy.TestPolicy.test_default_hosts_include_native) ... ok
test_enforcement_matrix_native_vs_external (tests.test_policy.TestPolicy.test_enforcement_matrix_native_vs_external) ... ok
test_intersection (tests.test_policy.TestPolicy.test_intersection) ... ok
test_project_cannot_grant (tests.test_policy.TestPolicy.test_project_cannot_grant) ... ok
test_unsupported (tests.test_policy.TestPolicy.test_unsupported) ... ok
test_v05_fields_and_tightening (tests.test_policy.TestPolicy.test_v05_fields_and_tightening) ... ok
test_cmd_wrapper_uses_original_tokens (tests.test_host.HostTest.test_cmd_wrapper_uses_original_tokens) ... ok
test_dsh_magpie_and_model_rejected (tests.test_host.HostTest.test_dsh_magpie_and_model_rejected) ... ok
test_dsh_run_command_usage_and_ledger (tests.test_host.HostTest.test_dsh_run_command_usage_and_ledger) ... ok
test_freehand_run_streams_ledger_without_text (tests.test_host.HostTest.test_freehand_run_streams_ledger_without_text) ... ok
test_host_failures_and_argument_validation (tests.test_host.HostTest.test_host_failures_and_argument_validation) ... ok
test_magpie_freehand_dot_cmd_wrapper (tests.test_host.HostTest.test_magpie_freehand_dot_cmd_wrapper) ... ok
test_missing_usage_stays_none (tests.test_host.HostTest.test_missing_usage_stays_none) ... ok
test_reasoning_events_never_reach_ledger (tests.test_host.HostTest.test_reasoning_events_never_reach_ledger) ... ok
test_spawn_error_writes_failed_record_and_raises (tests.test_host.HostTest.test_spawn_error_writes_failed_record_and_raises) ... ok
test_stdin_receives_prompt_bytes (tests.test_host.HostTest.test_stdin_receives_prompt_bytes) ... ok
test_timeout_kills_and_marks_run (tests.test_host.HostTest.test_timeout_kills_and_marks_run) ... ok
test_unparsed_and_error_events (tests.test_host.HostTest.test_unparsed_and_error_events) ... ok
test_usage_and_runs_commands_and_parser (tests.test_host.HostTest.test_usage_and_runs_commands_and_parser) ... ok

----------------------------------------------------------------------
Ran 39 tests in 0.181s

OK (skipped=1)
```
- Windows Job Object 结构体尺寸校验：
  - `sizeof BASIC= 64 IO= 48 EXT= 144`
- 真实子进程 + 孙进程验证：当前 Windows 环境下嵌套 Job Object 正常生效，`job.close()` 后子进程与孙进程均被立即终止，无 `winerror`。
- 未验证范围：
  - `test_path_guard_symlink_escape` 因当前 Windows 账户无 symlink 创建权限而跳过。
  - 未执行 `git commit`；未改动独占写区外文件。
  - 未与真实 `freehand` / `dsh` CLI 做端到端联调（`test_host.py` 使用 mock `Popen`）。

## 4. 遗留风险与下一步建议
- `fom/engine/` 可直接复用 `fom.runtime` 中的 `PathGuard`、`is_local_model`、`BudgetTracker`、`DoomLoopDetector`、`CheckpointManager`、`redact_text`/`redact_obj` 与 `JobObjectHandle`。
- 通用 shell 工具在 `native` 宿主下仍属进程权限边界，`enforcement_matrix(cfg, "native")["advisory"]` 已显式提示 `path limit read/write (general shell may bypass)`。
- 如后续在启用开发者模式或 POSIX 环境运行 CI，可自动覆盖 `test_path_guard_symlink_escape` 与 POSIX `start_new_session`/`killpg` 路径。
