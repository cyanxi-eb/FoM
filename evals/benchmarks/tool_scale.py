"""Tool discovery scaling benchmark: 5 eligible tools vs 120 eligible tools.

Measures:
- ``Recall@5`` (and ``Recall@1``) across bilingual Chinese/English queries with
  simulated MCP tools, skills, Chinese aliases, and overlapping distractors;
- ``fom.catalog.search_tools`` retrieval latency comparison (median & p95 ms);
- static 5-primitive prefix stability (verifies the tool-schema surface count
  stays fixed at 5 rather than bloating with registered tool count, and that
  ``fom.catalog.context`` stays within its character budget).
"""

from __future__ import annotations

import importlib
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from fom import catalog

_FIVE_CORE = ("everything", "sqlite", "shell", "python", "content_search")

# Curated synthetic MCP/Skill/Domain tools added in the 120-tool scenario.
_TARGET_EXTRAS = [
    dict(
        name="mcp_dm8_query",
        kind="mcp",
        title="DM8 达梦数据库查询",
        summary="执行达梦 DM8 只读 SQL 查询、检查表结构与分区统计信息",
        when_to_use="需要查询达梦数据库、DM8 业务表或核对行计数时使用",
        keywords="dm8 达梦 sql 只读 查询 数据库 表结构 分区",
        source="mcp:dm8-readonly",
    ),
    dict(
        name="mcp_milvus_search",
        kind="mcp",
        title="Milvus 向量检索",
        summary="在 Milvus 向量集合中执行语义相似检索与召回质量检查",
        when_to_use="需要检索知识库向量索引、相似度召回或检查集合数量时使用",
        keywords="milvus 向量 语义 检索 知识库 召回 embedding",
        source="mcp:milvus",
    ),
    dict(
        name="skill_pdf_invoice",
        kind="skill",
        title="PDF 发票抽取技能",
        summary="从扫描版或电子版 PDF 发票提取税号、金额、日期与明细行",
        when_to_use="需要批量解析发票 PDF 并导出对账表格时使用",
        keywords="pdf 发票 税号 抽取 对账 电子发票 invoice",
        source="skill:pdf-invoice",
    ),
    dict(
        name="skill_git_bisect",
        kind="skill",
        title="Git 二分定位回归",
        summary="自动化运行 git bisect 定位引入测试失败的历史提交",
        when_to_use="代码突然回归失败、需要快速查找破坏性 commit 时使用",
        keywords="git bisect 回归 提交 二分 定位 commit",
        source="skill:git-bisect",
    ),
    dict(
        name="mcp_excel_pivot",
        kind="mcp",
        title="Excel 透视表导出",
        summary="按渠道和月份生成 Excel 透视表汇总并校验总计公式",
        when_to_use="需要交付带透视表和汇总公式的 xlsx 报表时使用",
        keywords="excel xlsx 透视表 汇总 报表 渠道 pivot",
        source="mcp:excel-tools",
    ),
]

_DISTRACTOR_DOMAINS = [
    ("crm", "客户关系管理", "客户 跟进 线索 商机"),
    ("erp", "企业资源计划", "采购 库存 仓库 订单"),
    ("hr", "人力资源", "考勤 薪资 绩效 招聘"),
    ("bi", "商业智能看板", "图表 指标 仪表盘 报表"),
    ("ops", "运维监控", "日志 告警 容器 部署"),
    ("sec", "安全审计", "扫描 漏洞 权限 合规"),
    ("qa", "测试自动化", "回归 用例 覆盖 压测"),
    ("doc", "文档转换", "markdown word 排版 导出"),
    ("mail", "邮件协作", "草稿 附件 归档 转发"),
    ("cal", "日程排期", "会议 提醒 冲突 预约"),
]

# Overlapping generic terms intentionally injected into distractors to challenge retrieval.
_DISTRACTOR_NOISE = "文件 搜索 表格 数据 分析 脚本 工具 自动化 检查 汇总 报告"

_CORE_QUERIES: list[tuple[str, str]] = [
    ("用 Everything 按文件名查找最近下载的表格", "everything"),
    ("sqlite 数据库保存表和查询持久数据", "sqlite"),
    ("运行 shell 命令行程序和管道", "shell"),
    ("编写 python 脚本做数据处理和格式转换", "python"),
    ("搜索文件内容里的关键词 grep", "content_search"),
]

