# FoM v0.3 · 运行手册

下文假设从源码目录调用 `python -m fom`，也可以用 Windows 的 `fom.cmd`。每个项目先运行 `init`，已有配置不会被覆盖。`--root` 指向项目，不指定时用当前目录。默认输出 UTF-8 JSON。启动失败或验收失败时进程返回非零状态。`batch verify` 的逐项失败明细在标准输出。

## 运行权限与配置

运行 `doctor` 查看宿主路径和配置。用户层默认从 `~/.config/fom/policy.toml` 读取，可用 `FOM_USER_CONFIG` 更换。项目层在 `.fom/config.toml`。示例使用允许的字段。

```toml
[environment]
profiles = ["data", "engineering"]
capabilities = ["excel", "everything"]

[autonomy]
approval = "manual"
method = "model-directed"
wake = "interactive"

[adaptation]
context = false

[access]
hosts = ["freehand", "dsh"]

[budget]
max_seconds = 300
```

- `manual` 默认要求传 `--approve`。`auto` 只对 dsh 的 workspace-write 路径允许免本次启动确认。`full` 对可用宿主免启动确认。项目设置不能自行放宽用户配置，未建用户策略时有效免确认上限为手动。`--approve` 不绕过宿主清单、时间上限或不支持的硬限制。这里是进程启动级审批；Freehand 启动后不会逐条询问 FoM。
- `access.hosts` 取交集，`max_seconds` 取更小值，按单次调用计时。`access.remote_data=false`、`access.read/write` 和 `budget.task_usd` 目前无法硬性落实，识别后拒绝启动。`doctor` 分别报告已落实、仅提示和不支持项。不支持的字段直接报错。三种审批档都不构成对同用户 Shell 的权限隔离。
- `--profile data --profile engineering` 可以覆盖本次配置。内置 minimal、engineering、data、aesthetic 是轻量环境提示，使用者仍要安装对应工具。检索目录的 `requires` 检查项目 `environment.capabilities`。`--context` 或 `adaptation.context=true` 注入可选目录和偏好，`run --bare` 不加 FoM 说明。工作库按项目保存，user/device 等范围标签不自动跨项目同步。task/session 偏好不会自动注入另一会话。
- `run --resume ID` 沿用宿主会话。不开 `--resume` 就是新会话。`db sql` 默认 private，`--space shared` 可作协作约定。private 也位于项目中，同一系统账户下其他会话能直接访问文件。备份时在所有调用停止后复制整个工作区，并检查旧绝对路径引用。

## 任务执行和交接

```powershell
$w = Join-Path $HOME 'FoM-demo'
python -m fom --root $w init
$t = python -m fom --root $w task new "检查工作目录中的文件名并总结，不修改文件" | ConvertFrom-Json
python -m fom --root $w work $t.id --approve --magpie
python -m fom --root $w task show $t.id
```

`work` 先领取任务，再给模型标题、描述、输入版本、来源和交接信息。完成后只提交 `submitted`。由人或独立程序实际检查，再运行 `task verify ID --evidence "实际核对依据"`，或加 `--reject` 退回修订。证据是调用方给出的记录，命令不会替用户证明陈述为真。失败或返回 `BLOCKED:` 时暂停，排除问题并核对外部操作后用 `task resume ID` 恢复。进程意外消失可在租约过期后按 ID 重新领取。

把 `wake` 设为 `until-goal-or-blocked` 后，`work --limit 3 --approve --magpie` 最多处理三项当前待领取工作。每次启动前重新读策略。队列为空时退出。没有安装常驻服务，也没有自动开机或后台无限运行。多个工作进程需要不同输出位置，任务租约只能防止过期提交，不能锁住所有外部文件。

## 在副本里试一次模型提出的改进

```powershell
python -m fom --root $w improve everything "用户常说落盘附件，指已索引的本地文件" --probe "落盘附件" --probe "查全文关键词" --approve --magpie
python -m fom --root $w lab list
```

这次调用只把目标工具的几个描述字段与观察作为任务内容。模型的回答按关键词提案解析，保留来源。检索对照只在临时数据库副本中采用。保留查询不拼入请求。Freehand 仍有宿主工具权限，请勿把它当作无工具的隔离模型。查看返回的候选 ID，下面以 `lab:1` 为例。

```powershell
python -m fom --root $w lab compare lab:1
python -m fom --root $w lab apply lab:1
python -m fom --root $w search tools "落盘附件"
python -m fom --root $w lab rollback lab:1
```

更开放的实验可以用 `run` 或 `work` 发起，成果通过 `artifact publish`、`adopt`、`handoff` 管理。发布和采用只登记文件版本，不执行代码。撤回配置不会撤销已执行的现实操作。

## 运行记录与隐私

`.fom/runs` 保存每次启动的 JSONL 元数据和结束摘要。`usage` 只统计当前工作区已结束的记录；中断可能缺少末次用量。每个 `trial` 建立独立目录，报告位于 `.fom/trials/<id>/report.json`。价格不可证实时按未知处理。原始宿主自身可能有独立会话记录。任务描述、交接、手动导入的历史、证据和错误信息可能含敏感数据，勿直接公开 `.fom`。
