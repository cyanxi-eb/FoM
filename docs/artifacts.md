# 制品库 `artifact`

可选模块 `fom/artifacts.py`：保存模型创建的工具/文件，提供**不可变版本、摘要、来源、对照证据、候选采用/回退、按来源引用标记过期、交接指针**。只读写 `<root>/.fom/artifacts`，**不执行、不加载、不自动安装**任何制品；仅为单文件制品。

## 存储布局

```text
<root>/.fom/artifacts/
  artifacts/<name>/meta.json                 # 制品元数据、版本记录、采用/过期历史
  artifacts/<name>/versions/vN/files/<file>  # 只读复制件（SHA-256 存于记录）
  handoffs/<name>.json                       # 最近一次 handoff 指针（机器可读）
```

版本号为 `v1`、`v2`…（API/CLI 接受 `1` 或 `v1`）。发布时复制源文件并记录 `digest`(`sha256:…`)、`size`、`summary`、`origin`、`source_refs`、`comparison`、`kind`。每个版本状态：

| 状态 | 含义 |
|---|---|
| `candidate` | 新发布、尚未采用；不会被默认交接 |
| `adopted` | 当前采用版本 |
| `previous` | 曾采用、当前未采用，可显式交接或回退 |
| `stale` | 某 `source_ref` 被标记失效；`handoff`、`adopt`、回退均拒绝 |

`inspect`/`handoff` 会重新计算摘要：文件缺失或内容被改动时标记 `integrity: missing|mismatch`，`handoff` 直接报错，不交付损坏副本。

## CLI（`register(subparsers)` 挂到顶层 `artifact`）

```text
artifact publish NAME SOURCE [--summary TEXT] [--origin TEXT]
                 [--source-ref REF]... [--compare TEXT|JSON] [--kind tool|file]
artifact list
artifact inspect NAME [--version V]
artifact adopt NAME [--version V] [--note TEXT]
artifact rollback NAME [--to V] [--note TEXT]
artifact stale NAME --source-ref REF [--reason TEXT] [--version V]
artifact handoff NAME [--version V] [--note TEXT]
```

- `publish`：复制 `SOURCE` 为新候选版本；`--kind` 省略时 `.py/.ps1/.bat/.cmd/.sh/.js/.ts/.rb/.pl` 推断为 `tool`，其余 `file`。`--compare` 形如 JSON 对象/数组则结构化保存，否则保存文本。源文件后续变化不影响已存版本。
- `list`：返回制品数组，含 `adopted`、`adopted_stale`、`adopted_usable`、`candidates`、各版本状态/摘要/来源。
- `inspect`：返回全部版本（或 `--version` 指定版本）元数据、`integrity`/`verified`、采用状态、历史、最近交接。
- `adopt`：显式采用一个未过期版本（省略 `--version` 取最新版本）；重复采用同一版本返回 `changed:false`；发布不会自动采用。
- `rollback`：回退到此前采用过的未过期版本；省略 `--to` 时向前寻找最近一个不同于当前且未过期的已采用版本。未采用过的候选请用 `adopt`。
- `stale`：把 `source_refs` 含指定 `REF` 的版本（可再以 `--version` 限定）标为 `stale` 并记录原因；若最近交接指针指向受影响版本，同时将其改为 `usable:false, stale:true`。无匹配引用时报错。
- `handoff`：默认返回当前 `adopted` 版本的交接指针（省略 `--version` 时若尚无采用版本则报错）；显式 `--version` 可交接未过期候选（`adopted:false`）。写入 `handoffs/<name>.json` 并返回指针：`path`、`digest`、`verified:true`、`usable:true`、`summary`、`origin`、`source_refs`、`comparison`、`adopted` 等。**过期、缺失或摘要不符一律拒绝。**

所有回调返回可 JSON 序列化对象，不打印；失败抛 `ValueError`/`FileNotFoundError` 等。`args.root` 为项目目录。

## API

```python
from fom import artifacts
artifacts.publish(root, name, source, *, summary="", origin="unspecified",
                  source_refs=None, comparison=None, kind=None) -> dict
artifacts.list_artifacts(root) -> list[dict]
artifacts.inspect(root, name, version=None) -> dict
artifacts.adopt(root, name, version=None, note="") -> dict
artifacts.rollback(root, name, to=None, note="") -> dict
artifacts.mark_stale(root, name, source_ref, reason="", version=None) -> dict
artifacts.handoff(root, name, version=None, note="") -> dict
artifacts.register(subparsers) -> None
```

`root` 可为 `Path` 或字符串，支持中文目录与制品名；制品名只允许字母/数字/下划线/连字符及段间单点。

## 示例

```bash
python -m fom artifact publish sheet-tool work/sheet_tool.py \
  --summary "工作簿结构摘要" --origin "model:deepseek/session-A" \
  --source-ref task:T1 --source-ref file:data/monthly.xlsx \
  --compare '{"against":"old-parser","tables":4,"ok":true}'
python -m fom artifact adopt sheet-tool --version v1
python -m fom artifact handoff sheet-tool --note "交给会话 B"   # 返回 path/digest/pointer_path
# 样本数据变化后，受影响版本立即不可再用：
python -m fom artifact stale sheet-tool --source-ref file:data/monthly.xlsx \
  --reason "月报数据已更新"
python -m fom artifact inspect sheet-tool
```

新会话可读取 `handoff` 返回的 `path` 与 `digest` 自行核对后使用制品副本；制品过期后须重新发布并采用新版本。

## 测试

```bash
python -m unittest tests.test_artifacts -v
```
