# state.py · 控制任务与持久工作空间

`fom/state.py` 提供两类互相隔离的持久状态（仅用 Python 标准库与 SQLite）：

| 状态 | 文件（均位于 `<root>/.fom` 下） | 访问方式 |
| --- | --- | --- |
| 控制状态（调度/验收） | `control.sqlite3` | `task ...` 子命令和 Python API |
| 模型私有工作区 | `workspace/private.sqlite3` | `db sql`，默认空间 |
| 项目共享工作区 | `workspace/shared.sqlite3` | `db sql --space shared`，别名 `project` |

工作区 SQL 与 `control.sqlite3` 完全分离：工作区连接安装 SQLite authorizer，拒绝
`ATTACH`/`DETACH`（包括 `VACUUM INTO` 内部触发的 attach），并拒绝
`writable_schema`、`temp_store_directory`、`data_store_directory`、`trusted_schema`
等 PRAGMA。因此工作区 SQL 无法读写控制库，也不能通过附加数据库访问其他文件。
`PRAGMA busy_timeout`、普通建表/查询/触发器/事务均可正常使用。

## 命令行

集成入口：`python -m fom --root <DIR> ...`（或 `fom.cmd`；需先 `fom init` 生成配置）。
本模块也可单独注册到任意 `argparse` 子解析器：`state.register(subparsers)`。

### task 任务控制

任务状态：`pending → claimed → submitted → verified`；
`submitted --reject--> needs_revision → claimed`；
`pending/claimed/needs_revision → paused → pending`。`verified` 为终态。
状态文字不区分大小写地用于 `list --status`，存储为小写。

所有操作以 `BEGIN IMMEDIATE` 串行化写入，并附带条件更新检查，跨进程并发安全。
每次变更都会向 `task_events` 追加事件（`created/claimed/submitted/revision_requested/verified/paused/resumed`），
`show` 返回按 `seq` 排序的历史。未指定操作者时使用当前系统用户名。

```text
task new TITLE [--description TEXT] [--source REF ...] [--input-version V]
task list [--status STATUS]
task show TASK_ID
task claim TASK_ID [--owner NAME] [--lease-seconds N]
task submit TASK_ID --token TOKEN --handoff TEXT [--result TEXT] [--source REF ...] [--input-version V]
task verify TASK_ID --evidence TEXT [--verifier NAME] [--reject]
task pause TASK_ID [--reason TEXT] [--token TOKEN]
task resume TASK_ID
```

* **new**：创建 `pending` 任务，`--source` 可重复，去空白并去重；`TITLE` 不能为空。
* **claim**：原子领取。`pending`、`needs_revision`，或租约已过期的 `claimed` 任务可领取。
  成功时生成新的随机 `claim_token`（返回结果同时带 `token` 别名）、记录 `owner`、
  `claimed_at`、`lease_until = now + lease_seconds`（默认 3600，必须有限且 > 0）。
  已被他人持有且租约未过期的任务拒绝领取（`RuntimeError`）。
  过期任务被重新领取后旧 token 立即失效，旧执行者不能覆盖新提交。
* **submit**：只有当前持有者能提交：任务必须是 `claimed`、`--token` 与 `claim_token`
  一致、租约未过期；若给出 `--input-version` 必须与任务登记值一致。
  `--handoff` 必填；任务最终必须至少有一条来源引用（任务原有引用与本次 `--source` 合并去重），
  否则 `ValueError`。提交后状态变为 `submitted`，清空 token/租约，记录 `handoff`、`result`、
  `source_refs`、`submitted_at`，并清除修订说明。`--result` 省略时保留旧值。
* **verify**：只能验收 `submitted` 任务，`--evidence` 必填（空则 `ValueError`）。
  默认通过：要求 `handoff` 非空且 `source_refs` 非空，写入 `evidence`、`verified_by`、
  `verified_at`，状态改为 `verified`。加 `--reject` 则改为 `needs_revision`，把证据写入
  `revision_note`，任务可被重新领取。
* **pause**：可暂停 `pending`、`claimed`、`needs_revision`，记录 `paused_from` 与
  `pause_reason`，清空 token/租约。暂停 `claimed` 任务时若给出 `--token` 会校验归属；
  省略则允许调度方直接暂停。`submitted/verified/paused` 拒绝暂停。
* **resume**：仅 `paused` 任务可恢复，回到 `pending`，清空 `owner`、token、租约、
  `paused_from`、`pause_reason`，需重新领取。

示例（bash）：

```bash
python -m fom --root ./proj task new "核对 3 月流水" --source in:sales.csv --input-version v1
# 返回 id = task-xxxxxxxxxxxx
python -m fom --root ./proj task claim task-xxxxxxxxxxxx --owner alice --lease-seconds 600
python -m fom --root ./proj task submit task-xxxxxxxxxxxx --token <TOKEN> \
    --handoff "结果在 out.csv，按渠道汇总" --result "done" --source out:out.csv
python -m fom --root ./proj task verify task-xxxxxxxxxxxx --evidence "行数与总额核对通过"
python -m fom --root ./proj task show task-xxxxxxxxxxxx
```

