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
