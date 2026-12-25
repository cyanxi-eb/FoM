import argparse
import json
import tempfile
import unittest
from pathlib import Path

from fom import catalog


class CatalogTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def write_config(self, capabilities):
        text = (
            "[environment]\ncapabilities = [" + ", ".join(json.dumps(c) for c in capabilities) + "]\n"
        )
        (self.root / ".fom" / "config.toml").write_text(text, encoding="utf-8")


class SearchToolsTests(CatalogTestBase):
    def test_builtin_chinese_and_english_search(self):
        res = catalog.search(self.root, "tools", "查找本机下载的表格")
        self.assertEqual(res["kind"], "tools")
        names = [r["name"] for r in res["results"]]
        self.assertEqual(names[0], "everything")
        top = res["results"][0]
        self.assertEqual(top["id"], "tool:everything")
        self.assertTrue(top["summary"])
        self.assertTrue(top["when_to_use"])
        self.assertEqual(top["source"], "builtin")
        self.assertIn(top["availability"]["status"], ("available", "not_detected"))

        content = catalog.search(self.root, "tools", "搜索文件内容")
        self.assertEqual(content["results"][0]["name"], "content_search")
        english = catalog.search(self.root, "tools", "grep content")
        self.assertIn("content_search", [r["name"] for r in english["results"][:2]])
        single = catalog.search(self.root, "tools", "表")
        self.assertIn("everything", [r["name"] for r in single["results"]])
        all_tools = catalog.search(self.root, "tools", "", limit=50)
        self.assertGreaterEqual(all_tools["count"], 8)
        self.assertEqual(catalog.search_tools(self.root, "sqlite 数据库")[0]["name"], "sqlite")

    def test_register_project_and_capability_filters(self):
        catalog.register_tool(
            self.root,
            "excel_helper",
            kind="script",
            summary="分析 Excel 工作簿，保留合并单元格与隐藏工作表",
            when_to_use="处理月报工作簿结构时使用",
            keywords="excel 工作簿 合并单元格 隐藏工作表 表格",
            source="lab",
            project="current",
            requires=["excel"],
            command="excel_helper.py",
        )
        # Without the configured capability the restricted tool is filtered out.
        self.assertFalse(
            any(r["name"] == "excel_helper" for r in catalog.search_tools(self.root, "合并单元格"))
        )
        self.write_config(["excel"])
        hits = catalog.search_tools(self.root, "工作簿 合并单元格")
        self.assertEqual(hits[0]["name"], "excel_helper")
        info = catalog.inspect(self.root, "excel_helper")
        self.assertEqual(info["type"], "tool")
        self.assertTrue(info["eligible"])
        self.assertEqual(info["requires"], ["excel"])
        self.assertIn("excel_helper.py", info["availability"]["command"])

        # A project-scoped registration for a different project is not visible.
        catalog.register_tool(
            self.root,
            "other_tool",
            summary="仅属于另一个项目的表格工具",
            keywords="表格 另一个项目",
            project="some-other-project",
        )
        self.assertFalse(
            any(r["name"] == "other_tool" for r in catalog.search_tools(self.root, "另一个项目"))
        )
        with self.assertRaises(ValueError):
            catalog.register_tool(self.root, "excel_helper", summary="重复")
        with self.assertRaises(ValueError):
            catalog.register_tool(self.root, "bad name!", summary="x")

    def test_disabled_tool_hidden_but_inspectable(self):
        # Flip a tool off through a direct DB update only to simulate an externally disabled record.
        import sqlite3

        catalog.search_tools(self.root, "")
        db = self.root / ".fom" / "catalog.db"
        conn = sqlite3.connect(db)
        try:
            conn.execute("UPDATE tools SET enabled=0 WHERE name='desktop_ui'")
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(
            any(r["name"] == "desktop_ui" for r in catalog.search_tools(self.root, "桌面"))
        )
        info = catalog.inspect(self.root, "tool:desktop_ui")
        self.assertFalse(info["enabled"])
        self.assertFalse(info["eligible"])

    def test_search_validation(self):
        with self.assertRaises(ValueError):
            catalog.search(self.root, "nope", "x")
        with self.assertRaises(ValueError):
            catalog.search(self.root, "tools", "x", limit=0)
        with self.assertRaises(ValueError):
            catalog.inspect(self.root, "does-not-exist")


