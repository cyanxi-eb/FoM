# Milestone M0 · 止血、安全补漏与底座加固任务板

**对应蓝图**：[`docs/design/DESIGN-DIRECTION.md`](../../docs/design/DESIGN-DIRECTION.md#m0--止血安全补漏与底座加固立即执行)  
**状态**：`READY`（所有任务均已拆分清楚边界，可直接分配给不同 Agent 并行推进）

---

## 任务清单

### [M0-01] 修复打包版用户数据误写入安装目录（P0 Bug）
- **归属 Track**：Track F (`desktop/`)
- **状态**：`TODO`
- **问题定位**：`desktop/app.py:28-33` 的 `_api()` 写成了 `Api(br.HERE, ...)`，未使用 `main()` 计算的 `base`（`%LOCALAPPDATA%\FoM\Desktop` 或 `FOM_DESKTOP_HOME`），导致 `preferences.json` 与 `extensions/` 落盘在程序安装目录。
- **允许修改**：`desktop/app.py`、`tests/test_desktop*.py`
- **验收标准**：
  1. `_api(base)` 显式接收并传入 `base`；
  2. 新增离线测试验证通过 `app._api(tmp_home)` 启动时，安装目录零新增文件，偏好与会话正确写入 `tmp_home`；
  3. 全量 `unittest` 通过。

### [M0-02] 修复自修改多代采用历史覆盖与日志路径错误（P0 Bug）
- **归属 Track**：Track F / 信任根（需独立审查）
- **状态**：`TODO`
- **问题定位**：`fom/selfmod.py` 第 164 行 `read_active(d)`、第 246 行 `rt._read_active(d)`、第 254 行 `logs(d, ...)` 将候选目录 `d` 误传为全局状态目录 `state()`，导致二次采用新代时覆盖前一代历史，破坏链式回滚；同时 `adopt(d)` 存在与 `validate_adopt(d)` 重复的冗余校验块。
- **允许修改**：`fom/selfmod.py`、`tests/test_selfmod*.py`
- **验收标准**：
  1. 统一传参 `state()`，删除 `adopt()` 内重复校验；
  2. 新增测试：连续采用 `g-1`、`g-2` 两代，`active.json` 保留 `["base", "g-1", "g-2"]`，且能依次从 `g-2` 回滚到 `g-1` 再回滚到 `base`；
  3. 确认 `events.jsonl` 正确写入 `state()/events.jsonl`；
  4. 经独立 Agent 在 `collab/reviews/` 审查通过。

### [M0-03] 隔离自修改前端 `app.js` 与受信任桌面桥接高危接口（P0 安全）
- **归属 Track**：Track F（需独立审查）
- **状态**：`TODO`
- **问题定位**：`desktop/app.py:21-22` 将可由模型编辑的 `desktop/ui/app.js` 与受信任的 `desktop/forge_ui.js` 注入同一 WebView2 JS 上下文，共享 `window.pywebview.api.request`，使被修改的 `app.js` 可在后台以 `approved: true` 静默调用 `start`。
- **允许修改**：先在 `docs/specs/desktop-bridge-isolation.md` 提交隔离方案 Spec，再修改 `desktop/app.py`、`desktop/bridge.py`、`desktop/forge_bridge.py`、`desktop/forge_ui.js`、`tests/`。
- **验收标准**：
  1. 明确可编辑 UI 与受信任操作（`forge_*`、发送授权 `start`）的隔离边界或原生/独立凭证机制；
  2. 新增负面安全测试覆盖未授权调用拦截；
  3. 独立审查签字。

### [M0-04] 为子进程接入 Windows Job Object 防孤儿进程（P1 底座）
- **归属 Track**：Track B (`fom/runtime/`)
- **状态**：`TODO`
- **问题定位**：主进程异常崩溃或强杀时，由 `host.py` 启动的 Freehand/Python 子进程会遗留为孤儿进程继续运行。
- **允许修改**：`fom/runtime/job_object.py`（新建）、`docs/specs/runtime-process-tree.md`、`tests/test_runtime_job.py`（经确认后再接入 `fom/host.py`）。
- **验收标准**：
  1. 使用标准库 `ctypes` 封装 Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)，非 Windows 优雅回退进程组；
  2. 新增离线子进程测试：父辅助进程被强杀后，其派生的孙子进程在 2 秒内自动终止。

### [M0-05] 建立一键质量门禁脚本（P1 工程化）
- **归属 Track**：Track E (`scripts/` + `evals/`)
- **状态**：`TODO`
- **目标**：提供 `scripts/check_all.py`，统一跑全量单测、离线 `demo.py`、CLI smoke check 与禁止写入 `releases/` 检查，输出结构化 JSON 摘要供多 Agent 交接单直接引用。
- **允许修改**：`scripts/check_all.py`、`tests/`。
