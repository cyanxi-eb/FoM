# ADR-0001 · “100 倍性能提升 / 删掉一半代码量”物理极限分析与架构重构蓝图

- **状态**：Proposed（2026-12-25 · 基于 FoM v0.5 实测基线）
- **背景**：评估如何在**不破坏任何现有功能**的前提下，实现 **100x 性能提升** 或 **50% 代码量削减**；直面物理瓶颈并给出工程可落地的最接近重构路线。

---

## 一、实测基线数据（2026-12-25，Windows 10 / Python 3.15）

### 1. 代码量分布（非测试代码总量：**26,457 行**）

| 子系统 | 行数 | 占比 | 典型大文件 |
|---|---:|---:|---|
| `fom/`（核心与历史模块） | 9,949 | 37.6% | `catalog.py` (2,004)、`reconcile.py` (1,602)、`experiment.py` (1,407)、`state.py` (1,244)、`host.py` (957)、`artifacts.py` (848)、`selfmod.py` (620) |
| `fom/engine/` | 4,213 | 15.9% | `providers.py` (1,042)、`tools.py` (854)、`store.py` (684)、`loop.py` (536)、`service.py` (442) |
| `desktop/ui/` | 3,045 | 11.5% | `app.js` (1,770)、`style.css` (1,269) |
| `desktop/` | 2,482 | 9.4% | `bridge.py` (1,224)、`forge_runtime.py` (387)、`forge_bridge.py` (283) |
| `fom/protocol/` | 2,459 | 9.3% | `memory.py` (882)、`mcp_client.py` (621) |
| `evals/` | 1,497 | 5.7% | `benchmarks/` (1,260)、`runner.py` (237) |
| `fom/runtime/` | 1,357 | 5.1% | `checkpoint.py` (366) |
| `fom/orchestrator/` | 1,031 | 3.9% | `verifier.py` (343) |
| `scripts/` | 424 | 1.6% | `check_all.py`、`demo.py` |

### 2. 本地热路径微基准（临时目录实测）

| 操作 | 当前耗时 | 主要根因 |
|---|---:|---|
| `catalog.search_tools`（仅 8 条内置工具） | **25.58 ms/op** | 每次调用都重新 `sqlite3.connect` + `executescript(SCHEMA)`（11 条 DDL）+ `_seed`（8 次 SELECT）+ `commit()` + Python 全表倒排扫描 |
| `state.task_new` | **2.75 ms/op** | 每次调用重连 SQLite + `_migrate_control` `PRAGMA table_info` + `commit` + `close` |
| `SessionStore.emit_event` | **2.64 ms/op** | 每次调用重连 SQLite + `BEGIN IMMEDIATE` + `commit` + `close` |
| `SessionStore.wait_approval` | **50 ms 轮询延迟** | `time.sleep(0.05)` 轮询重连 SQLite，而非 `threading.Condition` 事件唤醒 |
| 真实单轮端到端（`gs-ds/deepseek-flash`） | **1,239 ms** | 网络 RTT + 云端模型推理（占总耗时 **> 97%**） |

---

## 二、直说物理瓶颈：哪些 100x 做不到，哪些真的能做到

### 1. **端到端任务耗时 100x：物理上不可能（Amdahl 定律）**
- 真实活体实测中，单轮原生引擎调用 `gs-ds/deepseek-flash` 耗时 `1,239 ms`，本地 Harness 全部 Python 开销不足 `30 ms`（**< 2.5%**）。
- 按 Amdahl 定律，即便把本地 Harness 耗时**压缩到 0 ms（无穷快）**，端到端加速比上限也只有：
  $$\text{Speedup}_{\max} = \frac{1}{1 - 0.025} \approx 1.026\times$$
- 真正决定端到端耗时的是**模型推理 TTFT/TPS、往返轮数、工具并发度与 Prefix Cache 命中率**。

### 2. **但两件事真实可达成**：
- **本地 Harness 控制面热路径：真的能做到 50x–200x**（例如 `catalog.search_tools` 从 `25.58 ms` 压到 **`0.1–0.3 ms`**；`emit_event` 从 `2.64 ms` 压到 **`0.02–0.05 ms`**；`wait_approval` 从 `50 ms` 压到 **`< 0.1 ms`**）。
- **端到端任务耗时：通过架构降轮次 + 路由 + 并发，现实可达 3x–10x**。
- **代码量削减 50%（26,457 → ~12,500 行）：完全可行！** 当前代码膨胀的核心原因是**历史原型双轨并存 + 重复 SQLite 样板 + 单文件堆叠**，而非功能本身复杂。

---

## 三、最接近极限的架构级重构方案

### 路线 A · 本地执行面 100x 突破（5 刀）

1. **进程级 SQLite 连接池 + 一次性 Schema 初始化**
   - 替换当前“每操作 `connect → DDL/migrate → commit → close`”反模式，按 `(db_path, thread_id)` 复用长连接，`SCHEMA` 与 `_seed` 只在进程首次打开且 `PRAGMA user_version` 未达标时执行。
   - 预期：`task_new` **`2.75 ms → ~0.08 ms`（~34x）**。
