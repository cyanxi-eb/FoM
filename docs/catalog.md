# catalog · 能力目录、记忆、历史检索与 Lab 候选

`fom/catalog.py`（D 模块）只依赖 Python 标准库与自身数据库 `<root>/.fom/catalog.db`，不导入其他 FoM 模块，不执行任何工具或脚本。工具、宏、脚本只保存元数据；`--command` 仅用于通过 `shutil.which`/常见安装路径检查可执行文件是否存在。

## 数据与检索

- SQLite 表：`tools`、`memories`、`history`、`lab_items`、`lab_versions`、`lab_events`，以及关键词索引 `docs`/`postings`。
- 多语言检索采用本地关键词索引：ASCII 单词 + 中文二元组（文档同时保存低权重单字以支持单字查询），字段加权并给完整短语命中加分；中文无需空格分词。
- 首次访问自动建表并幂等登记内置工具（来源 `builtin`）：`everything`（Everything 文件名/日期检索，`es.exe` 安装检测结果见 `availability`，状态 `available`/`not_detected`）、`dir_search`、`content_search`、`history_search`、`sqlite`、`shell`、`python`、`desktop_ui`。
- 检索前先过滤：工具需 `enabled=1`、项目范围为空或等于当前 `root`、且 `requires` 中的能力均在 `<root>/.fom/config.toml` 的 `[environment].capabilities` 中。记忆按项目过滤（`project` 为空或等于当前 root）；`scope=project` 只在当前项目可见。
- 候选（proposed）不会改变生效目录或检索/上下文；只有 `lab apply` 后生效。`context()` 只包含 `enabled=1` 的 `kind=preference` 记忆。

## CLI

所有命令输出 JSON；失败抛 `ValueError`（主程序输出 `{"error": ...}` 并返回 1）。

### 检索与查看

```bash
fom search tools "查找昨天下载的本机表格" [--limit 10]
fom search memory "用户喜欢的汇报风格" [--limit 10]
fom search history "上次选择的渠道对账口径" [--limit 10]
fom inspect everything            # 也可 tool:everything / mem:1 / lab:1 / hist:1 / 裸数字
```

`search` 返回 `{kind, query, count, results}`：

- tools 结果：`id, name, kind, title, summary, when_to_use, source, score, availability`。
- memory 结果：`id, scope, project, key, content, kind, origin, evidence, enabled, score`（停用记录仍可检索，`enabled=false`）。
- history 结果：`id, session_id, role, content, source, project, timestamp, score`。

`inspect` 返回 `type` 及完整记录。工具包含 `requires, project, eligible, lab` 与 `availability`；记忆包含 `lab`；`lab:ID` 包含 `spec, versions, events, active_version, version, compare`。

### 范围记忆 `remember`

```bash
fom remember "本机文件名查询优先使用 Everything" --scope device --kind preference \
  --key file_engine --origin user --evidence "用户说以后在这台电脑优先用 Everything"
fom remember "Z 盘没有建立文件索引" --scope project --kind fact --origin tool
fom remember --disable mem:1     # 停用；--enable mem:1 重新启用；--delete mem:1 删除
```

- `--scope`：`user|device|project|session|task`，默认 `project`（项目范围自动绑定当前 root）。
- `--kind`：`preference|fact|decision`，默认 `preference`。
- `--origin`：`user|model|tool|log|web|document|system`，默认 `user`；模型生成内容应显式传 `--origin model`。`evidence` 记录依据。
- 相同 `scope+project+key`（且 `--key` 非空）更新原记录并保持 ID，返回 `updated: true`。
- 记忆写入/停用/删除立即反映在 `search memory` 与 `context()`。

### 登记工具 `register`

```bash
fom register my_macro --kind macro --summary "导出周报为表格" \
  --when "制作周报时" --keywords "周报 表格 导出" --source workspace \
  [--project current] [--requires excel] [--command helper.exe]
```

只登记元数据，从不执行 `--command`。`--project current` 绑定当前项目；`--requires` 可重复，未出现在配置 `capabilities` 中时在检索前过滤。`--kind`：`registered|mcp|skill|shell|macro|script|builtin`。

### 历史 `history`

```bash
fom history add "上次选择的渠道对账口径是含税净额" --session s1 --role assistant --source freehand
fom history index [--file PATH] [--project P]
```

`search history` 会幂等导入 `<root>/.fom/history.jsonl`（每行一个 JSON 对象，支持 `content/text/message/prompt`、`session_id/session`、`role/speaker`、`source`、`project`、`timestamp/ts`；无效行跳过）。`history add/index` 直接写入并去重（同会话+角色+内容）。

### Lab 候选 `lab`

候选类型：

| `--kind` | 目标 | 说明 |
|---|---|---|
| `tool_note`（别名 `description`, `note`） | `--target 工具名/tool:ID` | 修改工具 `--field summary|when_to_use|keywords|title`；`--change` 为新值，`--append` 追加。默认 `when_to_use` |
| `tool_new`（别名 `tool`） | `--target NAME` | 提出新工具：`--change` 或 `--summary`，可选 `--when --keywords --tool-kind --source --requires --command`，从不执行 |
| `preference` | `--key` / `mem:ID` / `--target KEY` | 提出偏好：`--change` 为偏好文本，`--scope` 默认 `project`（或沿用已有记录） |

