# Freedom of Movement (FoM) · 成熟 Harness 设计方向与演进蓝图

**版本基准**：v0.4 → v0.5 / v1.0 · 2026-12-25  
**适用对象**：项目维护者、架构设计者，以及所有参与并行开发/审查的 AI Agent（Antigravity / Codex / Claude Code / DeepSeek Harness / Freehand）  
**上位理念**：[01 · 设计理念](01-philosophy.md) · [02 · 系统设计](02-design.md) · [03 · 持续改进](03-adaptation.md) · [04 · 验证计划](04-experiments.md) · [05 · 决策记录](05-decisions.md)

> **核心命题不变**：**少指导，多提供（Less Prescription, More Capability）。**  
> Harness 不应替未知任务提前写死解题套路，而应提供**可控的执行环境、跨会话持久工作空间、可验证边界、跨模型可迁移的私域能力，以及带着证据删掉旧脚手架的机制**。

---

## 一、先分清：设计不变量 vs 当前工程诊断

### `[设计不变量]`（任何后续迭代都必须坚守）

1. **信息决定决策权**：用户拥有目标、代价与授权边界；开发者定义底层原语与安全不变量；模型在现场按真实证据选择解题方法。
2. **边界诚实（Honest Boundaries）**：严格区分 `enforced`（运行时/OS 硬保证）、`advisory`（仅提示/应用层建议）、`unsupported`（未实现则 fail-closed 拒跑）。绝不把 Prompt 约定伪装成安全沙箱，绝不把缺失用量伪造为 `0`。
3. **双轨并存**：日常 `Workspace` 追求低摩擦、稳定与可撤回；可选 `Lab` 保留模型自主探索、编写工具与小算法实验的空间，但默认关闭且不为闲置实验付费。
4. **控制面与数据面分离**：任务租约、预算、授权、验收状态由受控控制面维护；模型私有/项目工作库（SQLite）允许自由建表；“声称完成（`submitted`）”永远不等于“通过客观验收（`verified`）”。
5. **信任根不可由模型自改**：自修改机制（`selfmod` / Forge）不得修改认证、策略、宿主启动、验证器、测试套件与信任引导器；正式生效与验收口径覆盖必须由用户确认。
6. **实证优先**：一切 Harness 机制、工具暴露方式、多模型协作策略和自进化改动，最终以**交付质量、人工返工时长、精确总费用**的真实对照为准，允许并鼓励在新模型升级后**做减法**。

### 当前基线（v0.4）与成为“成熟 Harness”的 7 个结构性缺口

v0.4 已经验证了基础控制状态机（`state.py`）、策略三态检查（`policy.py`）、CLI/Desktop 包装与隔离副本自修改闭环（`selfmod.py` + `forge_runtime.py`，134 项单测通过）。但对照成熟生产级 Agent Harness，当前仍存在 7 个关键断层：

