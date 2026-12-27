# Native Model Spine · 内化供应商、会话、路由、网关、用量与可开关脱敏（v0.9 冻结规格）

**状态**：Frozen · 2026-12-27  
**目标版本**：`v0.9` / `Desktop-0.9`  
**关联决策**：[`ADR-0003-native-model-spine.md`](../decisions/ADR-0003-native-model-spine.md)

---

## 1. 背景与目标

在 v0.5–v0.8 中，FoM 已具备极简原生 5 原语 Agent Loop、信任格、分层记忆、DAG 编排与本体感知自锻手脚，但模型连接面仍默认依赖本机外部 Magpie 进程（`http://127.0.0.1:3425/v1`），存在以下断层：

1. **供应商管理外置**：FoM 自身没有供应商预设库、多 Key 池、环境变量密钥绑定、备用地址故障切换与供应商级额度/冷却管理；且 `ProviderClient` 仅支持 `openai-chat`、`openai-responses`、`anthropic`，缺少原生 `gemini` 协议。
2. **智能路由与决策溯源缺失**：缺少跨供应商 `group/<id>` 路由组（`order` / `rotate` / `weight` / `fast` / `cheap` / `free-cheap` / `fit`）、会话粘性（`stays`）与可解释路由单（`route_id`：“为什么走这条线路、哪些候选处于冷却或预算耗尽”）。
3. **内置多协议网关缺失**：缺少内嵌于 FoM 的本地回环网关（`/v1/models`、`/v1/chat/completions`、`/v1/responses`、`/v1/messages` 跨协议互转 + 作用域访问密钥 `gateway-key`），无法在无外部 Magpie 时统一服务 FoM 子进程与本机其他 CLI Agent。
4. **跨会话与跨 Agent 检索割裂**：缺少类似 Magpie Sessions 的统一会话中枢（既检索 FoM 各工作区原生会话，又在**用户显式逐项授权**前提下只读检索本机 Claude Code / Codex / Gemini CLI / OpenCode / DSH / FreeHand 会话历史并统计按日花费）。
5. **统一请求级用量台账缺失**：现有 `.fom/runs/*.json` 仅按单次任务粗粒度落盘，缺少跨直接调用与内置网关调用的 SQLite WAL 请求级用量台账（`today` / `7d` / `30d` / `all` / `--last` 窗口聚合、按供应商/模型/工作区/密钥拆解与 CSV 导出）。
6. **脱敏不可开关、不可逆**：`fom/runtime/redact.py` 仅有固定写死的落盘正则脱敏，不支持按策略/界面开关出境请求脱敏（`off` / `secrets` / `strict`、个人信息 PII、本机用户路径名、自定义敏感词），也不支持**可逆占位符本地还原**（`⟦FOM:KIND:N⟧` 在发往远端前替换、模型回传工具参数或文本时在本地内存无损还原）。

### Non-Goals（明确不做）
- 不引入任何第三方 Python 依赖（纯 Python 3.11+ 标准库实现）。
- 不新增任何 `fom/` 顶层 `.py` 文件（严格保持 `16` 个顶层 `.py` 文件），不新增 `STATIC_TOOLS`（严格保持 `5` 个原语），不膨胀 `STATIC_SYSTEM_PROMPT`。
- 不实现云端 WebDAV/S3/GitHub 账号同步、浏览器 OAuth 订阅抓包或外部闭源插件市场。
- 未经用户显式开启对应 Agent 读取开关（`sessions read on <agent>`），**绝不**读取本机外部 Agent（Claude Code / Codex / Gemini CLI 等）的会话目录。

---

## 2. 不变量与诚实安全边界

