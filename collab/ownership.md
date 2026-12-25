# 模块与目录归属矩阵（Ownership & Boundaries）

为了避免多 AI 并行修改产生冲突或静默破坏不变量，本表定义每条 Track 的独占写区、只读依赖区和需双人审查的信任根。

## 1. 并行 Track 写区划分

| Track | 负责范围 | 独占可写路径 | 可参考（只读） | 同步补充测试 |
|---|---|---|---|---|
| **Track A · Engine** | 原生 Agent Loop、Provider 适配、Context Manager、Hook 管线、持久化事件流 | `fom/engine/`、`docs/specs/engine-*.md` | `fom/host.py`、`fom/policy.py`、`fom/magpie.py` | `tests/test_engine*.py` |
| **Track B · Runtime** | Windows Job Object、路径写边界/轻沙箱、Workspace Checkpointing、硬预算/空转熔断、脱敏 | `fom/runtime/`、`docs/specs/runtime-*.md` | `fom/policy.py`、`fom/activity.py` | `tests/test_runtime*.py` |
| **Track C · Protocol & Memory** | MCP Client 与动态路由、Skills 加载器、全局+项目分层记忆、摘要信任格、`artifacts→catalog` 闭环 | `fom/protocol/`、`extensions/`、`docs/specs/protocol-*.md` | `fom/catalog.py`、`fom/artifacts.py` | `tests/test_protocol*.py` |
| **Track D · Orchestrator** | Subagent 派生原语、DAG 任务调度、租约续期、Worktree 隔离、可执行 Verifier、Daemon 调度 | `fom/orchestrator/`、`docs/specs/orchestrator-*.md` | `fom/state.py`、`fom/work.py` | `tests/test_orchestrator*.py` |
| **Track E · Evals & QA** | 行为级基准集、回归门禁、换模做减法评测、独立审查与验收 | `evals/`、`collab/reviews/` | 全仓只读 | `tests/test_eval*.py` |
| **Track F · Clients & Forge** | Desktop UI/Bridge 演进、P0 缺陷修复、HITL 交互、Magpie 扩展、打包脚本 | `desktop/`、`magpie-agent/` | `fom/`、`docs/` | `tests/test_desktop*.py`、`tests/test_ui_contract.py` |

## 2. 共享稳定模块（修改前须在 `collab/board/` 声明锁单）

以下既有 v0.4 模块跨多条 Track 被引用，**严禁两个 Agent 同时修改**：
- `fom/catalog.py`、`fom/artifacts.py`、`fom/work.py`、`fom/activity.py`、`fom/vision.py`、`fom/improve.py`、`fom/reconcile.py`、`fom/experiment.py`、`fom/trial.py`
- `CONTRACT.md`、`README.md`、`AGENTS.md`、`desktop/FoM.spec`

## 3. 冻结信任根（必须独立审查）

以下文件承担授权门禁、持久化控制状态、自修改验签与引导职责；任何修改必须走 **PR/交接 + 独立审查 Agent 签字**：
- `fom/__init__.py`、`fom/__main__.py`
- `fom/policy.py`、`fom/host.py`、`fom/state.py`、`fom/magpie.py`、`fom/selfmod.py`
- `fom_cli.py`
- `desktop/__main__.py`、`desktop/app.py`、`desktop/bridge.py`
- `desktop/forge_runtime.py`、`desktop/forge_cli.py`、`desktop/forge_host.py`、`desktop/forge_bridge.py`

## 4. 绝对只读区（日常开发禁止写入）

- `releases/`（仅发版构建写入新版本目录，绝不修改历史版本）
- `docs/history/`（历史设计草案与评审记录，只读归档）
- `evidence/` 中已有的历史实验文件（新实验请使用新文件名追加）