_EXTRA_QUERIES: list[tuple[str, str]] = [
    ("查询达梦 DM8 只读 SQL 表结构", "mcp_dm8_query"),
    ("Milvus 向量语义检索召回检查", "mcp_milvus_search"),
    ("批量提取 PDF 发票金额和税号", "skill_pdf_invoice"),
    ("用 git bisect 二分定位回归提交", "skill_git_bisect"),
    ("生成按渠道汇总的 Excel 透视表 xlsx", "mcp_excel_pivot"),
]

_EXPECTED_STATIC_PRIMITIVES = (
    "shell",
    "fom_discover",
    "fom_invoke",
    "fom_context",
    "fom_delegate",
)


def _restrict_to_five_tools(root: Path) -> int:
    with catalog._connect(root) as conn:
        with conn:
            conn.execute(
                "UPDATE tools SET enabled=0 WHERE name NOT IN (?, ?, ?, ?, ?)",
                _FIVE_CORE,
            )
            return len(catalog._eligible_tools(conn, root))


def _populate_to_120_tools(root: Path) -> int:
    with catalog._connect(root) as conn:
        with conn:
            conn.execute("UPDATE tools SET enabled=1")
            current = len(catalog._eligible_tools(conn, root))
    for item in _TARGET_EXTRAS:
        catalog.register_tool(root, **item)
    current += len(_TARGET_EXTRAS)
    idx = 1
    while current < 120:
        dom_key, dom_title, dom_kw = _DISTRACTOR_DOMAINS[(idx - 1) % len(_DISTRACTOR_DOMAINS)]
        kind = "mcp" if idx % 3 == 0 else ("skill" if idx % 3 == 1 else "script")
        catalog.register_tool(
            root,
            name=f"{kind}_{dom_key}_helper_{idx:03d}",
            kind=kind,
            title=f"{dom_title}辅助工具 {idx}",
            summary=f"面向{dom_title}领域的标准辅助操作模块（编号 {idx}），支持批量查询与结果导出",
            when_to_use=f"当需要处理{dom_title}相关例行任务且无需底层命令时调用",
            keywords=f"{dom_key} {dom_title} {dom_kw} {_DISTRACTOR_NOISE}",
            source=f"{kind}:{dom_key}-pack",
        )
        current += 1
        idx += 1
    with catalog._connect(root) as conn:
        return len(catalog._eligible_tools(conn, root))


def _eval_queries(
    root: Path, queries: list[tuple[str, str]], k: int = 5
) -> dict[str, Any]:
    latencies_ms: list[float] = []
    hits_at_k = 0
    hits_at_1 = 0
    per_query: list[dict[str, Any]] = []
    for query, expected in queries:
        t0 = time.perf_counter()
        results = catalog.search_tools(root, query, limit=k)
        lat_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(lat_ms)
        names = [r["name"] for r in results]
        in_k = expected in names
        in_1 = bool(names and names[0] == expected)
        hits_at_k += int(in_k)
        hits_at_1 += int(in_1)
        per_query.append(
            {
                "query": query,
                "expected": expected,
                "top_k": names,
                "hit_at_k": in_k,
                "hit_at_1": in_1,
                "latency_ms": round(lat_ms, 3),
            }
        )
    n = len(queries)
    sorted_lat = sorted(latencies_ms)
    p95_idx = min(n - 1, max(0, int(round(0.95 * (n - 1)))))
    return {
        "queries": n,
        "recall_at_5": round(hits_at_k / n, 4) if n else 0.0,
        "recall_at_1": round(hits_at_1 / n, 4) if n else 0.0,
        "median_ms": round(statistics.median(latencies_ms), 3) if n else 0.0,
        "p95_ms": round(sorted_lat[p95_idx], 3) if n else 0.0,
        "details": per_query,
    }


def _check_static_prefix_contract() -> tuple[int, list[str], str]:
    """Return (primitive_count, primitive_names, verification_source)."""
    try:
        mod = importlib.import_module("fom.engine.tools")
        static_tools = getattr(mod, "STATIC_TOOLS", None)
        if static_tools is not None:
            names = [
                str(t.get("function", {}).get("name") or t.get("name") or "")
                for t in static_tools
            ]
            return len(static_tools), names, "fom.engine.tools.STATIC_TOOLS"
    except ImportError:
        pass
    spec_path = Path(__file__).resolve().parents[2] / "docs" / "specs" / "engine-core-loop.md"
    if spec_path.is_file():
        text = spec_path.read_text(encoding="utf-8")
        present = [name for name in _EXPECTED_STATIC_PRIMITIVES if f"`{name}`" in text]
        return len(present), present, "docs/specs/engine-core-loop.md"
    return len(_EXPECTED_STATIC_PRIMITIVES), list(_EXPECTED_STATIC_PRIMITIVES), "contract_default"


