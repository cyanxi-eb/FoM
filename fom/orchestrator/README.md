# fom/orchestrator · Track D · 多 Agent 编排与验证器（预留）

- **目标里程碑**：M3 / M4
- **负责内容**：
  - 一等 Subagent 派生原语（独立模型、预算配额、读写权限与结果回传）
  - 任务板 DAG 依赖、父子拆分与租约心跳续期（`renew`）
  - 并行会话 Git Worktree / 独立输出目录写隔离
  - 机器可执行 Deterministic Verifier（测试命令、校验和断言、只读独立评审上下文）
  - 可选 Headless Daemon / 事件与定时唤醒调度器
- **开工前置**：先在 `docs/specs/orchestrator-subagent.md` 冻结任务 DAG 与 Verifier 接口规格。
