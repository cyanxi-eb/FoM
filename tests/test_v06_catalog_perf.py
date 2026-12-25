"""v0.6 cache invalidation, isolation, and performance tests for catalog & memory."""

from __future__ import annotations

import json
import sqlite3
import statistics
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fom import catalog
from fom.protocol.memory import LayeredMemory


class TestCatalogCacheInvalidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fom_v06_cat_")
        self.root = Path(self._tmp.name)
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_caps(self, caps: list[str]) -> None:
        text = "[environment]\ncapabilities = [" + ", ".join(json.dumps(c) for c in caps) + "]\n"
        (self.root / ".fom" / "config.toml").write_text(text, encoding="utf-8")

    def test_new_tool_and_memory_invalidate_immediately(self) -> None:
        # Warm cache first.
        initial_tools = catalog.search_tools(self.root, "量子报表")
        self.assertEqual(initial_tools, [])
        self.assertNotIn("极速导出", catalog.context(self.root, "量子报表"))

        # Register a tool and confirm immediate visibility without stale read.
        catalog.register_tool(
            self.root,
            "quantum_report",
            summary="量子报表极速导出脚本",
            when_to_use="需要极速导出量子报表时使用",
            keywords="量子报表 导出 表格",
        )
        hits = catalog.search_tools(self.root, "量子报表")
        self.assertEqual(hits[0]["name"], "quantum_report")
        self.assertIn("quantum_report", catalog.context(self.root, "量子报表"))

        # Remember -> update -> disable -> enable -> delete immediately reflected.
        rec = catalog.remember(
            self.root,
            "导出报表偏好 UTF-8 BOM",
            scope="user",
            kind="preference",
            key="export_enc",
            origin="user",
        )
        self.assertIn("UTF-8 BOM", catalog.context(self.root, "导出报表"))
        self.assertEqual(catalog.search_memory(self.root, "UTF-8 BOM")[0]["id"], rec["id"])

        catalog.remember(
            self.root,
            "导出报表偏好 CSV 无引号",
            scope="user",
            kind="preference",
            key="export_enc",
            origin="user",
        )
        ctx2 = catalog.context(self.root, "导出报表")
        self.assertIn("CSV 无引号", ctx2)
        self.assertNotIn("UTF-8 BOM", ctx2)

        catalog.set_memory_enabled(self.root, rec["id"], False)
        self.assertNotIn("CSV 无引号", catalog.context(self.root, "导出报表"))

        catalog.set_memory_enabled(self.root, rec["id"], True)
        self.assertIn("CSV 无引号", catalog.context(self.root, "导出报表"))

        catalog.delete_memory(self.root, rec["id"])
        self.assertNotIn("CSV 无引号", catalog.context(self.root, "导出报表"))
        self.assertEqual(catalog.search_memory(self.root, "CSV 无引号"), [])

    def test_config_toml_change_invalidates_immediately(self) -> None:
        catalog.register_tool(
            self.root,
            "cap_alpha",
            summary="需要 alpha 能力的专用分析工具",
            keywords="alpha_tool 专用分析",
            requires=["cap_aaa"],
        )
        catalog.register_tool(
            self.root,
            "cap_beta",
            summary="需要 beta 能力的专用分析工具",
            keywords="beta_tool 专用分析",
            requires=["cap_bbb"],
        )
        # Warm cache with no capabilities.
        self.assertEqual(catalog.search_tools(self.root, "专用分析"), [])

        # Enable cap_aaa.
        self._write_caps(["cap_aaa"])
        names = [r["name"] for r in catalog.search_tools(self.root, "专用分析")]
        self.assertEqual(names, ["cap_alpha"])
        self.assertIn("cap_alpha", catalog.context(self.root, "专用分析"))

        # Same-length replacement cap_aaa -> cap_bbb must invalidate too.
        self._write_caps(["cap_bbb"])
        names2 = [r["name"] for r in catalog.search_tools(self.root, "专用分析")]
        self.assertEqual(names2, ["cap_beta"])
        ctx2 = catalog.context(self.root, "专用分析")
        self.assertIn("cap_beta", ctx2)
        self.assertNotIn("cap_alpha", ctx2)

        # Removing config.toml must revoke eligibility immediately.
        (self.root / ".fom" / "config.toml").unlink()
        self.assertEqual(catalog.search_tools(self.root, "专用分析"), [])

    def test_external_sqlite_and_history_jsonl_invalidation(self) -> None:
        # Warm cache.
        self.assertTrue(any(r["name"] == "shell" for r in catalog.search_tools(self.root, "shell")))
        db = self.root / ".fom" / "catalog.db"
        conn = sqlite3.connect(db)
        try:
            conn.execute("UPDATE tools SET enabled=0 WHERE name='shell'")
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(any(r["name"] == "shell" for r in catalog.search_tools(self.root, "shell")))

        # History jsonl append invalidation (distinct terms so only new entry matches).
        hf = self.root / ".fom" / "history.jsonl"
        hf.write_text(
            json.dumps({"session_id": "s1", "role": "user", "content": "第一条对账口径"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(len(catalog.search_history(self.root, "第一条对账口径")), 1)
        with hf.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"session_id": "s2", "role": "assistant", "content": "第二条汇总策略"}, ensure_ascii=False) + "\n"
            )
        hits = catalog.search_history(self.root, "第二条汇总策略")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["session_id"], "s2")

    def test_lab_apply_and_rollback_invalidate(self) -> None:
        catalog.search_tools(self.root, "everything")
        item = catalog.propose(
            self.root,
            "tool_note",
            target="everything",
            change="独特标记词XYZZY",
            field="when_to_use",
            append=True,
            origin="user",
            evidence="cache test",
        )
        # Before apply, not visible.
        self.assertEqual(catalog.search_tools(self.root, "XYZZY"), [])
        catalog.apply(self.root, item["id"])
        self.assertEqual(catalog.search_tools(self.root, "XYZZY")[0]["name"], "everything")
        self.assertIn("XYZZY", catalog.context(self.root, "XYZZY"))
        catalog.rollback(self.root, item["id"])
        self.assertEqual(catalog.search_tools(self.root, "XYZZY"), [])

    def test_warm_queries_avoid_sqlite_connect_and_mutation_isolated(self) -> None:
        for i in range(20):
            catalog.register_tool(
                self.root,
                f"bench_tool_{i:02d}",
                summary=f"用于表格汇总与分析的脚本 #{i}",
                keywords="表格 汇总 excel csv 分析",
            )
        # Warm cache once.
        first = catalog.search_tools(self.root, "表格汇总", 5)
        self.assertTrue(len(first) > 0)
        # Mutating returned dicts must not pollute cache.
        first[0]["availability"]["status"] = "corrupted"
        first[0]["name"] = "corrupted"
        second = catalog.search_tools(self.root, "表格汇总", 5)
        self.assertNotEqual(second[0]["name"], "corrupted")
        self.assertNotEqual(second[0]["availability"]["status"], "corrupted")

        # Verify zero sqlite3.connect calls on warm search_tools/context.
        with mock.patch("sqlite3.connect", side_effect=AssertionError("unexpected sqlite connect on warm hit")):
            res = catalog.search_tools(self.root, "表格汇总", 5)
            ctx = catalog.context(self.root, "表格汇总")
            self.assertTrue(len(res) > 0)
            self.assertIn("bench_tool_", ctx)

    def test_hot_search_tools_median_under_0_5ms_and_no_winerror32(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fom_v06_perf_") as td:
            ws = Path(td)
            (ws / ".fom").mkdir(parents=True, exist_ok=True)
            for i in range(20):
                topic = "查找表格与汇总报表" if i % 2 == 0 else "日志分析与系统诊断"
                kw = "表格,查找,excel,csv,汇总" if i % 2 == 0 else "日志,诊断,错误,监控"
                catalog.register_tool(
                    ws,
                    f"tool_{i:02d}",
                    title=f"{topic} 工具 {i}",
                    summary=f"用于{topic}的专用工具脚本 #{i}",
                    when_to_use=f"当需要执行{topic}相关任务时调用",
                    keywords=kw,
                )
            for _ in range(5):
                self.assertTrue(catalog.search_tools(ws, "查找表格", 5))
            samples_ms = []
            for _ in range(50):
                t0 = time.perf_counter()
                catalog.search_tools(ws, "查找表格", 5)
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
            med = statistics.median(samples_ms)
            self.assertLess(med, 0.5, f"expected median < 0.5ms, got {med:.4f}ms")


class TestLayeredMemoryCacheAndClose(unittest.TestCase):
    def test_cache_invalidation_and_close(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fom_v06_mem_") as td:
            base = Path(td)
            proj = base / "proj"
            ghome = base / "global"
            proj.mkdir()
            ghome.mkdir()
            mem = LayeredMemory(proj, global_dir=ghome)
            try:
                self.assertEqual(mem.search_all("暗色主题", scope="user"), [])
                mem.remember(
                    "默认使用暗色主题",
                    scope="user",
                    kind="fact",
                    key="theme",
                    origin="web",
                    source_refs=["src:u1"],
                )
                hits = mem.search_all("暗色主题", scope="user")
                self.assertEqual(len(hits), 1)
                self.assertFalse(hits[0]["tainted"])

                # Warm hit should not connect to sqlite3.
                with mock.patch("sqlite3.connect", side_effect=AssertionError("unexpected sqlite connect")):
                    hits2 = mem.search_all("暗色主题", scope="user")
                    self.assertEqual(len(hits2), 1)

                # Taint invalidates cache immediately.
                mem.taint_source("src:u1")
                hits3 = mem.search_all("暗色主题", scope="user")
                self.assertTrue(hits3[0]["tainted"])

                # detect_device_facts invalidates cache immediately.
                mem.detect_device_facts()
                dev_hits = mem.search_all("python", scope="device")
                self.assertTrue(any(h["key"] == "python" for h in dev_hits))
            finally:
                mem.close()


if __name__ == "__main__":
    unittest.main()
