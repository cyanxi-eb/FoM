import ast
import os
import secrets
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from desktop import app
from desktop import forge_runtime as rt
from desktop.forge_bridge import ForgeBridgeMixin
from fom import selfmod as s


FORBIDDEN_PUBLIC_METHODS = (
    "set_forge_nonce",
    "forge_start",
    "forge_verify",
    "forge_cancel",
    "forge_cancel_verify",
    "forge_prepare_adopt",
    "forge_prepare_rollback",
    "forge_switch",
    "forge_rollback_direct",
    "forge_adopt_confirmed",
    "forge_rollback_confirmed",
    "forge_snapshot",
    "before_close",
    "wait_for_page",
)


class DesktopSecurityRegressionTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.work = self.tmp / "work"
        self.state = self.tmp / "state"
        self.base = self.tmp / "base"
        self.user_policy = self.tmp / "policy.toml"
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
                "FOM_USER_CONFIG": str(self.user_policy),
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

    def _wait_forge_job(self, api, timeout=5.0):
        deadline = time.monotonic() + timeout
        job_path = self.state / "job.json"
        while time.monotonic() < deadline:
            job = s.read(job_path, {}) or {}
            if job.get("status") in ("error", "done", "cancelled") and getattr(api, "_forge_cancel", None) is None:
                return job
            time.sleep(0.02)
        self.fail(f"forge worker did not finish in {timeout}s; last job={s.read(job_path, {})}")

    def test_p0_2_js_api_facade_exposes_only_request(self):
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        facade = app._JsApiFacade(api)

        public_attrs = [name for name in dir(facade) if not name.startswith("_")]
        self.assertEqual(public_attrs, ["request"])
        for forbidden in FORBIDDEN_PUBLIC_METHODS:
            self.assertNotIn(forbidden, public_attrs)
            self.assertFalse(hasattr(facade, forbidden))

        # Forwarding works for read-only snapshot and nonce-protected calls.
        snap = facade.request("forge_snapshot")
        self.assertNotIn("error", snap)
        self.assertIn("active", snap["value"])

        ok_cancel = facade.request("forge_cancel", {"value": None, "_nonce": nonce})
        self.assertEqual(ok_cancel.get("value"), True)

    def test_p0_2_main_passes_facade_to_webview_create_window(self):
        captured = {}

        class FakeEvents:
            def __init__(self):
                self.shown = MagicMock()
                self.shown.__iadd__ = lambda self_, fn: self_
                self.closing = MagicMock()
                self.closing.__iadd__ = lambda self_, fn: self_

        fake_window = types.SimpleNamespace(events=FakeEvents(), destroy=lambda: None)

        def fake_create_window(*args, **kwargs):
            captured.update(kwargs)
            return fake_window

        fake_webview = types.SimpleNamespace(
            settings={},
            create_window=fake_create_window,
            start=lambda **kwargs: None,
        )
        fake_windll = MagicMock()
        fake_windll.user32.GetDpiForSystem.return_value = 96

        with (
            patch.dict(sys.modules, {"webview": fake_webview}),
            patch.dict(os.environ, {"_FOM_RUNTIME_READY": "1"}),
            patch.object(app.ctypes, "windll", fake_windll),
            patch.object(rt, "needs_boot_watch", return_value=False),
            patch.object(sys, "argv", ["app.py"]),
        ):
            rc = app.main()

        self.assertEqual(rc, 0)
        self.assertIn("js_api", captured)
        js_api = captured["js_api"]
        self.assertIsInstance(js_api, app._JsApiFacade)
        public_attrs = [name for name in dir(js_api) if not name.startswith("_")]
        self.assertEqual(public_attrs, ["request"])

        # AST check ensures app.py does not pass raw js_api=api anywhere.
        tree = ast.parse(Path("desktop/app.py").read_text(encoding="utf8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "js_api":
                        self.assertIsInstance(kw.value, ast.Call)
                        self.assertEqual(getattr(kw.value.func, "id", None), "_JsApiFacade")

    def test_p0_2_request_blocks_set_forge_nonce_and_internal_actions(self):
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        facade = app._JsApiFacade(api)

        for action, arg in [
            ("set_forge_nonce", "attacker_nonce_123456"),
            ("set_forge_nonce", {"value": "attacker_nonce_123456", "_nonce": nonce}),
            ("forge_adopt_confirmed", {"id": "c-1"}),
            ("forge_adopt_confirmed", {"id": "c-1", "_nonce": nonce}),
            ("forge_rollback_confirmed", {"id": "c-1"}),
            ("forge_rollback_confirmed", {"id": "c-1", "_nonce": nonce}),
            ("forge_start", {"goal": "evil"}),
            ("forge_prepare_adopt", "c-1"),
            ("forge_prepare_rollback", "c-1"),
            ("forge_switch", {"id": "c-1"}),
            ("forge_rollback_direct", {"id": "c-1"}),
            ("forge_verify", "c-1"),
            ("forge_cancel", None),
            ("forge_cancel_verify", "c-1"),
        ]:
            with self.subTest(action=action, arg=arg):
                res = facade.request(action, arg)
                self.assertIn("error", res)

        # Even if ForgeBridgeMixin is constructed without nonce init, internal actions are blocked.
        class BareApi(ForgeBridgeMixin):
            def request(self, action, arg=None):
                return super().request(action, arg)

        bare = BareApi()
        for internal in ("set_forge_nonce", "forge_adopt_confirmed", "forge_rollback_confirmed"):
            res = bare.request(internal, {"id": "c-1"})
            self.assertIn("error", res)

    def test_p0_2_set_forge_nonce_is_one_shot(self):
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        with self.assertRaises(ValueError):
            api.set_forge_nonce(secrets.token_hex(24))
        self.assertEqual(api._forge_nonce, nonce)

    def test_p1_9_forge_start_blocks_when_remote_data_false(self):
        self.user_policy.write_text("[access]\nremote_data = false\n", encoding="utf8")
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        facade = app._JsApiFacade(api)

        with (
            patch("fom.magpie.config", return_value={"model": "remote/model"}),
            patch("fom.host.execute") as m_exec,
        ):
            res = facade.request("forge_start", {"goal": "improve ui", "_nonce": nonce})
            self.assertNotIn("error", res)
            job = self._wait_forge_job(api)
            m_exec.assert_not_called()

        self.assertEqual(job["status"], "error")
        self.assertEqual(job["phase"], "done")
        self.assertIn("local data only", job.get("error", ""))

    def test_p1_9_forge_start_blocks_when_freehand_excluded(self):
        self.user_policy.write_text('[access]\nhosts = ["native"]\n', encoding="utf8")
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        facade = app._JsApiFacade(api)

        with (
            patch("fom.magpie.config", return_value={"model": "remote/model"}),
            patch("fom.host.execute") as m_exec,
        ):
            res = facade.request("forge_start", {"goal": "improve ui", "_nonce": nonce})
            self.assertNotIn("error", res)
            job = self._wait_forge_job(api)
            m_exec.assert_not_called()

        self.assertEqual(job["status"], "error")
        self.assertIn("Host excluded by policy", job.get("error", ""))

    def test_p1_9_forge_start_fails_closed_on_invalid_policy(self):
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        facade = app._JsApiFacade(api)
        # Corrupt policy after startup to specifically exercise forge_start's worker check.
        self.user_policy.write_text("[access]\nunknown_flag = true\n", encoding="utf8")

        with (
            patch("fom.magpie.config", return_value={"model": "remote/model"}),
            patch("fom.host.execute") as m_exec,
        ):
            res = facade.request("forge_start", {"goal": "improve ui", "_nonce": nonce})
            self.assertNotIn("error", res)
            job = self._wait_forge_job(api)
            m_exec.assert_not_called()

        self.assertEqual(job["status"], "error")
        self.assertIn("Unknown configuration", job.get("error", ""))

    def test_p1_9_forge_start_allows_valid_policy_and_clamps_timeout(self):
        self.user_policy.write_text("[budget]\nmax_seconds = 120\n", encoding="utf8")
        nonce = secrets.token_hex(24)
        api = app._api(self.home, forge_nonce=nonce)
        facade = app._JsApiFacade(api)

        with (
            patch("fom.magpie.config", return_value={"model": "test/model"}),
            patch("fom.host.execute", return_value={"returncode": 0, "text": "done"}) as m_exec,
        ):
            res = facade.request("forge_start", {"goal": "improve ui", "_nonce": nonce})
            self.assertNotIn("error", res)
            job = self._wait_forge_job(api)
            m_exec.assert_called_once()
            call_args = m_exec.call_args.args
            self.assertEqual(call_args[2], "freehand")
            self.assertEqual(call_args[4], 120)

        self.assertEqual(job["status"], "done")


if __name__ == "__main__":
    unittest.main()