| 能力项 | 边界级别 | 具体保证与诚实披露 |
|---|---|---|
| **密钥落盘与展示** | `enforced` | `<global_home>/spine.json` 写入时尝试收紧权限（POSIX `0o600`）；所有公开查询 API、CLI 列表、Desktop Snapshot 与错误消息一律返回掩码 `mask_secret()`（如 `sk-••••abcd`），绝不回显明文密钥；优先支持 `api_key_env`（仅存环境变量名，不落盘密钥）。 |
| **`remote_data = false` 出境硬拦截** | `enforced` | 无论直接调用、通过 `group/<id>` 路由组、供应商 `fallback` 还是经过 FoM 内置网关转发，每一个最终选中的 `(served_model, api_base)` 在发起网络连接前均强制经过 `is_local_model` 校验；本地模型故障时**严禁**静默回退至远端供应商。 |
| **策略单向收紧 `[privacy]`** | `enforced` | `redaction` 等级遵守偏序 `off < secrets < strict`：若用户级 `policy.toml` 设为 `strict`，项目级 `.fom/config.toml` 或运行时 UI 不得降级为 `secrets` 或 `off`；未设用户级下限时允许用户在 UI / CLI 自由开关。 |
| **可逆脱敏占位符（Reversible Vault）** | `enforced` (in-memory) | 占位符格式 `⟦FOM:<KIND>:<N>⟧` 的真实值映射**仅存在于当次会话/网关请求进程内存**，绝不写入远端请求报文，也不以明文写入 `usage.sqlite3`；对供应商标记 `unmasked=True` 时仅在用户显式配置且允许时跳过出境脱敏。 |
| **内置网关监听地址与鉴权** | `enforced` | 默认仅绑定回环地址 `127.0.0.1`；若显式指定非回环地址（`--lan` / `0.0.0.0`），**强制要求**至少存在 1 个启用态 `gateway-key` 且拒绝一切匿名请求（Fail-Closed）。所有上游探测/转发禁用 HTTP 重定向防 SSRF。 |
| **跨 Agent 会话读取授权** | `enforced` | FoM 自身工作区会话始终可读；外部 Agent（`claude`, `codex`, `gemini`, `opencode`, `dsh`, `freehand`）默认全部 `False`，未开启时 `list`/`search`/`show` 硬拒绝或跳过并明确提示需用户授权。 |
| **缺失用量诚实性** | `enforced` | 上游未返回 Token 或未配置定价时，`input_tokens` / `output_tokens` / `cost_usd` 保持 `None`，绝不伪造为 `0`。 |

---

## 3. 模块划分与冻结接口契约

全局数据根目录统一由 `fom.engine.registry.get_global_home()` 解析：
1. 环境变量 `FOM_GLOBAL_HOME`（测试与隔离沙箱优先）；
2. 默认 `Path.home() / ".config" / "fom"`。

### 3.1 可开关与可逆脱敏（`fom/runtime/redact.py` + `fom/policy.py`）

保持 `REDACTED = "[REDACTED]"`、`redact_text(text, limit=None)`、`redact_obj(obj, limit=None)` 原签名与默认行为 100% 向后兼容。新增：

- **模式枚举**：`REDACTION_MODES = ("off", "secrets", "strict")`
  - `"off"`：不改写出境/展示文本（但错误日志与密钥管理自身的 `mask_secret` 仍始终掩码明文凭证）。
  - `"secrets"`：脱敏私钥块、URL userinfo、`Bearer` 令牌、主流 API Key（`sk-*`, `ghp_*`, `github_pat_*`, `AIza*`, `AKIA*`, `xox[baprs]-*`）及敏感键值（`password/secret/token/api_key/...`）。
  - `"strict"`：在 `"secrets"` 基础上默认开启个人信息 PII（邮箱、手机号、公网 IPv4）与本机用户主目录用户名路径（如 `C:\Users\alice\...` → `C:\Users\[USER]\...`、`/home/alice/...` → `/home/[USER]/...`）及自定义词表。
- **`RedactionConfig` dataclass**：
  - `mode: str = "secrets"`（`"off" | "secrets" | "strict"`）
  - `redact_personal: bool = False`（邮箱、中国大陆/国际常见手机号、非回环/非内网公网 IPv4）
  - `redact_paths: bool = False`（当前 OS 登录用户名在主目录路径中的片段）
  - `redact_words: tuple[str, ...] = ()`
  - `words_any_case: bool = True`
  - `words_whole: bool = False`
  - `reversible: bool = True`（出境使用 `⟦FOM:<KIND>:<N>⟧` 并在入站文本/工具参数中还原）
  - `redact_storage: bool = True`（落盘日志/事件/跨端会话展示是否应用脱敏）
