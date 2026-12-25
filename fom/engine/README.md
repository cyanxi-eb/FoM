# fom/engine · Track A · 原生核心执行引擎（预留）

- **目标里程碑**：M1
- **负责内容**：
  - 极简原生 Agent Execution Loop（摆脱黑盒 `subprocess` 套壳）
  - 多 Provider 统一适配（OpenAI Chat/Responses、Anthropic Messages、本地 Magpie 网关，精确拆分 cache token）
  - 可控 Context Manager（窗口占用计量、Output Spilling、按需压缩、分叉与回退）
  - Hook 管线（`PreToolUse` / `PostToolUse` / `PreCompact` / `Stop`）与持久化事件流（SQLite WAL + Cursor）
- **开工前置**：先在 `docs/specs/engine-core-loop.md` 冻结事件流与 Provider 接口规格。
