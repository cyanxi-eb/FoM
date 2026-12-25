import ctypes
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from fom.runtime import (
    BudgetExceededError,
    BudgetTracker,
    CheckpointManager,
    DoomLoopDetector,
    DoomLoopError,
    JobObjectHandle,
    PathGuard,
    REDACTED,
    attach_subprocess,
    compute_cost_usd,
    create_job,
    is_local_model,
    redact_obj,
    redact_text,
)
from fom.runtime import job_object


def _pid_alive_windows(pid: int) -> bool:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    k32.GetExitCodeProcess.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    if not h:
        return False
    try:
        code = ctypes.c_uint32()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive_windows(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive_windows(pid)


class TestJobObject(unittest.TestCase):
    def test_non_windows_returns_none(self):
        with mock.patch.object(job_object.os, "name", "posix"):
            self.assertIsNone(create_job())
            self.assertIsNone(attach_subprocess(object()))

    def test_invalid_memory_mb_rejected(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        with self.assertRaises(ValueError):
            create_job(memory_mb=0)
        with self.assertRaises(ValueError):
            create_job(memory_mb=-5)
        with self.assertRaises(ValueError):
            create_job(memory_mb=True)

    def test_fake_object_does_not_open_unrelated_pid(self):
        if os.name != "nt":
            self.skipTest("Windows only")

        class FakeProc:
            pid = os.getpid()

        self.assertIsNone(attach_subprocess(FakeProc()))

    def test_context_manager_and_idempotent_close(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        job = create_job(memory_mb=512, kill_on_close=True)
        self.assertIsInstance(job, JobObjectHandle)
        assert job is not None
        with job as ctx:
            self.assertIs(ctx, job)
            self.assertFalse(job.closed)
        self.assertTrue(job.closed)
        job.close()
        self.assertTrue(job.closed)
        self.assertFalse(job.assign(os.getpid()))

    def test_real_child_and_grandchild_killed_on_close(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        child_code = textwrap.dedent(
            """
            import subprocess, sys, time
            gc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            print(gc.pid, flush=True)
            time.sleep(60)
            """
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        job = None
        gc_pid = None
        try:
            job = create_job(kill_on_close=True)
            self.assertIsNotNone(job, "CreateJobObjectW returned None")
            assert job is not None
            assigned = job.assign(proc)
            if not assigned:
                self.fail(
                    f"AssignProcessToJobObject failed in this environment: winerror={job.last_error}"
                )
            line = proc.stdout.readline().strip()
            self.assertTrue(line.isdigit(), f"Expected grandchild PID, got {line!r}")
            gc_pid = int(line)
            self.assertTrue(_pid_alive_windows(proc.pid))
            self.assertTrue(_pid_alive_windows(gc_pid))

            # Closing the job object handle must terminate both child and grandchild.
            job.close()
            self.assertTrue(_wait_dead(proc.pid, timeout=5.0), "Child survived job close")
            self.assertTrue(_wait_dead(gc_pid, timeout=5.0), "Grandchild survived job close")
        finally:
            if job is not None:
                job.close()
            if proc.poll() is None:
                proc.kill()
            if gc_pid is not None and _pid_alive_windows(gc_pid):
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(gc_pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            for s in (proc.stdout, proc.stderr):
                if s is not None:
                    s.close()
            proc.wait(timeout=5)


class TestCheckpointManager(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.mgr = CheckpointManager(self.root)

    def _write(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_snapshot_excludes_ignored_dirs_and_deduplicates(self):
        self._write("a.txt", "same-content")
        self._write("sub/b.txt", "same-content")
        self._write(".git/HEAD", "ref: refs/heads/main")
        self._write(".fom/state.json", "{}")
        self._write("releases/v1/app.exe", "bin")
        self._write("__pycache__/x.pyc", "pyc")
        self._write("node_modules/pkg/index.js", "js")
        self._write("dist/out.js", "out")
        self._write("build/tmp.o", "o")

        snap = self.mgr.snapshot("initial")
        self.assertEqual(snap["file_count"], 2)
        self.assertEqual(snap["total_bytes"], len("same-content") * 2)
        self.assertEqual(snap["label"], "initial")
        objects = list(self.mgr.objects_dir.iterdir())
        self.assertEqual(len(objects), 1)
        listed = self.mgr.list_checkpoints()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], snap["id"])

    def test_diff_and_rollback(self):
        self._write("keep.txt", "k")
        self._write("mod.txt", "v1")
        self._write("del.txt", "bye")
        fom_marker = self._write(".fom/history.log", "do-not-touch")

        snap = self.mgr.snapshot("before")
        self._write("mod.txt", "v2-changed")
        (self.root / "del.txt").unlink()
        self._write("added/new.txt", "new")

        diff = self.mgr.diff(snap["id"])
        self.assertEqual(
            diff,
            {
                "id": snap["id"],
                "added": ["added/new.txt"],
                "modified": ["mod.txt"],
                "deleted": ["del.txt"],
            },
        )

        res = self.mgr.rollback(snap["id"])
        self.assertEqual(res["restored"], ["del.txt", "mod.txt"])
        self.assertEqual(res["removed"], ["added/new.txt"])
        self.assertEqual(res["skipped"], [])
        self.assertEqual((self.root / "mod.txt").read_text(encoding="utf-8"), "v1")
        self.assertEqual((self.root / "del.txt").read_text(encoding="utf-8"), "bye")
        self.assertFalse((self.root / "added/new.txt").exists())
        self.assertEqual(fom_marker.read_text(encoding="utf-8"), "do-not-touch")
        self.assertEqual(
            self.mgr.diff(snap["id"]),
            {"id": snap["id"], "added": [], "modified": [], "deleted": []},
        )

    def test_scoped_snapshot_only_touches_scope(self):
        self._write("src/a.py", "print(1)")
        self._write("notes.md", "outside")
        snap = self.mgr.snapshot("src-only", paths=["src"])
        self._write("src/a.py", "print(2)")
        self._write("src/b.py", "print(3)")
        self._write("notes.md", "outside-modified")
        self._write("other.txt", "outside-new")

        diff = self.mgr.diff(snap["id"])
        self.assertEqual(diff["added"], ["src/b.py"])
        self.assertEqual(diff["modified"], ["src/a.py"])
        self.assertEqual(diff["deleted"], [])

        res = self.mgr.rollback(snap["id"])
        self.assertEqual(res["restored"], ["src/a.py"])
        self.assertEqual(res["removed"], ["src/b.py"])
        self.assertEqual((self.root / "notes.md").read_text(encoding="utf-8"), "outside-modified")
        self.assertTrue((self.root / "other.txt").exists())

    def test_corrupt_object_skipped_and_bad_id_rejected(self):
        self._write("a.txt", "hello")
        snap = self.mgr.snapshot("s")
        self._write("a.txt", "corrupted-workspace")
        for obj in self.mgr.objects_dir.iterdir():
            obj.write_bytes(b"tampered")
        res = self.mgr.rollback(snap["id"])
        self.assertEqual(res["skipped"], ["a.txt"])
        self.assertEqual(res["restored"], [])
        with self.assertRaises(ValueError):
            self.mgr.diff("../evil")
        with self.assertRaises(FileNotFoundError):
            self.mgr.diff("nonexistent-cp")

    def test_side_effects_journal(self):
        self.mgr.record_side_effect("http_post", "https://example.com/a", False, "sent")
        self.mgr.record_side_effect("git_push", "origin/main", False, "pushed")
        self.mgr.record_side_effect("file_write", "a.txt", True, "local")
        recent = self.mgr.list_side_effects(limit=2)
        self.assertEqual(len(recent), 2)
        self.assertEqual([e["kind"] for e in recent], ["git_push", "file_write"])
        self.assertEqual(self.mgr.list_side_effects(limit=0), [])


class TestBudgetAndLoop(unittest.TestCase):
    def test_compute_cost_usd_deducts_cached_tokens(self):
        usage = {
            "input_tokens": 1000,
            "cached_tokens": 600,
            "cache_write_tokens": 100,
            "output_tokens": 200,
        }
        pricing = {
            "prompt": "0.00001",
            "completion": "0.00003",
            "input_cache_read": "0.000001",
            "input_cache_write": "0.0000125",
        }
        # uncached = 1000 - 600 - 100 = 300
        expected = 300 * 1e-5 + 600 * 1e-6 + 100 * 1.25e-5 + 200 * 3e-5
        self.assertAlmostEqual(compute_cost_usd(usage, pricing), expected, places=12)

    def test_compute_cost_usd_missing_pricing_returns_none(self):
        usage = {"input_tokens": 100, "cached_tokens": 50, "output_tokens": 20}
        self.assertIsNone(compute_cost_usd(usage, None))
        self.assertIsNone(compute_cost_usd(None, {"prompt": 1e-6, "completion": 2e-6}))
        self.assertIsNone(compute_cost_usd(usage, {"prompt": 1e-6}))
        # Missing cache_read pricing when cached_tokens > 0 must return None honestly.
        self.assertIsNone(compute_cost_usd(usage, {"prompt": 1e-6, "completion": 2e-6}))
        # Zero cached_tokens works without cache pricing.
        usage_no_cache = {"input_tokens": 100, "cached_tokens": 0, "output_tokens": 20}
        self.assertAlmostEqual(
            compute_cost_usd(usage_no_cache, {"prompt": 1e-6, "completion": 2e-6}),
            140e-6,
            places=12,
        )

    def test_budget_tracker_limits(self):
        now = [100.0]
        tracker = BudgetTracker(
            max_usd=0.05,
            max_tokens=500,
            max_seconds=10.0,
            _clock=lambda: now[0],
        )
        pricing = {"prompt": 1e-4, "completion": 1e-4}
        st = tracker.record({"input_tokens": 100, "output_tokens": 50}, pricing)
        self.assertEqual(st["total_tokens"], 150)
        self.assertAlmostEqual(st["spent_usd"], 0.015, places=9)
        self.assertTrue(st["cost_known"])

        # Token limit exceeded
        with self.assertRaises(BudgetExceededError) as ctx:
            tracker.record({"input_tokens": 300, "output_tokens": 100}, pricing)
        self.assertEqual(ctx.exception.reason, "tokens")

        # USD limit exceeded
        usd_tracker = BudgetTracker(max_usd=0.01, _clock=lambda: now[0])
        with self.assertRaises(BudgetExceededError) as ctx2:
            usd_tracker.record({"input_tokens": 100, "output_tokens": 50}, pricing)
        self.assertEqual(ctx2.exception.reason, "usd")

        # Wall-clock limit exceeded
        now[0] = 111.0
        with self.assertRaises(BudgetExceededError) as ctx3:
            tracker.check()
        self.assertEqual(ctx3.exception.reason, "seconds")

        # Unknown cost flips cost_known to False
        unknown = BudgetTracker()
        st2 = unknown.record({"input_tokens": 10, "output_tokens": 5}, None)
        self.assertFalse(st2["cost_known"])

    def test_doom_loop_detector(self):
        det = DoomLoopDetector(window=3)
        det.observe("read_file", {"path": "a.py"}, "same")
        det.observe("read_file", {"path": "a.py"}, "same")
        with self.assertRaises(DoomLoopError) as ctx:
            det.observe("read_file", {"path": "a.py"}, "same")
        self.assertEqual(ctx.exception.count, 3)

        det.reset()
        det.observe("shell", {"cmd": "test"}, "err1", failed=True)
        det.observe("shell", {"cmd": "test"}, "err2", failed=True)
        with self.assertRaises(DoomLoopError) as ctx2:
            det.observe("shell", {"cmd": "test"}, "err3", failed=True)
        self.assertEqual(ctx2.exception.count, 3)

        # Progress resets consecutive failure count.
        det.reset()
        det.observe("shell", {"cmd": "test"}, "err1", failed=True)
        det.observe("shell", {"cmd": "test"}, "err2", failed=True)
        det.observe("shell", {"cmd": "fix"}, "ok", failed=False)
        det.observe("shell", {"cmd": "test"}, "err1", failed=True)


class TestGuardAndLocalModel(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name) / "ws"
        self.outside = Path(td.name) / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        (self.root / "src").mkdir()
        (self.root / "src" / "app.py").write_text("x=1", encoding="utf-8")
        (self.root / "docs").mkdir()
        (self.root / "docs" / "readme.md").write_text("hi", encoding="utf-8")
        (self.outside / "secret.txt").write_text("top-secret", encoding="utf-8")

    def test_path_guard_containment_and_rw_rules(self):
        guard = PathGuard(self.root, read_paths=["src", "docs/*.md"], write_paths=["src"])
        self.assertTrue(guard.check_read("src/app.py"))
        self.assertTrue(guard.check_read("docs/readme.md"))
        self.assertFalse(guard.check_read("docs/other.txt"))
        self.assertTrue(guard.check_write("src/new.py"))
        self.assertFalse(guard.check_write("docs/readme.md"))
        self.assertFalse(guard.check_read("../outside/secret.txt"))
        self.assertFalse(guard.check_write("../outside/pwn.txt"))
        with self.assertRaises(PermissionError):
            guard.assert_read("../outside/secret.txt")
        with self.assertRaises(PermissionError):
            guard.assert_write("docs/readme.md")

        # Empty write_paths denies all writes.
        ro = PathGuard(self.root, write_paths=[])
        self.assertFalse(ro.check_write("src/app.py"))
        self.assertTrue(ro.check_read("src/app.py"))

    def test_path_guard_symlink_escape(self):
        link = self.root / "escape_link"
        try:
            link.symlink_to(self.outside / "secret.txt")
        except OSError:
            self.skipTest("Symlink privilege not available on this host")
        guard = PathGuard(self.root)
        self.assertFalse(guard.check_read("escape_link"))
        with self.assertRaises(PermissionError):
            guard.resolve_safe("escape_link")

    def test_is_local_model_magpie_distinction(self):
        magpie = "http://127.0.0.1:3425/v1"
        # Explicit local prefixes are always local.
        self.assertTrue(is_local_model("200/qwen3.8-27b", magpie))
        self.assertTrue(is_local_model("local/llama3", magpie))
        self.assertTrue(is_local_model("ollama/qwen2.5"))
        self.assertTrue(is_local_model("lmstudio/gemma"))
        self.assertTrue(is_local_model("vllm/qwen3"))
        self.assertTrue(is_local_model("corp-lan/internal", local_prefixes=["corp-lan/"]))

        # Remote models via loopback Magpie gateway MUST NOT be misclassified as local!
        for remote in (
            "gs-ds/deepseek-flash",
            "codex/gpt-5",
            "gemini/gemini-2.5-pro",
            "anthropic/claude-sonnet-4",
            "openai/gpt-4o",
            "unknown-provider/mystery",
        ):
            self.assertFalse(is_local_model(remote, magpie), f"Misclassified {remote}")

        # Direct RFC1918 endpoint with non-remote model name is local.
        self.assertTrue(is_local_model("qwen3-27b", "http://172.16.0.10:8000/v1"))
        # Loopback gateway on any port fails closed unless model has an explicit local prefix.
        self.assertFalse(is_local_model("custom-gguf", "http://127.0.0.1:11434/v1"))
        self.assertTrue(is_local_model("ollama/custom-gguf", "http://127.0.0.1:11434/v1"))
        # Known remote prefix stays remote even on LAN URL.
        self.assertFalse(is_local_model("openai/gpt-4o", "http://192.168.1.50:8000/v1"))
        # Public cloud endpoint is remote.
        self.assertFalse(is_local_model("my-model", "https://api.example.com/v1"))


class TestRedact(unittest.TestCase):
    def test_redact_text_preserves_surrounding_content(self):
        fake_sk = "sk-" + "aB12cD34eF56gH78iJ90"
        fake_ghp = "ghp_" + "1234567890abcdefghijklmno"
        fake_gpat = "github_pat_" + "11ABCDEFG0_1234567890abcdef"
        fake_aiza = "AIza" + "SyD1234567890abcdefghijklm"
        sample = (
            f"prefix ok | key={fake_sk} | ghp={fake_ghp} | pat={fake_gpat} | "
            f"google={fake_aiza} | Authorization: Bearer mySecretTokenValue123 | "
            f'password="super_secret_pw" | https://alice:pw123@db.internal:5432/app | '
            f"-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY----- | suffix ok"
        )
        out = redact_text(sample)
        for leaked in (
            fake_sk,
            fake_ghp,
            fake_gpat,
            fake_aiza,
            "mySecretTokenValue123",
            "super_secret_pw",
            "pw123",
            "MIIE...",
        ):
            self.assertNotIn(leaked, out)
        self.assertIn("prefix ok", out)
        self.assertIn("suffix ok", out)
        self.assertIn("db.internal:5432/app", out)
        self.assertIn(f"Bearer {REDACTED}", out)
        self.assertNotIn(f"{REDACTED} {REDACTED}", out)

        limited = redact_text(sample, limit=30)
        self.assertLessEqual(len(limited), 30)

    def test_redact_obj_recursive(self):
        data = {
            "note": "hello world",
            "max_tokens": 1024,
            "api_key": "some-key-value",
            "nested": [
                {"url": "postgres://user:pass@localhost/db", "ok": True},
                ("Bearer tok_abcdef123456", 42),
            ],
        }
        out = redact_obj(data)
        self.assertEqual(out["note"], "hello world")
        self.assertEqual(out["max_tokens"], 1024)
        self.assertEqual(out["api_key"], REDACTED)
        self.assertNotIn("pass", out["nested"][0]["url"])
        self.assertIn("localhost/db", out["nested"][0]["url"])
        self.assertEqual(out["nested"][0]["ok"], True)
        self.assertEqual(out["nested"][1], (f"Bearer {REDACTED}", 42))


if __name__ == "__main__":
    unittest.main()
