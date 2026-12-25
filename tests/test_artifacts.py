import argparse
import contextlib
import hashlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path

from fom import artifacts


def sha256_ref(path):
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ArtifactStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "proj"
        (self.root / ".fom").mkdir(parents=True)
        self.src_dir = self.tmp / "src"
        self.src_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def source(self, filename, content):
        path = self.src_dir / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    # ------------------------------------------------------------------
    def test_publish_copies_immutable_version_with_metadata(self):
        src = self.source("analyzer.py", "print('v1')\n")
        result = artifacts.publish(
            self.root,
            "sheet-tool",
            src,
            summary="工作簿结构摘要",
            origin="model:deepseek/session-1",
            source_refs=["task:T1", " file:data/a.xlsx ", "task:T1"],
            comparison={"against": "manual", "cases": 3, "ok": True},
        )
        self.assertEqual(result["version"], "v1")
        self.assertEqual(result["kind"], "tool")
        self.assertEqual(result["digest"], sha256_ref(src))
        self.assertEqual(result["size"], len(src.read_bytes()))
        self.assertEqual(result["source_refs"], ["task:T1", "file:data/a.xlsx"])
        self.assertEqual(result["comparison"]["against"], "manual")
        self.assertEqual(result["summary"], "工作簿结构摘要")
        self.assertEqual(result["origin"], "model:deepseek/session-1")
        self.assertEqual(result["status"], "candidate")
        self.assertFalse(result["adopted"])

        stored = Path(result["path"])
        self.assertTrue(stored.is_file())
        self.assertNotEqual(stored.resolve(), src.resolve())
        self.assertEqual(stored.read_bytes(), src.read_bytes())
        self.assertTrue(stored.is_relative_to(self.root / ".fom" / "artifacts"))
        self.assertEqual(stored.stat().st_mode & stat.S_IWRITE, 0)

        # Later edits to the source file never alter the stored immutable copy.
        src.write_text("print('source changed')\n", encoding="utf-8")
        self.assertEqual(stored.read_text(encoding="utf-8"), "print('v1')\n")
        self.assertEqual(sha256_ref(stored), result["digest"])

        second = artifacts.publish(
            self.root,
            "sheet-tool",
            src,
            summary="第二版",
            origin="model:deepseek/session-2",
            source_refs=["task:T2"],
            comparison="逐表比对通过",
        )
        self.assertEqual(second["version"], "v2")
        self.assertEqual(second["comparison"], "逐表比对通过")
        self.assertEqual(Path(second["path"]).read_text(encoding="utf-8"), "print('source changed')\n")
        self.assertEqual(stored.read_text(encoding="utf-8"), "print('v1')\n")
        self.assertNotEqual(second["path"], result["path"])

        listing = artifacts.list_artifacts(self.root)
        self.assertEqual(len(listing), 1)
        entry = listing[0]
        self.assertEqual(entry["name"], "sheet-tool")
        self.assertIsNone(entry["adopted"])
        self.assertEqual(entry["candidates"], ["v1", "v2"])
        self.assertEqual([v["status"] for v in entry["versions"]], ["candidate", "candidate"])

        # Another file extension is inferred as a plain file artifact.
        data_src = self.source("report.csv", "a,b\n1,2\n")
        data_res = artifacts.publish(self.root, "sample-report", data_src)
        self.assertEqual(data_res["kind"], "file")
        names = [item["name"] for item in artifacts.list_artifacts(self.root)]
        self.assertEqual(names, ["sample-report", "sheet-tool"])

    def test_publish_validation(self):
        src = self.source("x.py", "x = 1\n")
        for bad_name in ("", "..", "a/b", "a\\b", "has space", ".hidden", "trail."):
            with self.assertRaises(ValueError, msg=bad_name):
                artifacts.publish(self.root, bad_name, src)
        with self.assertRaises(ValueError):
            artifacts.publish(self.root, "ok-name", self.src_dir)
        with self.assertRaises(FileNotFoundError):
            artifacts.publish(self.root, "ok-name", self.src_dir / "missing.py")
        with self.assertRaises(ValueError):
            artifacts.publish(self.root, "ok-name", src, source_refs=[""])
        with self.assertRaises(ValueError):
            artifacts.publish(self.root, "ok-name", src, source_refs=[123])
        with self.assertRaises(ValueError):
            artifacts.publish(self.root, "ok-name", src, comparison={"bad": object()})
        with self.assertRaises(ValueError):
            artifacts.publish(self.root, "ok-name", src, kind="plugin")
        self.assertEqual(artifacts.list_artifacts(self.root), [])
        with self.assertRaises(ValueError):
            artifacts.inspect(self.root, "unknown")

    def test_adoption_and_rollback_are_separate(self):
        src = self.source("tool.py", "v1\n")
        artifacts.publish(self.root, "tool", src, source_refs=["task:T1"])
        src.write_text("v2\n", encoding="utf-8")
        artifacts.publish(self.root, "tool", src, source_refs=["task:T2"])

        # A candidate exists but is not adopted or handed off by default.
        with self.assertRaises(ValueError):
            artifacts.handoff(self.root, "tool")
        info = artifacts.inspect(self.root, "tool")
        self.assertIsNone(info["adopted"])
        self.assertEqual(info["candidates"], ["v1", "v2"])

        first = artifacts.adopt(self.root, "tool", version="1", note="先试用")
        self.assertTrue(first["changed"])
        self.assertEqual(first["version"], "v1")
        self.assertEqual(first["previous"], None)
        self.assertEqual(first["adopted"], "v1")

        same = artifacts.adopt(self.root, "tool", version="v1")
        self.assertFalse(same["changed"])
        self.assertEqual(len(artifacts.inspect(self.root, "tool")["history"]), 3)  # 2 publish + 1 adopt

        pointer = artifacts.handoff(self.root, "tool")
        self.assertEqual(pointer["version"], "v1")
        self.assertTrue(pointer["adopted"])
        self.assertTrue(pointer["usable"])
        self.assertTrue(pointer["verified"])
        self.assertFalse(pointer["stale"])

        second = artifacts.adopt(self.root, "tool", version="v2")
        self.assertTrue(second["changed"])
        self.assertEqual(second["previous"], "v1")
        self.assertEqual(artifacts.handoff(self.root, "tool")["version"], "v2")

        rb = artifacts.rollback(self.root, "tool", note="v2 有回归")
        self.assertEqual(rb["action"], "rollback")
        self.assertEqual(rb["version"], "v1")
        self.assertEqual(rb["from"], "v2")
        self.assertEqual(artifacts.handoff(self.root, "tool")["version"], "v1")

        # Default rollback toggles to the most recent other non-stale adopted version.
        rb2 = artifacts.rollback(self.root, "tool")
        self.assertEqual(rb2["version"], "v2")
        rb3 = artifacts.rollback(self.root, "tool", to="v1")
        self.assertEqual(rb3["version"], "v1")

        with self.assertRaises(ValueError):
            artifacts.rollback(self.root, "tool", to="v1")  # already current
        with self.assertRaises(ValueError):
            artifacts.rollback(self.root, "tool", to="v9")
        with self.assertRaises(ValueError):
            artifacts.adopt(self.root, "tool", version="v9")

        # An unadopted candidate cannot be reached through rollback; use adopt.
        src.write_text("v3\n", encoding="utf-8")
        artifacts.publish(self.root, "tool", src, source_refs=["task:T3"])
        with self.assertRaises(ValueError):
            artifacts.rollback(self.root, "tool", to="v3")
        artifacts.adopt(self.root, "tool", version="v3")
        self.assertEqual(artifacts.inspect(self.root, "tool")["adopted"], "v3")

        info = artifacts.inspect(self.root, "tool")
        statuses = {v["version"]: v["status"] for v in info["versions"]}
        self.assertEqual(statuses, {"v1": "previous", "v2": "previous", "v3": "adopted"})
        self.assertEqual(info["candidates"], [])

    def test_rollback_requires_adoption(self):
        src = self.source("a.py", "a\n")
        artifacts.publish(self.root, "a", src)
        with self.assertRaises(ValueError):
            artifacts.rollback(self.root, "a")

    def test_stale_by_source_reference_blocks_reuse(self):
        src = self.source("t.py", "v1\n")
        artifacts.publish(self.root, "t", src, source_refs=["task:T1", "file:data/a.csv"])
        src.write_text("v2\n", encoding="utf-8")
        artifacts.publish(self.root, "t", src, source_refs=["task:T2"])
        src.write_text("v3\n", encoding="utf-8")
        artifacts.publish(self.root, "t", src, source_refs=["task:T1", "task:T3"])
        artifacts.adopt(self.root, "t", version="v3")
        pointer = artifacts.handoff(self.root, "t")
        self.assertEqual(pointer["version"], "v3")
        pointer_path = Path(pointer["pointer_path"])

        with self.assertRaises(ValueError):
            artifacts.mark_stale(self.root, "t", "task:T")
        self.assertFalse(artifacts.inspect(self.root, "t")["versions"][0]["stale"])

        stale = artifacts.mark_stale(self.root, "t", "task:T1", reason="输入数据已变更")
        self.assertEqual([a["version"] for a in stale["affected"]], ["v1", "v3"])
        self.assertTrue(stale["adopted_stale"])
        self.assertEqual(stale["adopted"], "v3")

        info = artifacts.inspect(self.root, "t")
        self.assertEqual(info["adopted"], "v3")
        self.assertTrue(info["adopted_stale"])
        self.assertFalse(info["adopted_usable"])
        by_version = {v["version"]: v for v in info["versions"]}
        self.assertTrue(by_version["v1"]["stale"])
        self.assertFalse(by_version["v2"]["stale"])
        self.assertTrue(by_version["v3"]["stale"])
        self.assertEqual(by_version["v3"]["status"], "stale")
        self.assertEqual(by_version["v3"]["stale_reason"], "输入数据已变更")
        self.assertEqual(by_version["v3"]["stale_refs"], ["task:T1"])
        self.assertIsNotNone(by_version["v3"]["stale_at"])
        self.assertEqual(by_version["v2"]["status"], "candidate")
        self.assertEqual(info["candidates"], ["v2"])

        # The persisted pointer no longer claims to be usable.
        persisted = json.loads(pointer_path.read_text(encoding="utf-8"))
        self.assertTrue(persisted["stale"])
        self.assertFalse(persisted["usable"])
        self.assertEqual(persisted["version"], "v3")

        # Adopted stale version cannot be handed off, adopted, or rolled back to.
        with self.assertRaises(ValueError):
            artifacts.handoff(self.root, "t")
        with self.assertRaises(ValueError):
            artifacts.handoff(self.root, "t", version="v1")
        with self.assertRaises(ValueError):
            artifacts.adopt(self.root, "t")  # latest v3 is stale
        with self.assertRaises(ValueError):
            artifacts.adopt(self.root, "t", version="v3")
        with self.assertRaises(ValueError):
            artifacts.adopt(self.root, "t", version="v1")

        # A stale version is never a rollback target.
        artifacts.adopt(self.root, "t", version="v2")
        self.assertEqual(artifacts.handoff(self.root, "t")["version"], "v2")
        with self.assertRaises(ValueError):
            artifacts.rollback(self.root, "t")  # prior adopted v3 is stale
        with self.assertRaises(ValueError):
            artifacts.rollback(self.root, "t", to="v1")

        # Marking one version only affects that version.
        stale2 = artifacts.mark_stale(self.root, "t", "task:T2", version="2")
        self.assertEqual([a["version"] for a in stale2["affected"]], ["v2"])
        self.assertTrue(stale2["adopted_stale"])
        with self.assertRaises(ValueError):
            artifacts.handoff(self.root, "t")
        with self.assertRaises(ValueError):
            artifacts.mark_stale(self.root, "t", "task:T1", version="v2")
        with self.assertRaises(ValueError):
            artifacts.mark_stale(self.root, "t", "task:T2", version="v9")

    def test_stale_additional_ref_keeps_history_and_reason(self):
        src = self.source("d.py", "d\n")
        artifacts.publish(self.root, "d", src, source_refs=["task:A", "file:x"])
        first = artifacts.mark_stale(self.root, "d", "task:A", reason="原因一")
        self.assertTrue(first["affected"][0]["newly_stale"])
        second = artifacts.mark_stale(self.root, "d", "file:x")
        self.assertFalse(second["affected"][0]["newly_stale"])
        rec = artifacts.inspect(self.root, "d")["versions"][0]
        self.assertEqual(rec["stale_refs"], ["task:A", "file:x"])
        self.assertEqual(rec["stale_reason"], "原因一")

    def test_tamper_and_missing_files_are_refused(self):
        src = self.source("check.py", "123\n")
        res = artifacts.publish(self.root, "chk", src, source_refs=["task:T1"])
        artifacts.adopt(self.root, "chk")
        stored = Path(res["path"])
        ok = artifacts.handoff(self.root, "chk")
        self.assertTrue(ok["verified"])

        stored.chmod(stat.S_IWRITE)
        stored.write_bytes(b"tampered")
        info = artifacts.inspect(self.root, "chk")
        ver = info["versions"][0]
        self.assertFalse(ver["verified"])
        self.assertEqual(ver["integrity"], "mismatch")
        self.assertNotEqual(ver["actual_digest"], ver["digest"])
        self.assertFalse(info["adopted_usable"])
        self.assertEqual(info["adopted_integrity"], "mismatch")
        with self.assertRaises(ValueError):
            artifacts.handoff(self.root, "chk")

        src2 = self.source("missing.py", "456\n")
        res2 = artifacts.publish(self.root, "missing", src2)
        artifacts.adopt(self.root, "missing")
        stored2 = Path(res2["path"])
        stored2.chmod(stat.S_IWRITE)
        stored2.unlink()
        info2 = artifacts.inspect(self.root, "missing")
        self.assertEqual(info2["versions"][0]["integrity"], "missing")
        self.assertFalse(info2["versions"][0]["verified"])
        self.assertFalse(info2["adopted_usable"])
        with self.assertRaises(FileNotFoundError):
            artifacts.handoff(self.root, "missing")

    def test_handoff_pointer_for_another_session(self):
        src = self.source("report.py", "print('report')\n")
        artifacts.publish(
            self.root,
            "report",
            src,
            summary="月报结构摘要",
            origin="model:deepseek/session-A",
            source_refs=["file:data/a.xlsx", "task:T1"],
            comparison={"baseline": "old-parser", "tables": 4},
        )
        artifacts.adopt(self.root, "report", version="v1")
        pointer = artifacts.handoff(self.root, "report", note="交给会话 B")
        self.assertEqual(pointer["artifact"], "report")
        self.assertEqual(pointer["adopted"], True)
        self.assertEqual(pointer["note"], "交给会话 B")
        pointer_path = Path(pointer["pointer_path"])
        self.assertEqual(pointer_path, self.root / ".fom" / "artifacts" / "handoffs" / "report.json")
        self.assertTrue(pointer_path.is_file())
        on_disk = json.loads(pointer_path.read_text(encoding="utf-8"))
        for key in (
            "artifact",
            "version",
            "kind",
            "adopted",
            "usable",
            "stale",
            "path",
            "filename",
            "digest",
            "size",
            "summary",
            "origin",
            "source_refs",
            "comparison",
            "verified",
            "handed_at",
            "note",
        ):
            self.assertEqual(on_disk[key], pointer[key], key)
        stored = Path(on_disk["path"])
        self.assertEqual(sha256_ref(stored), on_disk["digest"])

        # Explicit handoff of a non-adopted candidate is allowed but marked unadopted.
        src.write_text("print('v2')\n", encoding="utf-8")
        artifacts.publish(self.root, "report", src, source_refs=["task:T2"])
        cand = artifacts.handoff(self.root, "report", version="v2")
        self.assertFalse(cand["adopted"])
        self.assertTrue(cand["usable"])
        self.assertEqual(cand["version"], "v2")
        # Default handoff still points at the adopted version.
        self.assertEqual(artifacts.handoff(self.root, "report")["version"], "v1")
        info = artifacts.inspect(self.root, "report")
        self.assertEqual(info["last_handoff"]["version"], "v1")
        self.assertEqual(info["handoff_pointer"], str(pointer_path))
        listing = artifacts.list_artifacts(self.root)[0]
        self.assertEqual(listing["last_handoff"]["version"], "v1")

    def test_chinese_root_and_names(self):
        self.root = self.tmp / "中文项目"
        (self.root / ".fom").mkdir(parents=True)
        src = self.source("对账.py", "print('对账')\n")
        artifacts.publish(
            self.root, "对账工具", src, summary="合成数据对账", source_refs=["task:中文任务"]
        )
        artifacts.adopt(self.root, "对账工具")
        pointer = artifacts.handoff(self.root, "对账工具")
        self.assertEqual(Path(pointer["path"]).read_text(encoding="utf-8"), "print('对账')\n")
        self.assertEqual(artifacts.list_artifacts(self.root)[0]["name"], "对账工具")
        stale = artifacts.mark_stale(self.root, "对账工具", "task:中文任务")
        self.assertTrue(stale["adopted_stale"])
        with self.assertRaises(ValueError):
            artifacts.handoff(self.root, "对账工具")

    # ------------------------------------------------------------------
    def test_register_cli_and_json_serializable(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        artifacts.register(sub)

        def run(argv):
            args = parser.parse_args(["artifact"] + argv)
            args.root = self.root
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = args.func(args)
            self.assertEqual(out.getvalue(), "")
            json.dumps(result, ensure_ascii=False)
            return result

        src1 = self.source("cli.py", "v1\n")
        src2 = self.source("cli.py", "v2\n")
        pub1 = run(
            [
                "publish",
                "cli-tool",
                str(src1),
                "--summary",
                "第一版",
                "--origin",
                "model:deepseek",
                "--source-ref",
                "task:T1",
                "--source-ref",
                "run:R1",
                "--compare",
                '{"against": "v0", "ok": true}',
            ]
        )
        self.assertEqual(pub1["version"], "v1")
        self.assertEqual(pub1["comparison"], {"against": "v0", "ok": True})
        self.assertEqual(pub1["source_refs"], ["task:T1", "run:R1"])
        self.assertEqual(pub1["kind"], "tool")

        pub2 = run(
            ["publish", "cli-tool", str(src2), "--source-ref", "task:T2", "--compare", "手工逐表比对"]
        )
        self.assertEqual(pub2["version"], "v2")
        self.assertEqual(pub2["comparison"], "手工逐表比对")

        listed = run(["list"])
        self.assertIsInstance(listed, list)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["name"], "cli-tool")

        ins = run(["inspect", "cli-tool", "--version", "v1"])
        self.assertTrue(ins["versions"][0]["verified"])

        adopted = run(["adopt", "cli-tool", "--version", "v1", "--note", "候选采用"])
        self.assertTrue(adopted["changed"])
        adopted = run(["adopt", "cli-tool", "--version", "v2"])
        self.assertEqual(adopted["previous"], "v1")
        pointer = run(["handoff", "cli-tool"])
        self.assertEqual(pointer["version"], "v2")
        rb = run(["rollback", "cli-tool", "--note", "回退"])
        self.assertEqual(rb["version"], "v1")
        self.assertEqual(run(["handoff", "cli-tool"])["version"], "v1")

        stale = run(["stale", "cli-tool", "--source-ref", "task:T1", "--reason", "来源变更"])
        self.assertEqual([a["version"] for a in stale["affected"]], ["v1"])
        self.assertTrue(stale["adopted_stale"])
        with self.assertRaises(ValueError):
            run(["handoff", "cli-tool"])
        run(["adopt", "cli-tool", "--version", "v2"])
        self.assertEqual(run(["handoff", "cli-tool"])["version"], "v2")
        with self.assertRaises(ValueError):
            run(["rollback", "cli-tool"])

        # Explicit kind override and auto inference for non-tool files.
        note = self.source("notes.md", "# 说明\n")
        pub_note = run(["publish", "notes", str(note)])
        self.assertEqual(pub_note["kind"], "file")
        pub_csv = run(["publish", "csv-as-tool", str(self.source("x.csv", "a\n1\n")), "--kind", "tool"])
        self.assertEqual(pub_csv["kind"], "tool")
        self.assertEqual(pub_csv["summary"], "")
        self.assertEqual(pub_csv["origin"], "unspecified")

        # CLI errors surface as ValueError.
        with self.assertRaises(ValueError):
            run(["inspect", "no-such-artifact"])


if __name__ == "__main__":
    unittest.main()
