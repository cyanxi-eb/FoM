# Spec · Runtime & Enforcement (`fom/runtime/`)

**状态**：FROZEN · v0.5 · Track B  
**约束原则**：纯 Python 3.11+ 标准库（Windows 原生 `ctypes`，非 Windows 优雅降级）；不新增 `fom/` 顶层 `.py` 文件。

## 1. `fom/runtime/job_object.py`
- `class JobObjectHandle`:
  - `assign(pid_or_proc) -> bool`
  - `terminate(exit_code: int = 1) -> None`
  - `close() -> None`
  - 支持上下文管理 `__enter__ / __exit__`。
- `create_job(memory_mb: int | None = None, kill_on_close: bool = True) -> JobObjectHandle | None`
  - Windows 使用 `CreateJobObjectW` + `SetInformationJobObject(JobObjectExtendedLimitInformation)` 设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`（可选 `JOB_OBJECT_LIMIT_JOB_MEMORY`），允许嵌套 Job（注意兼容已处于 Job 中的父进程，不抛致命异常）。
  - 非 Windows 返回 `None`（调用方回退 `start_new_session` / `killpg`）。
- `attach_subprocess(proc, memory_mb: int | None = None) -> JobObjectHandle | None`：安全封装；失败时记录但不阻断启动。

## 2. `fom/runtime/checkpoint.py`
- `class CheckpointManager(root: Path)`:
  - 存储：`<root>/.fom/checkpoints/`（内容寻址 `objects/<sha256>` + `snapshots/<cp_id>.json` + `side_effects.jsonl`）。
  - 排除目录：`.fom`、`.git`、`releases`、`__pycache__`、`node_modules`、`dist`、`build`。
  - `snapshot(label: str, paths: list[str] | None = None) -> dict`（返回 `{id, label, created_at, file_count, total_bytes}`）。
  - `list_checkpoints() -> list[dict]`
  - `diff(cp_id: str) -> dict`（返回 `{id, added, modified, deleted}` 列表，均为相对路径）。
  - `rollback(cp_id: str) -> dict`（仅恢复快照范围内的工作区文件，删除快照之后新增的文件；返回 `{restored, removed, skipped}`；绝不修改 `.fom/` 历史）。
  - `record_side_effect(kind: str, target: str, reversible: bool, detail: str = "") -> dict`
  - `list_side_effects(limit: int = 100) -> list[dict]`

## 3. `fom/runtime/budget.py`
- `class BudgetExceededError(RuntimeError)`：`reason` 属性（`"usd" | "tokens" | "seconds"`）。
- `class DoomLoopError(RuntimeError)`：`signature` 属性、`count` 属性。
- `compute_cost_usd(usage: dict | None, pricing: dict | None) -> float | None`：
  - `pricing` 字段支持 `prompt`、`completion`、`input_cache_read`、`input_cache_write`（每 Token 单价，字符串或浮点）。
  - 注意：`input_tokens` 可能包含 `cached_tokens`（OpenAI/DeepSeek 约定），计算未缓存输入时 `uncached = max(0, input_tokens - cached_tokens - cache_write_tokens)`；缺定价时诚实返回 `None`。
- `class BudgetTracker(max_usd=None, max_tokens=None, max_seconds=None)`:
  - `record(usage: dict | None, pricing: dict | None = None) -> dict`（累计并返回当前状态；超限抛 `BudgetExceededError`）。
  - `check() -> None`（检查时长/累计超限）。
  - `status() -> dict`（`spent_usd`、`total_tokens`、`elapsed_s`、`limits`、`cost_known`）。
- `class DoomLoopDetector(window: int = 4)`:
  - `observe(tool_name: str, args: Any, outcome: str, failed: bool = False) -> None`（连续 `window` 次相同 `(tool_name, args_hash, outcome_hash)` 且无进展或连续失败则抛 `DoomLoopError`）。
  - `reset() -> None`

## 4. `fom/runtime/guard.py`
- `class PathGuard(root: Path, read_paths: list[str] | None = None, write_paths: list[str] | None = None)`:
  - `resolve_safe(path: str | Path) -> Path`（防 `..` 和 symlink 逃逸）。
  - `check_read(path: str | Path) -> bool`
  - `check_write(path: str | Path) -> bool`
  - `assert_read(path: str | Path) -> Path` / `assert_write(path: str | Path) -> Path`（越界抛 `PermissionError`）。
- `is_local_model(model_id: str | None, api_base: str | None = None, local_prefixes: list[str] | None = None) -> bool`:
  - 识别 `200/*`、`local/*`、`ollama/*`、`lmstudio/*` 或用户配置 `local_prefixes`（同时排除仅因网关在 `127.0.0.1` 就把云端模型如 `gs-ds/*`、`codex/*`、`gemini/*` 误判为本地！）。只有明确为本地前缀或直连非 Magpie 已知远端前缀的 loopback/LAN 端点才返回 `True`。

## 5. `fom/runtime/redact.py`
- `redact_text(text: str, limit: int | None = None) -> str`：精准替换私钥块、Bearer、API Key（`sk-`、`ghp_`、`github_pat_`、`AIza`）、密码/token 字段、URL userinfo 凭据，**不误删同一字符串中的其他合法正文**。
- `redact_obj(obj: Any, limit: int | None = None) -> Any`：递归脱敏 dict/list/str。

## 6. `fom/policy.py` 增量升级契约
- `FIELDS` 增补：`access.local_models`（list[str]）、`budget.max_tokens`（int）、`autonomy.evolution`（str）。
- 默认 `hosts`：`{"native", "freehand", "dsh"}`。
- 单向收紧求交：`approval` 取更严格、`max_seconds` / `task_usd` / `max_tokens` 取更小、`remote_data` 取 `and`、`hosts` 取交集。
- `enforcement_matrix(cfg: dict, host: str = "freehand") -> dict`: 返回 `{enforced: [...], advisory: [...], unsupported: [...]}`。
  - 当 `host == "native"`：`remote_data=false`、`task_usd`、`max_tokens` 标为 `enforced`；`read/write` 路径限制标为 `enforced`（同时在 shell 开启时标 `advisory` 提示通用 shell 边界）。
  - 当 `host in ("freehand", "dsh")`：保持原有 `unsupported` 列表行为，确保 `tests/test_policy.py` 中 `test_unsupported` 100% 通过。
- `check_launch(args, cfg)` 按 `args.host` 使用对应 `enforcement_matrix`。
