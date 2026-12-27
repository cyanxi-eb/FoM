# FoM v0.8 · 本体感知与自锻手脚（Cybernetic Limb Evolution）接口规格书

- **状态**：Frozen（v0.8 实现契约）
- **日期**：2026-12-27
- **上位理念**：[`docs/design/01-philosophy.md`](../design/01-philosophy.md) · [`docs/design/03-adaptation.md`](../design/03-adaptation.md) · [`docs/decisions/ADR-0002-cybernetic-limb-evolution.md`](../decisions/ADR-0002-cybernetic-limb-evolution.md)

## 1. 背景与目标（更深，而非更大）

v0.7 已经具备极速原生 5 原语引擎、分层记忆与信任格、DAG 编排器、行为级 Eval 以及对话内 UI/内核自修改能力；但围绕“让 AI 改进 Agent，让 AI 调整改进自己的手脚”这一核心命题，仍有 4 处闭环断裂：
1. **本体感知断裂**：运行时的搜索落空、改写命中、工具失败后恢复、`>12 KB` 反复落盘、用户纠偏、审批拒绝与回滚信号未沉淀至任何感知存储。
2. **义肢与神经断裂**：`fom/artifacts.py` 仅版本化文件，无法校验、无法同步入 `catalog.db`、也无法通过 `fom_invoke` 安全执行。
3. **重排器与钩子空悬**：`experiment.py` 仅拟合 10 个合成工具；`HookManager` 仅内存空字典，无声明式持久化反射。
4. **退化与减法空悬**：`EpochGC` 仅翻动 `regret_ledger.jsonl` 状态，未真正停用/恢复活跃工作区资产；`selfmod.verify()` 未接入行为级 Eval 门禁。

**Non-Goals**：
- 不向 `STATIC_TOOLS` 增加第 6 个静态工具（严格保留 5 原语以保护 KV 前缀缓存）。
- 不膨胀 `STATIC_SYSTEM_PROMPT`（保持精简、静态、无动态指令）。
- 不在 `fom/` 顶层新增 `.py` 文件（严格维持 16 个顶层 `.py`）。
- 不声称拥有 OS 级强沙箱；继续诚实区分 `enforced` 与 `advisory`。

---

## 2. 模块与数据结构规格

### 2.1 本体感知（`fom/protocol/proprioception.py`）

存储路径（工作区私有）：
- `<root>/.fom/adaptation/proprioception.jsonl`（追加式脱敏信号流）
- `<root>/.fom/adaptation/tool_stats.json`（按 `limb_id` 聚合的执行统计）

`SIGNAL_TYPES`：
```python
(
    "discover_miss",
    "discover_reformulation",
    "exec_failure",
    "exec_recovery",
    "spill_churn",
    "repeated_inline_script",
    "user_steering",
    "approval_denied",
    "checkpoint_rollback",
)
```

每条 JSONL 信号字段：
- `id`: `"sig-<10 hex>"`
- `signal_type`: 上述枚举之一
- `session_id`: 所属会话 ID（可为空）
- `origin`: 来源标签（如 `"user"` / `"tool"` / `"system"` / `"log"`）
- `trust_level`: `int(origin_to_level(origin))`
- `at`: ISO-8601 UTC 时间戳
- `payload`: 所有字符串值均经 `redact_text` 脱敏且截断至 `<= 300` 字符

`tool_stats.json` 按 `limb_id` 记录：
`calls`, `successes`, `failures`, `spills`, `rollbacks_after_use`, `total_ms`, `avg_ms`, `success_rate`, `last_used_at`, `last_error`（脱敏且 `<= 160` 字符）。

`classify_steering_scope(text)`：
- 含 `"这次" / "本次" / "本轮" / "暂时" / "just this time" / "for now"` → `"once"`
- 含 `"以后" / "始终" / "每次" / "在这台电脑" / "记住" / "always" / "from now on"` → `"persistent"`
- 否则 → `"ambiguous"`

