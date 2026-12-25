# FoM Desktop · Magpie Agent

在 Magpie 的插件发现页选择本地文件 `fom.agent.js`，或打开此目录运行 `magpie plugin add ./fom.agent.js`。请保留本地 JS 文件及其路径。若安装在新电脑，先启动一次 FoM Desktop，再在 Agent 栏选择 FoM Desktop 的模型。可通过 `magpie ls` 验证。请直接安装 `.agent.js`，不要将整个目录作为 npm 压缩包导入。

本插件把所选模型和网关地址写入 `~/.fom/magpie.json`，不会替换 Freehand 或 dsh 的配置。FoM Desktop 的「跟随 Magpie」每个新会话读取一次，旧对话仍然使用原模型。断开可用 `magpie fom disconnect`。当前只支持本机 HTTP 回环 `/v1`，需要网关允许本地模型查询和调用。
