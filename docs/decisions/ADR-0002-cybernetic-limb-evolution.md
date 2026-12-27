# ADR-0002：FoM v0.8 本体感知与自锻手脚（更深而非更大）

- **状态**：Accepted（2026-12-27）
- **背景**：v0.7 已完成原生 5 原语引擎、分层记忆与信任格、DAG 编排器、行为级 Eval 以及对话内 UI/内核自修改。但面向“让 AI 改进 Agent、让 AI 调整改进自己的手脚”的核心目标，现有模块仍呈孤岛状态：运行时摩擦信号未被感知、`artifacts` 里的工具脚本无法校验和执行、重排器仅用于合成数据、`HookManager` 缺少声明式持久化反射、`EpochGC` 只改台账状态未停用活跃资产、`selfmod` 缺 Eval 门禁。
- **决定**：
  1. **严格维持 5 个静态工具原语与精简静态系统提示词**：所有能力演进挂载在既有 `fom_discover` / `fom_invoke`（扩展 `target="tool"` 与 `target="lab"`）之下，保护 KV 前缀缓存命中率，不走“不断堆工具和提示词”的更大路线。
  2. **闭环五链路落盘在 `fom/protocol/`**：新增 `proprioception.py`（零 LLM 感知与会话去重聚类）、`reflexes.py`（声明式安全钩子反射）、`limb.py`（五步诊断、自锻工具、在线重排训练、双基线+阴性对照+摊薄评估、自省），严格保持 `fom/` 顶层 16 个 `.py` 不变。
  3. **可执行工具制品安全契约**：强制隔离探针验证 + `readonly` 写入诚实检测 + 每次执行 SHA-256 复验 + Schema 校验 + `PathGuard` + `JobObject`，并自动同步进 `catalog.db`。
  4. **零第三方依赖实现真实 `.xlsx` 结构分析器（`table-outline`）**：使用标准库 `zipfile` + `xml.etree.ElementTree` 提取工作表名、隐藏表标记与合并单元格范围，兑现 `03-adaptation.md §3` 案例二。
  5. **双基线与真实活跃资产减法**：在 `evals/runner.py` 保留冻结 4 套件默认行为的同时新增 `EXTENDED_SUITES = ("limb_evolution",)`；让 `EpochGC` 真实停用并可在 1 秒内还原 5 类活跃资产；让 `selfmod.verify()` 在存在 `evals/runner.py` 时执行行为回归门禁。
- **备选方案与权衡**：
  - *备选 A：新增 `fom_limb` / `fom_reflect` / `fom_forge` 多个静态工具* — 会增大首轮固定工具 schema 并扰动前缀缓存，违背“更深而非更大”。
  - *备选 B：允许模型直接写入任意 Python Hook 脚本并在主进程 `exec`* — 破坏信任根和可审查性；改用无 `eval/exec` 的声明式 JSON 反射 + 信任格门禁。
  - *备选 C：引入 `openpyxl` 等第三方库* — 违背核心包标准库优先原则并增大打包体积。
- **推翻条件（Revisit Trigger）**：
  - 若实测前沿模型在 `fom_invoke(target="tool")` 二级路由上持续出现显著漏用或额外轮次成本，超过静态前缀缓存收益，则重新评估常驻高价值工具入口。
  - 若 `.xlsx` 真实用户样本中大量包含加密/复杂公式缓存缺失且 stdlib XML 解析无法覆盖，再单独立项 ADR 评估可选解析依赖。