`cluster_frictions(min_sessions=1)`：
按 `(signal_type, normalized_intent_or_target)` 聚类，区分 `raw_count` 与 `independent_sessions`（同一会话重复重试 10 次仅计为 1 个独立会话），避免误把单次挫败当作普遍规律。

---

### 2.2 可执行 Hash 校验工具制品（`fom/artifacts.py` ↔ `fom/catalog.py`）

`tool_spec` 字段（存于 `meta.json` 的 `versions[v]["tool_spec"]`）：
```json
{
  "title": "表格与工作簿结构摘要",
  "summary": "只读解析 CSV/TSV/JSONL/JSON/SQLite/XLSX 的工作表、隐藏表、合并单元格与表头摘要",
  "when_to_use": "在读取大表格或 Excel 前先查看结构，避免整表读入上下文",
  "keywords": "表格 excel xlsx csv 隐藏工作表 合并单元格 结构 摘要 table-outline",
  "parameters": {
    "type": "object",
    "properties": {
      "path": {"type": "string", "format": "path"}
    },
    "required": ["path"],
    "additionalProperties": false
  },
  "readonly": true,
  "timeout_s": 30.0,
  "category": "env_fact",
  "probes": [
    {
      "name": "smoke",
      "args": {"path": "sample.csv"},
      "files": {"sample.csv": "id,amount\n0001,100\n"},
      "expect_ok": true,
      "expect_contains": ["0001"],
      "expect_json": {}
    }
  ]
}
```

**不变量（`enforced`）**：
1. `publish()` 若未显式传入 `tool_spec` 且源文件为 `.py`，仅允许通过顶部注释 `# fom-tool: {...}` 或 `ast.parse` + `ast.literal_eval` 解析 `TOOL_SPEC` 常量，**严禁导入或执行源文件**。
2. `verify_tool()` 在隔离 `TemporaryDirectory` 中逐一运行 `probes`；若 `tool_spec.readonly == true`，在运行前后对临时目录文件做 `(size, sha256)` 快照对比（忽略 `__pycache__`/`.pyc`），任何写入/修改/删除均判定失败并记录 `readonly_violation: true`。
3. `execute_tool()` 每次调用强制要求非 `stale`、重新校验磁盘文件 SHA-256 与 `meta.json` 记录一致、严格校验参数 JSON Schema，并对 `format == "path"` 或键名匹配 `path / file / dir / target_path` 的字符串参数调用 `PathGuard`；子进程接入 Windows `JobObject`。
4. **目录自动同步**：`adopt()`、`rollback()`、`mark_stale()`（命中当前采用版本时）在 `.fom` 存在且 `kind == "tool"` 时自动调用 `catalog.sync_artifact_tool()` 更新 `catalog.db` 并失效缓存；`fom_discover` 对已同步工具附带 `runnable: true, invoke_target: "tool", readonly, arg_names`。
5. **引擎审批规则**：`StaticToolRouter` 仅在 `tool_spec.readonly is True` 且 `verification.ok is True` 且 `verification.digest == digest` 时将调用风险评为 `"low"`，否则评为 `"medium"` 并经既有审批门禁。

---

### 2.3 在线目录重排覆盖层（`fom/catalog.py`）

路径：`<root>/.fom/adaptation/reranker.json`
```json
{
  "schema": 1,
  "enabled": true,
  "category": "model_workaround",
  "feature_names": [
    "base_lex_norm",
    "exact_name_hit",
    "keyword_cov",
    "when_cov",
    "summary_cov",
    "char_bigram_cos",
    "avail_flag"
  ],
  "weights": [1.0, 1.0, 0.8, 0.5, 0.4, 0.6, 0.3],
  "biases": {},
  "trained_at": "2026-12-27T00:00:00Z",
  "metrics": {}
}
```
- `_snapshot_sig(root_path)` 纳入 `reranker.json` 的 `_file_sig()`；无文件时零开销，热检索维持 `<0.25 ms`。

---

### 2.4 声明式钩子反射（`fom/protocol/reflexes.py`）

