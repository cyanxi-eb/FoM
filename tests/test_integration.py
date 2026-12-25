import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from argparse import Namespace
from fom import state, trial, work


class Flow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="FoM 测试 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        ctx = patch.dict(os.environ, FOM_USER_CONFIG=str(self.root / "user.toml"))
        ctx.start()
        self.addCleanup(ctx.stop)
        state.init(self.root)
        self.args = Namespace(
            root=self.root,
            task_id=None,
            model=None,
            host="freehand",
            approve=True,
            magpie=True,
            timeout=100,
            profile=None,
            context=False,
            limit=2,
        )

    def cli(self, *args, ok=True):
        p = subprocess.run(
            [sys.executable, "-m", "fom", "--root", str(self.root), *args],
            text=True,
            capture_output=True,
            encoding="utf8",
        )
        self.assertEqual(p.returncode, 0 if ok else 1, (p.stderr, p.stdout))
        return json.loads(p.stdout if ok else p.stderr)

    def test_cross_process(self):
        self.cli("init")
        self.cli("db", "sql", "create table t(a); insert into t values ('保存')")
        self.assertIn("保存", str(self.cli("db", "sql", "select * from t")))
        self.cli("run", "test", ok=False)
        self.cli("db", "sql", "attach database 'x' as danger", ok=False)

    def test_lease(self):
        item = state.task_new(self.root, "job")
        first = state.task_claim(self.root, item["id"], lease_seconds=1)
        with patch("fom.state.time.time", return_value=first["lease_until"] + 1):
            second = state.task_claim(self.root, item["id"])
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, item["id"], first["token"], "x", source_refs=["x"])
        self.assertNotEqual(first["token"], second["token"])

    def test_failure_pauses(self):
        self.args.task_id = state.task_new(self.root, "job")["id"]
        with (
            patch("fom.host.execute", return_value={"text": "BLOCKED: missing input", "returncode": 0}),
            self.assertRaises(RuntimeError),
        ):
            work.process(self.args)
        self.assertEqual(state.task_show(self.root, self.args.task_id)["status"], "paused")

    def test_queue(self):
        for _ in range(3):
            state.task_new(self.root, "job")
        with self.assertRaises(ValueError):
            work.process(self.args)
        (self.root / ".fom" / "config.toml").write_text('[autonomy]\nwake="until-goal-or-blocked"')
        with patch(
            "fom.host.execute", return_value={"run_id": "synthetic", "text": "ready", "returncode": 0}
        ):
            self.assertEqual(len(work.process(self.args)["submitted"]), 2)
        self.assertEqual(len(state.task_list(self.root, "pending")), 1)
        self.assertFalse(state.task_list(self.root, "verified"))

    def test_oracle(self):
        for k, v in trial.fixture(1).items():
            (self.root / k).write_text(v)
        out = self.root / "result.json"
        out.write_text('{"0001":0,"0002":0,"0003":45,"0004":90,"0005":-90}')
        self.assertTrue(trial.score(self.root, 1)["passed"])
        self.assertFalse(trial.score(self.root, 2)["passed"])
        out.write_text(out.read_text().replace("45", "44"))
        self.assertFalse(trial.score(self.root, 1)["passed"])

    def test_fault_and_tamper(self):
        self.cli("init")
        self.cli("batch", "generate")
        self.assertTrue(self.cli("batch", "process", "--interrupt-after", "1")["interrupted"])
        self.cli("batch", "process")
        self.assertTrue(self.cli("batch", "verify")["ok"])
        self.cli("batch", "mutate", "--kind", "output")
        p = subprocess.run(
            [sys.executable, "-m", "fom", "--root", str(self.root), "batch", "verify"],
            capture_output=True,
        )
        self.assertEqual(p.returncode, 1)
        self.assertFalse(json.loads(p.stdout)["ok"])

    def test_model_candidate_kept_separate(self):
        from fom import catalog, improve

        self.cli("init")
        self.args.tool = "everything"
        self.args.observation = "synthetic"
        self.args.probe = ["uniquealias"]
        with patch(
            "fom.host.execute",
            return_value={"text": '{"keywords":"uniquealias"}', "returncode": 0, "run_id": "run-1"},
        ):
            res = improve.improve(self.args)
        self.assertIn("everything", res["comparison"][0]["candidate"])
        self.assertNotIn("everything", res["comparison"][0]["before"])
        self.assertEqual(catalog.search_tools(self.root, "uniquealias"), [])

    def test_token_not_published(self):
        item = state.task_new(self.root, "job")
        claim = state.task_claim(self.root, item["id"])
        self.assertNotIn(claim["token"], str(state.task_list(self.root)))
        self.assertNotIn(claim["token"], str(state.task_show(self.root, item["id"])))

    def test_limited_preference_not_injected(self):
        from fom import catalog

        catalog.remember(self.root, "localonly", scope="session")
        self.assertNotIn("localonly", catalog.context(self.root, "localonly"))