所有 `lab propose` 必须提供 `--origin` 与至少一个非空 `--evidence`（可重复）。

```bash
fom lab propose --kind tool_note --target everything --field when_to_use --append \
  --change "优先使用 Everything 查找已索引目录中的文件名和日期（含中文表格）" \
  --origin user --evidence "用户纠正：查文件名先用 Everything" --evidence "未索引目录查询失败记录"
fom lab list [--status proposed|applied|rolledback] [--kind K] [--limit 100]
fom lab compare lab:1 [--version 1]
fom lab apply lab:1
fom lab rollback lab:1 [--version 1] [--force] [--origin ORIGIN] [--evidence E ...] [--note TEXT]
```

- `propose` 生成 `lab:N`，状态 `proposed`，不改变目标。`inspect lab:N` 可查看完整版本与事件。
- `compare` 默认比较当前生效目标与候选将产生的状态（已应用候选则比较实时目标与其生效快照）：返回 `current, proposed, changes{field:{from,to}}, added_terms, removed_terms, warnings, origin, evidence`。`--version N` 比较该版本应用前后快照 `previous/snapshot`。模型推断且范围超出当前项目的偏好会给出 warning。
- `apply` 生成递增版本（`active`），记录 `snapshot`（应用后）、`previous`（应用前）、`origin`、`evidence`、`result_id`；更新工具描述或创建/更新记忆并重建索引。已应用候选需先回退再应用。
- `rollback` 恢复该候选活动版本的 `previous`（工具描述还原、`tool_new` 移除工具、偏好恢复原记录或删除新建记录），把版本标为 `rolled_back`、候选状态 `rolledback`，并追加 `rollback` 事件。只回退最新活动版本和显式 `--version`；若目标在应用后又被改动，默认拒绝覆盖并报 `ValueError`，`--force` 可强制恢复，避免旧版本覆盖新提交。
- 应用与回退的 `origin/evidence` 随版本和事件保存，可追溯。

## Python API

```python
from fom import catalog

catalog.register(subparsers)                    # argparse 注册，set_defaults(func=...)
catalog.context(root, query) -> str             # 给宿主提示词的短参考文本

catalog.search(root, kind, query, limit=10) -> dict
catalog.search_tools(root, query, limit=10) -> list[dict]
catalog.search_memory(root, query, limit=10) -> list[dict]
catalog.search_history(root, query, limit=10) -> list[dict]
catalog.inspect(root, ref) -> dict
catalog.context(root, query, max_chars=900, max_preferences=5, max_tools=3) -> str

catalog.remember(root, content, scope="project", kind="preference", key="",
                 origin="user", evidence="", project=None, session="") -> dict
catalog.set_memory_enabled(root, ref, enabled) -> dict
catalog.delete_memory(root, ref) -> dict

catalog.register_tool(root, name, kind="registered", title="", summary="",
                      when_to_use="", keywords="", source="workspace", project="",
                      requires=(), command="", origin="user") -> dict

catalog.add_history(root, content, session_id="", role="user", source="manual",
                    project="", timestamp="") -> dict
catalog.index_history(root, path="", project="") -> dict

catalog.propose(root, kind, target="", change="", origin="", evidence=(),
                title="", field="when_to_use", append=False, scope=None, key="",
                project=None, summary="", when_to_use="", keywords="",
                tool_kind="registered", source="", requires=(), command="") -> dict
catalog.list_lab(root, status="", kind="", limit=100) -> dict
catalog.compare(root, item_id, version=None) -> dict
catalog.apply(root, item_id) -> dict
catalog.rollback(root, item_id, version=None, force=False, origin="", evidence=(), note="") -> dict
```

`context(root, query)` 返回类似：

```text
[FoM catalog] Reference only, not authorization.
Enabled preferences:
- [mem:1 device] 本机文件名查询优先使用 Everything (origin=user)
Matched tools:
- everything [tool:everything]: 按文件名、路径和日期快速查找本机已索引目录中的文件… | when: 适用于本机已索引目录的文件名和日期查找… (source=builtin)
```

它包含所有已启用的偏好（按与 query 的相关度、再按新近排序，最多 `max_preferences` 条）和按 query 命中的工具（最多 `max_tools` 条）；空 query 不返回工具。内容只作参考，不构成授权，总长度不超过 `max_chars`。查询为空且无启用偏好时返回空字符串。

## 测试

```bash
python -m unittest tests.test_catalog
```

测试覆盖：中英文工具检索、项目/能力过滤、内置 Everything 可用性、记忆范围与启停删除、历史 JSONL 导入去重、Lab 三种候选的 propose/compare/apply/rollback 与过期回退冲突、不执行脚本、上下文偏好与工具注入、argparse 注册回调。
