# Track E 交接单 · Behavioral Eval Harness & Quality Gate

- **日期**：2026-12-25
- **分支 / 基线**：`59372ea`（未执行 `git commit`，未修改 `fom/`、`desktop/`、`releases/`）
- **独占写区**：`evals/`、`scripts/check_all.py`、`tests/test_evals.py`、`collab/handoffs/20261225-track-e-evals.md`

## 1. 交付清单

### Eval 运行器与统一报告格式（§6）
- `evals/__init__.py`：导出 `SUITES`、`run_suite`、`run_all`。
- `evals/runner.py`：
  - 支持 `run_suite(name, mode="offline", report_dir=None, save_report=True, **kwargs)` 与 `run_all(...)`。
  - CLI：`python -m evals.runner [--suite all|<name>] [--mode offline|live] [--report-dir PATH] [--no-save]`。
  - 按 `docs/specs/orchestrator-evals.md` §6 格式落盘至 `evals/reports/<suite>-<timestamp>.json`（文件名采用 Windows 安全的 UTC 紧凑戳 `YYYYMMDDTHHMMSSZ`，JSON 内 `timestamp` 为 ISO-8601 UTC 字符串；同秒防覆盖自动追加序号）。
  - 缺失的 `input_tokens` / `cached_tokens` / `output_tokens` / `cost_usd` 诚实保持 `None`（JSON `null`），不伪造为 `0`。

### 4 条基准赛道（`evals/benchmarks/`）
1. **`reconcile_hard.py`**（6 用例，`score=1.0`，`elapsed_s=0.1076`）：
   - 在临时目录生成 `fom.reconcile` 默认 6 批数据并额外注入压力批次 `2026-07`（UTF-8 BOM、表头漂移/重排、前缀前导零 ID `ORD-00090`、跨月负数退款与括号负数 `(123.45)`、`0.005` / `19.995` / 浮点噪声 `0.100000000000000005`、双侧重复、缺失/未匹配结算）。
   - 验证：输出落盘后提交前中断与幂等认领恢复（`adopted`）、独立 oracle 逐行逐列比对（7 批 35 行全匹配）、单批输入变更仅增量重算 `2026-01`（跳过其余 6 批）、篡改输出被 `verify()` 和非修复 `process()` 拒收、`--repair` 显式修复后恢复通过。
2. **`tool_scale.py`**（4 用例，`score=1.0`，`elapsed_s=1.3009`）：
   - 对比 5 个可用工具 vs 120 个可用工具（含模拟 MCP/Skill、中文别名及高频重叠干扰项）。
   - 实测结果：5 工具 Recall@5=`1.0`（中位 `2.298 ms` / p95 `25.758 ms`）；120 工具 Recall@5=`1.0`、Recall@1=`1.0`（中位 `20.809 ms` / p95 `45.159 ms`，延迟比 `9.06×`）。
   - 静态前缀稳定性校验：当前 `fom.engine.tools` 尚未合入时自动回退校验 `docs/specs/engine-core-loop.md` 契约，确认静态 5 原语数量固定为 5（`shell`/`fom_discover`/`fom_invoke`/`fom_context`/`fom_delegate`），动态 `catalog.context(..., max_chars=900, max_tools=3)` 在 5 工具下为 `448` 字符、120 工具下为 `485` 字符，不随工具规模膨胀。
3. **`troubleshoot.py`**（4 用例，`score=1.0`，`elapsed_s=0.0846`）：
   - 在临时目录构造含 3 个真实缺陷的多文件 Python 项目（`finance/totals.py` 浮点与折扣边界错误、`io_utils/loader.py` UTF-8 BOM/中文 ASCII 解码失败、`finance/report.py` 丢弃负数退款）与独立验证脚本 `verify_project.py`。
   - 验证修复前必败、离线确定性修复桩修复后全绿（预留 `exec_fn` 钩子支持接入 live 模型并透传真实 token/cost usage）、`RegretLedger` 沉淀闭环及双基线对比（`noop=0.0`, `prompt=0.1133`, `candidate=1.0`, `adopt_candidate`）。
4. **`epoch_gc_bench.py`**（5 用例，`score=1.0`，`elapsed_s=0.0063`）：
   - 在隔离 `root` + `global_dir` 中模拟 6 条 `model_workaround`（4 条过时 + 2 条仍需保留）+ 2 条 `rare_high_stakes` 红线 + 1 条 `env_fact`。
   - 验证 `EpochGC.plan()` 精确提议退役 4 条过时补丁、保留 2 条必要补丁与 1 条 `env_fact`、硬保护 2 条红线（强行 `retire` 抛 `PermissionError`）、归档退役保留完整账本历史（活跃 5/总数 9），且 `restore()` 回滚耗时 `0.0009s`（`< 1s`）完整恢复 9 条活跃记录。

### 一键质量门禁（`scripts/check_all.py`）
- 串联执行 5 项检查：`unittest`、`scripts/demo.py`、离线 4 套件 evals（默认写入临时目录，传 `--save-report` 才落盘至 `evals/reports/`）、`fom/` 顶层 `.py` 严格 16 个、`releases/` git 洁净且 `Desktop-0.4` 关键文件完好。
- 支持 `--json` 与 `--save-report`，退出码 `0`/`1`。

### 单元测试与基线报告
- `tests/test_evals.py`：9 项用例，覆盖全部 4 套件 §6 schema 与诚实 `null` 检查、CLI 单套件落盘、自定义 `exec_fn` live usage 透传、未知套件/模式校验、门禁辅助检查。
- 已落盘 4 份可复现离线基线报告至 `evals/reports/`：
  - `evals/reports/reconcile_hard-20261225T073316Z.json`
  - `evals/reports/tool_scale-20261225T073316Z.json`
  - `evals/reports/troubleshoot-20261225T073318Z.json`
  - `evals/reports/epoch_gc_bench-20261225T073318Z.json`

## 2. 验证结果

- `python -m unittest tests.test_evals -v`：`Ran 9 tests in 3.213s` — **OK**
- `python scripts/check_all.py --json --save-report`：退出码 `0`，总耗时 `22.186s`
  - `unittest`: `197` tests, `0` failures, `0` errors, `1` skipped (`18.132s`)
  - `demo`: `8` PASS lines (`2.448s`)
  - `evals`: `4/4` suites passed, `avg_score=1.0` (`1.502s`)
  - `fom_top_py_count`: `16/16`
  - `releases_integrity`: `git_clean=true`, `missing_items=[]`, `empty_items=[]`

## 3. 后续集成建议
- Track A 合入 `fom/engine/tools.py` 后，`tool_scale.py` 会自动切换至直接检查 `fom.engine.tools.STATIC_TOOLS`（无需改代码）。
- 后续接入 Magpie / live 模型回归时，可直接通过 `evals.runner.run_suite("troubleshoot", mode="live", exec_fn=...)` 透传真实 token 与费用指标。
- `git status` 中存在 Track A 并发产生的 `fom/magpie.py`、`fom/engine/providers.py`、`fom/engine/store.py` 改动，本任务未触碰这些文件。