- **`RedactionSession`**：
  - `redact_str(text: str) -> str` / `redact_payload(obj: Any) -> Any`：按 `RedactionConfig` 执行脱敏；当 `reversible=True` 时同一明文在同会话内映射为稳定占位符 `⟦FOM:SECRET:1⟧`、`⟦FOM:EMAIL:2⟧`、`⟦FOM:PATH:3⟧`、`⟦FOM:WORD:4⟧`，并累计 `self.redaction_count` 与 `self.by_kind`。
  - `restore_str(text: str) -> str` / `restore_payload(obj: Any) -> Any`：将占位符无损还原为原始本地值（仅当 `reversible=True` 且映射表非空）。
  - `stream_restorer(on_delta: Callable[[str], Any] | None) -> StreamPlaceholderRestorer`：处理流式 SSE 分片（若 chunk 末尾出现未闭合的 `⟦FOM:...`，暂存最多 48 字符直至匹配 `⟧` 或确认为普通文本后刷出，确保流式输出零残留占位符）。
- **全局/工作区运行时开关持久化**：
  - `load_redaction_settings(root=None, global_dir=None) -> dict`（合并 `<global_home>/spine.json["redaction"]` 与 `policy.resolve(root)` 单向收紧上限，返回 `{config, effective, ceiling, locked_by_policy}`）。
  - `save_redaction_settings(patch: dict, global_dir=None) -> dict`
  - `preview_redaction(sample_text: str, config: RedactionConfig | dict | None = None) -> dict`（返回 `{redacted, restored, count, by_kind}` 供 CLI `fom redact test` 与桌面端实时预览）。
- **`fom/policy.py` 扩展**：
  - `FIELDS["privacy"] = {"redaction", "redact_personal", "redact_paths", "redact_words", "reversible", "redact_storage"}`
  - 单向收紧：`redaction` 按 `["off", "secrets", "strict"]` 取 **更严格者（`max`）** 作为下限（若用户层配置了 `privacy.redaction = "strict"`，项目层不可降为 `"off"`）；未配置时 `cfg["privacy"]` 提供解析后的有效字典且不影响既有测试字段。

---

### 3.2 供应商与预设注册表（`fom/engine/registry.py`）

持久化文件：`<global_home>/spine.json`（原子写 + 文件锁保护）。

- **内置供应商预设 `VENDOR_PRESETS`（18 个开箱即用预设）**：
  - 直连厂商：`openai`, `anthropic`, `google`（原生 Gemini `/v1beta`）, `deepseek`, `moonshot`, `moonshot-cn`, `zhipu`, `minimax`, `qwen`, `volcengine`, `mistral`, `groq`, `xai`
  - 聚合中继：`openrouter`
  - 本地与上游网关：`ollama` (`http://127.0.0.1:11434/v1`, `local=True`), `lmstudio` (`http://127.0.0.1:1234/v1`, `local=True`), `vllm` (`http://127.0.0.1:8000/v1`, `local=True`), `magpie` (`http://127.0.0.1:3425/v1`, 本地联邦上游)
  - 每个预设自带：`label`, `api_base`, `protocol` (`openai-chat` / `openai-responses` / `anthropic` / `gemini`), `local`, `free`, `default_models`（含 `context_window`、`max_output_tokens`、`pricing`、`image`、`reasoning`、`reasoning_levels` 元数据，离线零网络即可列出并计费！）。
