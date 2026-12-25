# FoM Desktop 本地插件 API 1

目标是让插件作者能够改变工作台上有哪些功能、放在哪里和如何表现，不必改动应用本体。插件是声明式 JSON。当前工坊从本地文件安装，无在线商店、资金交易、Steam 或 Wallpaper Engine 服务。

## 做一个可移动的面板

将以下内容存成 UTF-8 JSON，在「扩展工坊 → 安装扩展」中选取。插件安装后可停用或移除。界面布局由用户最后决定，`slot` 只给出初始位置。

```json
{
  "api": 1,
  "id": "my.research",
  "name": "研究桌",
  "version": "1.0",
  "icon": "flask-conical",
  "description": "将研究笔记和实验状态放在对话旁。",
  "panels": [
    {"id":"notes", "title":"研究笔记", "slot":"right", "blocks":[
      {"type":"title","text":"待验证的假设"},
      {"type":"note","key":"ideas","placeholder":"记录观察…"},
      {"type":"prompt","label":"设计对照","text":"根据以下假设设计对照实验："}
    ]},
    {"id":"overview", "title":"实验总览", "slot":"left", "blocks":[
      {"type":"usage"}, {"type":"tasks"}
    ]}
  ],
  "home":[{"label":"研究计划","text":"请列出实验目标与验证办法。"}],
  "prompts":[{"label":"复盘","text":"请对本轮工作做一次证据复核。"}],
  "status":"研究桌",
  "colors":{"accent":"#9ec8ff"}
}
```

`id` 和面板 id 用小写字母开头，只包含小写字母、数字、点、下划线、连字符，最长 64 位。`core.` 保留给内置面板。布局 ID 为 `插件id:面板id`，笔记按工作区、面板 ID 和 key 保存。更新清单时保留这些标识。扩展目录是 `%LOCALAPPDATA%\FoM\Desktop\extensions`。正常安装会按 id 命名。更新时编辑这个文件并点重新加载。外部清单解析失败会在工坊单独显示。删除清单不会删除笔记。

| 插槽或组件 | 可用内容 |
|---|---|
| `panels` | `left` 主导航页面，`right` 可停靠面板。用户可以调换、拖动或隐藏 |
| `blocks` | `title`、`text` 读取 text，`note` 需要 key，`prompt` 需要 label 和 text。另有 `tasks`、`usage`、`memory`、`tools`、`runs`、`clock`、`feed` |
| `home`、`prompts` | 首页建议和输入框快捷菜单。只插入草稿，用户自己发送 |
| `status` | 底部状态栏简短标记 |
| `colors` | 支持 accent、surface、rail、card、ink、muted 六个 #RRGGBB 色值，用户选择的强调色优先 |
| `icon` | 使用打包的 Lucide 图标，例如 notebook-pen、flask-conical、database、cpu。未知名称回退为 box |

## 把外部数据放到界面上

1. 安装 `examples/insights.json`。这是一个可运行的项目简报面板示例。`daily.json` 是数据示例，不是插件。
2. 从右上角选择项目简报。首次打开显示期望的数据路径。创建 `%LOCALAPPDATA%\FoM\Desktop\feeds\local.insights`，把 `daily.json` 复制进去。
3. 点击卡片刷新，显示标题、正文和可选的草稿按钮。模型、脚本或其他应用可以定期将新的 JSON 数据原子替换到该路径。数据不会自动发送给模型。

通用格式为 `feeds/<插件id>/<key>.json`，组件声明 `{"type":"feed","key":"daily","title":"最新动态"}`。数据为对象数组，每项支持 `title`、`text`、`prompt`。每次最多显示 100 项，单文件上限 512000 字节。面板仅显示转义文本，禁用直接执行 HTML、JavaScript 或命令。维护动态壁纸等需要单独的原生提供方，可以从 `#wall` 背景层接入，当前只实现静态本机图片。

## 开发者入口

`desktop/bridge.py` 管理数据边界、manifest 和内置组件注册，`desktop/ui/app.js` 的 `panels`、`hydrate`、`render` 负责布局合成和组件展示。`ui/style.css` 提供设计变量和分栏尺寸。新增组合不必改程序，新增具有原生权限的组件类型需更新桥接和渲染实现并重新构建。不要将不可信插件代码与桌面桥接放在同一 JavaScript 上下文。