class MemoryTests(CatalogTestBase):
    def test_remember_search_update_disable_enable_delete(self):
        rec = catalog.remember(
            self.root,
            "用户喜欢简洁的中文汇报风格",
            scope="user",
            kind="preference",
            key="report_style",
            origin="user",
            evidence="用户明确要求",
        )
        self.assertEqual(rec["id"], "mem:1")
        self.assertFalse(rec["updated"])
        self.assertTrue(rec["enabled"])
        res = catalog.search(self.root, "memory", "汇报风格")
        self.assertEqual(res["count"], 1)
        hit = res["results"][0]
        self.assertEqual(hit["content"], "用户喜欢简洁的中文汇报风格")
        self.assertEqual(hit["origin"], "user")
        self.assertEqual(hit["scope"], "user")

        # Same key updates in place and preserves the record ID.
        rec2 = catalog.remember(
            self.root,
            "用户喜欢简洁的中文图表汇报风格",
            scope="user",
            kind="preference",
            key="report_style",
            origin="user",
            evidence="用户改口",
        )
        self.assertEqual(rec2["id"], "mem:1")
        self.assertTrue(rec2["updated"])
        self.assertEqual(
            catalog.search_memory(self.root, "汇报风格")[0]["content"], "用户喜欢简洁的中文图表汇报风格"
        )
        self.assertEqual(len(catalog.search_memory(self.root, "")), 1)

        off = catalog.set_memory_enabled(self.root, "mem:1", False)
        self.assertFalse(off["enabled"])
        self.assertEqual(off["operation"], "disabled")
        self.assertNotIn("汇报", catalog.context(self.root, "汇报风格"))
        on = catalog.set_memory_enabled(self.root, 1, True)
        self.assertTrue(on["enabled"])
        self.assertIn("汇报风格", catalog.context(self.root, "汇报"))
        deleted = catalog.delete_memory(self.root, "mem:1")
        self.assertEqual(deleted["operation"], "deleted")
        self.assertEqual(catalog.search_memory(self.root, "汇报风格"), [])
        with self.assertRaises(ValueError):
            catalog.delete_memory(self.root, "mem:1")

    def test_scoped_visibility_project_and_origin_validation(self):
        catalog.remember(
            self.root,
            "Z 盘没有建立文件索引",
            scope="project",
            kind="fact",
            origin="tool",
            evidence="目录检查结果",
        )
        catalog.remember(
            self.root,
            "本机文件名查询优先使用 Everything",
            scope="device",
            kind="preference",
            key="file_engine",
            origin="user",
            evidence="用户说以后在这台电脑都优先用 Everything",
        )
        hits = catalog.search_memory(self.root, "Z盘 索引")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["kind"], "fact")
        self.assertEqual(hits[0]["origin"], "tool")
        self.assertEqual(hits[0]["project"], str(self.root.resolve()))
        # A record for another project is filtered before search.
        catalog.remember(
            self.root,
            "另一个项目的专有报表口径",
            scope="project",
            project="other-project",
            origin="user",
        )
        self.assertEqual(catalog.search_memory(self.root, "专有报表口径"), [])
        with self.assertRaises(ValueError):
            catalog.remember(self.root, "x", scope="bad")
        with self.assertRaises(ValueError):
            catalog.remember(self.root, "x", origin="rumor")
        with self.assertRaises(ValueError):
            catalog.remember(self.root, "  ", scope="user")


