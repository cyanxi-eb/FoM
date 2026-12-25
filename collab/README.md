# FoM 多 AI / 多 Agent 协作指南

本目录用于协调多个 AI Agent（不同会话、不同工具、不同模型）在同一套 FoM 代码库上并行开发，核心目标是：**接口清晰、写区隔离、交接有据、审查独立**。

## 目录结构

- `ownership.md`：模块与目录归属矩阵、信任根红线、共享文件变更协议。
- `board/`：任务看板。每个里程碑或任务组使用独立 Markdown 文件（如 `M0-p0-fixes.md`），避免并发编辑冲突。
- `handoffs/`：跨会话 / 跨模型结构化交接单。每次阶段性完成或切换 Agent 时新建独立文件（命名：`YYYYMMDD-HHMM-<track>-<slug>.md`）。
- `reviews/`：独立代码审查与验收报告（命名：`YYYYMMDD-<target>-review.md`）。

## 标准协作流程

```text
1. 编排 Agent 拆解任务 → 在 collab/board/ 写清目标、验收标准、独占写区
         ↓
2. 跨模块接口先在 docs/specs/ 落盘冻结（Spec-First）
         ↓
3. 执行 Agent 按 Track 并行编码（建议使用独立 git worktree 或互斥目录）
         ↓
4. 执行 Agent 跑通单测并提交交接单至 collab/handoffs/
         ↓
5. 独立审查 Agent 核对 diff、红线与测试证据 → 输出至 collab/reviews/
         ↓
6. 编排 Agent / 维护者集成验证、合入主干、更新看板状态
```

## 防踩踏 4 条规则

1. **一任务一归属**：一个执行 Agent 只改任务单明确列出的目录/文件；发现范围外 bug 时，记录到 `collab/board/` 或交接单，不要顺手跨区乱改。
2. **单文件追加不覆写**：`handoffs/` 和 `reviews/` 永远新建带时间戳的文件，不要互相覆写同一个日志文件。
3. **测试先行或同步补齐**：每个功能/修复任务必须附带离线可重复的 `unittest` 用例；涉及行为能力变化时同步补充 `evals/` 用例。
4. **编排、执行、审查角色分离**：
   - 强推理模型适合做：架构 Spec、任务拆解、根因定位、独立安全/架构审查、Eval 指标分析；
   - 快速执行模型适合做：按既定 Spec 在单一 Track 内编写模块代码、补齐单元测试、整理文档。

## 推荐 Git Worktree 并行方式（启用 git 后）

当多个 Agent 需要同时改动代码时，推荐在仓库根目录初始化 Git 后为每个活跃 Track 创建独立 worktree：

```powershell
# 示例：为 Track A 与 Track F 开辟隔离工作树
git worktree add ..\FoM-wt-track-a -b feat/track-a-engine
git worktree add ..\FoM-wt-track-f -b fix/track-f-m0-p0
```
