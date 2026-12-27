# 架构决策记录（ADR · docs/decisions/）

记录重大技术选型与权衡（例如：引入新依赖、原生 Loop Provider 协议选型、沙箱实现路径、存储 Schema 演进），让未来接手的工程师和下一代模型能看清“当时为什么这样选、什么新证据出现后可以推翻”。

## 命名规范

`ADR-0001-<short-title>.md`

## 模板

- **状态**：Proposed / Accepted / Superseded by ADR-xxxx
- **背景**：当时面临什么问题与约束？
- **决定**：最终选择了什么方案？
- **备选方案与权衡**：放弃了哪些方案，代价是什么？
- **推翻条件（Revisit Trigger）**：什么新证据或模型能力变化会让本决定过时？

## 已归档决策

- [`ADR-0001-100x-perf-and-half-loc.md`](ADR-0001-100x-perf-and-half-loc.md) · FoM v0.6 性能极限分析与瘦身蓝图
- [`ADR-0002-cybernetic-limb-evolution.md`](ADR-0002-cybernetic-limb-evolution.md) · FoM v0.8 本体感知与自锻手脚（更深而非更大）
- [`ADR-0003-native-model-spine.md`](ADR-0003-native-model-spine.md) · FoM v0.9 内化模型中枢（供应商、会话、路由、网关、用量与可开关脱敏）