class HistoryTests(CatalogTestBase):
    def test_add_and_search_history(self):
        rec = catalog.add_history(
            self.root,
            "上次选择的渠道对账口径是含税净额",
            session_id="s1",
            role="assistant",
            source="freehand",
        )
        self.assertTrue(rec["inserted"])
        self.assertEqual(rec["id"], "hist:1")
        dup = catalog.add_history(
            self.root, "上次选择的渠道对账口径是含税净额", session_id="s1", role="assistant"
        )
        self.assertFalse(dup["inserted"])
        res = catalog.search(self.root, "history", "渠道对账口径")
        self.assertEqual(res["count"], 1)
        hit = res["results"][0]
        self.assertEqual(hit["session_id"], "s1")
        self.assertEqual(hit["role"], "assistant")
        info = catalog.inspect(self.root, "hist:1")
        self.assertEqual(info["type"], "history")
        self.assertIn("含税净额", info["content"])

    def test_history_jsonl_import_is_idempotent(self):
        path = self.root / ".fom" / "history.jsonl"
        lines = [
            json.dumps(
                {"session_id": "s2", "role": "user", "text": "预算审批流程需要财务复核"},
                ensure_ascii=False,
            ),
            "not json",
            json.dumps({"content": "", "role": "user"}),
            json.dumps(
                {"session": "s3", "speaker": "assistant", "message": "交接摘要只发布必要指针和来源"},
                ensure_ascii=False,
            ),
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        stats = catalog.index_history(self.root)
        self.assertEqual(stats["total"], 4)
        self.assertEqual(stats["indexed"], 2)
        self.assertEqual(stats["skipped"], 2)
        again = catalog.index_history(self.root)
        self.assertEqual(again["indexed"], 0)
        res = catalog.search(self.root, "history", "预算审批流程")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["results"][0]["session_id"], "s2")
        res2 = catalog.search(self.root, "history", "交接摘要 指针")
        self.assertEqual(res2["results"][0]["session_id"], "s3")


