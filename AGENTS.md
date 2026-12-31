# FoM · 多 AI / 多 Agent 开发协作总契约（AGENTS.md）

欢迎参与 **Freedom of Movement (FoM)** 开发。本仓库 (`C:\Users\test\Desktop\FoM`) 是 FoM 的**统一开发区**，专为多模型、多 Agent（Antigravity、Codex、Claude Code、DeepSeek Harness、Freehand 等）并行协作设计。

任何 Agent 在读取或修改代码前，请先花 30 秒核对本文件。

---

## 1. 先读哪些文档（按需最小读取）

1. **核心理念与演进蓝图**：[`docs/design/DESIGN-DIRECTION.md`](docs/design/DESIGN-DIRECTION.md)（必读：定位、不变量、M0–M4 里程碑、6 条并行 Track）
2. **模块接口契约**：[`CONTRACT.md`](CONTRACT.md)（既有 v0.4 模块 CLI/API 约束）与 [`docs/specs/`](docs/specs/README.md)（v0.5+ 新模块接口规格）
3. **当前任务看板与归属**：[`collab/ownership.md`](collab/ownership.md) 与 [`collab/board/`](collab/board/README.md)
4. **最新交接记录**：[`collab/handoffs/`](collab/handoffs/README.md)

---

## 2. 仓库目录地图

| 目录 | 定位 | 谁可修改 |
|---|---|---|
| `fom/` | 核心 Python Harness 包（含既有 v0.4 模块及 `engine/`、`runtime/`、`protocol/`、`orchestrator/` 演进子包） | 对应 Track 负责人（受信任根规则约束） |
| `desktop/` | Windows 桌面客户端（pywebview + Edge WebView2 + 自修改引导器） | Track F（信任启动文件需双人审查） |
| `tests/` | 确定性单元测试与集成/契约测试（`python -m unittest discover -s tests -t .`） | 所有开发/测试 Agent（禁止删改已有断言掩盖回归） |
| `evals/` | 行为级 Eval Harness、真实基准任务、脱敏样本与回归报告 | Track E（评测标准变更需用户确认） |
| `docs/design/` | **设计方向与核心理念文档**（含 `DESIGN-DIRECTION.md` 与 v0.3 全套设计） | 架构师 / 经评审更新 |
| `docs/specs/` | 跨模块接口 RFC / 规格书（开工前先写 Spec） | 编排者 / Track 负责人 |
| `docs/decisions/` | 架构决策记录（ADR） | 架构师 / 维护者 |
| `docs/history/` | 历史草案（v0.1/v0.2）与评审归档 | **只读归档，勿修改** |
| `collab/` | 多 Agent 协作区（`ownership.md`、`board/`、`handoffs/`、`reviews/`） | 所有协作 Agent（按单文件追加，避免覆盖他人记录） |
| `extensions/` | 声明式插件模板与领域 Preset / Overlay | Track C / Track F |
| `magpie-agent/` | 本机 Magpie 网关 Agent 扩展 | Track F / Track C |
| `scripts/` | 演示、校验、构建与发布辅助脚本 | 对应维护者 |
| `evidence/` | 历史实测证据 JSON | **追加新证据，勿覆写旧证据** |
| `releases/` | **可执行版本归档区**（`Desktop-0.1`～`1.0`、`cli-v0.3` 等） | **严禁日常开发修改！仅发版流程写入新版本目录** |

---

## 3. 工程红线（不可违背）

1. **严禁改动 `releases/` 中的历史可执行版本**，也不要把大体积二进制/打包产物提交到源码目录。
2. **尊重信任根边界（当前版本 `v1.0` / `1.0.0`，与 `fom/selfmod.py` `TRUST` 13 项严格一致）**：以下文件属于信任根，**禁止在未获明确任务指派和独立审查的情况下修改**：
   - `fom/__init__.py`、`fom/__main__.py`、`fom/policy.py`、`fom/host.py`、`fom/state.py`、`fom/magpie.py`、`fom/selfmod.py`
   - `desktop/forge_runtime.py`、`desktop/forge_host.py`、`desktop/forge_cli.py`、`desktop/app.py`、`fom_cli.py`、`desktop/bridge.py`
3. **边界诚实原则**：
   - 无法硬落实的约束必须保持 fail-closed 或明确标为 `advisory/unsupported`，禁止假装已隔离；
   - 缺失的 Token/费用统计保持 `None`，禁止填 `0`；
   - 不在测试中依赖真实外网/收费模型调用（离线单测必须零外部依赖）。
4. **Windows & UTF-8 兼容**：所有文本读写显式声明 `encoding="utf-8"`（或 `utf-8-sig`），兼容中文路径，注意 `CRLF/LF` 不产生无意义 diff。
5. **标准库优先（核心包）**：`fom/` 核心逻辑优先使用 Python 3.11+ 标准库，引入任何第三方依赖前必须在 `docs/decisions/` 写 ADR 并说明打包影响（`desktop/FoM.spec`）。
6. **不伪造验证**：提交/交接前必须实际执行验证命令并记录真实输出；如果某项验证未运行，必须显式写“未验证”。

---

## 4. 常用验证命令（根目录执行）

```powershell
# 1. 运行一站式质量门禁（含全量单测、离线演示、行为评测、文档/信任根/工具面一致性校验）
python scripts/check_all.py

# 2. 单独运行全量确定性单测
python -m unittest discover -s tests -t .

# 3. 运行离线八步演示（零模型调用）
python -X utf8 scripts/demo.py

# 4. 核查 CLI 版本与入口（临时目录，不污染源码）
python -m fom --version
python fom_cli.py --root $env:TEMP\fom-smoke doctor
```

---

## 5. 多 Agent 协作标准动作

1. **开工前**：在 `collab/board/` 查看对应任务单，确认目标 Track 与允许修改的文件范围，避免两个 Agent 同时修改同一文件。
2. **改接口前**：涉及跨 Track 契约变更时，先在 `docs/specs/` 写/更新规格书并经编排者确认。
3. **收工前**：跑通相关单测 + 全量回归测试；在 `collab/handoffs/` 写一份简明交接单（含修改文件清单、验证命令与结果、遗留风险）。
4. **发版时**：确认全量测试与真机冒烟通过后，按 `releases/README.md` 打包输出至 `releases/Desktop-0.x/`，不覆盖旧版。
