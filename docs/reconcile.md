# reconcile · 合成 CSV 批量对账、可恢复处理与独立验收

模块：`fom/reconcile.py`（CLI 注册与全部逻辑）　测试：`tests/test_reconcile.py`　状态目录：`<root>/batch-demo/`

本模块是完全离线、无 LLM、确定性的批量对账演示，用来验证 FoM 长程批处理实验（`docs/design/04-experiments.md` 第 3 节）的基础设施：

- 每个输入文件对独立处理，状态**逐文件落盘**，中断后可恢复；
- `--interrupt-after N` 在写出第 N 个输出文件后、保存其状态记录前停止（受控的“输出落盘后、状态更新前退出”故障）；
- 恢复时若未登记的已有输出与新计算的字节完全一致，则**直接认领（adopted）而不重写**，不重复写、不漏算；
- 输入指纹变化只重算受影响文件（失效/重算）；删除输入会暴露孤立状态；
- 不覆盖用户数据：未登记的外部输出文件、被用户改动过的已登记输出默认拒绝覆盖；
- `batch verify` 用**独立实现的 oracle** 重算每个文件并逐字节比较，篡改、过期、缺失、未处理、孤立状态都会被拒收。

所有数据只在 `<root>/batch-demo` 下读写，不写其他目录；不依赖 `state`、`host` 等其他模块，无全局状态，仅用 Python 标准库。

## 1. 目录与路径约定

```
<root>/batch-demo/
  .demo.json                 演示清单（标记这是本模块拥有的演示目录 + 输入文件哈希）
  inputs/
    2026-01.sales.csv        销售流水
    2026-01.settlement.csv   渠道结算表
    ...                      （按 <stem>.sales.csv / <stem>.settlement.csv 配对，按 stem 排序）
  output/
    2026-01.csv              每个 stem 一份对账结果（只有 process 会写，原子替换）
  .state/state.json          逐文件处理状态、历史运行记录（process 每完成一个文件即原子保存）
  .seed/inputs/...           原始输入副本，供 batch mutate --restore 恢复
```

- 输入发现：`inputs/` 中匹配 `^(.+)\.(sales|settlement)\.csv$` 的文件；只有一侧文件也可以处理（另一侧按空表）。
- 输出与状态都只位于 `batch-demo` 内；`batch generate` 不会覆盖没有 `.demo.json` 标记的非空目录。

## 2. CLI

统一入口（主程序要求先 `fom init` 建立工作区）：

```text
fom --root <DIR> batch generate [--force]
fom --root <DIR> batch process [--interrupt-after N] [--repair]
fom --root <DIR> batch verify
fom --root <DIR> batch status
fom --root <DIR> batch mutate [--stem STEM] [--kind input|output] [--restore]
```

下例假设已完成 `fom --root D:\demo init`。

### generate
生成确定性合成数据（6 个批次 stem：`2026-01`…`2026-06`，共 11 个 CSV）。已存在演示目录且未加 `--force` 时幂等返回 `created:false`；目录存在但没有 `.demo.json` 且含文件时抛出 `ValueError`，不覆盖任何文件。`--force` 仅删除并重建带标记的演示目录，同时把状态清空。

### process
按 stem 升序处理：

1. 计算输入快照（两个输入文件的 sha256 + 规则版本 `SCHEMA` 合成 `input_sha256`）。
2. 若状态为 `done`、输入指纹一致且输出文件哈希仍等于登记值 → `skipped`（reason `current`）。
3. 否则重新计算对账结果：
   - 输出不存在 → 原子写入（`action: written`）；
   - 输出已存在且与新结果**逐字节一致** → 不写盘，直接认领（`action: adopted`, `recovered: true`）——这就是中断恢复路径；
   - 输出已存在但内容不同：若该 stem 没有状态记录（外来/用户文件）→ 抛 `ValueError` 拒绝覆盖；若已有记录但输出哈希不等于上次登记值（用户改动）→ 默认抛 `ValueError`，仅在 `--repair` 时允许重写；若文件哈希等于上次登记值（自己的旧结果，因输入变化而失效）→ 允许覆盖。
4. 每个完成项立即原子保存 `state.json`，状态含 `input_sha256`、`output_sha256`、行数、状态计数、金额总计、渠道总计、`revision`（每重算一次 +1）、`invalidated_from`（输入变化时记录旧指纹）、`recovered` 等。

`--interrupt-after N`（N 为整数，≥0）：

