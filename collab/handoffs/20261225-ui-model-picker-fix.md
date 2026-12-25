# Handoff · 模型选择弹窗头部竖排 UI 修复（Desktop-0.6.1）

- **时间**：2026-12-25
- **范围**：`desktop/ui/style.css`、`tests/test_ui_contract.py`、`releases/Desktop-0.6.1/`、`releases/README.md`

## 根因
`#pop button { width: 100% }` 也作用于模型弹窗头部仅图标的刷新按钮（`button.icon`），在 flex 行中抢走整行宽度，`.grow` 标题被压到最小宽度而逐字换行。

## 修改
- `desktop/ui/style.css`：`#pop button` → `#pop button:not(.icon)`，新增 `#pop button.icon { width: auto; justify-content: center; }`。
- `tests/test_ui_contract.py`：新增静态回归测试 `test_popup_icon_buttons_do_not_stretch`。
- 重建并归档 `releases/Desktop-0.6.1/FoM Desktop/`，新增版本说明并更新 `releases/README.md`。

## 验证
- `python scripts/check_all.py`：PASS（335 tests, 0 fail, 0 err, 1 skipped；8/8 demo；4/4 evals；16/16 顶层模块；releases 洁净）。另一次 gate 运行曾在既有网络单测遇到瞬时 `WinError 10053`，随后直接单测与二次 gate 均全绿。
- Edge headless 修复前后对照渲染：确认从逐字竖排恢复为单行标题。
- 打包版隔离启动 + WebView2 CDP：点击模型按钮后 `#pop` 内标题为 276×22px 单行，刷新按钮 31×31px 靠右，16 个模型/筛选框正常。
- 未改动用户正在运行的 Desktop-0.6 进程；新快捷方式下一次启动生效。
