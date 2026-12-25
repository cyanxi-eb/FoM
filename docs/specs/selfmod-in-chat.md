# 对话内自修改（Selfmod v2）规格与实现说明

日期：2026-12-25  
状态：已实现并纳入 `Desktop-0.7`（测试基线 345 项）

## 1. 用户目标

1. **在正常对话里完成自修改**，并支持普通对话的图片/文件附件（解决此前自修改入口无法传图片的问题）。
2. 在对话中弹出**小窗**展示自修改进度：模型修改 → 完整单元测试 → 真实启动候选应用并操作取证 → 等待确认。
3. 完成后**真实启动并操作候选应用**，把真实运行日志、页面截图、操作录屏作为验收证据展示并保存。
4. 完成后只弹出一个**切换选项**：用户确定后直接采用并重启到新版本，不再要求先关闭窗口再二次确认。
5. 版本存储收敛：**只保留 1 份完整当前版本**（`state/current/`）；旧版本不再保留完整副本，只保留可回退的**修改点位记录**，最多 **3 版**，超出自动淘汰最旧记录。
6. 支持回退：当前生效版本可在对话卡片或工坊中一键确认回退到上一版并重启。

## 2. 为什么不沿用旧工坊流程

旧实现的问题：
- 自修改只能在左侧「自修改工坊」面板发起，输入框是纯文本，不经过普通对话的附件管线，因此不能传图片。
- 验证只做到 `--forge-smoke` 页面桥接握手，没有真正操作页面，也没有截图/录屏/运行日志证据。
- 「采用并重启」只是登记意图，用户还要手动关闭窗口并在原生确认框中再确认一次，共两步。
- 每次采用都复制一份 `generations/<gid>/files` 完整源码，候选 `candidates/<cid>/workspace` 也长期保留，历史无限增长。

## 3. 对话内自修改流程

### 3.1 入口
- 普通对话输入栏新增「自修改」按钮（`data-act=selfmode`）；也可直接输入 `/selfmod 目标...`。
- 输入框复用普通对话的附件能力：回形针、拖放、粘贴图片；附件保存在当前工作区 `.fom/attachments/`，与普通对话一致。
- 发送时前端调用可信 `forge_ui.js` 暴露的 `forgeChatStart(payload)`；该函数使用仅存于闭包中的会话 nonce 调用特权动作 `forge_start`，载荷包含 `goal / files / approved:true / in_chat:true / chat_id / model / resolved / profile / context`。

### 3.2 后端
- `ForgeBridgeMixin.forge_start` 对 `in_chat` 请求要求 `approved === true`，复用 `desktop.attachments.prepare` 生成正文摘录 `notes` 与图片 `images`；`notes` 拼进提示词，`images` 原样传给 `host.execute(..., images=...)`（经现有 vision worker 走视觉模型）。若路由模型不支持图片则 fail-closed。
- 在当前工作区创建/复用普通对话，写入用户消息（含附件）和 `kind:"selfmod"` 的助手占位消息，并写 `state/job.json`（含 `chat_id / phase / live / trace / events`）。
- 后台线程先运行模型修改隔离候选副本；模型结束后**自动调用** `fom.selfmod.verify(cid, progress=...)`：
  1. 封存候选并校验清单；
  2. 在一次性源码副本中运行完整单元测试（`FOM_FORGE_VERIFY_COPY=1`，避免要求候选副本携带历史发行包）；
  3. 启动候选桌面应用（隔离配置 + WebView2 调试端口），由 `desktop/forge_evidence.py` 经 CDP 实际操作页面；
  4. 写回 `report.json`，更新候选状态与对话助手消息。
- 旧工坊入口保留为高级入口与回退点位面板，但推荐使用对话内模式。

### 3.3 进度小窗与最终选项
- 前端在 `document.body` 维护浮动小窗 `#selfmod-hud`，每 800ms 只读轮询 `forge_snapshot`，展示阶段条、实时文本/事件、耗时、工具轨迹与停止按钮。
- 完成后小窗与对话消息卡片展示：改动文件、完整 diff、真实运行日志、测试输出、冒烟输出、WebView 握手、**截图缩略图**与**操作录屏 GIF**；截图可点击放大。
- 验证通过时前端自动请求一次 `forgeSwitchVersion(cid)`（可信闭包调用 `forge_switch`）。桥接层弹出**唯一一次原生确认框**；用户点「确定」后直接：adopt → 更新对话消息为已切换 → 启动新进程 → 关闭旧窗口。取消则保留完成界面，可再次点击小窗/卡片里的「确定，切换到新版本」。
- 采用后消息卡片提供「回退到上一版」，调用 `forge_rollback_direct`，同样只确认一次，回退并重启。

## 4. 真实验证取证（`desktop/forge_evidence.py`）