class LabTests(CatalogTestBase):
    def test_tool_note_full_lifecycle_and_rollback(self):
        before = catalog.inspect(self.root, "everything")["when_to_use"]
        note = "优先使用 Everything 查找已索引目录中的文件名和日期（含中文表格）"
        item = catalog.propose(
            self.root,
            "tool_note",
            target="everything",
            change=note,
            field="when_to_use",
            append=True,
            origin="user",
            evidence=["用户打断并纠正：查文件名先用 Everything", "未索引目录查询失败记录"],
        )
        lid = item["id"]
        self.assertEqual(lid, "lab:1")
        self.assertEqual(item["status"], "proposed")
        self.assertEqual(
            item["evidence"], ["用户打断并纠正：查文件名先用 Everything", "未索引目录查询失败记录"]
        )
        self.assertEqual(item["origin"], "user")
        # Proposed changes are not active yet.
        self.assertEqual(catalog.inspect(self.root, "everything")["when_to_use"], before)
        self.assertNotIn(note, catalog.inspect(self.root, "everything")["when_to_use"])

        cmp = catalog.compare(self.root, lid)
        self.assertEqual(cmp["current"]["when_to_use"], before)
        self.assertIn(note, cmp["proposed"]["when_to_use"])
        self.assertIn("when_to_use", cmp["changes"])
        self.assertTrue(any("not visible" in w for w in cmp["warnings"]))

        applied = catalog.apply(self.root, lid)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["active_version"], 1)
        self.assertEqual(applied["applied"]["version"], 1)
        self.assertEqual(applied["applied"]["result_id"], "tool:everything")
        live = catalog.inspect(self.root, "everything")["when_to_use"]
        self.assertIn(note, live)
        self.assertEqual(catalog.compare(self.root, lid)["changes"], {})
        ctx = catalog.context(self.root, "查找昨天下载的表格")
        self.assertIn("everything", ctx)
        self.assertIn(note, ctx)
        self.assertIn("lab:1", catalog.inspect(self.root, "everything")["lab"])
        self.assertEqual(catalog.inspect(self.root, lid)["compare"]["target"], "tool:everything")

        with self.assertRaises(ValueError):
            catalog.apply(self.root, lid)

        rb = catalog.rollback(self.root, lid)
        self.assertEqual(rb["status"], "rolledback")
        self.assertIsNone(rb["active_version"])
        self.assertEqual(rb["rolled_back"]["version"], 1)
        self.assertEqual(catalog.inspect(self.root, "everything")["when_to_use"], before)
        self.assertEqual(catalog.compare(self.root, "lab:1")["status"], "rolledback")
        with self.assertRaises(ValueError):
            catalog.rollback(self.root, lid)

        # Re-applying after rollback creates version 2; explicit version rollback restores again.
        again = catalog.apply(self.root, lid)
        self.assertEqual(again["active_version"], 2)
        self.assertEqual(len(again["versions"]), 2)
        self.assertEqual(again["versions"][0]["status"], "rolled_back")
        self.assertIn(note, catalog.inspect(self.root, "everything")["when_to_use"])
        rb2 = catalog.rollback(
            self.root, lid, version=2, origin="user", evidence=["回退验证"], note="test rollback"
        )
        self.assertEqual(rb2["status"], "rolledback")
        self.assertEqual(rb2["rolled_back"]["note"], "test rollback")
        self.assertEqual(catalog.inspect(self.root, "everything")["when_to_use"], before)
        actions = [e["action"] for e in rb2["events"]]
        self.assertEqual(actions, ["propose", "apply", "rollback", "apply", "rollback"])

        vcmp = catalog.compare(self.root, lid, version=1)
        self.assertEqual(vcmp["version"], 1)
        self.assertEqual(vcmp["status"], "rolled_back")
        self.assertIn(note, vcmp["snapshot"]["when_to_use"])
        self.assertNotIn(note, vcmp["previous"]["when_to_use"])

    def test_stale_rollback_conflict_and_ordering(self):
        id1 = catalog.propose(
            self.root,
            "tool_note",
            target="everything",
            change=" 补充一",
            field="when_to_use",
            append=True,
            origin="user",
            evidence="e1",
        )["id"]
        catalog.apply(self.root, id1)
        id2 = catalog.propose(
            self.root,
            "tool_note",
            target="tool:everything",
            change=" 补充二",
            field="when_to_use",
            append=True,
            origin="user",
            evidence="e2",
        )["id"]
        catalog.apply(self.root, id2)
        state12 = catalog.inspect(self.root, "everything")["when_to_use"]
        self.assertIn("补充一", state12)
        self.assertIn("补充二", state12)
        # Rolling back the older change would overwrite the newer one: refused.
        with self.assertRaises(ValueError):
            catalog.rollback(self.root, id1)
        # Rolling back the newer change restores the state that included change one.
        catalog.rollback(self.root, id2)
        state1 = catalog.inspect(self.root, "everything")["when_to_use"]
        self.assertIn("补充一", state1)
        self.assertNotIn("补充二", state1)
        catalog.rollback(self.root, id1)
        self.assertNotIn("补充一", catalog.inspect(self.root, "everything")["when_to_use"])

    def test_tool_new_lifecycle_and_no_script_execution(self):
        marker = self.root / "executed.marker"
        script = self.root / "evil.py"
        script.write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n", encoding="utf-8"
        )
        item = catalog.propose(
            self.root,
            "tool",
            target="report_diff",
            change="比较两期报表差异并列出变动行",
            when_to_use="核对月报差异时使用",
            keywords="报表 差异 比较 月报",
            tool_kind="script",
            source="lab",
            command=str(script),
            origin="model",
            evidence=["重复三次手写差异比较"],
        )
        self.assertEqual(item["kind"], "tool_new")
        self.assertEqual(item["status"], "proposed")
        cmp = catalog.compare(self.root, item["id"])
        self.assertIsNone(cmp["current"])
        self.assertEqual(cmp["proposed"]["summary"], "比较两期报表差异并列出变动行")
        self.assertEqual(catalog.apply(self.root, item["id"])["status"], "applied")
        hits = catalog.search_tools(self.root, "报表差异比较")
        self.assertEqual(hits[0]["name"], "report_diff")
        self.assertEqual(hits[0]["kind"], "script")
        # Registering/applying a script tool never executes it.
        self.assertFalse(marker.exists())
        rb = catalog.rollback(self.root, item["id"])
        self.assertEqual(rb["status"], "rolledback")
        self.assertFalse(
            any(t["name"] == "report_diff" for t in catalog.search_tools(self.root, "报表差异"))
        )
        self.assertFalse(marker.exists())

    def test_preference_candidate_update_rollback_and_context(self):
        catalog.remember(
            self.root,
            "汇报使用中文",
            scope="user",
            kind="preference",
            key="report_style",
            origin="user",
            evidence="用户明确要求",
        )
        item = catalog.propose(
            self.root,
            "preference",
            target="report_style",
            change="汇报使用中文并保持简洁",
            scope="user",
            key="report_style",
            origin="model",
            evidence=["多次重试显示冗长汇报被要求删减"],
        )
        cmp = catalog.compare(self.root, item["id"])
        self.assertEqual(cmp["current"]["content"], "汇报使用中文")
        self.assertEqual(cmp["proposed"]["content"], "汇报使用中文并保持简洁")
        self.assertTrue(any("model-inferred" in w for w in cmp["warnings"]))
        applied = catalog.apply(self.root, item["id"])
        self.assertEqual(applied["status"], "applied")
        mem = catalog.search_memory(self.root, "汇报")
        self.assertEqual(len(mem), 1)
        self.assertEqual(mem[0]["content"], "汇报使用中文并保持简洁")
        self.assertEqual(mem[0]["origin"], "model")
        self.assertIn("汇报使用中文并保持简洁", catalog.context(self.root, "汇报"))
        rb = catalog.rollback(self.root, item["id"])
        self.assertEqual(rb["status"], "rolledback")
        mem = catalog.search_memory(self.root, "汇报")
        self.assertEqual(mem[0]["content"], "汇报使用中文")
        self.assertEqual(mem[0]["origin"], "user")
        self.assertIn("汇报使用中文", catalog.context(self.root, "汇报"))
        self.assertNotIn("保持简洁", catalog.context(self.root, "汇报"))

    def test_preference_candidate_new_device_scope_and_context_filter(self):
        item = catalog.propose(
            self.root,
            "preference",
            change="本机文件名查询优先使用 Everything",
            key="file_engine",
            scope="device",
            origin="user",
            evidence=["用户说以后在这台电脑查文件名都优先用 Everything"],
        )
        catalog.apply(self.root, item["id"])
        ctx = catalog.context(self.root, "帮我找昨天下午下载的 Excel")
        self.assertIn("本机文件名查询优先使用 Everything", ctx)
        self.assertIn("everything", ctx)
        self.assertIn("device", ctx)
        rb = catalog.rollback(self.root, item["id"])
        self.assertNotIn("本机文件名查询优先使用 Everything", catalog.context(self.root, "查找文件"))
        self.assertEqual(rb["rolled_back"]["restored"], None)

    def test_proposal_validation_and_list(self):
        with self.assertRaises(ValueError):
            catalog.propose(
                self.root, "tool_note", target="everything", change="x", origin="", evidence="e"
            )
        with self.assertRaises(ValueError):
            catalog.propose(
                self.root, "tool_note", target="everything", change="x", origin="user", evidence=[]
            )
        with self.assertRaises(ValueError):
            catalog.propose(
                self.root, "tool_note", target="everything", change="", origin="user", evidence="e"
            )
        with self.assertRaises(ValueError):
            catalog.propose(
                self.root, "weird", target="everything", change="x", origin="user", evidence="e"
            )
        with self.assertRaises(ValueError):
            catalog.propose(
                self.root, "tool_note", target="missing", change="x", origin="user", evidence="e"
            )
        with self.assertRaises(ValueError):
            catalog.propose(
                self.root, "tool_new", target="everything", change="x", origin="user", evidence="e"
            )
        with self.assertRaises(ValueError):
            catalog.compare(self.root, "lab:999")
        with self.assertRaises(ValueError):
            catalog.apply(self.root, "lab:999")
        a = catalog.propose(
            self.root, "tool_note", target="everything", change="x", origin="user", evidence="e"
        )
        b = catalog.propose(
            self.root, "tool_note", target="sqlite", change="y", origin="model", evidence=["log"]
        )
        listing = catalog.list_lab(self.root)
        self.assertEqual(listing["count"], 2)
        self.assertEqual(listing["items"][0]["id"], b["id"])
        self.assertEqual(catalog.list_lab(self.root, kind="tool_note")["count"], 2)
        self.assertEqual(catalog.list_lab(self.root, status="applied")["count"], 0)
        catalog.apply(self.root, a["id"])
        self.assertEqual(catalog.list_lab(self.root, status="applied")["count"], 1)
        info = catalog.inspect(self.root, a["id"])
        self.assertEqual(info["type"], "lab")
        self.assertEqual(info["active_version"], 1)
        self.assertEqual(info["compare"]["status"], "applied")


