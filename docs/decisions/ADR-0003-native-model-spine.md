# ADR-0003 · 内化模型中枢（Native Model Spine：供应商、会话、路由、网关、用量与可开关脱敏）

- **状态**：Accepted · 2026-12-27
- **关联规格**：[`docs/specs/native-model-spine-v0.9.md`](../specs/native-model-spine-v0.9.md)

---

## 1. 背景

截至 v0.8，FoM 已经把执行循环、5 原语静态工具面、信任格、分层记忆、DAG 验证器以及本体感知自锻手脚全部内化，唯独“模型连接与治理层”（多厂商接入、跨协议网关、智能路由与故障切换、细粒度请求级用量账本、跨 Agent 会话历史检索、出境可开关隐私脱敏）仍仰赖外部独立运行的 Magpie 客户端。

用户明确提出目标：将 Magpie 中最核心的**供应商、会话、路由、网关、用量，以及可开关的脱敏**内化为 FoM 本身的原生能力，使 FoM 成为真正自包含（Self-Contained）、可独立运行也可对外提供本地回环网关的成熟 Agent Harness。

同时必须严守 FoM 既有硬约束：
1. `fom/` 顶层 `.py` 文件数严格保持 `16`（保护 `selfmod` 信任根白名单与 `scripts/check_all.py`）；
2. `STATIC_TOOLS` 严格保持 `5` 个原语，`STATIC_SYSTEM_PROMPT` 不膨胀，保护 KV Prefix Cache；
3. 核心包零第三方 Python 依赖（纯 Python 3.11+ 标准库），确保 PyInstaller 单目录打包 `FoM Desktop.exe` / `fom.exe` 体积可控、零外部运行时依赖；
4. 边界诚实（Honest Boundaries）：密钥绝不回显明文、外部 Agent 会话未授权绝不偷读、`remote_data=false` 绝不因路由回退而静默出境、缺失用量保持 `None`。

---

## 2. 决定

1. **在 `fom/engine/` 与 `fom/runtime/` 内构建五模块一体的 Native Model Spine（零顶层文件新增）**：
   - `fom/runtime/redact.py`：在完全保留既有 `redact_text` / `redact_obj` 基础上，升级为支持 `off | secrets | strict` 三档切换、PII / 本机路径用户名 / 自定义词独立开关，以及**进程内存级可逆占位符（`⟦FOM:<KIND>:<N>⟧`）与流式 SSE 跨分片还原器（`StreamPlaceholderRestorer`）**的隐私管线，并在 `fom/policy.py` 中增加 `[privacy]` 单向收紧约束。
   - `fom/engine/registry.py`：内置 18 个主流厂商与本地引擎预设（含离线定价、上下文窗口与推理档位元数据）、多 Key 池、环境变量绑定、冷却退避与全链路掩码输出。
   - `fom/engine/usage_ledger.py`：以独立全局 SQLite WAL 库（`<global_home>/usage.sqlite3`）统一记录直接调用与内置网关调用的请求级 Token、缓存读写、TTFT/总耗时、费用与路由轨迹（不存提示词与回复正文）。
   - `fom/engine/router.py`：实现 `group/<id>` 7 种路由策略（`order`, `rotate`, `weight`, `fast`, `cheap`, `free-cheap`, `fit`）、`stays="session"` 前缀缓存粘性、首字节前故障自动切换与可解释 `route_id` 溯源。
   - `fom/engine/gateway.py` + `fom/engine/providers.py`：为 `ProviderClient` 增加原生 `gemini` 协议，并用标准库 `ThreadingHTTPServer` 实现支持 `/v1/models`、`/v1/chat/completions`、`/v1/responses`、`/v1/messages` **任意协议互转**与作用域访问密钥（SHA-256 哈希存储）的本地回环网关。
   - `fom/engine/sessions_hub.py`：统一检索 FoM 各工作区原生会话，并在**默认全部关闭、用户逐项显式开启（`sessions read on`）**的前提下，支持检索与阅读本机 Claude Code、Codex、Gemini CLI、OpenCode、DSH、FreeHand 会话历史。
2. **无缝兼容而非破坏式替换外部 Magpie**：
   - 将本机 `127.0.0.1:3425/v1` 作为一个可选联邦预设（`magpie`）保留：当用户未运行外部 Magpie 时，FoM 依靠自身 `ProviderRegistry` 与内置网关（默认 `127.0.0.1:3426`）100% 独立工作；当外部 Magpie 在线时仍可平滑发现与复用其模型。
3. **自修改隔离保护**：
   - 所有 Spine 模块均位于 `fom/engine/` 与 `fom/runtime/`（不在 `selfmod.CORE` 模型可自改白名单内），从架构上杜绝模型通过自修改窃取 API Key、篡改网关鉴权或关闭策略锁定的脱敏下限。

---

## 3. 备选方案与权衡

- **备选 A：引入 `fastapi` / `uvicorn` / `httpx` / `tiktoken` 实现网关与多协议代理**  
  *放弃原因*：违背 `AGENTS.md` 纯标准库优先原则，会使 PyInstaller 桌面包体积暴涨并引入异步事件循环与现有同步 `SessionStore` / `JobObject` 的线程模型摩擦。标准库 `ThreadingHTTPServer` + `http.client` 已在本地回环流式 SSE 下验证延迟 `< 1 ms`。
- **备选 B：把可逆脱敏映射表落盘到 SQLite 以便跨进程持久还原**  
  *放弃原因*：把原始密钥/PII 与占位符映射落盘等于制造了一个新的明文敏感信息库。仅保留在当次会话/请求的进程内存中，进程结束即销毁，安全边界最诚实干净。
- **备选 C：自动默认扫描本机 `~/.claude`、`~/.codex` 等所有 Agent 会话目录**  
  *放弃原因*：其他 Agent 的历史会话可能包含用户未授权给当前项目的敏感内容。严格对齐 Magpie 的隐私契约：**外部 Agent 默认一律 `off`，仅在用户显式开启后只读检索**。

---

## 4. 推翻条件（Revisit Trigger）

1. 若未来主流厂商全面收敛至单一开放标准协议（例如所有厂商原生统一 Responses + MCP 传输且废弃专有 `/v1/messages` 与 `/v1beta`），可裁剪跨协议互转层代码。
2. 若需要在高并发多机团队共享场景下运行网关（>200 并发长连接），届时可评估可选的 `asyncio` 流式转发后端替代 `ThreadingHTTPServer`。
