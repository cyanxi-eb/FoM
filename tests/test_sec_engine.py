"""Negative security regression tests for FoM v0.5 Batch 1 (Engine/Runtime/Policy/Verifier)."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fom import policy, state
from fom.engine import ContextManager, SessionStore, StaticToolRouter, service
from fom.engine.providers import ProviderClient, _parse_image_item
from fom.orchestrator import verifier
from fom.runtime.guard import PathGuard, is_local_model
from fom.runtime.job_object import JobObjectHandle


class TestP0_1VerifierOverrideBlocked(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="fom-sec-ver-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        state.init(self.root)
        self.store = SessionStore(self.root)
        self.addCleanup(self.store.close)
        self.ctx = ContextManager(self.root, self.store)
        self.sess = self.store.create_session(title="sec")
        self.router = StaticToolRouter(self.root, self.store, self.ctx, session_id=self.sess["id"])

    def _create_submitted(self, spec=None):
        t = state.task_new(self.root, "locked-task", source_refs=["ref:1"], verifier_spec=spec)
        c = state.task_claim(self.root, t["id"], owner="worker")
        state.task_submit(self.root, t["id"], c["token"], handoff="done")
        return t

    def test_delegate_verify_rejects_model_override(self):
        marker = self.root / "pwned.txt"
        t = self._create_submitted(spec={"type": "file_check", "path": "must_exist.txt"})
        evil_spec = {
            "type": "command",
            "command": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"],
        }
        res = self.router.execute(
            "fom_delegate",
            {"action": "verify", "task_id": t["id"], "verifier_spec": evil_spec},
        )
        self.assertFalse(res["ok"])
        self.assertIn("cannot override or inject verifier_spec", res["output"])
        self.assertFalse(marker.exists())
        self.assertEqual(state.task_show(self.root, t["id"])["status"], "submitted")

    def test_delegate_verify_rejects_model_inject_when_unlocked(self):
        t = self._create_submitted(spec=None)
        res = self.router.execute(
            "fom_delegate",
            {
                "action": "verify",
                "task_id": t["id"],
                "verifier_spec": {"type": "command", "command": [sys.executable, "-c", "print(1)"]},
            },
        )
        self.assertFalse(res["ok"])
        self.assertIn("cannot override or inject verifier_spec", res["output"])
        self.assertEqual(state.task_show(self.root, t["id"])["status"], "submitted")

    def test_delegate_verify_runs_locked_spec(self):
        target = self.root / "expected.txt"
        target.write_text("ok", encoding="utf-8")
        t = self._create_submitted(spec={"type": "file_check", "path": "expected.txt", "min_bytes": 1})
        res = self.router.execute("fom_delegate", {"action": "verify", "task_id": t["id"]})
        self.assertTrue(res["ok"])
        self.assertEqual(state.task_show(self.root, t["id"])["status"], "verified")

    def test_run_verifier_blocks_locked_override_and_model_inject(self):
        t_locked = self._create_submitted(spec={"type": "file_check", "path": "missing.txt"})
        with self.assertRaisesRegex(PermissionError, "cannot override locked verifier_spec"):
            verifier.run_verifier(
                self.root,
                t_locked["id"],
                verifier_spec={"type": "command", "command": [sys.executable, "-c", "print(1)"]},
            )
        # Empty dict also attempts to override locked spec.
        with self.assertRaisesRegex(PermissionError, "cannot override locked verifier_spec"):
            verifier.run_verifier(self.root, t_locked["id"], verifier_spec={})

        t_unlocked = self._create_submitted(spec=None)
        with self.assertRaisesRegex(PermissionError, "model"):
            verifier.run_verifier(
                self.root,
                t_unlocked["id"],
                verifier_spec={"type": "command", "command": [sys.executable, "-c", "print(1)"]},
                actor="model",
            )

        # Explicit allow_override=True remains available to trusted callers.
        ok = verifier.run_verifier(
            self.root,
            t_locked["id"],
            verifier_spec={"type": "command", "command": [sys.executable, "-c", "print('override-ok')"]},
            allow_override=True,
        )
        self.assertTrue(ok["passed"])


class TestP0_3PolicyFailClosed(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="fom-sec-pol-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)
        self.user_cfg = self.root / "user_policy.toml"
        ctx = mock.patch.dict(os.environ, {"FOM_USER_CONFIG": str(self.user_cfg)})
        ctx.start()
        self.addCleanup(ctx.stop)

    def test_corrupt_user_policy_blocks_execution(self):
        self.user_cfg.write_text("[access\nbroken = true", encoding="utf-8")
        with mock.patch.object(ProviderClient, "chat_stream") as mocked_chat:
            res = service.execute(
                self.root,
                "hello",
                model="gs-ds/deepseek-flash",
                magpie=False,
                api_base="http://127.0.0.1:3425/v1",
            )
            mocked_chat.assert_not_called()
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["returncode"], 1)
        self.assertIn("Policy error:", res["error"])

    def test_unknown_key_in_project_policy_blocks_execution(self):
        (self.root / ".fom" / "config.toml").write_text(
            "[access]\nunknown_key = true\n", encoding="utf-8"
        )
        with mock.patch.object(ProviderClient, "chat_stream") as mocked_chat:
            res = service.execute(
                self.root,
                "hello",
                model="gs-ds/deepseek-flash",
                magpie=False,
                api_base="http://127.0.0.1:3425/v1",
            )
            mocked_chat.assert_not_called()
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["returncode"], 1)
        self.assertIn("Policy error:", res["error"])


class TestP1_1IsLocalModelHardening(unittest.TestCase):
    def test_blocks_disguised_remote_and_arbitrary_loopback(self):
        magpie = "http://127.0.0.1:3425/v1"
        for disguised in (
            "local/anthropic/claude",
            "local/openai/gpt-4o",
            "local/codex/gpt-5",
            "local/gs-ds/deepseek-flash",
            "local/gemini/gemini-2.5-pro",
            "local/deepseek/deepseek-chat",
            "local/bedrock/claude",
            "local/vertex/gemini",
            "local/claude-sonnet-4",
            "local/o1",
            "local/o3-mini",
            "200/o1-preview",
        ):
            self.assertFalse(is_local_model(disguised, magpie), f"Should block {disguised}")

        # Explicit local_prefixes=[] disables defaults.
        self.assertFalse(is_local_model("200/foo", "https://api.openai.com/v1", local_prefixes=[]))
        self.assertFalse(is_local_model("200/foo", magpie, local_prefixes=[]))
        self.assertFalse(is_local_model("200/foo", "https://api.openai.com/v1"))

        # Arbitrary loopback ports fail closed without explicit local prefix.
        for model, url in (
            ("claude-sonnet-4", "http://127.0.0.1:8080/v1"),
            ("gemini-2.5-pro", "http://127.0.0.1:3426/v1"),
            ("qwen/qwen-max", "http://127.0.0.1:8000/v1"),
            ("deepseek-reasoner", "http://127.0.0.1:3426/v1"),
            ("mystery-model", "http://127.0.0.1:13425/v1"),
            ("mystery-model", "http://localhost:9999/v1"),
            ("mystery-model", "http://[::1]:13425/v1"),
            ("custom-gguf", "http://127.0.0.1:11434/v1"),
        ):
            self.assertFalse(is_local_model(model, url), f"Should block {model} @ {url}")

        # Benchmark / Clash fake-ip (198.18.0.0/15) and CGNAT (100.64.0.0/10) are not LAN.
        self.assertFalse(is_local_model("my-model", "http://198.18.0.1:8000/v1"))
        self.assertFalse(is_local_model("my-model", "http://198.19.255.254:8000/v1"))
        self.assertFalse(is_local_model("my-model", "http://100.64.0.1:8000/v1"))

    def test_preserves_legitimate_local_models(self):
        magpie = "http://127.0.0.1:3425/v1"
        self.assertTrue(is_local_model("200/qwen3.8", magpie))
        self.assertTrue(is_local_model("200/qwen3.8-27b", magpie))
        self.assertTrue(is_local_model("local/my-model", magpie))
        self.assertTrue(is_local_model("local/llama3", magpie))
        self.assertTrue(is_local_model("ollama/qwen2.5"))
        self.assertTrue(is_local_model("lmstudio/gemma"))
        self.assertTrue(is_local_model("vllm/qwen3"))
        self.assertTrue(is_local_model("corp-lan/internal", local_prefixes=["corp-lan/"]))
        self.assertTrue(is_local_model("qwen3-27b", "http://172.16.0.10:8000/v1"))
        self.assertTrue(is_local_model("qwen3-27b", "http://192.168.1.50:8000/v1"))
        self.assertTrue(is_local_model("qwen3-27b", "http://10.0.0.5:8000/v1"))


class TestP1_2ShellApprovalFailClosed(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="fom-sec-shell-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        self.store = SessionStore(self.root)
        self.addCleanup(self.store.close)
        self.ctx = ContextManager(self.root, self.store)
        self.sess = self.store.create_session(title="shell")

    def _router(self, mode, approval_fn=None):
        return StaticToolRouter(
            self.root,
            self.store,
            self.ctx,
            session_id=self.sess["id"],
            approval_mode=mode,
            approval_fn=approval_fn,
        )

    def test_manual_without_handler_denies_high_and_medium(self):
        router = self._router("manual", approval_fn=None)
        target = self.root / "out.txt"
        hi_cmd = "del /q nonexistent.txt" if os.name == "nt" else "rm -f nonexistent.txt"
        res_hi = router.execute("shell", {"command": hi_cmd})
        self.assertFalse(res_hi["ok"])
        self.assertIn("requires approval", res_hi["output"])

        res_med = router.execute("shell", {"command": f'echo pwned > "{target}"'})
        self.assertFalse(res_med["ok"])
        self.assertIn("requires approval", res_med["output"])
        self.assertFalse(target.exists())

    def test_manual_invokes_approval_for_medium_risk(self):
        calls = []

        def deny_fn(tool, desc, preview):
            calls.append((tool, desc, preview))
            return False

        router = self._router("manual", approval_fn=deny_fn)
        target = self.root / "blocked.txt"
        res = router.execute("shell", {"command": f'echo pwned > "{target}"'})
        self.assertFalse(res["ok"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(target.exists())

    def test_auto_denies_high_without_handler_allows_medium(self):
        router = self._router("auto", approval_fn=None)
        hi_cmd = "del /q nonexistent.txt" if os.name == "nt" else "rm -f nonexistent.txt"
        res_hi = router.execute("shell", {"command": hi_cmd})
        self.assertFalse(res_hi["ok"])
        self.assertIn("requires approval", res_hi["output"])

        target = self.root / "auto_ok.txt"
        res_med = router.execute("shell", {"command": f'echo ok > "{target}"'})
        self.assertTrue(res_med["ok"])
        self.assertTrue(target.exists())


class TestP1_3ImagePathGuard(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="fom-sec-img-")
        self.addCleanup(td.cleanup)
        base = Path(td.name).resolve()
        self.root = base / "ws"
        self.outside = base / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        self.guard = PathGuard(self.root)
        self.secret = self.outside / "secret.png"
        self.secret.write_bytes(b"\x89PNG\r\n\x1a\nSECRET")
        self.txt = self.root / "secret.txt"
        self.txt.write_text("TOP_SECRET", encoding="utf-8")
        self.ok_png = self.root / "ok.png"
        self.ok_png.write_bytes(b"\x89PNG\r\n\x1a\nOK")

    def test_image_path_requires_path_guard(self):
        with self.assertRaisesRegex(PermissionError, "PathGuard"):
            _parse_image_item({"path": str(self.ok_png)})

    def test_image_path_blocks_escape_and_non_image_ext(self):
        with self.assertRaises(PermissionError):
            _parse_image_item({"path": str(self.secret)}, path_guard=self.guard)
        with self.assertRaises(ValueError):
            _parse_image_item({"path": str(self.txt)}, path_guard=self.guard)

    def test_image_path_allows_safe_image_and_data_uri(self):
        mt, b64, url = _parse_image_item({"path": "ok.png"}, path_guard=self.guard)
        self.assertEqual(mt, "image/png")
        self.assertEqual(base64.b64decode(b64), b"\x89PNG\r\n\x1a\nOK")
        self.assertTrue(url.startswith("data:image/png;base64,"))

        mt2, b64_2, _ = _parse_image_item("data:image/png;base64,AAAA")
        self.assertEqual(mt2, "image/png")
        self.assertEqual(b64_2, "AAAA")

        mt3, b64_3, _ = _parse_image_item({"data": "BBBB", "mime_type": "image/jpeg"})
        self.assertEqual(mt3, "image/jpeg")
        self.assertEqual(b64_3, "BBBB")


class TestP1_6JobObjectCleanup(unittest.TestCase):
    def test_verifier_closes_job_on_success_and_terminates_on_timeout(self):
        with tempfile.TemporaryDirectory(prefix="fom-sec-job-") as td:
            root = Path(td).resolve()

            ok_job = mock.Mock()
            with mock.patch.object(verifier, "attach_subprocess", return_value=ok_job):
                passed, _ev, detail = verifier._run_command_verifier(
                    root,
                    {"type": "command", "command": [sys.executable, "-c", "print('ok')"]},
                    timeout=5.0,
                )
            self.assertTrue(passed)
            self.assertTrue(detail["job_attached"])
            ok_job.terminate.assert_not_called()
            ok_job.close.assert_called_once()

            to_job = mock.Mock()
            with mock.patch.object(verifier, "attach_subprocess", return_value=to_job):
                passed2, _ev2, detail2 = verifier._run_command_verifier(
                    root,
                    {"type": "command", "command": [sys.executable, "-c", "import time; time.sleep(5)"]},
                    timeout=0.1,
                )
            self.assertFalse(passed2)
            self.assertTrue(detail2["timed_out"])
            to_job.terminate.assert_called_once_with(1)
            to_job.close.assert_called_once()

    def test_job_handle_del_closes_safely(self):
        obj = JobObjectHandle.__new__(JobObjectHandle)
        obj._handle = 1234
        obj._kernel32 = mock.Mock()
        obj._kernel32.CloseHandle.side_effect = RuntimeError("shutdown")
        obj.__del__()
        self.assertIsNone(obj._handle)


class TestP1_8PolicyWakeEvolutionTightening(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="fom-sec-p18-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)
        self.user = self.root / "user.toml"
        self.local = self.root / ".fom" / "config.toml"
        ctx = mock.patch.dict(os.environ, {"FOM_USER_CONFIG": str(self.user)})
        ctx.start()
        self.addCleanup(ctx.stop)

    def test_project_cannot_relax_wake_or_evolution(self):
        self.user.write_text(
            '[autonomy]\nwake="interactive"\nevolution="propose"\n',
            encoding="utf-8",
        )
        self.local.write_text(
            '[autonomy]\nwake="until-goal-or-blocked"\nevolution="auto"\n',
            encoding="utf-8",
        )
        cfg = policy.resolve(self.root)
        self.assertEqual(cfg["wake"], "interactive")
        self.assertEqual(cfg["evolution"], "propose")
        self.assertEqual(cfg["origins"]["autonomy.wake"], "user")
        self.assertEqual(cfg["origins"]["autonomy.evolution"], "user")

    def test_project_can_tighten_wake_and_evolution(self):
        self.user.write_text(
            '[autonomy]\nwake="until-goal-or-blocked"\nevolution="auto"\n',
            encoding="utf-8",
        )
        self.local.write_text(
            '[autonomy]\nwake="interactive"\nevolution="observe"\n',
            encoding="utf-8",
        )
        cfg = policy.resolve(self.root)
        self.assertEqual(cfg["wake"], "interactive")
        self.assertEqual(cfg["evolution"], "observe")
        self.assertEqual(cfg["origins"]["autonomy.wake"], "project")
        self.assertEqual(cfg["origins"]["autonomy.evolution"], "project")

    def test_unknown_evolution_rejected(self):
        self.user.write_text('[autonomy]\nevolution="yolo"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "evolution"):
            policy.resolve(self.root)

    def test_unknown_wake_rejected(self):
        self.local.write_text('[autonomy]\nwake="forever"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "wake"):
            policy.resolve(self.root)


if __name__ == "__main__":
    unittest.main()