- `N=0`：立即返回 `interrupted:true`，不处理任何文件。
- `N≥1`：只统计**本次新处理**的文件（跳过的 `current` 不计）。处理到第 N 个文件时：其输出文件已完整原子落盘，但**不更新该项的状态记录**，把运行记录标为 `interrupted` 后立即返回：
  - `interrupted: true`, `interrupted_at: <stem>`, `boundary: {stem, action, committed: false, ...}`；
  - `processed` 只包含此前已提交的 N-1 项；`pending` 列出尚未处于 current 状态的所有 stem（包含边界项）。
- 下次 `batch process` 会对边界项重新计算，发现磁盘输出与结果逐字节一致，于是 `adopted`（不重写，保留原 mtime），继续处理其余项；最终输出与一次不中断运行逐字节相同，行数/总额不重复也不遗漏。

### status
只读，不修改任何状态。逐项给出：

| `state` | 含义 |
|---|---|
| `pending` | 从未处理（或记录非 done 且无输出） |
| `leftover` | 未登记完成但磁盘已有输出（典型：输出后状态前中断） |
| `current` | 已登记、输入指纹一致、输出文件哈希一致 |
| `stale` | 输入文件已变化（或新增/消失），需要重算 |
| `missing_output` | 状态为 done 且输入一致，但输出文件丢失 |
| `modified` | 输出文件被改动，哈希与登记值不符 |
| `failed` | 状态记录为失败（当前流程抛错不写该项，保留给扩展） |

返回还包含 `state_counts`、`current_totals`（仅 `current` 项的汇总：行数、状态计数、销售/结算/差额总额、分渠道总计）、`orphan_state`（输入已删除但状态仍存在的 stem）、`last_run` 与 `runs` 数量。

### verify
独立验收：

1. 用**独立 oracle**（独立编写的表头别名表、ID/日期/金额归一化、匹配与汇总逻辑，不调用主流程的对账函数）从原始输入重算每个 stem 的结果字节与汇总；
2. 检查该 stem 已登记完成、输入指纹未过期、输出存在、输出哈希等于登记值、输出字节等于 oracle 字节、状态中的哈希/行数/计数/总计/渠道总计等于 oracle；
3. 检查已删除输入留下的孤立状态（`orphan_state`）。

任一项不满足返回 `ok:false` 及 `failures: [{stem, reason, ...}]`，reason 取值：`not_processed`、`stale_input`、`missing_output`、`output_modified`、`oracle_mismatch`、`state_hash_mismatch`、`state_summary_mismatch`、`orphan_state`、`oracle_error`。全部通过时返回 `ok:true`、`checked`、`rows`、`status_counts`、`totals`、`channel_totals`。篡改输出或状态文件都会使验收失败。

### mutate（仅演示）
只允许作用于带 `.demo.json` 的 `<root>/batch-demo`：

- 默认 `--kind input`（默认 stem 为排序后的第一个，如 `2026-01`）：把该批次结算表（缺失时用销售表）第一行数据金额加 `1.00` 并重写文件，改变输入指纹以演示失效/重算；`verify` 会报 `stale_input`，`process` 只重算这一项。
- `--kind input --restore`：从 `.seed/inputs/...` 恢复原始输入字节。
- `--kind output`：把输出 CSV 第一行数据的 `status` 改为 `TAMPERED`，演示篡改被 `verify` 拒收、`status` 显示 `modified`、`process` 默认拒绝覆盖；`process --repair` 可重建正确输出。
- 未知 stem、缺失输出、缺失 seed 均抛 `ValueError`。

## 3. 对账规则（主流程与 oracle 共同遵循的规格）

### 输入列与表头变化
表头按“去 BOM、去首尾空格、转小写、移除空格/下划线/连字符”归一化后按别名匹配，列顺序任意，多余列忽略；支持 UTF-8 与 UTF-8 BOM（`utf-8-sig`）。必需列为交易号、日期、金额；渠道缺失列时按空串处理。

- 交易号别名：`txn_id` / `transaction_id` / `id` / `reference` / `交易号` / `交易编号` / `流水号` / `订单号` / `参考号`（结算侧另含 `原始交易号`）
- 日期别名：销售 `date` / `sale_date` / `日期` / `交易日期`；结算 `date` / `settlement_date` / `settle_date` / `日期` / `结算日期` / `入账日期`
- 金额别名：销售 `amount` / `gross` / `gross_amount` / `金额` / `交易金额` / `应收金额`；结算 `amount` / `settled_amount` / `settlement_amount` / `net` / `net_amount` / `金额` / `结算金额` / `实结金额` / `入账金额`
- 渠道：`channel` / `渠道`；`type` / `类型` 列可存在但被忽略（退款由负数金额识别）。
- 缺失必需列、空文件、空交易号、非法日期或金额会抛 `ValueError`（带相对文件路径与物理行号）；该次运行此前已完成的项仍已持久化。

