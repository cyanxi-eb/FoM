# 任务看板（collab/board/）

每个里程碑或专题任务组使用独立 Markdown 文件，避免多 Agent 并行编辑冲突。

## 当前活跃看板

- [`M0-p0-fixes.md`](M0-p0-fixes.md) — **M0 · 止血、安全补漏与底座加固**（3 个已实证 P0 缺陷 + Job Object + 质量门禁）

## 任务状态约定

- `TODO`：待认领
- `SPEC`：正在 `docs/specs/` 编写接口规格
- `IN_PROGRESS (<agent/model>)`：已认领，注明执行方与分支/工作树
- `REVIEW`：已完成自测并提交交接单，等待独立审查
- `DONE`：审查通过并合入
- `BLOCKED`：受外部依赖或决策阻塞（须写清卡点）
