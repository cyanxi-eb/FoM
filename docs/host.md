# host · 真实模型宿主、逐事件账本与用量

`fom/host.py` 负责在项目目录里启动真实的 `freehand` 或 `dsh` 无头运行，把标准输出上的 JSONL 事件逐行写入 `.fom/runs/`，并把结果、会话、用量与退出状态整理成 JSON。提示词始终通过 **stdin** 传给宿主，不进入命令行，也不写入账本或运行记录。

## CLI

```text
fom run PROMPT [--host freehand|dsh] [--model NAME] [--timeout SECONDS] [--resume SESSION]
fom usage [--run RUN_ID] [--host freehand|dsh]
fom runs [--limit N] [--host freehand|dsh]
```

- `run`：启动一次宿主运行并返回结果对象（见下）。`--magpie` 与 `--approve` 由主程序追加；`--profile/--bare/--context` 也由主程序处理。
- `usage`：不带参数时汇总全部运行；`--run` 返回某次运行的完整记录；`--host` 只统计某个宿主。
- `runs`：按开始时间倒序列出最近运行记录，默认 `--limit 20`。

主程序 `fom` 的命令回调名为 `run(args)`；`register(subparsers)` 只负责注册 `run`、`usage`、`runs` 三个子命令及其参数（`prompt, host, model, timeout, resume`）。

### freehand

```text
freehand -p - --json [--model NAME] [--resume SESSION]
```

提示词从 stdin 送入。`--resume` 恢复旧会话（`--json` 首行 `{"type":"session","id":...}` 给出会话 ID，末行 `result` 给出 `status/summary/session/model/usage`）。

### Magpie 本地模型

`freehand` + `--magpie` 时自动追加：

```text
--provider openai-chat --api-base http://127.0.0.1:3425/v1
--api-key-env FOM_LOCAL_KEY --model gs-ds/deepseek-flash
```

- 环境变量 `FOM_LOCAL_KEY=local` 只注入子进程。
- `--model` 传入时替代默认 `gs-ds/deepseek-flash`。
- `dsh` + `--magpie` 直接拒绝并提示改用 `--host freehand`（ValueError，消息含 `freehand`）。

### dsh

```text
dsh --profile headless --json --permission-mode workspace-write --approval-policy never \
    [--session-id SESSION] -
```

- 使用已配置的 `headless` profile；强制 `workspace-write` 权限预设并拒绝需要人工审批的调用，不启用完整访问（`danger-full-access`）。
- `--resume SESSION` 映射为 `--session-id SESSION`。
- `dsh headless` 没有模型选择参数，模型来自 profile；因此 `--host dsh --model ...` 明确报错，`--model` 只用于 freehand。
- 事件：`session`、`status`（`step_end` 可带 `usage`）、`text`、`thinking`、`tool_call`、`tool_result`、`final`、`error`。最终文本取 `final.text`。

### Windows 可执行文件解析

- 通过 `shutil.which(host)` 解析；无扩展名时依次尝试 `.exe/.cmd/.bat/.com`；拒绝 `.ps1`；找不到抛 `RuntimeError`（含安装/PATH 提示）。
- `.exe` 等直接以参数列表启动，不走 shell。
- `.cmd/.bat` 通过 `"%COMSPEC%" /d /v:off /s /c "..."` 启动，每个参数单独加双引号；非提示词参数若含 `% " !` 或控制字符会拒绝（避免 cmd 变量展开/注入）。**提示词从不进入命令行**，所以其中的 `& | " %PATH%` 等不会被执行。
- 子进程 `cwd=root`，stdin/stdout/stderr 均为二进制管道，UTF-8 编解码，`errors=replace`。
- 超时：终止整个进程树（Windows `taskkill /F /T /PID` + `kill()`；POSIX `killpg`），返回 `returncode=124`、`timed_out=True`、`status="timeout"`。

## Python API

```python
execute(root, prompt, host='freehand', model=None, timeout=300, resume=None, magpie=False) -> dict
```

- `root`：项目目录（`Path` 或字符串），运行文件写入 `root/.fom/runs/`。
- `prompt`：字符串；以 UTF-8 字节写入宿主 stdin。
- `host`：`'freehand'` 或 `'dsh'`。
- `model`：freehand 模型名；Magpie 下缺省为 `gs-ds/deepseek-flash`；dsh 传模型会报错。
- `timeout`：正数秒；超时终止进程树。
- `resume`：会话 ID；不能以 `-` 开头或含换行/NUL。
- `magpie`：可选关键字，默认 `False`；仅 freehand 可用。

返回字典（均可 JSON 序列化）：