- **`ProviderRegistry(global_dir=None)` 核心方法**：
  - `list_presets() -> list[dict]`
  - `list_providers(*, include_disabled: bool = True) -> list[dict]`（**所有密钥字段全部掩码**，仅暴露 `key_count`, `masked_keys`, `api_key_env`, `has_credentials`, `resting_until`, `budget` 等公开元数据）
  - `add_provider(provider_id_or_preset: str, *, api_key: str = "", api_key_env: str = "", api_base: str = "", protocol: str = "", label: str = "", headers: dict | None = None, addresses: list[str] | None = None, models: list[Any] | None = None, fallback: list[str] | None = None, unmasked: bool = False, free: bool | None = None, local: bool | None = None, budget_daily_usd: float | None = None, budget_monthly_usd: float | None = None, budget_daily_tokens: int | None = None, enabled: bool = True) -> dict`
  - `update_provider(provider_id: str, **patch) -> dict`
  - `set_enabled(provider_id: str, enabled: bool, *, off_for_seconds: float | None = None) -> dict`
  - `remove_provider(provider_id: str) -> bool`
  - `add_key(provider_id: str, api_key: str, *, label: str = "", weight: int = 1, daily_usd_cap: float | None = None) -> dict`
  - `sync_models(provider_id: str, *, timeout: float = 4.0) -> dict`（调用上游 `/models` 或 Gemini `/v1beta/models`，禁用重定向，合并预设已知定价与上下文窗口）
  - `test_provider(provider_id: str, *, model: str | None = None, timeout: float = 8.0) -> dict`（执行轻量连通性探测并返回延迟与状态）
  - `list_models(*, include_federated_magpie: bool = True) -> dict`（返回全部可用 `provider/model` 与 `group/<id>` 模型清单，格式兼容 `magpie.discover()`）
  - `mark_cooldown(provider_id: str, key_id: str | None, *, reason: str, status_code: int | None = None, seconds: float | None = None) -> None` 与 `clear_cooldown(provider_id: str) -> None`
  - `resolve_credentials(provider_id: str) -> list[dict]`（内部受信任路由调用：返回未处于冷却期且未超限的可用密钥槽位 `[{key_id, api_key, masked, weight}]`）

---

### 3.3 统一用量与路由追踪台账（`fom/engine/usage_ledger.py`）

持久化文件：`<global_home>/usage.sqlite3`（SQLite WAL，线程本地连接池 + `close()` 确定性释放）。

- **数据表**：
  - `usage_requests`：`route_id TEXT PRIMARY KEY`, `created_at TEXT`, `epoch_s REAL`, `day TEXT`, `source TEXT` (`native`/`gateway`/`subagent`), `workspace TEXT`, `session_id TEXT`, `gateway_key_id TEXT`, `requested_model TEXT`, `group_id TEXT`, `served_provider TEXT`, `served_model TEXT`, `key_id TEXT`, `protocol TEXT`, `status_code INTEGER`, `status TEXT`, `latency_ms REAL`, `ttft_ms REAL`, `input_tokens INTEGER`, `cached_tokens INTEGER`, `cache_write_tokens INTEGER`, `output_tokens INTEGER`, `cost_usd REAL`, `redactions_count INTEGER DEFAULT 0`, `error_text TEXT`（自动经 `redact_text` 脱敏，绝不存对话正文）。
  - `route_traces`：`route_id TEXT PRIMARY KEY`, `created_at TEXT`, `requested_model TEXT`, `resolved_group TEXT`, `strategy TEXT`, `candidates_json TEXT`, `skipped_json TEXT`, `attempts_json TEXT`, `winner_json TEXT`, `total_ms REAL`。
