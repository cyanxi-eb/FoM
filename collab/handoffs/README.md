# 跨会话 / 跨模型交接单（collab/handoffs/）

每次任务告一段落、切换模型或交由下一位 Agent 接手时，在本目录新建独立文件：  
命名格式：`YYYYMMDD-HHMM-<track>-<slug>.md`（例如 `20261225-1800-track-f-m0-01.md`）。

## 交接单模板

```markdown
# Handoff · <任务编号与标题>

- **时间**：YYYY-MM-DD HH:MM
- **执行方**：<Agent / 模型名称>
- **归属 Track**：<Track A–F>
- **对应任务**：`collab/board/<file>.md` (`<Task ID>`)

## 1. 完成了什么
- 简述改动目的与核心设计取舍。

## 2. 修改/新增文件清单
- `path/to/file.py` — 改动摘要

## 3. 验证证据（必须如实记录真实执行输出）
- 执行命令：`python -m unittest discover -s tests -t .`
- 结果：`Ran XXX tests ... OK`
- 未验证范围：（明确写出没测到什么，不可省略）

## 4. 遗留风险与下一步建议
- 下一个接手 Agent 需要知道的上下文、接口假设或待确认问题。
```