- 可信模块，只用标准库（录屏 GIF 可选依赖 Pillow，失败则只保留截图）。
- `collect_evidence` 在隔离 `FOM_DESKTOP_HOME/ROOT` 下启动候选桌面应用（`fom.exe --forge-smoke` 或源码 `desktop/app.py --forge-smoke`），通过环境变量注入 `FOM_DEBUG_PORT` 与 `FOM_FORGE_EVIDENCE_HOLD`；`app.py` 的冒烟关闭线程会等页面桥接握手和取证完成标记后再退出，最长 60s。
- 最小 RFC6455 WebSocket + CDP 客户端：
  - `Runtime.enable` / `Page.enable` / `Log.enable` / `Page.startScreencast`；
  - 等待真实页面加载并完成 `pywebview` 桥接；
  - 实际点击并操作：首页截图、打开模型选择器并校验标题单行、遍历所有侧栏面板、打开/关闭扩展工坊与设置弹窗、返回新对话；
  - 采集 `Page.captureScreenshot` PNG 截图、screencast 帧合成 `recording.gif`、页面异常/控制台日志、候选进程 stdout/stderr；
  - 页面未就绪、出现未捕获 JS 错误或截图不足时 `evidence.ok = false`，验证拒绝。
- 证据保存在 `state/evidence/<candidate>/`；`report.evidence` 记录步骤、截图/录屏文件名、日志摘要与耗时；`forge_evidence` 只读动作按候选 ID + 受限文件名读取图片 data URL，用于对话卡片展示。
- `validate_adopt` 要求 `tests / smoke / page_handshake / evidence` 四项全部 ok，缺一不可采用。

## 5. 版本存储：1 个当前版本 + 最多 3 个修改点位记录

状态目录结构（schema 2）：
```
state/
  active.json            # {schema:2, history:["base", g...], current:g..., records:[p...]}
  current/               # 唯一一份完整当前版本
    files/...            # 白名单 UI/核心文件
    manifest.json        # generation/file_hashes/base_signature...
  records/<point>.json   # 最多 3 个修改点位记录（不是完整版本副本）
  candidates/<cid>/      # 仅 meta/report/evidence 索引；adopt 后删除 workspace 完整副本
  evidence/<cid>/        # 真实验证证据（截图/录屏/日志）
  job.json, boot.json, ...
```

修改点位记录 `records/<point>.json` 内容：
- `id / generation / title / created_at / source_candidate / goal / changed / changed_now / file_hashes / diff / report_summary`；
- `files[rel] = {before_sha, after_sha, ops:[{tag,i1,i2,j1,j2,new:[lines...]}]}`：相对**冻结基础源码**的变更片段（`difflib.SequenceMatcher` opcode，仅存变更行/插入内容，不存整文件）。

行为：
- **采用**：`adopt()` 校验后生成新记录，重建并原子替换唯一 `current/`，写 `active.json`；记录数超过 3 时删除最旧记录文件及其候选元数据；删除候选 `workspace/` 完整源码副本，只留小体积 meta/report。
- **回退**：`rollback()` 弹出当前记录，从下一条记录用「冻结基础文件 + 点位 opcode」正向重建上一版并校验哈希后写回 `current/`；没有剩余记录时删除 `current/` 回到 base。重建/哈希失败则保持当前版本不变并报错。
- **迁移**：旧的 `generations/` 多代历史在首次读取时自动迁移：取最近 3 代生成点位记录，保留最新为 `current/`，删除旧 `generations/`。
- 兼容：`rt._read_active()["history"]`、`selfmod.read_active()`、`status()` 保持原有形状；新增 `status()["points"] / max_records` 与 `forge_snapshot()["points"] / storage`。

## 6. 安全与信任边界

- 模型仍只能编辑白名单文件；不能采用/回滚/改测试/改信任文件。
- 对话内发起、切换、回退均经 `forge_ui.js` 闭包 nonce 调用特权动作；`forge_switch` / `forge_rollback_direct` 加入 `_PRIVILEGED_FORGE_ACTIONS`，缺 nonce 一律拒绝。
- 正式切换/回退的信任边界是**原生确认框**：即使模型可编辑的 `app.js` 主动调用切换动作，也必须由用户点原生「确定」才执行；确认后直接采用并重启。
- 候选 Python/JS 仅以普通用户权限运行于验证子进程；证据收集在隔离配置中进行，不读写用户真实工作区；仍非操作系统级沙箱（与既有边界诚实原则一致）。

## 7. 验证口径（实现时实测）

- 单元测试新增 `tests/test_selfmod_v2.py`：1 版本 + 3 点位淘汰/逐级回退、点位校验与篡改拒绝、对话内带图片自修改自动验证、拒绝状态、直接切换/回退确认、证据文件路径约束。
- 全量 `python -m unittest discover -s tests -t .`（345 项）与 `python scripts/check_all.py` 门禁。
- 打包版真实 E2E：在隔离 profile 中打开桌面应用 → 自修改模式附加一张含中文指令的图片 → 发送 → 观察进度小窗 → 自动测试/启动候选应用取证 → 点击原生确认「确定」→ 应用重启并显示图片中要求的首页文案改动；再经「回退到上一版」确认后重启回到 base。真实日志、截图、录屏见 `evidence/selfmod-v2-20261225/`。

## 8. 已知边界

- 真实验证依赖 WebView2 远程调试端口；若系统策略禁止本地调试端口，取证会失败并拒绝采用（fail-closed）。
- 证据巡览是通用 UI 操作（面板/模型选择器/弹窗/新对话）；对非常特定的新交互仍以单元测试 + 模型总结补充，未实现模型自定义脚本化取证。
- 操作录屏为 CDP screencast 帧合成的 GIF（最多 24 帧），不是高帧率视频；Pillow 不可用时降级为截图。
- 同上下文内可编辑 UI 与受信任 `forge_ui.js` 共享 WebView2 文档；nonce 闭包是纵深防御，最终强边界仍是原生确认框与 OS 权限。