- **`UsageLedger(global_dir=None)` 核心方法**：
  - `record_request(entry: dict) -> str`（写入请求用量，返回 `route_id`）
  - `record_route(trace: dict) -> str`（写入路由解释轨迹）
  - `get_route(route_id: str, *, reveal_keys: bool = False) -> dict | None`
  - `recent_requests(*, window: str = "30d", last_seconds: float | None = None, days: float | None = None, provider: str | None = None, model: str | None = None, workspace: str | None = None, source: str | None = None, gateway_key_id: str | None = None, limit: int = 200) -> list[dict]`
  - `summarize(*, window: str = "30d", last_seconds: float | None = None, days: float | None = None, provider: str | None = None, model: str | None = None, workspace: str | None = None, source: str | None = None, gateway_key_id: str | None = None) -> dict`（返回 `totals`、缓存命中率 `cache_hit_rate`、`by_provider`、`by_model`、`by_day`、`by_source`、`by_workspace`）
  - `export_csv(**filters) -> str`（标准 CSV：含 `route_id,created_at,source,requested_model,served_provider,served_model,input_tokens,cached_tokens,output_tokens,cost_usd,latency_ms,status,redactions_count`）
  - `provider_latency_stats() -> dict[str, float]`（供 `routing="fast"` 查询各 `provider/model` 最近成功请求的 EWMA 延迟/TTFT）
  - `spend_in_window(provider_id: str | None = None, gateway_key_id: str | None = None, *, window: str = "today") -> dict`（返回 `{cost_usd, tokens, requests}` 供路由预算熔断与 `gateway-key` 限额检查）
  - `close() -> None`

---

### 3.4 智能路由与故障切换器（`fom/engine/router.py`）

路由组配置存储在 `<global_home>/spine.json["groups"]`。

- **路由组策略 `ROUTING_STRATEGIES`**：
  - `"order"`：按成员声明顺序优先，故障/限流时自动切下一个；
  - `"rotate"`：跨请求轮询均摊；
  - `"weight"`：按成员权重（如 `deepseek/deepseek-chat=3,openai/gpt-4.1-mini=1`）确定性平滑加权轮询；
  - `"fast"`：按 `UsageLedger.provider_latency_stats()` 最近最低 EWMA 延迟优先（无历史记录的候选排在已知慢节点前做探索）；
  - `"cheap"`：按 `(prompt_price + completion_price)` 有效单价从低到高排序；
  - `"free-cheap"`：`free=True` 或 `local=True` 模型优先，其次按 `"cheap"` 排序；
  - `"fit"`：按能够容纳当前估算请求体积（`estimated_tokens * 1.25 <= context_window`）的**最小上下文窗口**优先，把超长窗口留给大上下文任务。
- **粘性 `STAYS_MODES = ("off", "turn", "session")`**：
  - `stays="session"` 时，同一 `session_id` 在首选成员健康期间保持路由至同一后端，保护上游 KV Prefix Cache 不因轮询失效！
- **`ModelRouter(registry: ProviderRegistry, ledger: UsageLedger | None = None)` 核心方法**：
  - `list_groups() -> list[dict]` / `add_group(group_id_or_name: str, *, models: list[str], routing: str = "order", stays: str = "session", weights: dict[str, int] | None = None, fallback: list[str] | None = None, note: str = "") -> dict` / `update_group(...)` / `remove_group(group_id: str) -> bool`
  - `plan_route(requested_model: str, *, session_id: str | None = None, estimated_tokens: int = 0, require_vision: bool = False, remote_data: bool = True, local_prefixes: list[str] | None = None, allowed_model_patterns: list[str] | None = None) -> RoutePlan`
    - `RoutePlan` 包含有序候选列表 `candidates: list[RouteTarget]`、被跳过候选及精确原因 `skipped: list[dict]`（如 `disabled`, `cooldown`, `budget_exhausted`, `remote_data_blocked`, `vision_unsupported`, `key_disallowed`, `missing_credentials`）、`route_id`、`strategy`。
  - `execute_with_failover(plan: RoutePlan, call_fn: Callable[[RouteTarget], ModelResponse], ...) -> tuple[ModelResponse, dict]`
    - 若候选在输出首字节前抛出可重试上游错误（HTTP `408`/`429`/`500`/`502`/`503`/`504` 或连接拒绝/超时），自动对该 `provider/key` 标记冷却并尝试 `plan.candidates` 中的下一候选（**严禁**跨越 `remote_data=False` 边界），最终将完整 `attempts` 与耗时写入 `UsageLedger.record_route()`！

---

### 3.5 原生 Gemini 协议与内置多协议网关（`fom/engine/providers.py` + `fom/engine/gateway.py`）