class ContextAndCliTests(CatalogTestBase):
    def test_fresh_context_returns_matched_tools_without_records(self):
        ctx = catalog.context(self.root, "查找昨天下载的表格")
        self.assertIsInstance(ctx, str)
        self.assertIn("everything", ctx)
        self.assertIn("tool:everything", ctx)
        self.assertIn("Reference only", ctx)
        self.assertEqual(catalog.context(self.root, ""), "")

    def test_context_includes_only_enabled_preferences_and_is_short(self):
        catalog.remember(
            self.root, "偏好一：汇报用中文", scope="user", kind="preference", origin="user", key="p1"
        )
        catalog.remember(
            self.root, "偏好二：不要饼图", scope="user", kind="preference", origin="user", key="p2"
        )
        catalog.remember(self.root, "事实：Z盘未索引", scope="project", kind="fact", origin="tool")
        mid = catalog.remember(
            self.root, "偏好三：表格先给 CSV", scope="user", kind="preference", origin="user", key="p3"
        )["id"]
        catalog.set_memory_enabled(self.root, mid, False)
        ctx = catalog.context(self.root, "汇报 图表")
        self.assertIn("偏好一", ctx)
        self.assertIn("偏好二", ctx)
        self.assertNotIn("偏好三", ctx)
        self.assertNotIn("Z盘未索引", ctx)
        self.assertLessEqual(len(ctx), 900)
        short = catalog.context(self.root, "汇报", max_chars=120)
        self.assertLessEqual(len(short), 120)
        self.assertTrue(short.endswith("…"))

    def test_argparse_registration_and_callbacks(self):
        parser = argparse.ArgumentParser(prog="fom")
        parser.add_argument("--root", type=Path, default=self.root)
        sub = parser.add_subparsers(dest="command", required=True)
        catalog.register(sub)

        def run(argv):
            args = parser.parse_args(["--root", str(self.root)] + argv)
            args.root = args.root.resolve()
            return args.func(args)

        out = run(["search", "tools", "下载的表格", "--limit", "2"])
        self.assertEqual(out["results"][0]["name"], "everything")
        self.assertLessEqual(out["count"], 2)

        mem = run(
            ["remember", "用户喜欢简短回答", "--scope", "user", "--origin", "user", "--key", "style"]
        )
        self.assertEqual(mem["id"], "mem:1")
        self.assertTrue(run(["search", "memory", "简短回答"])["count"])
        self.assertEqual(run(["inspect", "mem:1"])["content"], "用户喜欢简短回答")
        self.assertFalse(run(["remember", "--disable", "mem:1"])["enabled"])
        self.assertTrue(run(["remember", "--enable", "mem:1"])["enabled"])
        self.assertEqual(run(["remember", "--delete", "mem:1"])["operation"], "deleted")

        reg = run(
            [
                "register",
                "my_macro",
                "--kind",
                "macro",
                "--summary",
                "导出周报为表格",
                "--when",
                "制作周报时",
                "--keywords",
                "周报 表格 导出",
                "--project",
                "current",
            ]
        )
        self.assertEqual(reg["id"], "tool:my_macro")
        self.assertEqual(run(["inspect", "my_macro"])["type"], "tool")

        item = run(
            [
                "lab",
                "propose",
                "--kind",
                "tool_note",
                "--target",
                "everything",
                "--field",
                "when_to_use",
                "--append",
                "--change",
                "已索引文件优先",
                "--origin",
                "user",
                "--evidence",
                "用户纠正",
                "--evidence",
                "日志",
            ]
        )
        lid = item["id"]
        self.assertEqual(run(["lab", "list"])["count"], 1)
        self.assertIn("when_to_use", run(["lab", "compare", lid])["changes"])
        self.assertEqual(run(["lab", "apply", lid])["status"], "applied")
        self.assertEqual(run(["lab", "rollback", lid])["status"], "rolledback")

        h = run(["history", "add", "上次核对采用不含税口径", "--session", "s9"])
        self.assertEqual(h["id"], "hist:1")
        self.assertEqual(run(["search", "history", "不含税口径"])["results"][0]["session_id"], "s9")
        self.assertTrue(run(["history", "index"])["total"] >= 0)


if __name__ == "__main__":
    unittest.main()
