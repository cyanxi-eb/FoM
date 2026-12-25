# Spec · Protocol, Layered Memory, Trust Lattice & Adaptation (`fom/protocol/`)

**状态**：FROZEN · v0.5 · Track C  
**约束原则**：纯 Python 3.11+ 标准库；不破坏 `fom/catalog.py` / `fom/artifacts.py` 现有 API；不新增 `fom/` 顶层 `.py` 文件。

## 1. `fom/protocol/trust.py`
- `class TrustLevel(IntEnum)`:
  - `EXTERNAL_DATA = 1`
  - `MODEL_INFERRED = 2`
  - `LOCAL_VERIFIED = 3`
  - `USER_EXPLICIT = 4`
- `origin_to_level(origin: str) -> TrustLevel`：映射 `user`/`user_explicit` → 4；`verified`/`local_verified`/`system` → 3；`model`/`model_inferred` → 2；`web`/`document`/`tool`/`log`/`external_data`/未知 → 1。
- `combine_trust(origins: Iterable[str | TrustLevel]) -> TrustLevel`：取最小值 `min()`（空集返回 `EXTERNAL_DATA`）。
- `assert_can_promote(origin: str | TrustLevel, target_kind: str) -> None`：当 `target_kind in ("preference", "policy", "instruction", "system_rule")` 且等级 `< MODEL_INFERRED`（即 `EXTERNAL_DATA`）时抛 `PermissionError`；`policy`/`instruction`/`system_rule` 要求 `USER_EXPLICIT`。
- `class TaintRegistry` 或 `mark_tainted(items, source_ref)`：按 `source_refs` 标记受影响项 `tainted=True`。

## 2. `fom/protocol/memory.py`
- `global_home() -> Path`：优先 `FOM_GLOBAL_HOME` 环境变量，默认 `Path.home() / ".config" / "fom"`。
- `class LayeredMemory(root: Path, global_dir: Path | None = None)`:
  - 全局 SQLite WAL + FTS5：`<global_dir>/global.sqlite3`
    - 表：`memories`（`id`, `scope`, `kind`, `key`, `content`, `origin`, `trust_level`, `source_refs`, `enabled`, `tainted`, `created_at`, `updated_at`）+ `memories_fts`（FTS5 或 CJK bigram 回退索引）
    - 表：`aesthetic_samples`（`id`, `title`, `asset_ref`, `polarity` (`positive|negative`), `context`, `reason`, `origin`, `created_at`）
    - 表：`device_facts`（`key`, `value`, `source`, `verified_at`）
  - 项目层：桥接 `fom.catalog`（`<root>/.fom/catalog.db`）和 `fom.artifacts`。
  - 方法：
    - `remember(content, scope="project", kind="fact", key="", origin="user", source_refs=None) -> dict`（自动经 `assert_can_promote` 校验，`user`/`device` 写全局层，其余写项目层）
    - `search_all(query, scope=None, limit=10) -> list[dict]`（合并全局+项目，每项含 `layer: "global"|"project"`, `scope`, `origin`, `trust_level`, `score`, `why_this`）
    - `add_aesthetic_sample(...)` / `search_aesthetic_samples(query, limit=6)`
    - `detect_device_facts() -> list[dict]`（检测 `D:\Everything\es.exe`、`git`、`node`、`uv` 等）
    - `promote_artifact(artifact_name, version=None, summary=None, keywords=None, input_schema=None) -> dict`（从 `fom.artifacts` 读取已采用或指定版本，注册进 `catalog.db` 为可发现工具并携带 `source="artifact:<name>@<ver>"` 与 schema）
    - `auto_index_turn(session_id, role, text, origin="model") -> None`（写入项目历史检索）
    - `taint_source(source_ref: str) -> dict`（跨层标脏引用了 `source_ref` 的记忆）

## 3. `fom/protocol/mcp_client.py`
- 配置文件：合并 `~/.config/fom/mcp.json`（优先 `FOM_GLOBAL_HOME`）与 `<root>/.fom/mcp.json`（格式：`{"mcpServers": {"name": {"command": ..., "args": [...], "env": {...}} | {"url": ..., "headers": {...}}}}`）。
- `class MCPManager(root: Path, global_dir: Path | None = None)`:
  - `list_servers() -> list[dict]`（含 `name`, `transport: "stdio"|"http"`, `scope`）
  - `discover_tools(query: str = "", server: str | None = None, limit: int = 10) -> list[dict]`（按需连接拉取并缓存工具清单；**返回精简元数据，不含完整大 schema**）
  - `inspect_tool(server: str, tool_name: str) -> dict`（返回完整 `inputSchema` 与描述）
  - `call_tool(server: str, tool_name: str, arguments: dict, timeout: float = 60.0) -> dict`（stdio 子进程绑定 `fom.runtime.job_object.attach_subprocess`；HTTP 用标准库 `urllib.request` JSON-RPC 2.0）
  - `close_all() -> None`

## 4. `fom/protocol/skills.py`
- `class SkillsLoader(root: Path, global_dir: Path | None = None)`:
  - 扫描 `<root>/.fom/skills`、`<global_dir>/skills`、仓库 `extensions/presets`（仅提取 `SKILL.md` 或 `.toml` preset）。
  - `list_skills() -> list[dict]`（仅 `name`, `description`, `path`, `scope`）
  - `search_skills(query: str, limit: int = 5) -> list[dict]`
  - `load_skill(name: str) -> dict`（按需返回完整正文）

## 5. `fom/protocol/adaptation.py`
- `CATEGORIES = ("model_workaround", "env_fact", "rare_high_stakes")`
- `class RegretLedger(root: Path, global_dir: Path | None = None)`:
  - 存储：`<root>/.fom/regret_ledger.jsonl`（同时支持跨项目查询）。
  - `record(prompt, observed_issue, expected, category="model_workaround", origin="user", patch_id=None, source_refs=None) -> dict`
  - `list_entries(category=None, active_only=True) -> list[dict]`
  - `record_explicit_correction(tool_or_target, correction, scope="project", keywords=None) -> dict`（显式纠偏 $N=1$ 窄作用域生效 + `why_this`）
  - `compare_baselines(candidate_fn, baseline_noop_fn, baseline_prompt_fn, probes) -> dict`（双基线对比：“什么都不改” vs “一句提示”）

## 6. `fom/protocol/epoch_gc.py`
- `class EpochGC(root: Path, global_dir: Path | None = None)`:
  - `plan(new_model: str, patches: list[dict], replay_fn) -> dict`:
    - 筛选 `category == "model_workaround"` 的旧补丁；**硬性跳过** `rare_high_stakes`（`protected=True`）；
    - 对每条候选补丁调用 `replay_fn(patch, entry, mode="minimal"|"patched")` 在 Regret Ledger 案例上复测；
    - 产出 `{new_model, retire_candidates: [...], keep: [...], protected: [...]}`。
  - `retire(patch_ids: list[str], reason: str = "") -> dict`（归档而非硬删，保留快照路径）
  - `restore(archive_id: str) -> dict`（秒级回滚）