### 归一化
- **交易号**：去首尾空白、转大写；对每个连续数字串去掉前导零（全零保留 `0`）。因此 `000101`→`101`、`A000103`→`A103`、`INV-0007`→`INV-7`。
- **日期**：接受 `YYYY-MM-DD`、`YYYY/MM/DD`、`YYYYMMDD`，统一输出 `YYYY-MM-DD`。
- **金额**：去空白与货币符号 `¥ ￥ $ € £`、千分位 `,`；支持括号负数 `(45.00)`→`-45.00`；用 `Decimal` 精确解析，按 `ROUND_HALF_UP` 量化到分（2 位），`-0.00` 归为 `0.00`。`19.995`→`20.00`，`0.30000000000000004`→`0.30`，`1,200.0`→`1200.00`。非有限数/非法文本报错。
- **渠道**：输出保留销售侧原值（无销售时用结算侧），比较时大小写不敏感。

### 匹配与状态
按归一化交易号分组，key 按字典序升序输出。每个 key：

- 有销售：取第一条销售为主记录；若也有一条结算则配对比较（量化后金额相等为 `MATCHED`，否则 `AMOUNT_MISMATCH`，`diff = sale - settlement`）；无结算则 `MISSING_SETTLEMENT`。
- 无销售但有结算：第一条为 `UNMATCHED_SETTLEMENT`。
- 多余的销售行（第 2 条起）逐条输出为 `DUPLICATE_SALE`；多余的结算行（第 2 条起）输出为 `DUPLICATE_SETTLEMENT`。重复行只标记、不参与配对与差额计算。
- 有配对时，多余销售排在配对行之后、多余结算排在多余销售之后。

`note` 为排序去重后用 `;` 连接的标签：

- `id_normalized`：该行原始交易号与归一化 key 不同（前导零被省略、大小写变化等）；
- `cross_month`：配对双方日期的 `YYYY-MM` 不同（含跨月退款、跨月入账）；
- `refund`：销售或结算金额为负；
- `channel_mismatch`：配对双方渠道均非空且大小写不敏感比较不同。

### 输出 CSV 列（`output/<stem>.csv`，UTF-8，`\n` 换行）
`key, txn_id, channel, sale_date, settlement_date, sale_amount, settlement_amount, diff, status, note, sale_file, sale_line, settle_file, settle_line`

`txn_id` 为该行原始编号；金额与差额保留两位小数，缺失侧及 `diff` 留空；`sale_file`/`settle_file` 为相对 `batch-demo` 的路径（如 `inputs/2026-01.sales.csv`），`*_line` 为 CSV 物理行号（表头为第 1 行），用于来源定位。

### 汇总
- 状态计数：各状态行数。
- 总额：所有结果行中非空 `sale_amount`/`settlement_amount` 求和（包含重复/未匹配行，不包含空侧），`diff_total = sales_total - settlement_total`。
- 分渠道总计：`channel`（空则 `unknown`）→ `{rows, sales_total, settlement_total, diff}`，按渠道名排序。单文件汇总保存在状态中；`status` 与 `verify` 给出当前项/全部 oracle 的汇总。

## 4. 内置合成数据覆盖的边界

| stem | 表头/格式 | 场景 |
|---|---|---|
| `2026-01` | 英文标准表头 | 前导零 `000101` vs `101`、带前缀 `A000103` vs `A103`、精度 `19.995`→`20.00`、`100.0` vs `100.00`、同月退款 |
| `2026-02` | 英文标准表头 | 销售重复、结算重复、缺结算、金额不一致、无销售结算 |
| `2026-03` | 中文表头、BOM、列顺序变化、多余列 | 跨月退款（2026-02-28 → 2026-03-02）、`¥1,200.00` vs `1,200.0`、括号负数 `(45.00)`、金额不一致 |
| `2026-04` | 英文别名表头（`Transaction ID`/`Sale Date`/`Gross`、`reference`/`settle_date`/`net_amount`） | 斜杠日期、浮点噪声 `0.30000000000000004`、渠道大小写差异、跨月入账 |
| `2026-05` | 英文标准表头 | 前缀编号 `INV-0007` vs `INV-7`、重复销售金额差 1 分、零金额、未匹配 |
| `2026-06` | 英文标准表头 | 只有销售文件、无结算文件（全部 `MISSING_SETTLEMENT`） |

