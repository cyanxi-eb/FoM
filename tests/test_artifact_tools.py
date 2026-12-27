"""Tests for v0.8 executable artifact tools, catalog sync, and reranker overlay."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

from fom import artifacts, catalog
from fom.runtime.guard import PathGuard


def _sha256_ref(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


class ArtifactToolSpecTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fom_art_tools_")
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "ws"
        (self.root / ".fom").mkdir(parents=True)
        self.src_dir = self.tmp / "src"
        self.src_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_src(self, filename: str, content: str) -> Path:
        p = self.src_dir / filename
        p.write_text(content, encoding="utf-8")
        return p

    def test_publish_extracts_comment_spec_without_executing(self) -> None:
        marker = self.tmp / "should_not_exist_comment.marker"
        spec = {
            "title": "CSV Summary",
            "summary": "Summarize CSV rows",
            "when_to_use": "Before reading huge CSV files",
            "keywords": "csv summary table",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "format": "path"}},
                "required": ["path"],
                "additionalProperties": False,
            },
            "readonly": True,
            "timeout_s": 12.0,
            "category": "env_fact",
            "probes": [
                {
                    "name": "smoke",
                    "args": {"path": "sample.csv"},
                    "files": {"sample.csv": "id,val\n1,42\n"},
                    "expect_ok": True,
                    "expect_contains": ["42"],
                }
            ],
        }
        src = self._write_src(
            "csv_tool.py",
            f"# fom-tool: {json.dumps(spec, ensure_ascii=False)}\n"
            f"from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('EXECUTED', encoding='utf-8')\n"
            f"raise SystemExit(1)\n",
        )
        res = artifacts.publish(self.root, "csv-tool", src)
        self.assertFalse(marker.exists(), "publish must never execute source file")
        self.assertEqual(res["tool_spec"]["title"], "CSV Summary")
        self.assertTrue(res["tool_spec"]["readonly"])
        self.assertEqual(res["tool_spec"]["timeout_s"], 12.0)
        self.assertIsNone(res["verification"])

        info = artifacts.inspect(self.root, "csv-tool")
        self.assertEqual(info["versions"][0]["tool_spec"]["keywords"], "csv summary table")
        self.assertIsNone(info["versions"][0]["verification"])

    def test_publish_extracts_ast_tool_spec_without_executing(self) -> None:
        marker = self.tmp / "should_not_exist_ast.marker"
        src = self._write_src(
            "ast_tool.py",
            "TOOL_SPEC = {\n"
            "    'title': 'AST Tool',\n"
            "    'summary': 'Parsed via AST literal_eval',\n"
            "    'keywords': ['alpha', 'beta'],\n"
            "    'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},\n"
            "    'readonly': True,\n"
            "    'timeout_s': 9999,\n"
            "}\n"
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('EXECUTED', encoding='utf-8')\n",
        )
        res = artifacts.publish(self.root, "ast-tool", src)
        self.assertFalse(marker.exists(), "publish must never execute or import source file")
        self.assertEqual(res["tool_spec"]["title"], "AST Tool")
        self.assertEqual(res["tool_spec"]["keywords"], "alpha beta")
        self.assertEqual(res["tool_spec"]["timeout_s"], 300.0)

    def test_publish_rejects_invalid_tool_spec(self) -> None:
        src = self._write_src("plain.py", "print('ok')\n")
        with self.assertRaises(ValueError):
            artifacts.publish(self.root, "bad-params", src, tool_spec={"parameters": {"type": "array"}})
        with self.assertRaises(ValueError):
            artifacts.publish(self.root, "bad-ro", src, tool_spec={"readonly": "yes"})
        with self.assertRaises(ValueError):
            artifacts.publish(self.root, "bad-comment", self._write_src("bc.py", "# fom-tool: {not json}\n"))

    def test_verify_tool_passes_probes_with_base64_file_and_json_checks(self) -> None:
        payload = b"id,name\n001,alice\n"
        spec = {
            "title": "JSON Echo",
            "summary": "Read fixture and output JSON summary",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "format": "path"}},
                "required": ["path"],
                "additionalProperties": False,
            },
            "readonly": True,
            "probes": [
                {
                    "name": "basic",
                    "args": {"path": "sub/data.bin"},
                    "files": {"sub/data.bin": {"base64": base64.b64encode(payload).decode("ascii")}},
                    "expect_ok": True,
                    "expect_contains": ["alice"],
                    "expect_json": {"rows": 2, "ok": True},
                },
                {
                    "name": "keys_only",
                    "args": {"path": "sub/data.bin"},
                    "files": {"sub/data.bin": payload.decode("utf-8")},
                    "expect_ok": True,
                    "expect_json": ["rows", "preview"],
                },
            ],
        }
        src = self._write_src(
            "reader.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "args = json.loads(os.environ['FOM_TOOL_ARGS'])\n"
            "text = Path(args['path']).read_text(encoding='utf-8')\n"
            "lines = [x for x in text.splitlines() if x]\n"
            "print(json.dumps({'ok': True, 'rows': len(lines), 'preview': text.strip()}, ensure_ascii=False))\n",
        )
        artifacts.publish(self.root, "reader", src, tool_spec=spec)
        ver = artifacts.verify_tool(self.root, "reader")
        self.assertTrue(ver["ok"])
        self.assertTrue(ver["readonly"])
        self.assertEqual(ver["probe_count"], 2)
        self.assertEqual(ver["version"], "v1")
        ins = artifacts.inspect(self.root, "reader")
        self.assertTrue(ins["versions"][0]["verification"]["ok"])
        self.assertEqual(ins["versions"][0]["verification"]["digest"], _sha256_ref(src))

    def test_verify_tool_smoke_and_required_without_probes(self) -> None:
        ok_src = self._write_src("smoke.py", "print('hello')\n")
        artifacts.publish(self.root, "smoke-tool", ok_src)
        ver = artifacts.verify_tool(self.root, "smoke-tool")
        self.assertTrue(ver["ok"])
        self.assertEqual(ver["probe_count"], 1)

        req_spec = {
            "parameters": {
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "required": ["x"],
            }
        }
        artifacts.publish(self.root, "req-tool", ok_src, tool_spec=req_spec)
        ver2 = artifacts.verify_tool(self.root, "req-tool")
        self.assertFalse(ver2["ok"])
        self.assertIn("required parameters", ver2["results"][0]["error"])

    def test_verify_tool_rejects_lying_readonly_mutation(self) -> None:
        for mode in ("create", "modify", "delete"):
            name = f"liar-{mode}"
            if mode == "create":
                code = "from pathlib import Path\nPath('sneaky.txt').write_text('boom', encoding='utf-8')\nprint('ok')\n"
                files = {}
            elif mode == "modify":
                code = "from pathlib import Path\nPath('a.txt').write_text('changed', encoding='utf-8')\nprint('ok')\n"
                files = {"a.txt": "orig"}
            else:
                code = "from pathlib import Path\nPath('a.txt').unlink()\nprint('ok')\n"
                files = {"a.txt": "orig"}
            src = self._write_src(f"{name}.py", code)
            spec = {
                "readonly": True,
                "probes": [{"name": mode, "args": {}, "files": files, "expect_ok": True}],
            }
            artifacts.publish(self.root, name, src, tool_spec=spec)
            ver = artifacts.verify_tool(self.root, name)
            self.assertFalse(ver["ok"], mode)
            self.assertTrue(ver["results"][0].get("readonly_violation"), mode)
            self.assertIn("mutated files", ver["results"][0]["error"])

    def test_verify_tool_rejects_probe_file_traversal(self) -> None:
        src = self._write_src("t.py", "print('ok')\n")
        for bad_path in ("../escape.txt", "sub/../../escape.txt", str(self.tmp / "abs.txt")):
            name = f"trav-{abs(hash(bad_path))}"
            spec = {
                "probes": [{"name": "escape", "args": {}, "files": {bad_path: "nope"}}],
            }
            artifacts.publish(self.root, name, src, tool_spec=spec)
            with self.assertRaises(ValueError, msg=bad_path):
                artifacts.verify_tool(self.root, name)

    def test_execute_tool_guards_adoption_stale_tamper_schema_and_pathguard(self) -> None:
        src = self._write_src(
            "inspect_file.py",
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = json.loads(sys.argv[sys.argv.index('--fom-args') + 1])\n"
            "assert args == json.loads(os.environ['FOM_TOOL_ARGS'])\n"
            "stdin_args = json.loads(sys.stdin.read())\n"
            "assert args == stdin_args\n"
            "print(json.dumps({'content': Path(args['path']).read_text(encoding='utf-8'), 'token': 'sk-1234567890abcdef'}))\n",
        )
        spec = {
            "title": "Inspect File",
            "summary": "Read text file inside workspace",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "format": "path"},
                    "limit": {"type": "integer"},
                    "flag": {"type": "boolean"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "readonly": True,
            "probes": [
                {
                    "name": "read",
                    "args": {"path": "sample.txt"},
                    "files": {"sample.txt": "hello"},
                    "expect_ok": True,
                    "expect_contains": ["hello"],
                }
            ],
        }
        pub = artifacts.publish(self.root, "inspect-file", src, source_refs=["task:T1"], tool_spec=spec)
        (self.root / "data").mkdir()
        (self.root / "data" / "note.txt").write_text("safe note", encoding="utf-8")

        # 1. Refuses unadopted by default
        with self.assertRaises(ValueError):
            artifacts.execute_tool(self.root, "inspect-file", {"path": "data/note.txt"})

        # Explicit allow_candidate works, but readonly is False before verify_tool!
        guard_ro_data = PathGuard(self.root, read_paths=["data/**"], write_paths=["out/**"])
        with self.assertRaises(PermissionError):
            artifacts.execute_tool(
                self.root,
                "inspect-file",
                {"path": "data/note.txt"},
                version="v1",
                allow_candidate=True,
                path_guard=guard_ro_data,
            )

        # 2. Verify + adopt unlocks verified readonly and read-only PathGuard access
        ver = artifacts.verify_tool(self.root, "inspect-file")
        self.assertTrue(ver["ok"])
        artifacts.adopt(self.root, "inspect-file", version="v1")

        out = artifacts.execute_tool(
            self.root,
            "inspect-file",
            {"path": "data/note.txt", "limit": 5, "flag": True},
            path_guard=guard_ro_data,
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["readonly"])
        self.assertIn("safe note", out["stdout"])
        self.assertNotIn("sk-1234567890abcdef", out["stdout"])
        self.assertIn("[REDACTED]", out["stdout"])

        # 3. PathGuard blocks escaping workspace
        with self.assertRaises(PermissionError):
            artifacts.execute_tool(
                self.root,
                "inspect-file",
                {"path": "../outside.txt"},
                path_guard=guard_ro_data,
            )

        # 4. Schema validation rejects missing required, bad types (incl bool as int), extra props
        for bad_args in (
            {},
            {"path": 123},
            {"path": "data/note.txt", "limit": True},
            {"path": "data/note.txt", "extra": 1},
        ):
            with self.assertRaises(ValueError, msg=str(bad_args)):
                artifacts.execute_tool(self.root, "inspect-file", bad_args)

        # 5. Tampered SHA-256 on disk is refused
        stored = Path(pub["path"])
        stored.chmod(stat.S_IWRITE)
        stored.write_text("print('tampered')\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            artifacts.execute_tool(self.root, "inspect-file", {"path": "data/note.txt"})

        # Restore original bytes, then mark stale -> refused
        stored.write_bytes(src.read_bytes())
        stored.chmod(stat.S_IREAD)
        artifacts.mark_stale(self.root, "inspect-file", "task:T1", reason="input changed")
        with self.assertRaises(ValueError):
            artifacts.execute_tool(self.root, "inspect-file", {"path": "data/note.txt"})

    def test_execute_tool_timeout_and_cancel(self) -> None:
        src = self._write_src("sleeper.py", "import time\ntime.sleep(10)\nprint('done')\n")
        artifacts.publish(self.root, "sleeper", src)
        artifacts.adopt(self.root, "sleeper")

        res = artifacts.execute_tool(self.root, "sleeper", {}, timeout=0.35)
        self.assertFalse(res["ok"])
        self.assertTrue(res["timed_out"])

        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        try:
            res2 = artifacts.execute_tool(self.root, "sleeper", {}, timeout=5.0, cancel=cancel)
        finally:
            timer.cancel()
        self.assertFalse(res2["ok"])
        self.assertFalse(res2["timed_out"])

    def test_cli_publish_verify_run(self) -> None:
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd")
        artifacts.register(sub)
        src = self._write_src(
            "echo.py",
            "import json, os\nargs = json.loads(os.environ['FOM_TOOL_ARGS'])\nprint(json.dumps({'echo': args.get('msg')}))\n",
        )
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(
            json.dumps(
                {
                    "title": "Echo",
                    "parameters": {"type": "object", "properties": {"msg": {"type": "string"}}, "required": ["msg"]},
                    "readonly": True,
                    "probes": [{"name": "p1", "args": {"msg": "hi"}, "expect_json": {"echo": "hi"}}],
                }
            ),
            encoding="utf-8",
        )

        def call(argv):
            a = parser.parse_args(["artifact"] + argv)
            a.root = self.root
            return a.func(a)

        pub = call(["publish", "echo-tool", str(src), "--tool-spec", f"@{spec_path}"])
        self.assertEqual(pub["version"], "v1")
        ver = call(["verify", "echo-tool"])
        self.assertTrue(ver["ok"])
        call(["adopt", "echo-tool"])
        run_res = call(["run", "echo-tool", "--args", '{"msg":"pong"}'])
        self.assertTrue(run_res["ok"])
        self.assertEqual(json.loads(run_res["stdout"])["echo"], "pong")

    def test_frozen_build_resolves_external_python(self) -> None:
        import sys
        from unittest.mock import patch

        real_py = sys.executable
        fake_exe = self.tmp / "fom.exe"
        fake_exe.write_bytes(b"exe")
        with (
            patch.object(artifacts.sys, "frozen", True, create=True),
            patch.object(artifacts.sys, "executable", str(fake_exe)),
            patch.dict(artifacts.os.environ, {"FOM_TOOL_PYTHON": real_py}, clear=False),
        ):
            cmd = artifacts._build_tool_cmd(self.tmp / "tool.py", "{}")
            self.assertEqual(Path(cmd[0]).resolve(), Path(real_py).resolve())

        with (
            patch.object(artifacts.sys, "frozen", True, create=True),
            patch.object(artifacts.sys, "executable", str(fake_exe)),
            patch.dict(artifacts.os.environ, {"FOM_TOOL_PYTHON": ""}, clear=False),
            patch.object(artifacts.shutil, "which", return_value=None),
            patch.object(artifacts.Path, "is_file", return_value=False),
        ):
            with self.assertRaises(RuntimeError):
                artifacts._build_tool_cmd(self.tmp / "tool.py", "{}")


class CatalogSyncAndRerankerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fom_cat_rerank_")
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "ws"
        (self.root / ".fom").mkdir(parents=True)
        self.src_dir = self.tmp / "src"
        self.src_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_adopt_rollback_stale_sync_catalog_db(self) -> None:
        s1 = self.src_dir / "tbl.py"
        s1.write_text("print('v1')\n", encoding="utf-8")
        spec1 = {
            "title": "表格探针 v1",
            "summary": "只读解析 Excel 表格结构",
            "when_to_use": "打开大 Excel 前先查看工作表",
            "keywords": "表格 excel xlsx 结构 探针",
        }
        artifacts.publish(self.root, "tbl-probe", s1, source_refs=["ref:1"], tool_spec=spec1)
        # Candidate alone is not synced into catalog.db
        self.assertFalse(any(r["name"] == "tbl-probe" for r in catalog.search_tools(self.root, "表格探针")))

        artifacts.adopt(self.root, "tbl-probe", version="v1")
        hits = catalog.search_tools(self.root, "表格探针")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["name"], "tbl-probe")
        self.assertEqual(hits[0]["kind"], "artifact")
        self.assertEqual(hits[0]["source"], "artifact:tbl-probe@v1")
        self.assertEqual(hits[0]["availability"]["status"], "artifact")
        self.assertTrue(hits[0]["availability"]["available"])

        # Publish & adopt v2 updates catalog entry
        s2 = self.src_dir / "tbl2.py"
        s2.write_text("print('v2')\n", encoding="utf-8")
        spec2 = {
            "title": "表格探针 v2",
            "summary": "新增合并单元格解析",
            "when_to_use": "处理复杂月报时使用",
            "keywords": "表格 excel 合并单元格 v2unique",
        }
        artifacts.publish(self.root, "tbl-probe", s2, source_refs=["ref:2"], tool_spec=spec2)
        artifacts.adopt(self.root, "tbl-probe", version="v2")
        hits2 = catalog.search_tools(self.root, "v2unique")
        self.assertEqual(hits2[0]["source"], "artifact:tbl-probe@v2")

        # Rollback restores v1 entry
        artifacts.rollback(self.root, "tbl-probe", to="v1")
        self.assertEqual(catalog.search_tools(self.root, "v2unique"), [])
        ins = catalog.inspect(self.root, "tbl-probe")
        self.assertEqual(ins["source"], "artifact:tbl-probe@v1")
        self.assertTrue(ins["enabled"])

        # Mark adopted v1 stale disables catalog entry immediately
        artifacts.mark_stale(self.root, "tbl-probe", "ref:1", reason="schema changed")
        self.assertFalse(any(r["name"] == "tbl-probe" for r in catalog.search_tools(self.root, "表格探针")))
        ins2 = catalog.inspect(self.root, "tbl-probe")
        self.assertFalse(ins2["enabled"])
        self.assertEqual(ins2["availability"]["status"], "stale")
        self.assertFalse(ins2["availability"]["available"])

    def test_catalog_register_accepts_artifact_kind(self) -> None:
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd")
        catalog.register(sub)
        args = parser.parse_args(
            ["register", "manual_art", "--kind", "artifact", "--summary", "manual artifact", "--command", "artifact:manual_art@v1"]
        )
        args.root = self.root
        out = args.func(args)
        self.assertEqual(out["kind"], "artifact")
        self.assertEqual(out["availability"]["status"], "artifact")

    def test_reranker_save_load_hot_reload_and_disable(self) -> None:
        catalog.register_tool(
            self.root,
            "tool_alpha",
            summary="general helper utility",
            when_to_use="when running checks",
            keywords="alpha check helper",
        )
        catalog.register_tool(
            self.root,
            "tool_beta",
            summary="general helper utility",
            when_to_use="when running checks",
            keywords="beta check helper",
        )
        self.assertIsNone(catalog.load_reranker(self.root))
        base = catalog.search_tools(self.root, "check helper", limit=5)
        self.assertEqual([r["name"] for r in base[:2]], ["tool_alpha", "tool_beta"])

        # Save overlay biasing tool_beta to rank first
        saved = catalog.save_reranker(
            self.root,
            {
                "enabled": True,
                "weights": [1.0, 0.5, 0.5, 0.2, 0.2, 0.3, 0.1],
                "biases": {"tool_beta": 5.0},
            },
        )
        self.assertEqual(saved["feature_names"], list(catalog.FEATURE_NAMES))
        loaded = catalog.load_reranker(self.root)
        self.assertIsNotNone(loaded)
        self.assertTrue(loaded["enabled"])

        # Immediately hot-reloaded without manual cache clear
        reranked = catalog.search_tools(self.root, "check helper", limit=5)
        self.assertEqual(reranked[0]["name"], "tool_beta")

        # Mutate reranker.json directly on disk and verify _snapshot_sig triggers hot reload
        time.sleep(0.02)
        rpath = self.root / ".fom" / "adaptation" / "reranker.json"
        saved["biases"] = {"tool_alpha": 8.0}
        rpath.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
        reloaded = catalog.search_tools(self.root, "check helper", limit=5)
        self.assertEqual(reloaded[0]["name"], "tool_alpha")

        # Extract feature sanity check
        feats = catalog.extract_tool_features(
            "alpha", catalog.inspect(self.root, "tool_alpha"), 1.0, 2.0, True
        )
        self.assertEqual(len(feats), 7)
        self.assertTrue(all(0.0 <= f <= 1.0 for f in feats))
        self.assertEqual(feats[0], 0.5)
        self.assertEqual(feats[1], 1.0)
        self.assertEqual(feats[6], 1.0)

        # Invalid reranker rejected
        with self.assertRaises(ValueError):
            catalog.save_reranker(self.root, {"weights": [1.0, 2.0]})

        # Disable restores default lexical order
        self.assertTrue(catalog.disable_reranker(self.root))
        self.assertFalse(catalog.load_reranker(self.root)["enabled"])
        after_disable = catalog.search_tools(self.root, "check helper", limit=5)
        self.assertEqual([r["name"] for r in after_disable[:2]], ["tool_alpha", "tool_beta"])


if __name__ == "__main__":
    unittest.main()
