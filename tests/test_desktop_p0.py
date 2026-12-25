import json
import os
import secrets
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop import app
from desktop import bridge as br
from desktop import forge_runtime as rt
from fom import selfmod as s


class DesktopP0FixesTests(unittest.TestCase):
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

    def test_p0_1_api_uses_passed_base_not_install_dir(self):
        install_before = sorted(p.relative_to(br.HERE).as_posix() for p in br.HERE.rglob("*"))
        api = app._api(self.home)
        api.request("prefs", {"accent": "#9ec8ff"})
        self.assertEqual(api._dir, self.home)
        self.assertTrue((self.home / "preferences.json").is_file())
        self.assertTrue((self.home / "extensions").is_dir())
        install_after = sorted(p.relative_to(br.HERE).as_posix() for p in br.HERE.rglob("*"))
        self.assertEqual(install_before, install_after)

    def test_p0_3_page_injects_nonce_only_in_closure(self):
        nonce = secrets.token_hex(24)
        html = app._page_from(self.base / "desktop" / "ui", forge_nonce=nonce)
        self.assertNotIn("/*FORGE_NONCE*/", html)
        self.assertIn(json.dumps(nonce), html)
        forge_src = (self.base / "desktop" / "forge_ui.js").read_text(encoding="utf8")
        self.assertNotIn("window._nonce", forge_src)
        self.assertNotIn("window.FORGE_NONCE", forge_src)
        self.assertNotIn("document.dataset", forge_src)
        self.assertNotIn("dataset.nonce", forge_src)
        self.assertIn("const _nonce = /*FORGE_NONCE*/;", forge_src)
        self.assertIn("window.pywebview.api.request(name, payload)", forge_src)

    def test_p0_3_privileged_forge_actions_require_valid_nonce(self):
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        expected_err = "受信任令牌无效，已拒绝执行自修改管理操作"
        for action, bad_arg in [
            ("forge_start", {"goal": "evil"}),
            ("forge_start", {"goal": "evil", "_nonce": "wrong"}),
            ("forge_start", {"goal": "evil", "_nonce": 12345}),
            ("forge_verify", "c-123"),
            ("forge_verify", {"value": "c-123"}),
            ("forge_verify", {"value": "c-123", "_nonce": "bad"}),
            ("forge_cancel", None),
            ("forge_cancel", {"value": None, "_nonce": "bad"}),
            ("forge_cancel_verify", "c-123"),
            ("forge_prepare_adopt", "c-123"),
            ("forge_prepare_rollback", "c-123"),
            ("forge_switch", {"id": "c-123"}),
            ("forge_switch", {"id": "c-123", "_nonce": "bad"}),
            ("forge_rollback_direct", {"id": "c-123"}),
            ("forge_rollback_direct", {"id": "c-123", "_nonce": "bad"}),
            ("forge_adopt_confirmed", {"id": "c-123", "_nonce": nonce}),
            ("forge_rollback_confirmed", {"id": "c-123", "_nonce": nonce}),
        ]:
            with self.subTest(action=action, bad_arg=bad_arg):
                res = api.request(action, bad_arg)
                self.assertEqual(res.get("error"), expected_err)

        snap = api.request("forge_snapshot")
        self.assertNotIn("error", snap)
        self.assertIn("active", snap["value"])

        cancel_res = api.request("forge_cancel", {"value": None, "_nonce": nonce})
        self.assertEqual(cancel_res.get("value"), True)

        with patch.object(s, "verify_in_background", return_value={"candidate": "c-1", "verifying": True}) as m_ver:
            c = s.start({"goal": "g", "title": "t"})["id"]
            s.write_file(c, "desktop/ui/app.js", "updated")
            res = api.request("forge_verify", {"value": c, "_nonce": nonce})
            self.assertNotIn("error", res)
            m_ver.assert_called_once_with(c)

        with patch.object(api, "forge_start", return_value={"candidate": "c-2", "running": True}) as m_start:
            res = api.request("forge_start", {"goal": "improve", "_nonce": nonce})
            self.assertNotIn("error", res)
            m_start.assert_called_once_with({"goal": "improve"})

    def test_p0_3_start_rejects_unapproved_or_non_boolean_approval(self):
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        for payload in [
            None,
            {"model": "freehand", "text": "hi"},
            {"model": "freehand", "text": "hi", "approved": False},
            {"model": "freehand", "text": "hi", "approved": "true"},
            {"model": "freehand", "text": "hi", "approved": 1},
        ]:
            with self.subTest(payload=payload):
                res = api.request("start", payload)
                self.assertIn("error", res)
                self.assertIn("approved", res["error"])

        with patch("desktop.bridge.host.execute", return_value={"returncode": 0, "run_id": "r1", "text": "ok"}):
            res = api.request("start", {"model": "freehand", "text": "hi", "approved": True})
            self.assertNotIn("error", res)
            self.assertTrue(isinstance(res["value"], str) and res["value"])
            for _ in range(40):
                if not api._running:
                    break
                import time
                time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()
