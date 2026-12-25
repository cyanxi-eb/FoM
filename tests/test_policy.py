import argparse
import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from fom import policy


class TestPolicy(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".fom").mkdir()
        self.user = self.root / "user.toml"
        self.local = self.root / ".fom" / "config.toml"
        ctx = patch.dict(os.environ, FOM_USER_CONFIG=str(self.user))
        ctx.start()
        self.addCleanup(ctx.stop)
        self.args = argparse.Namespace(host="freehand", timeout=100, approve=True)

    def test_intersection(self):
        self.user.write_text(
            '[autonomy]\napproval="manual"\n[budget]\nmax_seconds=9\n[access]\nhosts=["dsh"]'
        )
        self.local.write_text(
            '[autonomy]\napproval="full"\n[budget]\nmax_seconds=90\n[access]\nhosts=["dsh","freehand"]'
        )
        cfg = policy.resolve(self.root)
        self.assertEqual((cfg["approval"], cfg["max_seconds"], cfg["hosts"]), ("manual", 9, ["dsh"]))
        with self.assertRaises(ValueError):
            policy.check_launch(self.args, cfg)

    def test_unsupported(self):
        self.user.write_text("[access]\nremote_data=false")
        self.local.write_text("[access]\nremote_data=true")
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            policy.check_launch(self.args, policy.resolve(self.root))

    def test_project_cannot_grant(self):
        self.local.write_text('[autonomy]\napproval="full"')
        self.args.approve = False
        with self.assertRaisesRegex(ValueError, "approve"):
            policy.check_launch(self.args, policy.resolve(self.root))

    def test_bad_key(self):
        self.local.write_text("[access]\nremote_date=false")
        with self.assertRaisesRegex(ValueError, "Unknown"):
            policy.resolve(self.root)

    def test_default_hosts_include_native(self):
        cfg = policy.resolve(self.root)
        self.assertEqual(cfg["hosts"], ["dsh", "freehand", "native"])

    def test_v05_fields_and_tightening(self):
        self.user.write_text(
            '[autonomy]\napproval="auto"\nevolution="propose"\n'
            '[budget]\ntask_usd=2.5\nmax_tokens=10000\nmax_seconds=300\n'
            '[access]\nremote_data=false\nlocal_models=["200/","ollama/"]\n'
            'read=["src","docs"]\nwrite=["src"]\n'
        )
        self.local.write_text(
            '[autonomy]\napproval="full"\nevolution="auto"\n'
            '[budget]\ntask_usd=10.0\nmax_tokens=2000\nmax_seconds=600\n'
            '[access]\nremote_data=true\nlocal_models=["200/","evil/"]\n'
            'read=["src"]\nwrite=["src","dist"]\n'
        )
        cfg = policy.resolve(self.root)
        self.assertEqual(cfg["approval"], "auto")
        self.assertEqual(cfg["max_seconds"], 300)
        self.assertEqual(cfg["task_usd"], 2.5)
        self.assertEqual(cfg["max_tokens"], 2000)
        self.assertFalse(cfg["remote_data"])
        self.assertEqual(cfg["local_models"], ["200/"])
        self.assertEqual(cfg["read"], ["src"])
        self.assertEqual(cfg["write"], ["src"])
        self.assertEqual(cfg["evolution"], "propose")

    def test_enforcement_matrix_native_vs_external(self):
        self.user.write_text(
            '[budget]\ntask_usd=1.0\nmax_tokens=5000\n'
            '[access]\nremote_data=false\nread=["src"]\nwrite=["src"]\n'
        )
        cfg = policy.resolve(self.root)

        native = policy.enforcement_matrix(cfg, "native")
        self.assertEqual(native["unsupported"], [])
        self.assertIn("local data only", native["enforced"])
        self.assertIn("hard USD budget", native["enforced"])
        self.assertIn("hard token budget", native["enforced"])
        self.assertIn("path limit read", native["enforced"])
        self.assertIn("path limit write", native["enforced"])
        self.assertTrue(any("shell" in item for item in native["advisory"]))

        for ext_host in ("freehand", "dsh"):
            ext = policy.enforcement_matrix(cfg, ext_host)
            self.assertTrue(ext["unsupported"])
            self.assertTrue(any("local data only" in s for s in ext["unsupported"]))
            self.assertTrue(any("hard USD budget" in s for s in ext["unsupported"]))
            self.assertTrue(any("hard token budget" in s for s in ext["unsupported"]))

        # native launch is allowed; freehand/dsh launches are rejected.
        native_args = argparse.Namespace(host="native", timeout=100, approve=True)
        policy.check_launch(native_args, cfg)
        for ext_host in ("freehand", "dsh"):
            ext_args = argparse.Namespace(host=ext_host, timeout=100, approve=True)
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                policy.check_launch(ext_args, cfg)