2. **内存倒排索引 + 变更版本号懒重建（`catalog` / `LayeredMemory`）**
   - 8~500 个工具的个人目录完全常驻内存（< 1 MB）；只在写操作递增 `data_version` 时刷新索引。
   - 预期：`catalog.search_tools` **`25.58 ms → ~0.12 ms`（~210x）**。
3. **异步批量写事件总线 + `threading.Condition` 审批唤醒**
   - `emit_event` 写入内存环形缓冲 + 单调序号（UI 订阅即时推送），后台单一 writer 线程每 5–20 ms 批量事务刷盘（WAL `synchronous=NORMAL`）。
   - `wait_approval` 改为 `Condition.wait()` 唤醒（跨进程再回退 50ms 轮询）。
   - 预期：`emit_event` 吞吐 **`2.64 ms → ~0.015 ms`（~175x）**，审批响应 **`50 ms → < 0.1 ms`**。
4. **单轮并行工具执行 + 投机式发现**
   - 对只读/无依赖的多个 `tool_calls`（如并行 `fom_discover`、并行只读 `shell`）改用 `ThreadPoolExecutor` 并发执行，配合 `fom_context` 增量只读缓存。
5. **端到端 3x–10x 核心杠杆（比优化 Python 快 100 倍更值钱）**
   - **模型路由**：简单子步骤/分类/摘要切 `flash`/本地小模型，核心决策留 `pro`。
   - **严格 Prefix Cache + 少轮次合并**：保持 5 原语静态前缀（实测已达 65–87% 命中）；支持单轮批量 tool_calls 减少往返次数。
   - **独立 Rust/PyO3 加速？（暂不推荐）**：瓶颈不在 Python 解释器计算，而在每调用重连 SQLite 和云端推理；修好连接复用和批写之前，重写 Rust 是无效优化。

### 路线 B · 减半代码量（26,457 → ~12,500 行，净砍 ~53%，零功能损失）

| 精简刀口 | 当前行数 | 目标行数 | 净削减 | 手段（不破坏任何功能） |
|---|---:|---:|---:|---|
| 1. **统一单一 `fom/db.py` 连接与事务层**（消除 `state` / `catalog` / `store` / `memory` 四套重复 SQLite 样板 + 统一 CJK/FTS5 检索器） | ~4,814 | ~1,900 | **-2,914** | 共享 WAL 连接池、迁移器、Row 编解码与检索索引，合并 `catalog.py` 与 `protocol/memory.py` 重复逻辑 |
| 2. **剥离演示与实验夹具出核心包**（`reconcile.py` + `experiment.py` 迁入 `evals/fixtures` / 插件，或精简重复 CLI 包装） | ~3,009 | ~1,100 | **-1,909** | `reconcile.py` (1,602) 与 `experiment.py` (1,407) 本身是验证夹具而非 Harness 内核，与 `evals/` 高度重叠 |
| 3. **删除兼容双轨后的冗余宿主代码**（仅保留极简 `host.py` 兼容壳，移除硬编码侵入 Freehand 内部的 `vision.py` 与反扒日志 `activity.py`） | ~1,100 | ~350 | **-750** | 原生引擎已自带视觉输入与完整事件流，不再需要双套实现 |
| 4. **精简 `providers.py` 与 `tools.py` 为表驱动适配器** | ~1,896 | ~950 | **-946** | 3 套 SSE 解析与参数校验用统一声明式 schema 表 + 共享 SSE framing，消除复制粘贴 |
| 5. **Desktop 瘦前端化**（`bridge.py` + `app.js` + `style.css` 统一事件模型与声明式组件表，去除重复的 `host` 与 `engine` 双套状态同步） | ~4,263 | ~1,950 | **-2,313** | 统一走 `SessionStore` 单调游标与声明式面板渲染，砍掉内存 `_events` 双轨 |
| 6. **其余模块去冗余**（`artifacts`/`selfmod`/`forge_*`/`cli` 共用原子写、哈希、路径安全工具） | ~11,375 | ~6,300 | **-5,075** | 提取统一 `util` 原语，合并重复的 JSON 原子写、ID 正则与异常包装 |
| **合计** | **26,457** | **~12,550** | **-13,907（-52.6%）** | 功能 100% 保留 |

---

## 四、推翻条件与执行建议

- **执行顺序**：先完成 **v0.5.1 状态机缺陷清零** → 再做 **路线 A 的 1~3 项（半天工作量，本地热路径立竿见影 30x–200x）** → 然后按 **路线 B** 分模块无回归重构（以现有 `scripts/check_all.py` 258+ 测试作为护栏，每删一块立即复测）。
- **暂缓事项**：在本地控制面耗时压进 `0.5 ms` 后，若端到端仍慢，应把工程资源 100% 投入到**减少模型往返轮数、并行只读工具调用、缓存命中率优化与快慢模型分层路由**，而非引入 C/Rust 扩展。
