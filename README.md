# Freedom of Movement (FoM) · v1.0 (`1.0.0`) 开发工作区

**少指导，多提供（Less Prescription, More Capability）。**  
FoM 是一个允许用户选择模型自主程度、提供持久工作空间与诚实边界，并让模型在真实使用中积累可验证、可迁移能力的 Agent Harness。

本目录为 **FoM 统一开发区**；历史与当前可直接运行的桌面/CLI 发行包统一存放在 [`releases/`](releases/README.md)（与开发源码隔离）。

## 快速导航

- **多 AI / 多 Agent 协作必读**：[`AGENTS.md`](AGENTS.md) · [`collab/README.md`](collab/README.md) · [`collab/ownership.md`](collab/ownership.md) · [`collab/board/M0-p0-fixes.md`](collab/board/M0-p0-fixes.md)
- **核心设计方向与演进蓝图**：[`docs/design/DESIGN-DIRECTION.md`](docs/design/DESIGN-DIRECTION.md) · [`docs/design/README.md`](docs/design/README.md)
- **模块契约与接口规格**：[`CONTRACT.md`](CONTRACT.md) · [`docs/specs/README.md`](docs/specs/README.md) · [`docs/decisions/README.md`](docs/decisions/README.md)
- **可执行版本存放区**：[`releases/README.md`](releases/README.md)（历史与当前版本归档：`Desktop-0.1`～`1.0`）
- **实测与使用手册**：[`docs/usage.md`](docs/usage.md) · [`DELIVERY.md`](DELIVERY.md) · [`IMPLEMENTATION.md`](IMPLEMENTATION.md)

## 目录总览

```text
FoM/
├── AGENTS.md              # 多 AI / 多 Agent 协作总入口契约
├── docs/
│   ├── design/            # 设计方向（DESIGN-DIRECTION.md）与 v0.3 核心设计文档
│   ├── specs/             # 跨模块接口规格书（Spec-First）
│   ├── decisions/         # 架构决策记录（ADR）
│   ├── history/           # v0.1/v0.2 历史草案与评审归档（只读）
│   └── *.md               # 现有模块使用与 API 文档
├── collab/                # 多 Agent 协作区（ownership / board / handoffs / reviews）
├── fom/                   # 核心 Python 包（含 engine/ runtime/ protocol/ orchestrator/ 演进子包）
├── desktop/               # Windows 桌面客户端（pywebview + WebView2 + 自修改工坊）
├── extensions/            # 领域 Preset / Overlay 与声明式插件模板
├── magpie-agent/          # 本机 Magpie 网关 Agent 扩展
├── evals/                 # 行为级 Eval Harness 与真实基准套件
├── tests/                 # 离线确定性单元测试与契约测试（以 `python scripts/check_all.py` 为准）
├── evidence/              # 实跑实验证据 JSON
├── scripts/               # 演示、校验（`check_all.py`）与发布辅助脚本
└── releases/              # 可执行发行包存放区（Desktop-0.1~1.0、cli-v0.3，日常开发禁改）
```

## 快速验证与运行

```powershell
# 运行一站式质量门禁（全量单测 + 离线演示 + 行为评测 + 文档与不变量一致性）
python scripts/check_all.py

# 运行全量离线单元测试（零模型调用）
python -m unittest discover -s tests -t .

# 查看版本与精简首屏 CLI 帮助
python -m fom --version
python -m fom --help
python -m fom help --all

# 运行离线八步演示
python -X utf8 scripts/demo.py

# 启动个人演示工作区
$w = Join-Path $HOME 'FoM-demo'
.\fom.cmd --root $w init
.\fom.cmd --root $w doctor
.\fom.cmd --root $w search tools "查找刚下载的本机表格"

# 真实模型调用（经本机 Magpie 127.0.0.1:3425/v1）
.\fom.cmd --root $w run --approve --magpie --context "查看工作库里有哪些表，只读并简短汇报"
.\fom.cmd --root $w usage
```

## 现有核心组件文档

| 组件 | 文档 |
|---|---|
| 控制状态、共享任务、自由建表 | [docs/state.md](docs/state.md) |
| 宿主事件、会话、用量 | [docs/host.md](docs/host.md) |
| 工具与记忆、检索补丁 | [docs/catalog.md](docs/catalog.md) |
| 版本化成果与来源失效 | [docs/artifacts.md](docs/artifacts.md) |
| 六批对账、故障注入和独立验证 | [docs/reconcile.md](docs/reconcile.md) |
| 离线手写参数、拟合与微调 | [docs/experiment.md](docs/experiment.md) |
