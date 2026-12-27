"""Unit tests for FoM v0.8 proprioception store, session sensor, and hook reflexes."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from fom.engine.hooks import HookManager
from fom.protocol import (
    ProprioceptionStore,
    ReflexRegistry,
    SessionSensor,
    TrustLevel,
    classify_steering_scope,
)
from fom.protocol.proprioception import SIGNAL_TYPES
from fom.protocol.reflexes import _validate_safe_regex


class TestClassifySteeringScope(unittest.TestCase):
    def test_zh_and_en_once_cues(self) -> None:
        for text in (
            "这次先跳过测试",
            "本次直接输出 JSON",
            "本轮不要调用 shell",
            "暂时用旧接口",
            "skip checks just this time",
            "Use CSV for now",
        ):
            with self.subTest(text=text):
                self.assertEqual(classify_steering_scope(text), "once")

    def test_zh_and_en_persistent_cues(self) -> None:
        for text in (
            "以后都用 UTF-8",
            "始终先查目录",
            "每次修改后跑单测",
            "在这台电脑上默认用 py",
            "记住这个表头规则",
            "Always format with 2 spaces",
            "From now on return absolute paths",
        ):
            with self.subTest(text=text):
                self.assertEqual(classify_steering_scope(text), "persistent")

    def test_ambiguous(self) -> None:
        for text in ("把输出改短一点", "换个方式", "make it cleaner", ""):
            with self.subTest(text=text):
                self.assertEqual(classify_steering_scope(text), "ambiguous")

    def test_once_beats_persistent_when_both_present(self) -> None:
        self.assertEqual(classify_steering_scope("以后先不管，这次暂时跳过"), "once")
        self.assertEqual(classify_steering_scope("Always verify, but skip for now"), "once")


class TestProprioceptionStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = ProprioceptionStore(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_secret_redaction_and_truncation_in_signals_and_stats(self) -> None:
        secret_key = "sk-1234567890abcdefghijklmnop"
        long_msg = f"Bearer mysecretjwt.token.val api_key={secret_key} " + ("x" * 500)
        rec = self.store.record_signal(
            "exec_failure",
            session_id="s1",
            origin="tool",
            payload={
                "limb_id": "shell",
                "error": long_msg,
                "nested": {
                    "password": "super-secret-password",
                    "items": [f"token=abcdef123456 {secret_key}" + ("y" * 400)],
                },
            },
        )
        self.assertTrue(rec["id"].startswith("sig-"))
        self.assertEqual(rec["trust_level"], int(TrustLevel.EXTERNAL_DATA))
        self.assertNotIn(secret_key, rec["payload"]["error"])
        self.assertIn("[REDACTED]", rec["payload"]["error"])
        self.assertLessEqual(len(rec["payload"]["error"]), 300)
        self.assertEqual(rec["payload"]["nested"]["password"], "[REDACTED]")
        nested_item = rec["payload"]["nested"]["items"][0]
        self.assertNotIn(secret_key, nested_item)
        self.assertLessEqual(len(nested_item), 300)

        # Verify persisted JSONL does not leak raw secret.
        raw_jsonl = self.store.signals_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_key, raw_jsonl)
        self.assertNotIn("super-secret-password", raw_jsonl)

        # Tool stats redaction and <= 160 char truncation.
        stat = self.store.record_tool_outcome(
            "shell",
            ok=False,
            duration_ms=42.5,
            spilled=True,
            error=long_msg,
        )
        self.assertEqual(stat["calls"], 1)
        self.assertEqual(stat["failures"], 1)
        self.assertEqual(stat["successes"], 0)
        self.assertEqual(stat["spills"], 1)
        self.assertEqual(stat["success_rate"], 0.0)
        self.assertNotIn(secret_key, stat["last_error"])
        self.assertIn("[REDACTED]", stat["last_error"])
        self.assertLessEqual(len(stat["last_error"]), 160)

        raw_stats = self.store.stats_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_key, raw_stats)

    def test_invalid_signal_type_and_corrupt_lines(self) -> None:
        with self.assertRaises(ValueError):
            self.store.record_signal("not_a_real_signal")

        self.store.signals_path.parent.mkdir(parents=True, exist_ok=True)
        with self.store.signals_path.open("w", encoding="utf-8") as fh:
            fh.write("{corrupt json line\n")
            fh.write(json.dumps({"id": "bad", "signal_type": "unknown"}) + "\n")
        self.store.record_signal("discover_miss", session_id="s1", payload={"query": "excel"})
        rows = self.store.list_signals()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["signal_type"], "discover_miss")
        self.assertEqual(set(SIGNAL_TYPES), {
            "discover_miss",
            "discover_reformulation",
            "exec_failure",
            "exec_recovery",
            "spill_churn",
            "repeated_inline_script",
            "user_steering",
            "approval_denied",
            "checkpoint_rollback",
        })

    def test_cluster_session_deduplication(self) -> None:
        # 5 retries in 1 session -> independent_sessions == 1
        for _ in range(5):
            self.store.record_signal(
                "discover_miss",
                session_id="sess-A",
                origin="tool",
                payload={"query": "Excel  Outline"},
            )
        # Empty session_id retries all map to a single "__anon__" bucket
        for _ in range(3):
            self.store.record_signal(
                "exec_failure",
                session_id="",
                origin="tool",
                payload={"limb_id": "bash"},
            )
        # 3 independent sessions for another friction
        for sid in ("s1", "s2", "s3"):
            self.store.record_signal(
                "spill_churn",
                session_id=sid,
                origin="tool",
                payload={"limb_id": "read_file", "extensions": [".xlsx"]},
            )
        # Single explicit user steering signal must survive min_sessions=3
        self.store.record_signal(
            "user_steering",
            session_id="s9",
            origin="user",
            payload={"scope": "persistent", "text": "以后都用中文回复"},
        )

        all_clusters = self.store.cluster_frictions(min_sessions=1)
        by_type = {(c["signal_type"], c["key"]): c for c in all_clusters}
        self.assertEqual(by_type[("discover_miss", "excel outline")]["raw_count"], 5)
        self.assertEqual(by_type[("discover_miss", "excel outline")]["independent_sessions"], 1)
        self.assertEqual(len(by_type[("discover_miss", "excel outline")]["samples"]), 3)
        self.assertEqual(by_type[("exec_failure", "bash")]["independent_sessions"], 1)
        self.assertEqual(by_type[("spill_churn", "read_file|.xlsx")]["independent_sessions"], 3)

        # Sorting: explicit user steering first, then independent_sessions desc
        self.assertEqual(all_clusters[0]["signal_type"], "user_steering")
        self.assertTrue(all_clusters[0]["has_explicit_user_signal"])
        self.assertEqual(all_clusters[1]["signal_type"], "spill_churn")

        # Filtering min_sessions=2 keeps spill_churn (3) + user_steering (explicit)
        filtered = self.store.cluster_frictions(min_sessions=2)
        self.assertEqual(len(filtered), 2)
        self.assertEqual(filtered[0]["signal_type"], "user_steering")
        self.assertEqual(filtered[1]["signal_type"], "spill_churn")

    def test_concurrent_tool_outcome_updates(self) -> None:
        errors: list[Exception] = []

        def worker() -> None:
            try:
                for _ in range(15):
                    self.store.record_tool_outcome("limb_a", ok=True, duration_ms=10.0)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        stats = self.store.get_tool_stats()
        self.assertEqual(stats["limb_a"]["calls"], 60)
        self.assertEqual(stats["limb_a"]["successes"], 60)
        self.assertEqual(stats["limb_a"]["success_rate"], 1.0)


class TestSessionSensor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = ProprioceptionStore(self.root)
        self.sensor = SessionSensor(self.store, session_id="sess-1", enabled=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_discover_miss_then_reformulation(self) -> None:
        self.sensor.observe_discover("xlsx hidden sheet", "tool", [])
        self.sensor.observe_discover(
            "excel structure",
            "tool",
            [{"name": "table_outline"}, {"id": "sheet_info"}],
        )
        sigs = self.store.list_signals()
        self.assertEqual([s["signal_type"] for s in sigs], ["discover_miss", "discover_reformulation"])
        reform = sigs[1]["payload"]
        self.assertEqual(reform["initial_query"], "xlsx hidden sheet")
        self.assertEqual(reform["recovered_query"], "excel structure")
        self.assertEqual(reform["recovered_items"], ["table_outline", "sheet_info"])

    def test_exec_failure_then_recovery_and_spill_and_inline(self) -> None:
        self.sensor.observe_tool_result(
            "shell",
            ok=False,
            duration_ms=20.0,
            error="ModuleNotFoundError: openpyxl",
            preview="data.xlsx",
            command="python -c 'import openpyxl'",
        )
        self.sensor.observe_tool_result(
            "read_file",
            ok=True,
            duration_ms=35.0,
            spilled=True,
            preview="dump.jsonl report.csv",
            command="pwsh -Command \"Get-Content dump.jsonl\"",
        )
        types = [s["signal_type"] for s in self.store.list_signals()]
        self.assertIn("exec_failure", types)
        self.assertIn("exec_recovery", types)
        self.assertIn("spill_churn", types)
        self.assertIn("repeated_inline_script", types)

        inline = self.store.list_signals(signal_type="repeated_inline_script")[0]
        self.assertEqual(inline["payload"]["count"], 2)
        self.assertEqual(inline["payload"]["extensions"], [".csv", ".jsonl", ".xlsx"])

        spill = self.store.list_signals(signal_type="spill_churn")[0]
        self.assertEqual(spill["payload"]["extensions"], [".csv", ".jsonl"])

        recovery = self.store.list_signals(signal_type="exec_recovery")[0]
        self.assertEqual(recovery["payload"]["failed_limb"], "shell")
        self.assertEqual(recovery["payload"]["recovered_limb"], "read_file")

    def test_steering_approval_denied_and_rollback(self) -> None:
        self.sensor.observe_tool_result("shell", ok=True, duration_ms=5.0)
        self.sensor.observe_tool_result("edit_file", ok=True, duration_ms=8.0)
        self.sensor.observe_steering("记住这个格式", turn=3)
        self.sensor.observe_approval_denied("shell", "rm -rf /tmp/demo")
        self.sensor.observe_rollback("chk-42")

        steering = self.store.list_signals(signal_type="user_steering")[0]
        self.assertEqual(steering["origin"], "user")
        self.assertEqual(steering["trust_level"], int(TrustLevel.USER_EXPLICIT))
        self.assertEqual(steering["payload"]["scope"], "persistent")
        self.assertEqual(steering["payload"]["turn"], 3)

        denied = self.store.list_signals(signal_type="approval_denied")[0]
        self.assertEqual(denied["origin"], "user")
        self.assertEqual(denied["payload"]["tool_name"], "shell")

        rb = self.store.list_signals(signal_type="checkpoint_rollback")[0]
        self.assertEqual(rb["origin"], "system")
        self.assertEqual(rb["payload"]["checkpoint_id"], "chk-42")
        self.assertEqual(rb["payload"]["limb_ids"], ["shell", "edit_file"])

        stats = self.store.get_tool_stats()
        self.assertEqual(stats["shell"]["rollbacks_after_use"], 1)
        self.assertEqual(stats["edit_file"]["rollbacks_after_use"], 1)

    def test_disabled_sensor_is_noop(self) -> None:
        off = SessionSensor(self.store, session_id="sess-off", enabled=False)
        off.observe_discover("missing", "tool", [])
        off.observe_tool_result("shell", ok=False, duration_ms=10.0, spilled=True, command="python -c 1")
        off.observe_steering("以后这样")
        off.observe_approval_denied("shell", "ls")
        off.observe_rollback("chk-1")
        self.assertEqual(self.store.list_signals(), [])
        self.assertEqual(self.store.get_tool_stats(), {})


class TestReflexRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.reg = ReflexRegistry(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_redos_validation(self) -> None:
        for bad in (
            "",
            "a" * 201,
            r"(a+)+",
            r"(a*)*",
            r"(a+)*",
            r"(a+)+?",
            r"(a+)?",
            r"(a{1,5})+",
            r"a++",
            r"a**",
            r"a+*",
            r"a*+",
            r"[unclosed",
        ):
            with self.subTest(pattern=bad):
                with self.assertRaises(ValueError):
                    _validate_safe_regex(bad)

        # Safe patterns should compile cleanly.
        for good in (r"rm\s+-rf", r"https?://\S+", r"foo.*?bar", r"(?:csv|xlsx)$", r"\[a+\]"):
            with self.subTest(pattern=good):
                self.assertIsNotNone(_validate_safe_regex(good))

        with self.assertRaises(ValueError):
            self.reg.add_reflex(
                title="bad regex",
                event="PreToolUse",
                match={"tool": "shell", "arg_field": "command", "regex": "(a+)+$"},
                effect="advisory_note",
                message="nope",
                origin="user",
            )

    def test_trust_lattice_guards(self) -> None:
        for origin in ("external", "web", "document", "tool", "log"):
            with self.subTest(origin=origin):
                with self.assertRaises(PermissionError):
                    self.reg.add_reflex(
                        title="untrusted",
                        event="PostToolUse",
                        match={"tool": "shell"},
                        effect="advisory_note",
                        message="injected",
                        origin=origin,
                    )

        # Tainted even with USER origin must be blocked.
        with self.assertRaises(PermissionError):
            self.reg.add_reflex(
                title="tainted user",
                event="PreToolUse",
                match={"tool": "shell"},
                effect="block_with_hint",
                message="nope",
                origin="user",
                tainted=True,
            )

        # MODEL_INFERRED: advisory_note allowed, block_with_hint denied.
        adv = self.reg.add_reflex(
            title="model hint",
            event="PostToolUse",
            match={"tool": "shell", "ok": False},
            effect="advisory_note",
            message="try utf-8 encoding",
            origin="model",
        )
        self.assertEqual(adv["trust_level"], int(TrustLevel.MODEL_INFERRED))

        with self.assertRaises(PermissionError):
            self.reg.add_reflex(
                title="model block",
                event="PreToolUse",
                match={"tool": "shell"},
                effect="block_with_hint",
                message="cannot block",
                origin="model",
            )

        # LOCAL_VERIFIED can register block_with_hint.
        blk = self.reg.add_reflex(
            title="verified block",
            event="PreToolUse",
            match={"tool": "shell", "arg_field": "command", "contains": "drop table"},
            effect="block_with_hint",
            message="confirm destructive SQL first",
            origin="verified",
        )
        self.assertEqual(blk["trust_level"], int(TrustLevel.LOCAL_VERIFIED))

    def test_attach_to_real_hook_manager_events(self) -> None:
        pre = self.reg.add_reflex(
            reflex_id="rfx-pre-block",
            title="Block recursive force delete",
            event="PreToolUse",
            match={"tool": "shell", "arg_field": "command", "regex": r"rm\s+-rf"},
            effect="block_with_hint",
            message="Use trash or narrow target path",
            origin="user",
        )
        post = self.reg.add_reflex(
            reflex_id="rfx-post-note",
            title="Hint on encoding error",
            event="PostToolUse",
            match={"tool": "shell", "ok": False, "output_contains": "unicodedecodeerror"},
            effect="advisory_note",
            message="Pass encoding='utf-8'",
            origin="model",
        )
        stop = self.reg.add_reflex(
            reflex_id="rfx-stop-verify",
            title="Require verification mention",
            event="Stop",
            match={"text_not_contains": "verified", "text_regex": r"(?i)done|complete"},
            effect="block_with_hint",
            message="Include verification summary before stopping",
            origin="verified",
        )

        hooks = HookManager()
        attached = self.reg.attach_to_hooks(hooks)
        self.assertEqual(attached, 3)

        # PreToolUse block
        r1 = hooks.run("PreToolUse", {"name": "shell", "arguments": {"command": "rm -rf build"}})
        self.assertTrue(r1.blocked)
        self.assertIn(f"[reflex:{pre['id']}]", r1.reason or "")

        # PreToolUse non-matching command passes
        r1_ok = hooks.run("PreToolUse", {"name": "shell", "arguments": {"command": "ls -la"}})
        self.assertFalse(r1_ok.blocked)

        # PostToolUse advisory_note appends once (idempotent if already present)
        r2 = hooks.run(
            "PostToolUse",
            {"name": "shell", "ok": False, "output": "UnicodeDecodeError: gbk"},
        )
        self.assertFalse(r2.blocked)
        expected_note = f"[reflex:{post['id']} origin=model] Pass encoding='utf-8'"
        self.assertIn(expected_note, r2.payload["output"])

        r2_dup = hooks.run(
            "PostToolUse",
            {"name": "shell", "ok": False, "output": r2.payload["output"]},
        )
        self.assertEqual(r2_dup.payload["output"].count(expected_note), 1)

        # Stop block when missing 'verified'
        r3 = hooks.run("Stop", {"text": "Task is done."})
        self.assertTrue(r3.blocked)
        self.assertIn(f"[reflex:{stop['id']}]", r3.reason or "")

        r3_ok = hooks.run("Stop", {"text": "Task is done and verified."})
        self.assertFalse(r3_ok.blocked)

        # Fire counters persisted.
        by_id = {r["id"]: r for r in self.reg.list_reflexes()}
        self.assertEqual(by_id[pre["id"]]["fires"], 1)
        self.assertEqual(by_id[post["id"]]["fires"], 1)
        self.assertEqual(by_id[stop["id"]]["fires"], 1)

    def test_toggle_and_remove(self) -> None:
        rec = self.reg.add_reflex(
            reflex_id="rfx-toggle",
            title="Toggle me",
            event="PreToolUse",
            match={"tool": "shell", "contains": "echo"},
            effect="block_with_hint",
            message="blocked",
            origin="user",
        )
        self.assertEqual(len(self.reg.list_reflexes(active_only=True)), 1)

        disabled = self.reg.set_enabled(rec["id"], False)
        self.assertFalse(disabled["enabled"])
        self.assertEqual(len(self.reg.list_reflexes(active_only=True)), 0)

        hooks = HookManager()
        self.assertEqual(self.reg.attach_to_hooks(hooks), 0)

        removed = self.reg.remove_reflex(rec["id"])
        self.assertEqual(removed["id"], rec["id"])
        self.assertEqual(self.reg.list_reflexes(), [])

        with self.assertRaises(KeyError):
            self.reg.set_enabled("missing-id", True)
        with self.assertRaises(KeyError):
            self.reg.remove_reflex("missing-id")


if __name__ == "__main__":
    unittest.main()