| # | 结构性缺口 | v0.4 现状 | 目标态（成熟 Harness） |
|---|---|---|---|
| 1 | **缺少原生 Agent Execution Loop** | 黑盒 `subprocess` 套壳 `freehand -p`，连传图都要侵入宿主私有目录（`vision.py`），历史轨迹要反扒宿主日志（`activity.py`） | 极简可控原生 Core Engine（直连多 Provider + 自控 Tool Router + 自控 Context Manager + Hook 管线），`freehand/dsh` 降级为兼容 Adapter |
| 2 | **边界只有“诚实拒跑”，缺“真实执行”** | `remote_data=false`、`read/write` 路径、`task_usd` 均 `unsupported`；同权 Shell 可直接改 `control.sqlite3`；无工作区文件撤销 | Windows 轻沙箱 / 路径拦截、路由层本地禁出境、工作区文件 Checkpointing/Undo、硬预算与空转熔断（Doom Loop Breaker） |
| 3 | **五套子系统运行闭环断裂** | Desktop 对话不走 `state.py` 状态机；无后台守护与自主唤醒；`catalog.db` 不跨项目；`artifacts` 与 `catalog` 脱节；`improve.py` 只能补工具别名 | 统一单引擎底座；User/Device 全局库 + Project 库分层；`artifacts → catalog` 自动发现；Desktop 任务板直连控制状态机；自进化重心回归用户任务域 |
| 4 | **底座工程与协议欠债** | Desktop 全量覆写单 JSON 且无多实例锁；事件靠内存列表轮询；无 Windows Job Object 易留孤儿进程；缺 MCP/Skills 标准协议 | SQLite WAL 持久化事件流与会话；Job Object 硬绑子进程树；一等 MCP 动态路由与 Skills 标准加载器；结构化 Trace 与脱敏管线 |
| 5 | **多 Agent 与长程协作原语原始** | `trial.py` 硬编码外围脚本串行；`tasks` 扁平无 DAG/依赖/租约续期；并行会话共享工作区易写冲突；`verify` 仅收文本 | 一等 Subagent 派生原语（独立模型/预算/权限）；DAG 任务与心跳续期；Worktree/输出目录写隔离；可执行 Deterministic Verifier |
| 6 | **缺行为级 Eval Harness** | 单测只验“不崩”，`trial.py` 仅 4 行 CSV 无区分度；`Self-Mod` 缺行为回归门禁；“换模做减法”未落代码 | 10~20 个真实高难长程/排障/审美基准集作为 Harness 与自修改的行为回归门禁；摘要信任格（Trust Lattice）+ 换模大清洗（Epoch GC） |
| 7 | **HITL 可控性与前后端分裂** | 只能干等或硬杀；无运行中插话纠偏、单步确认、Context 透视；CLI 与 Desktop 两套会话路径 | 统一本地 Engine + 瘦前端（CLI / Desktop / Headless Daemon）；支持 Mid-turn Steering、高危单步 Diff 确认与 Context Inspector |

### v0.4 已定位的 3 个 P0 工程缺陷（须在 M0 优先清零）

1. **`desktop/app.py:32` 用户数据路径错位**：`_api()` 将 `br.HERE`（安装目录）而非 `main()` 计算的 `base`（`%LOCALAPPDATA%\FoM\Desktop` 或 `FOM_DESKTOP_HOME`）传给 `Bridge`，导致打包版把 `preferences.json` 和 `extensions/` 写进程序目录。
2. **`fom/selfmod.py:164,246,254` 多代历史覆盖**：`adopt(d)` 和 `project(cid)` 误把候选目录 `d` 传入 `rt._read_active(d)`、`read_active(d)` 与 `logs(d, ...)`（应为 `state()`），导致第二次采用新代时覆盖前一代历史，破坏链式回滚。
3. **`desktop/app.py:21-22` 自修改 JS 与受信任桥接同上下文**：模型可编辑的 `desktop/ui/app.js` 与受信任的 `desktop/forge_ui.js` 运行在同一 WebView2 全局上下文，共享 `window.pywebview.api.request`，违背 `EXTENSIONS.md` 的隔离原则。

---

## 二、目标架构蓝图（v0.5 → v1.0 五层单引擎架构）

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│  Clients（全部作为瘦前端，共享同一引擎会话、事件流与状态）                      │
│   CLI (fom)      │  Desktop GUI (WebView2)   │  Headless Daemon / Cron       │
└───────────────────────────────────────┬──────────────────────────────────────┘
                                        │ 统一本地 Engine API / 持久化事件游标