- **`ProviderClient` 新增 `"gemini"` 协议**：
  - `SUPPORTED_PROVIDERS = ("openai-chat", "openai-responses", "anthropic", "gemini")`
  - 支持 Google Gemini `/v1beta/models/{model}:streamGenerateContent?alt=sse` 与 `:generateContent`（通过 `x-goog-api-key` 请求头鉴权，绝不把 API Key 拼进日志 URL！）：
    - `system` 消息映射至 `systemInstruction`；
    - 多模态图片映射至 `inlineData` (`mimeType`, `data`)；
    - 工具定义映射至 `tools: [{"functionDeclarations": [...]}]`；
    - 助手 `tool_calls` 与 `tool` 结果映射至 `functionCall` 与 `functionResponse`；
    - 解析 `usageMetadata`（`promptTokenCount`, `candidatesTokenCount`, `cachedContentTokenCount`）。
  - `ProviderClient.chat_stream(..., redaction: RedactionConfig | RedactionSession | None = None)`：若传入启用态 `RedactionSession`（且目标供应商未设 `unmasked=True`），在构造请求前对出境 `messages` 执行脱敏，并在流式 `on_delta` 及最终 `ModelResponse.text` / `ModelResponse.tool_calls` 参数上执行 `restore`！
- **内置多协议网关 `SpineGateway`（`fom/engine/gateway.py`）**：
  - 纯标准库 `ThreadingHTTPServer`，默认绑定 `127.0.0.1:3426`（端口可配，支持 `port=0` 动态分配空闲端口）。
  - **支持端点**：
    - `GET /health`、`GET /v1/fom/status`：网关健康状态、监听地址、PID、运行请求数、版本；
    - `GET /v1/models`：返回当前调用方密钥可见的全部模型与 `group/<id>` 路由组（兼容 OpenAI & Magpie `/v1/models` 扩展字段）；
    - `POST /v1/chat/completions`：OpenAI Chat 入站（支持 `stream: true` SSE 与 `stream: false` JSON，支持工具调用与多模态图片）；
    - `POST /v1/responses`：OpenAI Responses 入站（支持 `stream: true` SSE 事件序列 `response.created` / `response.output_text.delta` / `response.output_item.done` / `response.completed` 与 `stream: false` JSON）；
    - `POST /v1/messages`：Anthropic Messages 入站（支持 `stream: true` SSE 事件序列 `message_start` / `content_block_start` / `content_block_delta` / `content_block_stop` / `message_delta` / `message_stop` 与 `stream: false` JSON，同时兼容 `Authorization: Bearer` 与 `x-api-key` 头）；
    - `GET /v1/fom/usage` 与 `GET /v1/fom/routes/<route_id>`：只读或全权密钥可查询脱敏用量摘要与路由决策解释。
  - **任意协议互转（Any-to-Any Translation）**：入站请求统一解析为标准 `(messages, tools, requested_model, stream, reasoning_effort, max_tokens)` → 经 `RedactionSession` 出境脱敏 → 经 `ModelRouter` 选路与故障切换 → 由 `ProviderClient` 按上游原生协议请求 → 实时将流式增量与工具调用编码回**客户端入站协议**，同时通过响应头 `X-FoM-Route-Id` 返回 `route_id` 并记入 `UsageLedger`！
  - **作用域访问密钥（Gateway Keys）**：存储在 `<global_home>/spine.json["gateway_keys"]`（磁盘仅存 SHA-256 哈希 + 掩码前缀 `fom-gk-••••xxxx`，明文仅在 `create_key` / `rotate_key` 当次返回一次！）：
    - 支持属性：`name`, `access` (`"full"` | `"read-only"`), `allowed_models` (`["all"]` 或 glob 列表如 `["deepseek/*", "group/*"]`), `expires_at` (`--ttl`), `max_usd`, `max_tokens`, `max_concurrency`, `enabled`。
  - **生命周期管理**：
    - 进程内后台线程模式：`start_in_process_gateway(...)` / `stop_in_process_gateway()` / `in_process_gateway_status()`（供 Desktop 一键启停与集成测试零子进程开销运行）；
    - 独立后台进程模式：`fom gateway serve` / `fom gateway start` / `fom gateway stop` / `fom gateway status`（维护 `<global_home>/gateway.json` 并校验 PID 存活）。