### db 工作区 SQL

```text
db sql QUERY [--space NAME]
```

`QUERY` 为位置参数，可包含多条以分号分隔的 SQL 语句（用 `sqlite3.complete_statement`
切分，能正确处理字符串、注释和 `CREATE TRIGGER ... BEGIN ... END` 触发器体；纯注释片段忽略）。
`--space` 默认 `private`；`shared` 与 `project` 指向同一项目共享库。

```bash
python -m fom --root ./proj db sql "CREATE TABLE runs(id INTEGER PRIMARY KEY, note TEXT); \
  INSERT INTO runs(note) VALUES ('第一轮'); SELECT * FROM runs;"
python -m fom --root ./proj db sql "CREATE TABLE decisions(k TEXT, v TEXT); INSERT INTO decisions VALUES ('口径','按渠道')" --space project
python -m fom --root ./proj db sql "SELECT * FROM decisions" --space shared
```

返回 JSON 对象：

| 字段 | 含义 |
| --- | --- |
| `space` | 实际空间：`private` 或 `shared`（`project` 归一为 `shared`） |
| `database` | 数据库文件绝对路径 |
| `statements` | 执行的语句数 |
| `columns` / `rows` | 最后一条语句的结果列名与行（`SELECT` 类） |
| `rowcount` | 最后一条语句的行数/影响行数（DDL 为 -1） |
| `last_insert_rowid` | 最后一条语句后的连接 `last_insert_rowid()` |
| `results` | 每条语句一项：`{columns, rows, rowcount, last_insert_rowid}` |

`rows` 保证可 JSON 序列化：`BLOB` 转为 `"hex:<十六进制>"`，其余保留
`int/float/str/None`。多语句按自动提交逐条执行（需要原子性时显式写 `BEGIN; ...; COMMIT;`）；
任一语句失败会回滚当前打开的事务，并抛出 `RuntimeError("workspace SQL failed: ...")`。
空 SQL、纯注释 SQL、未知空间名抛 `ValueError`。`ATTACH`/`DETACH`、危险 PRAGMA、
`VACUUM`（包括 `VACUUM INTO`）均被 authorizer/前置检查拒绝（`RuntimeError`）。
允许事务（`BEGIN`/`COMMIT`/`ROLLBACK`）、索引、视图、触发器、临时表等普通 SQL。

## Python API

```python
from fom import state

state.init(root) -> dict
# {"root": ..., "fom": ..., "control": ..., "spaces": {"private": ..., "shared": ...}}
# 幂等创建 <root>/.fom、control.sqlite3（WAL）和 workspace/ 目录；路径均在 .fom 内。
# 其它控制操作发现 control 库缺失时也会自动调用 init。

state.task_new(root, title, description="", source_refs=None, input_version="1") -> dict
state.task_list(root, status=None) -> list[dict]
state.task_show(root, task_id) -> dict          # 含 history 事件列表
state.task_claim(root, task_id, owner=None, lease_seconds=3600) -> dict   # 含 token 与 claim_token
state.task_submit(root, task_id, token, handoff, result=None, source_refs=None, input_version=None) -> dict
state.task_verify(root, task_id, evidence, verifier=None, reject=False) -> dict
state.task_pause(root, task_id, reason="", token=None) -> dict
state.task_resume(root, task_id) -> dict

state.db_sql(root, sql, space="private") -> dict
state.register(subparsers) -> None
```

任务字典字段：`id, title, description, status, input_version, source_refs (list[str]),
handoff, result, evidence, revision_note, owner, claim_token, lease_until, pause_reason,
paused_from, verified_by, created_at, updated_at, claimed_at, submitted_at, verified_at`；
时间戳为 UTC ISO-8601 毫秒字符串，`source_refs` 已从 JSON 文本解码为列表。
错误约定：缺少参数/任务不存在/空必填字段/非法租约或空间抛 `ValueError`；
状态不允许、token 不匹配、租约过期、竞争失败抛 `RuntimeError`。

### 控制库表结构

* `tasks`：每个任务一行，字段见上；`source_refs` 以 JSON 数组文本存储。
* `task_events(seq, task_id, at, event, actor, detail)`：追加式历史，`detail` 为 JSON 文本
  （例如 `{"evidence": ...}`、`{"reason": ..., "from": ...}`、`{"lease_until": ...}`）。

## 测试

```bash
python -m unittest tests.test_state -v
```

覆盖：初始化与中文路径、任务全生命周期与事件历史、租约过期/重领/旧 token 失效、
并发领取仅一个赢家、handoff/来源/输入版本/证据校验、拒收修订循环、暂停恢复、
私有/共享工作区隔离、多语句与触发器切分、值序列化，以及工作区 SQL 对
`ATTACH/DETACH/VACUUM INTO/PRAGMA` 的阻断。