路径：`<root>/.fom/adaptation/reflexes.json`
- 允许事件：`("PreToolUse", "PostToolUse", "Stop")`
- 允许效果：`("advisory_note", "block_with_hint")`
- 允许类别：`("model_workaround", "env_fact", "rare_high_stakes")`
- **信任格硬拦截（`enforced`）**：
  - `tainted=True` 或 `trust_level <= TrustLevel.EXTERNAL_DATA`：严禁注册任何反射（抛 `PermissionError`）。
  - `effect == "block_with_hint"`：必须满足未污染且 `trust_level >= TrustLevel.LOCAL_VERIFIED`（否则抛 `PermissionError`）。
- **防 ReDoS**：正则长度 `<= 200` 且拒绝嵌套量词；零 `eval`/`exec`。
- 当项目策略 `autonomy.evolution == "off"` 时，引擎不挂载反射与感知器，但已采用工具制品仍可运行。

---

### 2.5 五步根因诊断、双基线 + 阴性对照 + 摊薄评估（`fom/protocol/limb.py`）

五步诊断枚举（对齐 `03-adaptation.md §2`）：
1. `missing_capability` → `artifact_tool`
2. `unavailable_env` → `env_fact`
3. `recall_miss` → `tool_note`
4. `rank_miss` → `reranker`
5. `selection_or_env_boundary` → `reflex` / `when_to_use_note`

`evaluate_candidate()` 在一次性临时拷贝中对比三组（`noop` / `one_line_prompt` / `candidate`）× 两组探针（`target_probes` / `negative_controls`）：
- 阴性对照任意退化 → `verdict = "reject_negative_regression"`
- 未优于 `noop` → `verdict = "keep_noop"`
- 对 `reranker` / `artifact_tool`，若 `one_line_prompt >= candidate` 且单次节省 `<= 0` → `verdict = "keep_one_line_prompt"`
- 否则 → `verdict = "adopt_recommended"`
- 同时计算 `amortization = {creation_cost_tokens, per_use_saving_tokens, break_even_uses}`。

---

### 2.6 真实活跃资产减法（`fom/protocol/epoch_gc.py`）

- 保留原有 `plan / retire / restore` 全部签名与兼容性。
- 新增 `discover_live_patches()`、`audit_workspace(new_model, replay_fn=None)`。
- `retire(..., apply_live=False)`：当 `apply_live=True` 时，保存 `live_backups` 到归档 JSON 并**真实停用**对应活跃资产：`lab:<id>`、`mem:<id>`、`skill:<name>`、`reflex:<id>`、`reranker:catalog`。对 `rare_high_stakes`（含台账、传入参数与活跃扫描结果）一律抛 `PermissionError`。
- `restore(archive_id)`：若存在 `live_backups`，1 秒内逐项还原上述真实活跃资产并失效缓存。

---

### 2.7 自修改行为回归门禁（`fom/selfmod.py`）

- `verify()` 在 `tests` 通过且一次性验证副本包含 `evals/runner.py` 时，自动执行离线 Eval 套件（`--suite all --mode offline --no-save`），将结果写入 `report["evals"]` 并计入 `report["ok"]`。
- `validate_adopt()` 保留原有 4 项必填证据，且当 `report` 含 `"evals"` 键时强制校验其 `ok is True`（兼容历史合成单测报告）。

---

## 3. 验证与验收标准

- `python scripts/check_all.py --json --save-report` 全绿（含 `fom/` 顶层严格 16 个 `.py`）。
- `python -m evals.runner --suite extended` 5/5 套件均分 `1.0`（原有 4 套件契约零修改）。
- `python scripts/bench_v06.py --compare` 0 缺失公开 API/方法/CLI，热路径无大幅回退。
- 独立安全与质量审计报告：`collab/reviews/20261227-v0.8-limb-review.md` 状态 `APPROVE`。
- 打包 `releases/Desktop-0.8/` 并完成 CLI + 隔离桌面端 CDP 实证验收。