| 字段 | 含义 |
|---|---|
| `run_id` | `YYYYMMDD-HHMMSS-<8hex>`，唯一运行标识 |
| `session_id` | 宿主报告的会话 ID（`session` / `final` 事件；freehand 也可回退取 `result.session` 末段） |
| `text` | 最终文本：freehand 优先 `result.summary`，否则拼接 `text` 增量；dsh 优先 `final.text` |
| `returncode` | 宿主退出码；超时为 `124`；启动失败记录为 `-1` 并抛 `RuntimeError` |
| `host`, `model`, `magpie`, `resume` | 运行条件（`model` 以宿主报告为准） |
| `status` | freehand `result.status`；dsh `final.reason.kind`（`completed`→`done`）；超时 `timeout`；无结果且非零 `error`；其余 `incomplete` |
| `usage` | 规范化用量字典或 `None`（缺失用量保持未知，不记为 0） |
| `timed_out` | 是否超时 |
| `duration_s` | 墙钟耗时（秒，3 位小数） |
| `ledger` / `run_file` | 相对 `root` 的账本与运行记录路径（`.fom/runs/<run_id>.jsonl|json`） |
| `error` | 宿主显式 `error` 事件或启动失败消息（≤500 字符），否则 `None` |

`root` 下 `.fom/runs` 会自动创建。参数非法抛 `ValueError`，可执行文件缺失抛 `RuntimeError`，启动子进程的 `OSError` 会先落失败记录再抛 `RuntimeError`。

### 用量规范化

统一字段：`model_calls, tool_calls, input_tokens, cached_tokens, cache_write_tokens, output_tokens, cost_usd`。

- freehand：直接取 `result.usage` 的同名字段；整块缺失或全为 `None` 时 `usage=None`，单个缺失字段保留 `None`。
- dsh：汇总每个带 `usage` 的 `status/step_end`：`model_calls`=有样本的步数，`tool_calls`=`tool_call` 数，`input_tokens`=`inputTokens`，`cached_tokens`=`cacheReadTokens`，`cache_write_tokens`=`cacheWriteTokens`，`output_tokens`=`outputTokens`，`cost_usd=None`（dsh 事件不提供金额）。若没有任何用量样本，或有步骤缺少用量，则整个 `usage=None`；`cacheReadTokens/cacheWriteTokens` 全步都报告时才求和，否则对应字段为 `None`。

`fom usage` 汇总只累加已报告数值，并返回：

```json
{"runs": 3, "with_usage": 2, "missing_usage": 1, "all_reported": false,
 "totals": {"model_calls": 3, "tool_calls": 2, "input_tokens": 150,
            "cached_tokens": 20, "cache_write_tokens": 5, "output_tokens": 40, "cost_usd": 0.75},
 "missing_fields": {"model_calls": 0, "cost_usd": 0, "...": 0}}
```

`with_usage=0` 时 `totals=null`；只要有运行缺少用量或某字段缺失，`all_reported=false`，不会把缺失当成 0。

## 落盘格式与隐私

`.fom/runs/<run_id>.jsonl` 是逐行刷新（flush）的流式账本：

```json
{"seq":0,"ts":"...","type":"run_start","run_id":"...","host":"freehand","magpie":false,"model":"m","resume":null,"prompt_chars":12}
{"seq":1,"ts":"...","type":"session","session_id":"sess-123"}
{"seq":2,"ts":"...","type":"text","chars":5}
{"seq":3,"ts":"...","type":"tool_start","name":"shell"}
{"seq":4,"ts":"...","type":"result","status":"done","model":"m","usage":{...},"summary_chars":2}
```

- 不写入提示词、模型输出/摘要、工具参数或结果、stderr 文本；只保存类型、名称、状态、长度、用量等最小元数据。
- `reasoning` / `thinking` / `*_delta` 等私密推理事件**完全跳过**，不产生账本行。
- 非 JSON 行记为 `{"type":"unparsed","chars":N}`；宿主 `error` 事件只保留截断后的诊断消息；`dsh` 的 `final` 只记录状态与 `text_chars`。
- 每次运行结束原子写入 `.fom/runs/<run_id>.json`（先写 `.tmp` 再替换）：`run_id, host, magpie, model, resume, prompt_chars, prompt_sha256, session_id, status, returncode, timed_out, duration_s, started_at, finished_at, usage, text_chars, events, stderr_chars, error, ledger, run_file`。启动失败也会写入 `status="error"` 的记录及 `spawn_error` 账本行。

## 测试

```text
python -m unittest tests.test_host
```

测试全部在临时目录中用假的 `Popen` 回放真实宿主事件格式，不启动任何真实模型或外部宿主。
