# 独立审查记录（collab/reviews/）

凡修改信任根文件（见 `collab/ownership.md` §3）或跨 Track 核心接口，必须由**未参与编写该改动的独立 Agent** 在本目录出具审查报告。  
命名格式：`YYYYMMDD-<task-id>-review.md`。

## 审查报告模板

```markdown
# Review · <任务编号与标题>

- **审查时间**：YYYY-MM-DD HH:MM
- **审查方**：<独立 Agent / 模型名称>
- **审查对象**：<交接单链接或 commit/diff 范围>
- **结论**：`APPROVE` / `REQUEST_CHANGES` / `BLOCK`

## 1. 核查项
- [ ] 是否遵守设计不变量（少指导多提供、边界诚实、不绕过信任根）
- [ ] 是否严格限于任务单写区，未越权改写 `releases/` 或他人目录
- [ ] 边界条件、并发/锁、编码（UTF-8/Windows 路径）、异常处理是否完备
- [ ] 测试是否真正覆盖修复目标（非走过场 mock）

## 2. 发现的问题（按 P0/P1/P2 分级）
- `P0/P1/P2` · `file:line` · 问题描述与修复建议

## 3. 复现验证记录
- 审查者独立运行的验证命令及真实输出摘要
```
