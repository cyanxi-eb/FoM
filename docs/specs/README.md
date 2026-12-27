# 模块接口规格书（docs/specs/）

遵循 **Spec-First** 原则：凡涉及跨 Track 接口、共享数据结构、持久化 Schema 或安全边界的新模块，开工前先在此处落盘简明规格书并冻结接口，再由多个 Agent 并行编码。

## 命名规范

`<track>-<topic>.md`，例如：
- `engine-core-loop.md`
- `runtime-process-tree.md`
- `protocol-mcp-router.md`
- `desktop-bridge-isolation.md`

## 当前已冻结规格

- [`engine-core-loop.md`](engine-core-loop.md) · 原生 Core Engine 与 5 原语循环
- [`runtime-enforcement.md`](runtime-enforcement.md) · 运行时边界执行与快照
- [`protocol-ecosystem.md`](protocol-ecosystem.md) · MCP / Skills / 分层记忆 / 信任格 / Epoch GC
- [`orchestrator-evals.md`](orchestrator-evals.md) · DAG 编排器 / 验证器 / 行为级 Eval
- [`selfmod-in-chat.md`](selfmod-in-chat.md) · 对话内自修改与单版本点位回退（v0.7）
- [`limb-evolution-v0.8.md`](limb-evolution-v0.8.md) · 本体感知与自锻手脚闭环（v0.8）
- [`native-model-spine-v0.9.md`](native-model-spine-v0.9.md) · 内化模型中枢：供应商、会话、路由、网关、用量与可开关脱敏（v0.9）

## 最小模板

1. **背景与目标**：解决什么具体瓶颈，不做什么（Non-goals）。
2. **不变量与安全边界**：哪些由代码/OS 强制（`enforced`），哪些仅建议（`advisory`）。
3. **接口与数据结构**：公开函数签名、事件/Schema 字段定义、错误类型。
4. **测试与验收标准**：确定性离线测试用例与回归验证命令。
