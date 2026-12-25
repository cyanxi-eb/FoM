# fom/runtime · Track B · 运行时隔离与边界执行（预留）

- **目标里程碑**：M0 / M3
- **负责内容**：
  - Windows Job Object 进程树硬绑定（`KILL_ON_JOB_CLOSE`，M0 优先）
  - 路径写边界与 Windows 轻沙箱执行器、`remote_data=false` 路由层硬校验
  - 工作区文件级 Checkpointing / Undo（写前快照，区分对话回退与文件回退）
  - 累计 Token / 费用硬预算熔断与无进展空转检测（Doom Loop Breaker）
  - 结构化脱敏与敏感字段保护管线
- **开工前置**：先在 `docs/specs/runtime-process-tree.md` 冻结进程与隔离接口规格。