┌───────────────────────────────────────▼──────────────────────────────────────┐
│  Layer 4 · Orchestrator (`fom/orchestrator/` + `fom/state.py`)               │
│   Subagent 派生原语 · DAG 任务板 + 租约续期 · Worktree 写隔离 · 可执行 Verifier │
├──────────────────────────────────────────────────────────────────────────────┤
│  Layer 3 · Protocol & Knowledge (`fom/protocol/` + `fom/catalog.py` / `artifacts.py`)
│   MCP 动态发现路由 · Skills 加载器 · 全局(User/Device)+项目分层记忆 · 信任格   │
├──────────────────────────────────────────────────────────────────────────────┤
│  Layer 2 · Core Agent Engine (`fom/engine/`)                                 │
│   极简原生 Loop · 多 Provider 适配(OpenAI/Anthropic/Gemini/Magpie)           │
│   Context Manager(压缩/卸载/分叉/回退) · Static Prefix Cache · Hook 管线      │
│   [兼容适配] Legacy Host Adapter (`fom/host.py`: freehand / dsh)              │
├──────────────────────────────────────────────────────────────────────────────┤
│  Layer 1 · Runtime & Enforcement (`fom/runtime/` + `fom/policy.py`)          │
│   单向收紧策略 · Windows Job Object · 轻沙箱/路径边界 · 文件 Checkpointing     │
│   Token/USD 硬预算熔断 · Doom Loop 检测 · SQLite WAL 事件流与 Trace 脱敏       │
└──────────────────────────────────────────────────────────────────────────────┘
                    ▲                                   ▲
                    │ 行为回归门禁                       │ 隔离验证与原子换代
       ┌────────────┴────────────┐         ┌────────────┴────────────┐
       │ Eval Harness (`evals/`) │         │ Self-Mod Forge          │
       │ 真实长程/排障/审美/清债  │         │ (`selfmod` + `forge_*`) │
       └─────────────────────────┘         └─────────────────────────┘
