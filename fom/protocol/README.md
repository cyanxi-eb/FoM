# fom/protocol · Track C · 能力协议与分层知识（预留）

- **目标里程碑**：M2 / M4
- **负责内容**：
  - MCP Client（stdio / HTTP）与动态按需发现路由（静态极简工具面保护 Prefix Cache）
  - 开放 Agent Skills 规范加载器
  - User/Device 全局资产库与 Project 库分层同步，自动索引 FoM 运行与对话历史
  - `artifacts.py` → `catalog.py` 自动发现与发布闭环
  - 摘要信任格（Trust Lattice：`user_explicit > local_verified > model_inferred > external_data`）
- **开工前置**：先在 `docs/specs/protocol-mcp-router.md` 冻结能力注册与发现接口规格。