---

### 3.6 统一原生与跨 Agent 会话中枢（`fom/engine/sessions_hub.py`）

授权状态文件：`<global_home>/session_permissions.json`。

- **支持会话源 `SUPPORTED_SESSION_AGENTS`**：
  - `"fom"`：始终允许（扫描当前工作区、Desktop 已知工作区列表及传入 `extra_roots` 下的 `.fom/sessions.sqlite3`）；
  - 外部本机 Agent（**默认全部 `False`**，必须经 `set_read_permission(agent, True)` 显式开启后才允许读取）：
    - `"claude"`：`~/.claude/projects/**/*.jsonl`
    - `"codex"`：`~/.codex/sessions/**/*.jsonl`
    - `"gemini"`：`~/.gemini/tmp/**/chats/*.json`
    - `"opencode"`：`~/.local/share/opencode/**/*.json` 与 `~/.opencode/**/*.json`
    - `"dsh"`：`~/.dsh/sessions/**/*`（仅解析可读 UTF-8 JSON/JSONL，遇到压缩归档安全跳过不报错）
    - `"freehand"`：`~/.freehand/sessions/**/*`
- **`SessionsHub(root=None, global_dir=None, agent_homes: dict[str, Path] | None = None)` 核心方法**：
  - `get_permissions() -> dict[str, bool]`
  - `set_permissions(agents: list[str], enabled: bool) -> dict[str, bool]`（支持 `["all"]` 或指定 agent 名列表；`"fom"` 恒为 `True`）
  - `list_sessions(*, agent: str | None = None, days: float | str | None = None, model: str | None = None, folder: str | None = None, limit: int = 50) -> dict`（返回会话列表与未授权提示）
  - `usage_by_day(*, days: float | str | None = 7, model: str | None = None, folder: str | None = None) -> dict`（按日汇总会话数、Token 与已知费用、Top 模型与目录）
  - `search(words: list[str] | str, *, agent: str | None = None, days: float | str | None = None, limit: int = 20) -> dict`（所有查询词均在会话中出现且支持词前缀匹配，最新优先，返回 `{hits: [{ref: "agent:id", session: {...}, hit: {seq, role, before, match, after}}], indexed, skipped_unpermitted}`；若 `redact_storage` 开启则摘要自动脱敏）
  - `show(ref: str, *, find: str | None = None, from_index: int = 0, max_chars: int = 20000, full: bool = False) -> dict`（支持 `"agent:id"` 或唯一 `"id"`；若该外部 agent 未授权则抛出 `PermissionError` 明确提示开启命令）

---

### 3.7 CLI、引擎联动与桌面端 `Desktop-0.9` 契约

1. **引擎与 `fom/magpie.py` 兼容内化**：
   - `fom/magpie.py` 保留 `DEFAULT`、`config()`、`base()`、`discover()` 全部原有行为（不破坏任何既有测试），新增 `discover_merged(root=None, global_dir=None)`：优先汇总 `ProviderRegistry` 原生模型与 `ModelRouter` 路由组，并当外部本机 Magpie 在线（或配置了 `magpie` 上游）时自动合并去重。
   - `fom/engine/service.py` 的 `execute()` 接入 `ProviderRegistry` + `ModelRouter` + `UsageLedger` + `RedactionSession`：
     - 当传入显式 `api_base`（例如单元测试中的本地 `_MockGateway`）或 `replay_path` 时，保持直连 `ProviderClient`（同时应用有效 `RedactionSession` 与 `UsageLedger` 记录），确保既有 408 项单测零回归；
     - 当走模型名/路由组（如 `deepseek/deepseek-chat`、`group/fast`、`native:...`、`gs-ds/...`）时，自动经 `ModelRouter` 选路、故障切换并记录 `route_id`（写入返回字典 `result["route_id"]`）。
