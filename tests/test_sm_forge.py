import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from desktop import app
from desktop import forge_runtime as rt
from desktop.forge_bridge import ForgeBridgeMixin
from fom import selfmod as s


class FakeWindow:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def create_confirmation_dialog(self, title, message):
        self.calls.append((title, message))
        return self._responses.pop(0) if self._responses else False


class SmForgeFixesTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.work = self.tmp / "work"
        self.state = self.tmp / "state"
        self.base = self.tmp / "base"
        self.work.mkdir(parents=True)
        shutil.copytree("desktop", self.base / "desktop")
        shutil.copytree("fom", self.base / "fom")
        shutil.copytree("tests", self.base / "tests")
        (self.base / "scripts").mkdir()
        for name in ("fom_cli.py", "README.md"):
            shutil.copyfile(name, self.base / name)
        self.env = patch.dict(
            os.environ,
            {
                "FOM_DESKTOP_HOME": str(self.home),
                "FOM_DESKTOP_ROOT": str(self.work),
                "FOM_FORGE_STATE_DIR": str(self.state),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.p_base = patch("fom.selfmod.base", return_value=self.base)
        self.p_base.start()
        self.addCleanup(self.p_base.stop)
        self.p_root = patch.object(rt, "base_root", return_value=self.base)
        self.p_root.start()
        self.addCleanup(self.p_root.stop)
        self.sig = rt.base_signature()

    def _make_verified_candidate(self, marker="changed"):
        cid = s.start({"goal": marker, "title": marker})["id"]
        d = s.candidate(cid)
        s.write_file(cid, "desktop/ui/app.js", marker)
        s.seal(cid)
        m = rt.read_json(d / "manifest.json")
        h = m["file_hashes"]
        mh = rt.sha(
            json.dumps(
                {"files": h, "base": m["base_signature"], "edition": m["edition"]},
                ensure_ascii=True,
                sort_keys=True,
            ).encode()
        )
        report = {
            "candidate_id": cid,
            "base_signature": self.sig,
            "manifest_hash": mh,
            "files": h,
            "changed": ["desktop/ui/app.js"],
            "ok": True,
            "tests": {"ok": True},
            "smoke": {"ok": True},
            "page_handshake": {"ok": True},
            "evidence": {"ok": True, "screenshots": ["01-home.png"]},
        }
        rt.write_json_atomic(d / "manifest.json", {**m, "manifest_hash": mh})
        meta = rt.read_json(d / "meta.json")
        meta.update(changed=["desktop/ui/app.js"], manifest_hash=mh, status="verified")
        rt.write_json_atomic(d / "meta.json", meta)
        rt.write_json_atomic(d / "report.json", report)
        return cid, d

    def test_e1_source_mode_verify_no_unbound_local_error_and_cancelled_status(self):
        cid = s.start({"goal": "test", "title": "test"})["id"]
        s.write_file(cid, "desktop/ui/app.js", "updated-for-e1")
        wfile = self.state / "workers" / f"{cid}.json"
        s.atomic(wfile, {"pid": os.getpid(), "started_at": time.time()})

        def fake_run_checked(cmd, cwd, env, timeout, run_cid=None):
            s.cancel_worker(run_cid)
            return {"ok": False, "code": -1, "output": "用户取消验证", "at": time.time()}

        with (
            patch.object(s, "executable", return_value=None),
            patch.object(s, "run_checked", side_effect=fake_run_checked) as m_run,
        ):
            report = s.verify(cid)

        self.assertEqual(m_run.call_count, 1)
        self.assertFalse(report["ok"])
        self.assertTrue(report.get("cancelled"))
        meta = s.read(s.candidate(cid) / "meta.json")
        self.assertEqual(meta["status"], "cancelled")
        self.assertFalse(wfile.exists())

    def test_e1_source_mode_verify_rejected_when_not_cancelled_and_preserves_other_live_worker(self):
        cid = s.start({"goal": "test2", "title": "test2"})["id"]
        s.write_file(cid, "desktop/ui/app.js", "updated-for-e1-reject")
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        wfile = self.state / "workers" / f"{cid}.json"
        s.atomic(wfile, {"pid": other.pid, "started_at": time.time()})

        with (
            patch.object(s, "executable", return_value=None),
            patch.object(s, "run_checked", return_value={"ok": False, "code": 1, "output": "fail", "at": time.time()}),
        ):
            report = s.verify(cid)

        self.assertFalse(report["ok"])
        meta = s.read(s.candidate(cid) / "meta.json")
        self.assertEqual(meta["status"], "rejected")
        self.assertTrue(wfile.exists())

    def test_i4_recover_boot_writes_recovered_base_generation(self):
        cid, d = self._make_verified_candidate("bad-boot")
        adopted = s.adopt(d)
        gid = adopted["generation"]
        rt.write_json_atomic(self.state / "boot.json", {"generation": gid, "ok": False, "reason": "crash"})

        rt._recover_boot(self.state, "gui")

        self.assertEqual(rt._read_active(self.state)["history"], ["base"])
        boot = rt.read_json(self.state / "boot.json")
        self.assertEqual(boot["generation"], "base")
        self.assertIs(boot["ok"], True)

    def test_i4_recover_boot_writes_previous_valid_generation(self):
        _, d1 = self._make_verified_candidate("good-gen-1")
        g1 = s.adopt(d1)["generation"]
        _, d2 = self._make_verified_candidate("bad-gen-2")
        g2 = s.adopt(d2)["generation"]
        rt.write_json_atomic(self.state / "boot.json", {"generation": g2, "ok": False, "reason": "crash"})

        rt._recover_boot(self.state, "gui")

        self.assertEqual(rt._read_active(self.state)["history"], ["base", g1])
        boot = rt.read_json(self.state / "boot.json")
        self.assertEqual(boot["generation"], g1)
        self.assertIs(boot["ok"], True)

    def test_i6_forge_verify_rejects_live_concurrent_worker(self):
        cid = s.start({"goal": "conc", "title": "conc"})["id"]
        s.write_file(cid, "desktop/ui/app.js", "conc-change")
        s.seal(cid)
        d = s.candidate(cid)
        meta = s.read(d / "meta.json")
        meta["status"] = "verifying"
        s.atomic(d / "meta.json", meta)
        wfile = self.state / "workers" / f"{cid}.json"
        s.atomic(wfile, {"pid": os.getpid(), "started_at": time.time()})

        api = app._api(self.home)
        with patch.object(s, "verify_in_background") as m_bg:
            with self.assertRaisesRegex(ValueError, "该候选正在验证中"):
                api.forge_verify(cid)
            m_bg.assert_not_called()

    def test_i6_forge_verify_allows_retry_when_worker_pid_dead(self):
        cid = s.start({"goal": "stale", "title": "stale"})["id"]
        s.write_file(cid, "desktop/ui/app.js", "stale-change")
        s.seal(cid)
        d = s.candidate(cid)
        meta = s.read(d / "meta.json")
        meta["status"] = "verifying"
        s.atomic(d / "meta.json", meta)
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=5)
        wfile = self.state / "workers" / f"{cid}.json"
        s.atomic(wfile, {"pid": proc.pid, "started_at": time.time()})

        api = app._api(self.home)
        with patch.object(s, "verify_in_background", return_value={"candidate": cid, "verifying": True}) as m_bg:
            res = api.forge_verify(cid)
            self.assertTrue(res["verifying"])
            m_bg.assert_called_once_with(cid)

    def test_d5_cancel_adopt_dialog_clears_pending_and_allows_retry(self):
        cid, _ = self._make_verified_candidate("adopt-cancel")
        api = app._api(self.home)
        self.assertTrue(api.forge_prepare_adopt(cid))
        self.assertEqual(api._adopt_after_close, cid)

        win = FakeWindow([False])
        self.assertFalse(api.before_close(win, self.home))
        self.assertIsNone(api._adopt_after_close)

        # Must be allowed again immediately after cancelling close dialog.
        self.assertTrue(api.forge_prepare_adopt(cid))
        # Also clear again and verify forge_start is not blocked.
        self.assertFalse(api.before_close(FakeWindow([False]), self.home))
        self.assertIsNone(api._adopt_after_close)
        with (
            patch("fom.magpie.config", return_value={"model": "test/model"}),
            patch("fom.host.execute", return_value={"returncode": 0, "text": "ok"}),
        ):
            res = api.forge_start({"goal": "new goal"})
            self.assertTrue(res["running"])
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and getattr(api, "_forge_cancel", None) is not None:
                time.sleep(0.02)
            self.assertIsNone(getattr(api, "_forge_cancel", None))

    def test_d5_cancel_rollback_dialog_clears_pending_and_allows_retry(self):
        cid, d = self._make_verified_candidate("rb-cancel")
        s.adopt(d)
        api = app._api(self.home)
        self.assertTrue(api.forge_prepare_rollback(cid))
        self.assertEqual(api._rollback_after_close, cid)

        win = FakeWindow([False])
        self.assertFalse(api.before_close(win, self.home))
        self.assertIsNone(api._rollback_after_close)

        self.assertTrue(api.forge_prepare_rollback(cid))

    def test_e6_before_close_prompts_and_cancels_running_forge(self):
        api = app._api(self.home)
        cancel = threading.Event()
        api._forge_cancel = cancel
        s.atomic(self.state / "job.json", {"candidate": "c-run", "status": "running", "phase": "thinking"})

        # Declining close keeps forge running.
        win_no = FakeWindow([False])
        self.assertFalse(api.before_close(win_no, self.home))
        self.assertEqual(len(win_no.calls), 1)
        self.assertFalse(cancel.is_set())

        # Confirming close cancels forge and waits for worker cleanup.
        def simulate_worker_exit():
            cancel.wait(timeout=5)
            api._forge_cancel = None

        t = threading.Thread(target=simulate_worker_exit, daemon=True)
        t.start()
        win_yes = FakeWindow([True])
        self.assertTrue(api.before_close(win_yes, self.home))
        self.assertEqual(len(win_yes.calls), 1)
        self.assertTrue(cancel.is_set())
        t.join(timeout=2)
        self.assertIsNone(api._forge_cancel)
        job = s.read(self.state / "job.json")
        self.assertEqual(job["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