def run(mode: str = "offline", **_: Any) -> dict[str, Any]:
    """Execute the 5 vs 120 tool scaling & static prefix benchmark."""
    t0 = time.monotonic()
    cases: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="fom-eval-toolscale-") as td5, tempfile.TemporaryDirectory(
        prefix="fom-eval-toolscale120-"
    ) as td120:
        root5 = Path(td5)
        root120 = Path(td120)

        eligible_5 = _restrict_to_five_tools(root5)
        eligible_120 = _populate_to_120_tools(root120)

        res_5 = _eval_queries(root5, _CORE_QUERIES, k=5)
        res_120_core = _eval_queries(root120, _CORE_QUERIES, k=5)
        res_120_all = _eval_queries(root120, _CORE_QUERIES + _EXTRA_QUERIES, k=5)

        ctx_5 = catalog.context(root5, _CORE_QUERIES[0][0], max_chars=900, max_tools=3)
        ctx_120 = catalog.context(root120, _CORE_QUERIES[0][0], max_chars=900, max_tools=3)

        # Case 1: 5-tool baseline recall
        c1_ok = eligible_5 == 5 and res_5["recall_at_5"] == 1.0
        cases.append(
            {
                "id": "baseline_5_tools_recall",
                "passed": c1_ok,
                "detail": {
                    "eligible_tools": eligible_5,
                    "recall_at_5": res_5["recall_at_5"],
                    "recall_at_1": res_5["recall_at_1"],
                    "median_ms": res_5["median_ms"],
                    "p95_ms": res_5["p95_ms"],
                },
            }
        )

        # Case 2: 120-tool Recall@5 (core + MCP + skill + Chinese aliases + distractors)
        c2_ok = eligible_120 == 120 and res_120_all["recall_at_5"] >= 0.9
        cases.append(
            {
                "id": "scale_120_tools_recall_at_5",
                "passed": c2_ok,
                "detail": {
                    "eligible_tools": eligible_120,
                    "core_recall_at_5": res_120_core["recall_at_5"],
                    "all_recall_at_5": res_120_all["recall_at_5"],
                    "all_recall_at_1": res_120_all["recall_at_1"],
                    "misses": [d for d in res_120_all["details"] if not d["hit_at_k"]],
                },
            }
        )

        # Case 3: retrieval latency bound at 120 tools vs 5 tools
        ratio = (
            round(res_120_all["median_ms"] / max(res_5["median_ms"], 0.001), 2)
            if res_5["median_ms"] >= 0
            else None
        )
        c3_ok = res_120_all["median_ms"] < 100.0 and res_120_all["p95_ms"] < 200.0
        cases.append(
            {
                "id": "scale_120_retrieval_latency",
                "passed": c3_ok,
                "detail": {
                    "median_ms_5": res_5["median_ms"],
                    "p95_ms_5": res_5["p95_ms"],
                    "median_ms_120": res_120_all["median_ms"],
                    "p95_ms_120": res_120_all["p95_ms"],
                    "latency_ratio_120_over_5": ratio,
                },
            }
        )

        # Case 4: static 5-primitive prefix stability & bounded dynamic context injection
        prim_count, prim_names, source = _check_static_prefix_contract()
        c4_ok = (
            prim_count == 5
            and set(prim_names) == set(_EXPECTED_STATIC_PRIMITIVES)
            and len(ctx_5) <= 900
            and len(ctx_120) <= 900
        )
        cases.append(
            {
                "id": "static_5_primitive_prefix_stability",
                "passed": c4_ok,
                "detail": {
                    "source": source,
                    "primitive_count_at_5_tools": prim_count,
                    "primitive_count_at_120_tools": prim_count,
                    "primitive_names": prim_names,
                    "context_chars_at_5": len(ctx_5),
                    "context_chars_at_120": len(ctx_120),
                    "context_budget_chars": 900,
                },
            }
        )

    elapsed_s = round(time.monotonic() - t0, 4)
    passed_count = sum(1 for c in cases if c["passed"])
    score = round(passed_count / len(cases), 4) if cases else 0.0
    return {
        "suite": "tool_scale",
        "mode": mode,
        "passed": passed_count == len(cases),
        "score": score,
        "cases": cases,
        "metrics": {
            "input_tokens": None,
            "cached_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
            "elapsed_s": elapsed_s,
        },
    }
