# Milestone M0 · 止血、安全补漏与底座加固任务板

**对应蓝图**：[`docs/design/DESIGN-DIRECTION.md`](../../docs/design/DESIGN-DIRECTION.md#m0--止血安全补漏与底座加固立即执行)  
**状态**：`DONE`（全部 M0 任务及独立安全审查 3 P0 + 9 P1 修复均已完成并通过 258/258 全量回归与打包版隔离验收）

---

## 任务清单

### [M0-01] 修复打包版用户数据误写入安装目录（P0 Bug）
- **归属 Track**：Track F (`desktop/`)
- **状态**：`DONE`
- **证据**：`desktop/app.py` `_api(base)` 显式传递 `base`；`tests/test_desktop_p0.py` 与 `releases/Desktop-0.5` 隔离实机验收通过（`install_dir_prefs=False, install_dir_ext=False, isolated_home_prefs=True`）。

### [M0-02] 修复自修改多代采用历史覆盖与日志路径错误（P0 Bug）
- **归属 Track**：Track F / 信任根
- **状态**：`DONE`
- **证据**：`fom/selfmod.py` 全部 5 处误传 `d` 改为 `state()` 并清理冗余校验；`tests/test_selfmod.py` 新增多代采用与链式回滚测试（`g-2 -> g-1 -> base`）通过。

### [M0-03] 隔离自修改前端 `app.js` 与受信任桌面桥接高危接口（P0 安全）
- **归属 Track**：Track F
- **状态**：`DONE`
- **证据**：`desktop/forge_ui.js` 闭包注入会话 nonce、`desktop/forge_bridge.py` 校验并拦截内部动作、`desktop/app.py` 新增 `_JsApiFacade` 仅暴露 `request()` 唯一公开方法；`tests/test_sec_desktop.py` 与 `tests/test_desktop_p0.py` 全部通过（并诚实标注共享 WebView2 上下文的纵深防御边界）。

### [M0-04] 为子进程接入 Windows Job Object 防孤儿进程（P1 底座）
- **归属 Track**：Track B (`fom/runtime/`)
- **状态**：`DONE`
- **证据**：`fom/runtime/job_object.py`（纯 `ctypes` 封装 + `__del__` 兜底关句柄）已接入 `fom/host.py`、`fom/orchestrator/verifier.py`、`fom/protocol/mcp_client.py` 与 `fom/engine/tools.py`；真实子/孙进程强杀测试 `test_real_child_and_grandchild_killed_on_close` 通过。

### [M0-05] 建立一键质量门禁脚本（P1 工程化）
- **归属 Track**：Track E (`scripts/` + `evals/`)
- **状态**：`DONE`
- **证据**：`scripts/check_all.py` 串联 `unittest`（258 tests）、`demo.py`（8/8）、4 个 Eval 基准套件（avg `1.0`）、`fom/` 顶层 16/16 与 `releases/` 完整性检查。
