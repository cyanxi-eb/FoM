# M5 · Native Model Spine（内化供应商、会话、路由、网关、用量与可开关脱敏 · v0.9）

- **状态**：Completed · 2026-12-27
- **冻结规格**：[`docs/specs/native-model-spine-v0.9.md`](../../docs/specs/native-model-spine-v0.9.md)
- **架构决策**：[`docs/decisions/ADR-0003-native-model-spine.md`](../../docs/decisions/ADR-0003-native-model-spine.md)

## 并行 Track 与写边界划分

| Wave / Track | 独占写入范围 | 交付目标 | 状态 |
|---|---|---|---|
| **Wave 0 · Spec & ADR** | `docs/specs/native-model-spine-v0.9.md`, `docs/decisions/ADR-0003-native-model-spine.md` | 冻结六大能力接口、安全不变量与验收门槛 | Done |
| **Wave 1A · Toggleable Redaction & Policy** | `fom/runtime/redact.py`, `fom/policy.py`, `tests/test_spine_redaction.py` | 三档开关、PII/路径/词表、内存可逆占位符与 SSE 流式还原、`[privacy]` 单向收紧 | Pending |
| **Wave 1B · Providers, Usage Ledger & Router** | `fom/engine/registry.py`, `fom/engine/usage_ledger.py`, `fom/engine/router.py`, `tests/test_spine_registry_router.py` | 18 预设、多 Key 掩码池、SQLite 用量与路由账本、7 策略路由组与故障切换 | Pending |
| **Wave 2A · Gemini Wire & Multi-Protocol Gateway** | `fom/engine/providers.py`, `fom/engine/gateway.py`, `tests/test_spine_gateway.py` | `gemini` 协议支持、内置回环 HTTP 网关四协议任意互转、作用域 `gateway-key` | Pending |
| **Wave 2B · Unified Sessions Hub** | `fom/engine/sessions_hub.py`, `tests/test_spine_sessions.py` | FoM 原生会话 + 显式授权跨 Agent 会话（Claude/Codex/Gemini/OpenCode/DSH/FreeHand）检索与按日统计 | Pending |
| **Wave 3 · Engine / CLI / Desktop-0.9 / Evals** | `fom/engine/service.py`, `fom/engine/cli.py`, `fom/magpie.py`, `desktop/bridge.py`, `desktop/ui/*`, `desktop/FoM.spec`, `evals/benchmarks/model_spine.py`, `evals/runner.py`, `tests/test_desktop09_spine.py` | 全链路接线、`fom provider/group/route/gateway/sessions/redact` CLI、桌面「模型中枢」面板与扩展基准 | Pending |
| **Wave 4 · QA-9 Trust-Root Audit & Desktop-0.9 Release** | `collab/reviews/20261227-v0.9-spine-review.md`, `evidence/spine-v0.9-20261227/`, `releases/Desktop-0.9/`, `collab/handoffs/20261227-v0.9-native-model-spine.md` | 独立安全审计、真机网关+脱敏实证、PyInstaller 打包与 CDP 全页面取证、全量门禁提交 | Pending |
