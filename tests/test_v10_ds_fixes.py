"""Comprehensive tests for FoM v1.0 DS-1..DS-4 fixes and Checkpoint Diff Engine."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fom import catalog, policy, work
from fom.engine.context import SPILL_THRESHOLD_BYTES, ContextManager
from fom.engine.store import SessionStore
from fom.runtime.checkpoint import CheckpointManager
from fom.runtime.redact import (
    REDACTED,
    RedactionConfig,
    RedactionSession,
    _is_plausible_secret_value,
    redact_text,
    redact_tool_output,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestDS1RedactionPrecisionAndToolOutput(unittest.TestCase):
    def test_state_py_line_312_not_corrupted(self) -> None:
        state_path = REPO_ROOT / "fom" / "state.py"
        lines = state_path.read_text(encoding="utf-8").splitlines()
        line_312 = lines[311]
        self.assertIn("token: str) -> None:", line_312)

        self.assertEqual(redact_text(line_312), line_312)

        sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
        self.assertEqual(sess.redact_str(line_312), line_312)
        self.assertEqual(sess.redaction_count, 0)

        out, count = redact_tool_output(line_312)
        self.assertEqual(out, line_312)
        self.assertEqual(count, 0)

    def test_code_annotations_and_placeholders_preserved(self) -> None:
        samples = [
            'def fn(token: str) -> None: pass',
            'api_key: str = ""',
            'token: Optional[str] = None',
            'secret: dict[str, Any] = {}',
            'password: str | None = None',
            'token="<token>"',
            'api_key="..."',
            'password=""',
            'token="abc"',
            'api_key="short"',
            'secret="str"',
            'token=val',
            'Authorization: Bearer <token>',
        ]
        sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
        for sample in samples:
            self.assertEqual(redact_text(sample), sample, f"redact_text falsely redacted: {sample!r}")
            self.assertEqual(sess.redact_str(sample), sample, f"RedactionSession falsely redacted: {sample!r}")
        self.assertEqual(sess.redaction_count, 0)

    def test_is_plausible_secret_value_direct(self) -> None:
        self.assertFalse(_is_plausible_secret_value("str)", quoted=False, sep=":"))
        self.assertFalse(_is_plausible_secret_value("Optional[str", quoted=False, sep=":"))
        self.assertFalse(_is_plausible_secret_value("", quoted=True, sep="="))
        self.assertFalse(_is_plausible_secret_value("<token>", quoted=True, sep="="))
        self.assertFalse(_is_plausible_secret_value("...", quoted=True, sep="="))
        self.assertFalse(_is_plausible_secret_value("short", quoted=True, sep="="))
        self.assertFalse(_is_plausible_secret_value("abc", quoted=True, sep="="))
        self.assertTrue(_is_plausible_secret_value("sk-realSecret12345678", quoted=True, sep="="))
        self.assertTrue(_is_plausible_secret_value("hunter22", quoted=True, sep="="))
        self.assertTrue(_is_plausible_secret_value("deadbeef12345678cafe", quoted=False, sep=":"))
        self.assertTrue(_is_plausible_secret_value("dG9rZW5fMTIzNDU2Nzg5MA==", quoted=False, sep=":"))

    def test_real_secrets_still_redacted(self) -> None:
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA123456\n-----END RSA PRIVATE KEY-----"
        raw = (
            'token="sk-realSecret12345678" '
            'password="hunter22" '
            'api_key=sk-1234567890abcdef '
            'Authorization: Bearer realBearerToken98765 '
            'secret: deadbeef12345678cafe '
            'auth_token: dG9rZW5fMTIzNDU2Nzg5MA== '
            + pem
        )
        scrubbed = redact_text(raw)
        for leak in (
            "sk-realSecret12345678",
            "hunter22",
            "sk-1234567890abcdef",
            "realBearerToken98765",
            "deadbeef12345678cafe",
            "dG9rZW5fMTIzNDU2Nzg5MA==",
            "MIIEpAIBAAKCAQEA123456",
        ):
            self.assertNotIn(leak, scrubbed)
        self.assertIn(REDACTED, scrubbed)

        sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
        red = sess.redact_str(raw)
        for leak in (
            "sk-realSecret12345678",
            "hunter22",
            "sk-1234567890abcdef",
            "realBearerToken98765",
            "deadbeef12345678cafe",
            "dG9rZW5fMTIzNDU2Nzg5MA==",
            "MIIEpAIBAAKCAQEA123456",
        ):
            self.assertNotIn(leak, red)
        self.assertEqual(sess.restore_str(red), raw)

    def test_redact_tool_output_modes(self) -> None:
        raw = 'first token="sk-realSecret12345678" second password="hunter22"'

        # 1. Disabled via RedactionConfig(mode="off")
        out_off, cnt_off = redact_tool_output(raw, config=RedactionConfig(mode="off"))
        self.assertEqual(out_off, raw)
        self.assertEqual(cnt_off, 0)

        # 2. Disabled via dict {"enabled": False}
        out_dis, cnt_dis = redact_tool_output(raw, config={"enabled": False})
        self.assertEqual(out_dis, raw)
        self.assertEqual(cnt_dis, 0)

        # 3. Active reversible session
        sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
        out_rev, cnt_rev = redact_tool_output(raw, session=sess)
        self.assertEqual(cnt_rev, 2)
        self.assertIn("⟦FOM:SECRET:1⟧", out_rev)
        self.assertIn("⟦FOM:SECRET:2⟧", out_rev)
        self.assertEqual(sess.restore_str(out_rev), raw)

        # 4. Non-reversible / no session while enabled -> visible honest sequential markers
        out_mask, cnt_mask = redact_tool_output(raw)
        self.assertEqual(cnt_mask, 2)
        self.assertNotIn("sk-realSecret12345678", out_mask)
        self.assertNotIn("hunter22", out_mask)
        self.assertIn("[masked #1: SECRET]", out_mask)
        self.assertIn("[masked #2: SECRET]", out_mask)

        # 5. Non-reversible session explicitly passed
        nr_sess = RedactionSession(RedactionConfig(mode="secrets", reversible=False))
        out_nr, cnt_nr = redact_tool_output(raw, session=nr_sess)
        self.assertEqual(cnt_nr, 2)
        self.assertIn("[masked #1: SECRET]", out_nr)
        self.assertIn("[masked #2: SECRET]", out_nr)


class TestDS2OrphanReconciliationAndDoctor(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fom-v10-ds2-")
        self.root = Path(self._td.name).resolve()
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)
        self.user_toml = self.root / "user_policy.toml"

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_reconcile_orphans_dry_run_apply_idempotency_and_active_protection(self) -> None:
        with SessionStore(self.root) as store:
            # 1. Orphaned crashed session: session_start without run_end, dangling tool_start,
            #    and trailing assistant message with 2 tool_calls (1 closed, 1 unclosed).
            s_orphan = store.create_session(title="crashed", status="running")
            oid = s_orphan["id"]
            store.append_message(oid, "user", "run diagnostics")
            store.emit_event(oid, "session_start", {"model": "test"})
            store.append_message(
                oid,
                "assistant",
                "calling tools",
                tool_calls=[
                    {"id": "call_ok", "name": "shell", "arguments_json": "{}"},
                    {"id": "call_hang", "name": "shell", "arguments_json": "{}"},
                ],
            )
            store.emit_event(oid, "tool_start", {"call_id": "call_ok", "name": "shell"})
            store.append_message(oid, "tool", "done", tool_call_id="call_ok", tool_name="shell")
            store.emit_event(oid, "tool_end", {"call_id": "call_ok", "name": "shell", "ok": True})
            store.emit_event(oid, "tool_start", {"call_id": "call_hang", "name": "shell"})

            # 2. Active live session (must NOT be touched!)
            s_active = store.create_session(title="live", status="running")
            aid = s_active["id"]
            store.emit_event(aid, "session_start", {"model": "test"})
            store.emit_event(aid, "tool_start", {"call_id": "call_live", "name": "shell"})

            # 3. Clean finished session (must NOT be touched!)
            s_done = store.create_session(title="clean", status="done")
            did = s_done["id"]
            store.emit_event(did, "session_start", {"model": "test"})
            store.emit_event(did, "run_end", {"status": "done"})

            # Create matching .fom/runs/*.json files
            runs_dir = self.root / ".fom" / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)
            orphan_run_file = runs_dir / "run-orphan.json"
            active_run_file = runs_dir / "run-active.json"
            orphan_run_file.write_text(
                json.dumps({"run_id": "run-orphan", "session_id": oid, "status": "running"}),
                encoding="utf-8",
            )
            active_run_file.write_text(
                json.dumps({"run_id": "run-active", "session_id": aid, "status": "running"}),
                encoding="utf-8",
            )

            before_msg_count = len(store.get_all_messages(oid))

            # Dry run: apply=False must report issues without mutating DB or run files
            dry = store.reconcile_orphans(active_session_ids={aid}, apply=False)
            self.assertEqual(dry["orphaned_runs"], 1)
            self.assertEqual(dry["orphaned_tool_calls"], 1)
            self.assertEqual(dry["repaired"], 0)
            self.assertEqual(len(dry["details"]), 1)
            self.assertEqual(store.get_session(oid)["status"], "running")
            self.assertEqual(len(store.get_all_messages(oid)), before_msg_count)
            self.assertEqual(json.loads(orphan_run_file.read_text(encoding="utf-8"))["status"], "running")

            # Apply reconciliation
            res = store.reconcile_orphans(active_session_ids={aid}, apply=True)
            self.assertEqual(res["orphaned_runs"], 1)
            self.assertEqual(res["orphaned_tool_calls"], 1)
            self.assertEqual(res["repaired"], 1)

            # Session status is strictly "interrupted" (never "done" or "error")
            self.assertEqual(store.get_session(oid)["status"], "interrupted")
            self.assertEqual(store.get_session(aid)["status"], "running")
            self.assertEqual(store.get_session(did)["status"], "done")

            # History preserved + synthetic tool message appended
            all_msgs = store.get_all_messages(oid)
            self.assertEqual(len(all_msgs), before_msg_count + 1)
            synth = all_msgs[-1]
            self.assertEqual(synth["role"], "tool")
            self.assertEqual(synth["tool_call_id"], "call_hang")
            self.assertEqual(synth["content"], "[interrupted: orphan tool_call]")

            # tool_end(status="orphan") and run_end(status="interrupted") emitted
            evs = store.events_since(cursor=0, session_id=oid)
            tool_ends = [e for e in evs if e["type"] == "tool_end" and e["payload"].get("call_id") == "call_hang"]
            self.assertEqual(len(tool_ends), 1)
            self.assertEqual(tool_ends[0]["payload"]["status"], "orphan")
            run_ends = [e for e in evs if e["type"] == "run_end"]
            self.assertEqual(len(run_ends), 1)
            self.assertEqual(run_ends[0]["payload"]["status"], "interrupted")

            # Matching orphan run file marked interrupted; active run file still running
            self.assertEqual(json.loads(orphan_run_file.read_text(encoding="utf-8"))["status"], "interrupted")
            self.assertEqual(json.loads(active_run_file.read_text(encoding="utf-8"))["status"], "running")

            # Idempotent on second run
            again = store.reconcile_orphans(active_session_ids={aid}, apply=True)
            self.assertEqual(again["orphaned_runs"], 0)
            self.assertEqual(again["orphaned_tool_calls"], 0)
            self.assertEqual(again["repaired"], 0)

    def test_doctor_reports_orphans_read_only(self) -> None:
        args = argparse.Namespace(root=self.root, profile=None)
        with mock.patch.dict(os.environ, {"FOM_USER_CONFIG": str(self.user_toml)}):
            # Without sessions.sqlite3: clean and does NOT create DB
            d0 = policy.doctor(args)
            self.assertEqual(d0["orphan_runs"], 0)
            self.assertEqual(d0["orphan_tool_calls"], 0)
            self.assertEqual(d0["issues"], [])
            self.assertFalse((self.root / ".fom" / "sessions.sqlite3").exists())

            # Create an orphaned session
            with SessionStore(self.root) as store:
                s = store.create_session(title="orph", status="running")
                store.emit_event(s["id"], "session_start", {"model": "m"})
                store.emit_event(s["id"], "tool_start", {"call_id": "c1", "name": "shell"})
                sid = s["id"]

            d1 = policy.doctor(args)
            self.assertEqual(d1["orphan_runs"], 1)
            self.assertEqual(d1["orphan_tool_calls"], 1)
            self.assertTrue(len(d1["issues"]) >= 2)

            # Verify doctor was strictly read-only
            with SessionStore(self.root) as store:
                self.assertEqual(store.get_session(sid)["status"], "running")


class TestDS3SpillReadCapAndPruning(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fom-v10-ds3-")
        self.root = Path(self._td.name).resolve()
        self.ctx = ContextManager(self.root, store=None)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_read_spill_enforces_byte_cap_and_stays_below_spill_threshold(self) -> None:
        # 1. CJK payload (3 bytes/char) > 30 KB
        cjk_text = ("测试汉字数据行-0123456789\n") * 1200
        _preview, spill_path = self.ctx.spill_if_large("shell", cjk_text)
        self.assertIsNotNone(spill_path)
        assert spill_path is not None

        # Even with huge limit and huge max_bytes, cap <= 9600 and JSON wrapper < SPILL_THRESHOLD_BYTES
        page = self.ctx.read_spill(spill_path, offset=0, limit=65_536, max_bytes=50_000)
        self.assertIsInstance(page, dict)
        self.assertLessEqual(len(page["content"].encode("utf-8")), 9_600)
        wire_bytes = len(json.dumps(page, ensure_ascii=False).encode("utf-8"))
        self.assertLess(wire_bytes, SPILL_THRESHOLD_BYTES)
        self.assertTrue(page["truncated"])
        self.assertFalse(page["eof"])
        self.assertEqual(page["total_bytes"], Path(spill_path).stat().st_size)

        # Full pagination via next_offset reconstructs exact original text
        reconstructed = []
        off = 0
        pages = 0
        while True:
            p = self.ctx.read_spill(spill_path, offset=off, limit=8_192)
            self.assertLess(len(json.dumps(p, ensure_ascii=False).encode("utf-8")), SPILL_THRESHOLD_BYTES)
            reconstructed.append(p["content"])
            pages += 1
            if p["eof"]:
                self.assertFalse(p["truncated"])
                break
            self.assertGreater(p["next_offset"], off)
            off = p["next_offset"]
        self.assertEqual("".join(reconstructed), cjk_text)
        self.assertGreater(pages, 1)

        # raw=True returns raw str capped by min(max_bytes, 9600)
        raw_chunk = self.ctx.read_spill(spill_path, offset=0, limit=8_192, raw=True, max_bytes=128)
        self.assertIsInstance(raw_chunk, str)
        self.assertLessEqual(len(raw_chunk.encode("utf-8")), 128)

        # 2. Worst-case JSON-escaping expansion (\n and " double in JSON size!)
        esc_text = ('"\n\\') * 6000
        _p2, esc_path = self.ctx.spill_if_large("shell", esc_text)
        assert esc_path is not None
        esc_page = self.ctx.read_spill(esc_path, offset=0, limit=65_536, max_bytes=9_600)
        esc_wire = len(json.dumps(esc_page, ensure_ascii=False).encode("utf-8"))
        self.assertLess(esc_wire, SPILL_THRESHOLD_BYTES)

    def test_prune_spills_explicit_and_automatic(self) -> None:
        # Automatic pruning triggers when exceeding 64 spill files
        payload = "X" * (SPILL_THRESHOLD_BYTES + 100)
        paths = []
        for i in range(68):
            _prev, sp = self.ctx.spill_if_large("shell", f"{i:03d}-" + payload)
            assert sp is not None
            paths.append(sp)
        remaining = self.ctx.list_spills()
        self.assertLessEqual(len(remaining), 64)
        # Newest spill exists; oldest spill was pruned
        self.assertTrue(Path(paths[-1]).is_file())
        self.assertFalse(Path(paths[0]).is_file())

        # Explicit prune protects active_paths and enforces max_total_bytes
        protected_old = paths[5]  # still exists among remaining 64
        self.assertTrue(Path(protected_old).is_file())
        res = self.ctx.prune_spills(
            keep_recent_files=3,
            max_total_bytes=100_000,
            active_paths={protected_old},
        )
        self.assertGreater(res["deleted"], 0)
        self.assertTrue(Path(protected_old).is_file())
        self.assertLessEqual(res["remaining_files"], 3)
        self.assertLessEqual(res["remaining_bytes"], 100_000)

    def test_prune_spills_never_deletes_external_target_on_escape_or_symlink(self) -> None:
        outside_victim = self.root / "outside_victim.txt"
        outside_victim.write_text("precious external data", encoding="utf-8")
        self.ctx.spills_dir.mkdir(parents=True, exist_ok=True)
        in_spill = self.ctx.spills_dir / "legit-001.txt"
        in_spill.write_text("spill-data", encoding="utf-8")

        # 1. Mocked escape: a Path entry in spills_dir resolving outside spills_dir must be skipped
        fake_escape = self.ctx.spills_dir / "escaped.txt"
        fake_escape.write_text("stub", encoding="utf-8")
        orig_resolve = Path.resolve

        def _fake_resolve(path_obj: Path, strict: bool = False) -> Path:
            if path_obj.name == "escaped.txt":
                return outside_victim.resolve(strict=False)
            return orig_resolve(path_obj, strict=strict)

        with mock.patch.object(Path, "resolve", _fake_resolve):
            res = self.ctx.prune_spills(keep_recent_files=0, max_total_bytes=0)

        self.assertTrue(outside_victim.is_file(), "prune_spills must NEVER unlink outside .fom/spills/")
        self.assertEqual(outside_victim.read_text(encoding="utf-8"), "precious external data")
        self.assertFalse(in_spill.exists())
        self.assertEqual(res["deleted"], 1)

        # 2. Real symlink test if OS permits creating symlinks
        link_path = self.ctx.spills_dir / "sym_victim.txt"
        try:
            link_path.symlink_to(outside_victim)
        except OSError:
            pass
        else:
            self.ctx.prune_spills(keep_recent_files=0, max_total_bytes=0)
            self.assertTrue(outside_victim.is_file())
            self.assertEqual(outside_victim.read_text(encoding="utf-8"), "precious external data")


class TestDS4CatalogRelevanceAndNativePrompt(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fom-v10-ds4-")
        self.root = Path(self._td.name).resolve()
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_context_bundle_relevance_floor_and_no_zero_padding(self) -> None:
        # Empty query returns empty bundle
        self.assertEqual(
            catalog.context_bundle(self.root, ""),
            {"text": "", "injected_memory_ids": [], "matched_tool_ids": []},
        )

        m1 = catalog.remember(
            self.root, "偏好一：汇报用中文", scope="user", kind="preference", origin="user", key="p1"
        )
        m2 = catalog.remember(
            self.root, "偏好二：不要饼图", scope="user", kind="preference", origin="user", key="p2"
        )
        m_proj = catalog.remember(
            self.root,
            "本项目部署前必须先运行 Alembic 数据库迁移并备份 PostgreSQL 实例快照。" + ("说明" * 45),
            scope="project",
            kind="preference",
            origin="user",
            key="deploy_rule",
        )

        # Unrelated query MUST NOT pad with 0-score memories
        unrelated = catalog.context_bundle(self.root, "quantum_nonexistent_xyz")
        self.assertEqual(unrelated["injected_memory_ids"], [])
        self.assertEqual(unrelated["text"], "")

        # Query "汇报 图表" matches m1 (bigram "汇报") and m2 (short user pref CJK char "图"), NOT m_proj
        bundle = catalog.context_bundle(self.root, "汇报 图表")
        self.assertEqual(bundle["text"], catalog.context(self.root, "汇报 图表"))
        id1 = int(m1["id"].split(":")[1])
        id2 = int(m2["id"].split(":")[1])
        id_proj = int(m_proj["id"].split(":")[1])
        self.assertIn(id1, bundle["injected_memory_ids"])
        self.assertIn(id2, bundle["injected_memory_ids"])
        self.assertNotIn(id_proj, bundle["injected_memory_ids"])
        self.assertNotIn("Alembic", bundle["text"])

        # Longer project memory matches on real token/bigram ("Alembic 迁移")
        proj_bundle = catalog.context_bundle(self.root, "Alembic 迁移")
        self.assertIn(id_proj, proj_bundle["injected_memory_ids"])
        self.assertNotIn(id1, proj_bundle["injected_memory_ids"])
        self.assertNotIn(id2, proj_bundle["injected_memory_ids"])

    def test_record_memory_injections(self) -> None:
        m1 = catalog.remember(self.root, "偏好一：汇报用中文", scope="user", kind="preference", origin="user")
        m2 = catalog.remember(self.root, "偏好二：不要饼图", scope="user", kind="preference", origin="user")
        id1 = int(m1["id"].split(":")[1])
        id2 = int(m2["id"].split(":")[1])

        r1 = catalog.record_memory_injections(self.root, [id1, id2], run_id="run-1", session_id="sess-1")
        self.assertEqual(r1["recorded"], 2)
        self.assertEqual(r1["counts"], {id1: 1, id2: 1})

        r2 = catalog.record_memory_injections(self.root, [id1], run_id="run-2", session_id="sess-2")
        self.assertEqual(r2["recorded"], 1)
        self.assertEqual(r2["counts"], {id1: 2})

        # Verify persisted in catalog.db and close handle cleanly
        conn = sqlite3.connect(str(self.root / ".fom" / "catalog.db"))
        try:
            rows = dict(
                conn.execute("SELECT memory_id, injection_count FROM memory_injections").fetchall()
            )
            self.assertEqual(rows, {id1: 2, id2: 1})
            meta = conn.execute(
                "SELECT last_run_id, last_session_id, last_injected_at FROM memory_injections WHERE memory_id=?",
                (id1,),
            ).fetchone()
            self.assertEqual(meta[0], "run-2")
            self.assertEqual(meta[1], "sess-2")
            self.assertTrue(bool(meta[2]))
        finally:
            conn.close()

    def test_work_prompt_for_native_omits_cli_sql_boilerplate(self) -> None:
        cfg = policy.resolve(self.root)
        p_freehand = work.prompt_for(self.root, cfg, "Fix bug", context=False, host="freehand")
        self.assertIn("FoM CLI in project directory:", p_freehand)
        self.assertIn("db sql", p_freehand)

        p_native = work.prompt_for(self.root, cfg, "Fix bug", context=False, host="native")
        self.assertNotIn("FoM CLI in project directory:", p_native)
        self.assertNotIn("--help", p_native)
        self.assertNotIn("db sql", p_native)
        self.assertIn("Task: Fix bug", p_native)


class TestCheckpointDiffEngineAndRestoreFile(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fom-v10-cp-")
        self.root = Path(self._td.name).resolve()
        self.mgr = CheckpointManager(self.root)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _write(self, rel: str, content: str | bytes) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")
        return p

    def test_diff_details_workspace_and_checkpoint_to_checkpoint_and_truncation(self) -> None:
        self._write("mod.py", "line1\nline2\nline3\n")
        self._write("del.txt", "bye1\nbye2\n")
        self._write("same.txt", "unchanged\n")
        self._write("bin.dat", b"\x00\x01\x02\x03")
        cp1 = self.mgr.snapshot("base")

        self._write("mod.py", "line1\nline2-edited\nline3\nline4\n")
        (self.root / "del.txt").unlink()
        self._write("add.txt", "hello\nworld\n")
        self._write("bin.dat", b"\x00\x01\xff\xfe")
        cp2 = self.mgr.snapshot("target")

        # 1. Compare base vs current workspace
        d_ws = self.mgr.diff_details(cp1["id"])
        self.assertEqual(d_ws["base_checkpoint_id"], cp1["id"])
        self.assertIsNone(d_ws["target_checkpoint_id"])
        self.assertEqual(d_ws["file_count"], 4)
        by_path = {f["path"]: f for f in d_ws["files"]}
        self.assertEqual(by_path["mod.py"]["status"], "modified")
        self.assertEqual(by_path["mod.py"]["added"], 2)
        self.assertEqual(by_path["mod.py"]["removed"], 1)
        self.assertFalse(by_path["mod.py"]["binary"])
        self.assertIn("-line2", by_path["mod.py"]["diff"])
        self.assertIn("+line2-edited", by_path["mod.py"]["diff"])

        self.assertEqual(by_path["add.txt"]["status"], "added")
        self.assertEqual(by_path["add.txt"]["added"], 2)
        self.assertEqual(by_path["add.txt"]["removed"], 0)

        self.assertEqual(by_path["del.txt"]["status"], "deleted")
        self.assertEqual(by_path["del.txt"]["added"], 0)
        self.assertEqual(by_path["del.txt"]["removed"], 2)

        self.assertEqual(by_path["bin.dat"]["status"], "modified")
        self.assertTrue(by_path["bin.dat"]["binary"])

        self.assertEqual(d_ws["added"], 4)
        self.assertEqual(d_ws["removed"], 3)

        # 2. Compare base vs target checkpoint
        d_cp = self.mgr.diff_details(cp1["id"], cp2["id"])
        self.assertEqual(d_cp["target_checkpoint_id"], cp2["id"])
        self.assertEqual(d_cp["file_count"], 4)
        self.assertEqual(d_cp["added"], 4)
        self.assertEqual(d_cp["removed"], 3)

        # 3. max_diff_bytes cap
        d_cap = self.mgr.diff_details(cp1["id"], cp2["id"], max_diff_bytes=80)
        self.assertTrue(d_cap["truncated"])
        total_diff_bytes = sum(len(f["diff"].encode("utf-8")) for f in d_cap["files"])
        self.assertLessEqual(total_diff_bytes, 80)

    def test_restore_file_selective_and_rejects_traversal(self) -> None:
        self._write("a.txt", "orig-a")
        self._write("sub/b.txt", "orig-b")
        cp = self.mgr.snapshot("snap")

        self._write("a.txt", "changed-a")
        (self.root / "sub/b.txt").unlink()

        # Restore only sub/b.txt; a.txt stays changed
        res = self.mgr.restore_file(cp["id"], "sub/b.txt")
        self.assertTrue(res["restored"])
        self.assertEqual(res["path"], "sub/b.txt")
        self.assertEqual((self.root / "sub/b.txt").read_text(encoding="utf-8"), "orig-b")
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "changed-a")

        # Reject path traversal, absolute paths, excluded paths, and missing files
        for bad in ("../outside.txt", "sub/../../outside.txt", str(self.root / "a.txt"), ".fom/config.toml", ""):
            with self.assertRaises(ValueError):
                self.mgr.restore_file(cp["id"], bad)
        with self.assertRaises(FileNotFoundError):
            self.mgr.restore_file(cp["id"], "does_not_exist.txt")

    def test_restore_file_rejects_junction_and_symlink_components(self) -> None:
        self._write("sub/target.txt", "orig-target")
        self._write("other/target.txt", "precious-other")
        cp = self.mgr.snapshot("before-junction")

        # Replace sub/ with a Windows directory junction (or POSIX symlink) pointing to other/
        shutil.rmtree(self.root / "sub")
        sub_path = self.root / "sub"
        other_path = self.root / "other"
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(sub_path), str(other_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {proc.stderr}")
        else:
            sub_path.symlink_to(other_path)

        try:
            with self.assertRaises(ValueError):
                self.mgr.restore_file(cp["id"], "sub/target.txt")
            # other/target.txt MUST remain untouched!
            self.assertEqual((other_path / "target.txt").read_text(encoding="utf-8"), "precious-other")
        finally:
            if os.name == "nt" and sub_path.exists():
                subprocess.run(["cmd", "/c", "rmdir", str(sub_path)], capture_output=True, check=False)
            elif sub_path.is_symlink():
                sub_path.unlink()


if __name__ == "__main__":
    unittest.main()
