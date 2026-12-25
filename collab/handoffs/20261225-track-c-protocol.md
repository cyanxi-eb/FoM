# Handoff · Track C · Protocol, Layered Memory, Trust Lattice & Adaptation

- **时间**：2026-12-25 07:32
- **执行方**：Track C 执行工程师 (FoM v0.5)
- **归属 Track**：Track C (`fom/protocol/`, `extensions/presets/`)
- **对应规格**：`docs/specs/protocol-ecosystem.md`

## 1. 完成了什么
- 实现 `fom/protocol/` 全部 6 个核心模块及统一导出（纯 Python 标准库，未改动 `fom/catalog.py`、`fom/artifacts.py`、`fom/policy.py` 及顶层目录）：
  - `trust.py`：`TrustLevel` 偏序格（`EXTERNAL_DATA=1 < MODEL_INFERRED=2 < LOCAL_VERIFIED=3 < USER_EXPLICIT=4`）、`origin_to_level`、`combine_trust`（取 `min()`）、`assert_can_promote`（阻断外部数据升格为 `preference/policy/instruction/system_rule`，且后三者强制要求 `USER_EXPLICIT`）、`mark_tainted` 与 `TaintRegistry`。
  - `memory.py`：`global_home()`（`FOM_GLOBAL_HOME` 优先）与 `LayeredMemory`（全局 `global.sqlite3` WAL + FTS5/CJK bigram 回退索引、`aesthetic_samples` 正反例、`device_facts` 环境探针；项目层桥接 `fom.catalog` + sidecar `trust_meta.json` / `tool_schemas.json` 以零侵入方式支持 `source_refs`、`tainted` 与 `input_schema`；完成 `promote_artifact`、`auto_index_turn`、`taint_source`）。
  - `mcp_client.py`：纯标准库 JSON-RPC 2.0 MCP Client（`stdio` + `http`），合并全局/项目 `mcp.json`，可选解耦 `fom.runtime.job_object.attach_subprocess`，`list_servers()` 不泄露 env/headers，`discover_tools()` 仅返回精简摘要（不含完整 `inputSchema`），`inspect_tool()` 按需返回完整 schema，`call_tool()` 支持超时与 SSE/JSON 响应解析，`close_all()` 清理子进程与管道。
  - `skills.py`：`SkillsLoader` 按 `project > global > preset` 优先级扫描 `SKILL.md`（纯 stdlib YAML frontmatter 解析）与 `.toml` preset，`list_skills()` 保持轻量元数据，`load_skill()` 按需返回正文。
  - `adaptation.py`：`CATEGORIES = ("model_workaround", "env_fact", "rare_high_stakes")`、`RegretLedger`（`record`、`list_entries`、`record_explicit_correction` N=1 窄作用域显式纠偏、`compare_baselines` 双基线对比）。
  - `epoch_gc.py`：`EpochGC`（`plan` 仅评估 `model_workaround` 并硬保护 `rare_high_stakes`、`retire` 归档不硬删、`restore` 秒级回滚并同步 `RegretLedger` 激活态）。
- 在 `extensions/presets/` 新建 4 份领域预设：`minimal.toml`、`engineering.toml`、`data.toml`、`aesthetic.toml`。字段严格限定在 `fom/policy.py` 的 `FIELDS` 允许范围内（通过 `policy.load()` 校验），预设 `name`/`description` 通过顶部注释供 `SkillsLoader` 解析。
- 在 `tests/test_protocol.py` 编写全离线单元与端到端集成测试（包含 Mock stdio MCP Server 与临时线程 Mock HTTP MCP Server）。

## 2. 修改/新增文件清单
- `fom/protocol/__init__.py` — 导出 Track C 全部公共符号
- `fom/protocol/trust.py` — Trust Lattice 与污点传播
- `fom/protocol/memory.py` — 分层记忆、审美正反例、设备探测、制品晋升工具闭环、跨层标脏
- `fom/protocol/mcp_client.py` — stdio/HTTP JSON-RPC 2.0 MCP 客户端与精简路由
- `fom/protocol/skills.py` — Agent Skills (`SKILL.md`) 与 TOML 预设加载器
- `fom/protocol/adaptation.py` — Regret Ledger、N=1 显式纠偏与双基线对比
- `fom/protocol/epoch_gc.py` — 模型换代 GC（计划、归档退役、回滚）
- `extensions/presets/minimal.toml` — 极简基线预设
- `extensions/presets/engineering.toml` — 工程开发预设
- `extensions/presets/data.toml` — 数据分析预设
- `extensions/presets/aesthetic.toml` — 审美与视觉设计预设
- `tests/test_protocol.py` — Track C 离线测试套件
- `collab/handoffs/20261225-track-c-protocol.md` — 本交接单

## 3. 验证证据
- 执行命令：`python -m unittest tests.test_protocol tests.test_catalog tests.test_artifacts -v`
- 结果：详见下方复跑确认（38 tests OK，无 `ResourceWarning`）。
- 未验证范围：
  - 未连接真实外部公网 MCP Server（均由离线 Mock stdio/HTTP 验证）。
  - Track B `fom/runtime/job_object.py` 尚未合入时走 `attach_subprocess = None` 优雅降级路径；合入后需补充联合验证子进程 Job Object 绑定与回收。
  - 未修改 `fom_cli.py` 接入 CLI 子命令（不在 Track C 独占写区内）。

## 4. 遗留风险与下一步建议
- Track B 合入 `fom/runtime/job_object.py` 后，可在联调阶段确认 `attach_subprocess(proc)` 返回句柄在 `MCPManager.close_all()` 下正常释放且无嵌套 Job 异常。
- 若后续需要将 `fom.protocol` 暴露至 CLI 或 `fom/engine/`，建议在整合里程碑由主控统一挂载，保持各层依赖单向清晰。
- 本次未执行 `git commit`，工作区改动严格限定在 Track C 独占写区。