2. **CLI 新增子命令（注册于 `fom/engine/cli.py`）**：
   - `fom provider <presets|list|add|set|test|sync|fallback|on|off|rm>`
   - `fom group <list|add|show|set|rm>`
   - `fom route <route_id> [--reveal-keys]`
   - `fom gateway <serve|start|stop|status|healthcheck|key-list|key-add|key-rm>`
   - `fom sessions <list|stats|read|search|show>`
   - `fom redact <status|set|test>`
   - `fom spine-usage [--window today|7d|30d|all] [--last DUR] [--days N] [--provider P] [--model M] [--source S] [--csv]`
3. **Desktop `模型中枢`（`core.spine`）与 `本地用量`（`core.meter`）**：
   - `desktop/bridge.py` 在 `BUILTINS` 新增 `("spine", "模型中枢", "sliders-horizontal", "spine", "left")`，`_BLOCK_TYPES` 新增 `"spine"`，开放受控 Bridge Action：`spine_status`、`spine_action`、`spine_usage`。
   - `模型中枢` 面板提供五大可视化管理卡片：供应商与预设管理（掩码密钥）、智能路由组与 `route_id` 决策溯源、内置本地网关一键启停与访问密钥签发、可开关/可逆隐私脱敏开关与实时预览测试台、跨 Agent 会话授权开关与全文检索。

---

## 4. 测试与验收标准

1. **离线确定性单测（零外网依赖）**：
   - `tests/test_spine_redaction.py`：三种模式切换、PII/路径/自定义词开关、可逆占位符往返还原、SSE 分片跨边界流式还原、`policy.toml` `[privacy]` 单向收紧不可降级、`unmasked=True` 例外。
   - `tests/test_spine_registry_router.py`：18 个预设、多 Key 掩码零明文泄露、冷却退避、预算熔断、7 种路由组策略（`order`/`rotate`/`weight`/`fast`/`cheap`/`free-cheap`/`fit`）、会话粘性 `stays="session"`、`remote_data=false` 严禁跨域回退、`UsageLedger` 窗口聚合与 CSV 导出、`get_route` 决策解释。
   - `tests/test_spine_gateway.py`：`ProviderClient` 原生 `gemini` SSE/JSON + 工具调用；内置网关 `/v1/models`、`/v1/chat/completions`、`/v1/responses`、`/v1/messages` 四协议跨协议互转（如 Anthropic 客户端调 OpenAI/Gemini 上游）、故障切换、`gateway-key` 权限/模型白名单/TTL/并发/预算限额、非回环无 Key Fail-Closed 拒绝。
   - `tests/test_spine_sessions.py`：FoM 会话检索 + Claude/Codex/Gemini/DSH 模拟目录在未授权时硬拒绝、开启 `read on` 后前缀词检索与上下文定位读取、存储脱敏联动。
   - `tests/test_desktop09_spine.py` & `evals/benchmarks/model_spine.py`：Bridge `spine_status`/`spine_action`/`spine_usage` 集成测试与扩展 Eval 基准（6 套件均分 `1.0`）。
2. **QA-9 独立信任根安全审计**：由未参与编码的独立子代理对信任根与新模块执行对抗审查与 PoC 验证，输出 `collab/reviews/20261227-v0.9-spine-review.md` 并达 `APPROVE`。
3. **真机端到端与打包版 `Desktop-0.9` 验证**：
   - 启动 FoM 内置网关，实测跨协议调用真实本地上游、抓包证明开启可逆脱敏时敏感信息不出境且本地无损还原、关闭脱敏开关立即生效、`UsageLedger` 与 `route_id` 精确对账；
   - PyInstaller 打包 `releases/Desktop-0.9/FoM Desktop/`，通过 CDP 真实窗口巡检（含 `模型中枢` 面板截图与 GIF 录屏，0 页面报错，0 安装目录写入）并更新桌面快捷方式；
   - `python scripts/check_all.py --json`、`python -m evals.runner --suite extended`、`python scripts/bench_v06.py --compare` 全绿通过。