```

### 关键架构决策（Architecture Decisions）

1. **从黑盒套壳转向“极简原生 Core Loop + 兼容 Host Adapter”**
   - 原生引擎默认只暴露**绝对静态的极简核心工具面**（保持 Prefix Cache 稳定），扩展工具与 MCP 能力通过发现原语在对话尾部渐进加载并经统一路由器执行。
   - 保留 `fom/host.py` 作为可插拔后端，方便与原版 Freehand / dsh 做 A/B 对照实验（对照实验本身就是 FoM 验证自己是否真的更好的手段）。
2. **统一本地状态与持久化事件流**
   - 逐步废弃 `desktop/bridge.py` 的全量大 JSON 覆写与内存轮询列表，迁移至 **SQLite WAL + 单调事件序号（Event Cursor）**，让 CLI、Desktop、后台 Worker 看到完全一致的会话、任务与实时事件。
3. **两层记忆 + 摘要信任格（Trust Lattice）**
   - 明确物理分层：**全局资产库**（`~/.config/fom/global.sqlite3`，存 `user/device` 范围偏好、跨项目工具与脱敏防复发清单）与**项目库**（`<root>/.fom/`，存项目事实、工作库与控制状态）。
   - 所有记忆与交接记录强制携带 `origin` 与 `source_refs[]`，遵守偏序：`user_explicit > local_verified > model_inferred > external_data`，多源汇总自动继承最低信任等级，阻断外部网页/文档经摘要洗白成系统规则。
4. **自进化重回“用户任务域优先”**
   - `Lab` 的主战场是帮用户把反复踩坑的过程沉淀为**可独立测试的 Skill / Script / MCP Tool / Verifier**，以及在模型换代时运行**换模大清洗（Epoch GC）**把过时的模型补丁退役；`Self-Mod Forge` 保持严格隔离并接入行为级 Eval 门禁。

---

## 三、分阶段里程碑（M0 → M4）与验收门槛

每个里程碑必须满足**确定的工程验收标准**，不以“文档写完”或“看起来能跑”收尾。

### M0 · 止血、安全补漏与底座加固（立即执行）
- **目标**：清零 v0.4 已实证的 3 个 P0 缺陷，加固进程生命周期与测试覆盖。
- **关键交付**：
  - 修复 `desktop/app.py` 误传 `br.HERE` 的目录 bug，补齐启动路径集成测试；
  - 修复 `fom/selfmod.py` 中 `d` 与 `state()` 混用导致多代历史覆盖的 bug，补齐连续采用 2 代 + 逐代回滚测试；
  - 隔离 `desktop/ui/app.js` 与受信任桥接能力（受信任管理操作收口或采用独立权限令牌/隔离通道，阻断未授权静默 `start`）；
  - 为子进程启动接入 Windows Job Object (`KILL_ON_JOB_CLOSE`)，消除崩溃孤儿进程；
  - 建立 `collab/` 任务板和 CI 风格一键验证脚本（`scripts/check_all.py`）。
- **验收门槛**：全量单测 + 新增回归测试 100% 通过；打包版在隔离 `FOM_DESKTOP_HOME` 下零文件写入安装目录；连续 2 代 selfmod 采用与回滚全部验证通过。

### M1 · 原生 Core Engine 与前后端统一（核心拐点）
- **目标**：让 FoM 真正成为一个拥有自主 Execution Loop、Context Manager 和 Hook 管线的 Harness。
- **关键交付**：
  - 实现 `fom/engine/`：统一 Provider 抽象（原生支持 OpenAI Chat/Responses、Anthropic Messages、本地 Magpie 网关；精确拆解 cache read/write/input/output token）、原生 Tool Execution Loop、`PreToolUse / PostToolUse / PreCompact / Stop` Hook 管线；
  - 实现可控 Context Manager：实时上下文占用计量、大工具输出落盘卸载（Output Spilling）、按需压缩与会话分支/回退；
  - 引入持久化事件流（SQLite WAL + 事件游标），消除 `bridge.py` 全量 JSON 覆写与内存轮询丢事件；
  - 支持运行中插话纠偏（Mid-turn Steering）与高危工具单步确认。
- **验收门槛**：原生 Engine 在不依赖 `freehand` 私有内部代码的前提下，完整支持文本+视觉+工具流式执行；桌面端与 CLI 可查看/接续同一会话与事件流；支持离线 VCR 确定性回放测试。

### M2 · 生态协议、跨项目记忆与工作流闭环
- **目标**：打通“工具发现 → 执行 → 记忆沉淀 → 产物复用”的完整日常闭环。
- **关键交付**：
  - 实现 `fom/protocol/`：标准 **MCP Client（stdio/HTTP）+ 动态按需发现路由**（静态工具面保护 Prefix Cache）与 **Agent Skills 规范加载器**；
  - 拆分用户全局库（`user/device`）与项目库（`project`），自动索引 FoM 运行与对话历史；
  - 打通 `artifacts.py` 与 `catalog.py`：模型创建并通过验证的工具产物可一键发布为带 Schema 的可发现能力；
  - Desktop 任务板直连 `state.py` 控制状态机，并在界面提供「Why This?」溯源胶囊与 Context Inspector。
- **验收门槛**：在一个新项目目录中自动复用上一项目沉淀的 `device` 级工具与偏好；接入至少 2 个真实外部 MCP Server 并通过动态发现调用；安装 50+ 工具时初始上下文与单次首轮 Token 开销保持恒定。

### M3 · 真实边界执行与多 Agent 协作原语
- **目标**：把 `policy.py` 里“诚实拒跑”的硬约束真正变成可执行的保护，并补齐多模型长程自治能力。
- **关键交付**：
  - 实现 `fom/runtime/`：Windows 路径写边界与轻沙箱执行器、`remote_data=false` 路由层硬校验、工作区文件级 Checkpointing/Undo（写前快照）、累计费用/Token 硬熔断与 Doom Loop 空转检测；
  - 实现 `fom/orchestrator/`：一等 Subagent 派生原语（独立模型/权限/预算）、任务 DAG 依赖与租约心跳续期（`renew`）、并行会话 Git Worktree / 独立输出目录隔离、机器可执行的 Deterministic Verifier（命令/断言/独立只读评审上下文）以及可选 Headless Daemon 调度。
- **验收门槛**：`remote_data=false`、目录写限制、硬预算上限从 `unsupported` 转为可实测通过的 `enforced`；并行运行 2 个写任务零文件互相踩踏；中断/崩溃后自动按检验状态续跑无重复副作用。

### M4 · Eval 驱动的自进化与“换模做减法”
- **目标**：用真实高难基准兑现 FoM 最核心的长期研究主张。
- **关键交付**：
  - 在 `evals/` 建设 4 条真实基准赛道：复杂长程批量对账（含中断/篡改/输入变更）、真实本地代码排障、审美交付盲评协议、开放式工具创造（含阴性对照与“一句提示基线”）；
  - 将 `evals/` 接入 `Self-Mod Forge` 与 `Lab` 作为行为回归门禁（不只是单测不崩，还必须质量不降、成本不炸）；
  - 落地摘要信任格（Trust Lattice）与换模大清洗（Epoch GC：换新模型时用 Minimal 裸跑防复发清单，自动识别并提议退役过时模型补丁）。
- **验收门槛**：用真实配对实验数据回答“原生 FoM vs 原版 Freehand”及“带历史资产 vs 换模减法”的成本、质量与人工返工对比，所有结论均附可复现报告入库 `evals/reports/`。

---

## 四、多 AI / 多 Agent 并行开发编排模型

为支持多个 AI Agent（如 Antigravity 编排 + Codex / Claude Code / DeepSeek 并行编码 + 独立审查 Agent）高效协作且不互相踩踏，本仓库按 **6 条职责清晰、写边界互斥的并行 Track** 组织：

| Track | 归属目录（独占写区） | 核心职责 | 建议模型角色 |
|---|---|---|---|
| **Track A · Engine** | `fom/engine/` | 原生 Agent Loop、Provider 适配、Context Manager、Hook 管线、事件流 | 强推理 + 系统编码模型 |
| **Track B · Runtime** | `fom/runtime/` | 轻沙箱、Job Object、Checkpointing、硬预算与空转熔断、脱敏管线 | 系统/OS 专长模型 |
| **Track C · Protocol & Memory** | `fom/protocol/`、`extensions/` | MCP Client/路由、Skills 加载、全局+项目分层记忆、信任格 | 协议与数据工程模型 |
| **Track D · Orchestrator** | `fom/orchestrator/` | Subagent 原语、DAG 调度、租约续期、Worktree 隔离、可执行 Verifier | 并发与状态机模型 |
| **Track E · Evals & QA** | `evals/`、`tests/` | 真实长程基准集、回归门禁、VCR 回放测试、独立验收审查 | 独立强推理审查模型 |
| **Track F · Clients & Forge** | `desktop/`、`magpie-agent/` | Desktop 瘦前端、P0 修复、HITL 交互（Steering/Inspector）、打包发布 | 全栈/前端+桌面模型 |

### 多 Agent 协作 5 条铁律（详见 [AGENTS.md](../../AGENTS.md) 与 [collab/README.md](../../collab/README.md)）

1. **Spec-First（先定契约再并行写码）**：凡涉及跨 Track 接口或公共数据结构（如 `Event`、`ToolCall`、`PolicyResult`、`TaskNode`），先在 `docs/specs/` 落地简短接口规格书并冻结，再分头开发。
2. **目录隔离 + Worktree 并行**：同一时间每个 Track 只由一个执行 Agent 写入其独占目录；修改 `fom/` 既有稳定模块或跨 Track 共享文件时，必须在 `collab/board/` 明确锁单并在独立分支/工作树合入。
3. **信任根双人审查**：修改信任根文件（`fom/policy.py`、`fom/state.py`、`fom/host.py`、`fom/selfmod.py`、`desktop/forge_runtime.py`、`desktop/forge_cli.py`、`desktop/app.py`）必须由**未参与编写的独立 Agent** 在 `collab/reviews/` 出具审查意见后方可合并。
4. **交接必带可验证证据**：每次会话或阶段结束，按模板在 `collab/handoffs/` 留下交接单（改了什么、为什么、跑了哪条验证命令、输出是什么、未决风险是什么），不靠聊天记忆口头交接。
5. **可执行版本与开发区严格分离**：日常编码只在根目录开发并跑测试；发版时通过构建脚本输出到 `releases/<version>/`，严禁直接修改 `releases/` 内的历史归档包。