6 个批次共 27 行结果：`MATCHED 15`、`AMOUNT_MISMATCH 3`、`MISSING_SETTLEMENT 4`、`UNMATCHED_SETTLEMENT 2`、`DUPLICATE_SALE 2`、`DUPLICATE_SETTLEMENT 1`。

## 5. 示例

```text
> fom --root D:\demo batch generate
{"created": true, "items": ["2026-01", ..., "2026-06"], ...}

> fom --root D:\demo batch process --interrupt-after 2
{"ok": true, "interrupted": true, "interrupted_at": "2026-02",
 "boundary": {"stem": "2026-02", "action": "written", "committed": false, ...},
 "processed": [{"stem": "2026-01", "action": "written", ...}],
 "pending": ["2026-02", "2026-03", "2026-04", "2026-05", "2026-06"]}

> fom --root D:\demo batch status
{"state_counts": {"current": 1, "leftover": 1, "pending": 4}, ...}

> fom --root D:\demo batch verify
{"ok": false, "failures": [{"stem": "2026-02", "reason": "not_processed"}, ...]}

> fom --root D:\demo batch process
{"ok": true, "interrupted": false,
 "processed": [{"stem": "2026-02", "action": "adopted", "recovered": true, ...}, ...],
 "skipped": [{"stem": "2026-01", "reason": "current"}], "pending": []}

> fom --root D:\demo batch verify
{"ok": true, "checked": 6, "failures": [], "rows": 27, "totals": {...}, "channel_totals": {...}}

> fom --root D:\demo batch mutate --stem 2026-01
{"stem": "2026-01", "kind": "input", "action": "modified", "file": "inputs/2026-01.settlement.csv", ...}

> fom --root D:\demo batch process
{"processed": [{"stem": "2026-01", "action": "written", "revision": 2, ...}], "skipped": [5 items], ...}

> fom --root D:\demo batch mutate --stem 2026-01 --restore
> fom --root D:\demo batch process        # 2026-01 重算回原始结果（revision 3）

> fom --root D:\demo batch mutate --stem 2026-03 --kind output
{"stem": "2026-03", "kind": "output", "action": "tampered", ...}

> fom --root D:\demo batch verify
{"ok": false, "failures": [{"stem": "2026-03", "reason": "output_modified"},
                           {"stem": "2026-03", "reason": "oracle_mismatch"}]}

> fom --root D:\demo batch process            # 抛 ValueError，拒绝覆盖被改动的输出
> fom --root D:\demo batch process --repair   # 仅重写 2026-03
> fom --root D:\demo batch verify             # ok: true
```

## 6. Python API

`fom.reconcile` 不导入其他 FoM 模块，可直接按模块使用：

```python
from pathlib import Path
from fom import reconcile

root = Path(r"D:\demo")            # 仅使用 root/"batch-demo"
reconcile.generate(root)                                    # -> dict
reconcile.process(root, interrupt_after=2, repair=False)    # -> dict (interrupted/boundary/processed/skipped/pending)
reconcile.status(root)                                      # -> dict (逐项 state、current_totals、orphan_state、last_run)
reconcile.verify(root)                                      # -> dict (ok、failures、rows、status_counts、totals、channel_totals)
reconcile.mutate(root, stem="2026-01", kind="input", restore=False)  # -> dict
```

- `register(subparsers)` 注册 `batch` 命令及其 `generate/process/verify/status/mutate` 子命令，通过 `set_defaults(func=...)` 绑定回调；回调返回上述 JSON 可序列化 dict。
- 所有函数接受 `root`（`str` 或 `pathlib.Path`）；输入/状态非法、目录冲突、拒绝覆盖、`interrupt_after` 非法等以 `ValueError` 抛出；`verify` 业务不通过则返回 `ok:false`（不抛异常），由调用方决定是否失败退出。
- 可序列化性：返回值只含 dict/list/str/int/bool/None；状态文件为 UTF-8 JSON（`sort_keys`、缩进 1），通过同目录临时文件 + `os.replace` 原子更新，并使用 `fsync`。

## 7. 测试

```text
python -m unittest tests.test_reconcile -v
```

`tests/test_reconcile.py` 共 14 个用例，全部使用 `TemporaryDirectory`（含中文目录名），覆盖：确定性生成与不覆盖外来目录、全部边界场景与 oracle 验收、重复运行幂等、中断后输出先于状态的恢复与认领（与干净运行逐字节比较、不重复行、mtime 不变）、`--interrupt-after 0/1/2`、输入变更失效与恢复重算、外来输出拒写与逐项持久化、输出/状态篡改拒收与 `--repair`、非法输入报错且保留已有进度、删除输入后的孤立状态、CLI 注册回调流程，以及跨子进程中断恢复验收。
