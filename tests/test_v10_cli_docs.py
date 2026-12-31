"""Tests for FoM v1.0 Codex-style CLI, new subcommands, legacy compatibility, and docs_consistency gate."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fom
from fom import __main__ as fom_main
from fom.engine.store import SessionStore
from fom.runtime.checkpoint import CheckpointManager
from scripts import check_all


def _run_cli(argv: list[str], *, env_override: dict[str, str] | None = None) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    old_env: dict[str, str | None] = {}
    if env_override:
        for k, v in env_override.items():
            old_env[k] = os.environ.get(k)
            os.environ[k] = v
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = fom_main.main(argv)
    finally:
        for k, prev in old_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
    return rc, stdout.getvalue(), stderr.getvalue()


class CliFirstScreenAndDocsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ws"
        self.global_home = Path(self._tmp.name) / "global"
        self.root.mkdir(parents=True, exist_ok=True)
        self.global_home.mkdir(parents=True, exist_ok=True)
        self.env = {"FOM_GLOBAL_HOME": str(self.global_home)}

    def tearDown(self):
        self._tmp.cleanup()

    def _init_ws(self) -> None:
        rc, out, err = _run_cli(["-C", str(self.root), "init"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(Path(data["project"]).resolve(), self.root.resolve())

    def test_version_flags_match_single_source_of_truth(self):
        self.assertEqual(fom.__version__, "1.0.0")
        for flag in ("-V", "--version"):
            rc, out, err = _run_cli([flag], env_override=self.env)
            self.assertEqual(rc, 0, err)
            self.assertEqual(out.strip(), f"FoM CLI · v{fom.__version__}")

    def test_first_screen_help_lists_only_14_primary_commands(self):
        expected_14 = [
            "exec",
            "review",
            "resume",
            "fork",
            "sessions",
            "mcp",
            "plugin",
            "vector",
            "translate",
            "gateway",
            "provider",
            "doctor",
            "init",
            "help",
        ]
        rc, out, err = _run_cli(["--help"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        self.assertIn("[aliases: run, e]", out)
        # Extract lines inside the Commands: section
        lines = out.splitlines()
        cmd_start = lines.index("Commands:") + 1
        cmd_lines = []
        for line in lines[cmd_start:]:
            if not line.strip():
                break
            cmd_lines.append(line.strip().split()[0])
        self.assertEqual(cmd_lines, expected_14)
        self.assertEqual(len(cmd_lines), 14)
        # Legacy commands should NOT clutter the first screen
        for legacy in ("epoch-gc", "selfmod", "reconcile", "experiment", "trial"):
            self.assertNotIn(f"  {legacy} ", out)

    def test_help_all_lists_complete_grouped_reference(self):
        rc, out, err = _run_cli(["help", "--all"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        for required in (
            "exec",
            "run",
            "review",
            "resume",
            "fork",
            "sessions",
            "mcp",
            "plugin",
            "vector",
            "translate",
            "gateway",
            "provider",
            "doctor",
            "init",
            "task",
            "work",
            "batch",
            "experiment",
            "trial",
            "lab",
            "artifact",
            "limb",
            "epoch-gc",
            "selfmod",
            "remember",
            "register",
            "memory",
            "skills",
            "checkpoint",
            "handoff",
            "db",
            "usage",
            "runs",
            "search",
            "inspect",
            "history",
            "improve",
            "group",
            "route",
            "redact",
            "spine-usage",
            "workflow",
            "swarm",
            "schedule",
        ):
            self.assertIn(f"  {required} ", out, f"missing {required} in `fom help --all`")

    def test_direct_prompt_shorthand_and_top_level_options(self):
        self._init_ws()
        captured: dict[str, object] = {}

        def fake_launch(args):
            captured["command"] = args.command
            captured["prompt"] = args.prompt
            captured["model"] = args.model
            captured["sandbox"] = args.sandbox
            captured["images"] = args.images
            captured["root"] = str(args.root)
            return {"returncode": 0, "ok": True, "reply": "mocked"}

        with mock.patch.object(fom_main, "launch", side_effect=fake_launch):
            rc, out, err = _run_cli(
                [
                    "-C",
                    str(self.root),
                    "-m",
                    "deepseek-chat",
                    "-s",
                    "read-only",
                    "-i",
                    "shot.png",
                    "Summarize architecture",
                ],
                env_override=self.env,
            )
        self.assertEqual(rc, 0, err)
        self.assertEqual(captured["command"], "exec")
        self.assertEqual(captured["prompt"], "Summarize architecture")
        self.assertEqual(captured["model"], "deepseek-chat")
        self.assertEqual(captured["sandbox"], "read-only")
        self.assertEqual(captured["images"], ["shot.png"])
        self.assertEqual(json.loads(out)["reply"], "mocked")

    def test_legacy_commands_remain_compatible(self):
        self._init_ws()
        # task new + list
        rc, out, err = _run_cli(
            ["--root", str(self.root), "task", "new", "Legacy task check"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["title"], "Legacy task check")

        # doctor
        rc, out, err = _run_cli(["--root", str(self.root), "doctor"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertIn("policy", doc)
        self.assertIn("orphan_runs", doc)

        # selfmod status (works even without workspace)
        empty = Path(self._tmp.name) / "noworkspace"
        rc, out, err = _run_cli(["--root", str(empty), "selfmod", "status"], env_override=self.env)
        self.assertEqual(rc, 0, err)

    def test_cli_vector_crud_promote_and_stats(self):
        self._init_ws()
        rc, out, err = _run_cli(
            [
                "-C",
                str(self.root),
                "vector",
                "add",
                "Use WAL mode for SQLite on Windows",
                "--title",
                "SQLite WAL",
                "--tags",
                "sqlite,windows",
            ],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        item = json.loads(out)
        item_id = item["id"]
        self.assertTrue(item_id.startswith("wvec-"))

        rc, out, err = _run_cli(
            ["-C", str(self.root), "vector", "search", "SQLite Windows WAL", "--top-k", "3"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        hits = json.loads(out)["items"]
        self.assertTrue(any(h["id"] == item_id for h in hits))

        rc, out, err = _run_cli(
            ["-C", str(self.root), "vector", "update", item_id, "--content", "Always close SQLite handles cleanly"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)

        rc, out, err = _run_cli(
            ["-C", str(self.root), "vector", "history", item_id],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        revs = json.loads(out)["revisions"]
        self.assertGreaterEqual(len(revs), 1)

        rc, out, err = _run_cli(
            ["-C", str(self.root), "vector", "promote", item_id],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        promoted = json.loads(out)
        self.assertTrue(promoted["id"].startswith("gvec-"))

        rc, out, err = _run_cli(
            ["-C", str(self.root), "vector", "stats"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        stats = json.loads(out)
        self.assertIn("tiers", stats)
        self.assertEqual(stats["tiers"]["workspace"]["items_total"], 1)
        self.assertEqual(stats["tiers"]["global"]["items_total"], 1)

    def test_cli_plugin_lifecycle_and_migrations(self):
        self._init_ws()
        rc, out, err = _run_cli(
            [
                "-C",
                str(self.root),
                "plugin",
                "create",
                "demo-pack",
                "--description",
                "Demo plugin",
            ],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["name"], "demo-pack")

        rc, out, err = _run_cli(["-C", str(self.root), "plugin", "disable", "demo-pack"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        self.assertFalse(json.loads(out)["enabled"])

        rc, out, err = _run_cli(["-C", str(self.root), "plugin", "enable", "demo-pack"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["enabled"])

        rc, out, err = _run_cli(["-C", str(self.root), "plugin", "list"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        self.assertTrue(any(p["name"] == "demo-pack" for p in json.loads(out)["plugins"]))

        # Dry-run migrations against empty temp home
        fake_home = Path(self._tmp.name) / "fake_home"
        fake_home.mkdir(parents=True, exist_ok=True)
        rc, out, err = _run_cli(
            ["-C", str(self.root), "plugin", "migrate-agent-settings", "--home", str(fake_home)],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        self.assertFalse(json.loads(out)["applied"])

        rc, out, err = _run_cli(
            ["-C", str(self.root), "plugin", "migrate-workflows", "--home", str(fake_home)],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        self.assertFalse(json.loads(out)["applied"])

        rc, out, err = _run_cli(["-C", str(self.root), "plugin", "uninstall", "demo-pack"], env_override=self.env)
        self.assertEqual(rc, 0, err)

    def test_cli_translate_config_and_mocked_translate(self):
        rc, out, err = _run_cli(["translate", "--config"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        cfg = json.loads(out)
        self.assertEqual(cfg["service"], "bing")

        rc, out, err = _run_cli(
            ["translate", "--config", "--service", "google", "--to", "en"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        updated = json.loads(out)
        self.assertEqual(updated["service"], "google")
        self.assertEqual(updated["target_lang"], "en")

        fake_result = {
            "text": "你好",
            "translated_text": "Hello",
            "service": "google",
            "model": "",
            "target_lang": "en",
            "cached": False,
            "protected_blocks": 0,
            "error": None,
        }
        with mock.patch("fom.engine.cli.TranslationRouter.translate", return_value=fake_result):
            rc, out, err = _run_cli(["translate", "你好", "--to", "en"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["translated_text"], "Hello")

    def test_cli_review_fork_resume_schedule_swarm_and_workflow(self):
        self._init_ws()
        # 1. review
        sample = self.root / "hello.py"
        sample.write_text("x = 1\n", encoding="utf-8")
        cp_mgr = CheckpointManager(self.root)
        cp = cp_mgr.snapshot("before-edit")
        sample.write_text("x = 2\ny = 3\n", encoding="utf-8")

        rc, out, err = _run_cli(
            ["-C", str(self.root), "review", "--base", cp["id"], "--json"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        diff = json.loads(out)
        self.assertEqual(diff["file_count"], 1)
        self.assertGreaterEqual(diff["added"], 2)
        self.assertEqual(diff["files"][0]["path"], "hello.py")

        # 2. fork & resume (offline inspection)
        store = SessionStore(self.root)
        sess = store.create_session(title="Main Session", model="test-model")
        store.append_message(sess["id"], role="user", content="first turn")
        store.append_message(sess["id"], role="assistant", content="first answer")

        rc, out, err = _run_cli(
            ["-C", str(self.root), "fork", "--last", "--seq", "1", "--title", "Branch A"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        forked = json.loads(out)
        self.assertEqual(forked["title"], "Branch A")
        self.assertNotEqual(forked["id"], sess["id"])

        rc, out, err = _run_cli(
            ["-C", str(self.root), "resume", "--last"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        resumed = json.loads(out)
        self.assertEqual(resumed["session"]["id"], forked["id"])
        self.assertEqual(resumed["message_count"], 1)

        # 3. schedule add / list / cancel
        rc, out, err = _run_cli(
            ["-C", str(self.root), "schedule", "add", "every 10m", "check build"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        job = json.loads(out)
        self.assertEqual(job["kind"], "interval")

        rc, out, err = _run_cli(["-C", str(self.root), "schedule", "list"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["count"], 1)

        rc, out, err = _run_cli(
            ["-C", str(self.root), "schedule", "cancel", job["id"]],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["status"], "cancelled")

        # 4. swarm create / post / status / list
        rc, out, err = _run_cli(
            ["-C", str(self.root), "swarm", "create", "Release Swarm", "--goal", "Ship v1.0"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        sw = json.loads(out)
        self.assertEqual(sw["title"], "Release Swarm")

        rc, out, err = _run_cli(
            ["-C", str(self.root), "swarm", "post", "@all ready to test"],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("all", json.loads(out)["mentions"])

        rc, out, err = _run_cli(["-C", str(self.root), "swarm", "status"], env_override=self.env)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["post_count"], 1)

        # 5. workflow run
        rc, out, err = _run_cli(
            ["-C", str(self.root), "workflow", "run", "--script", 'log("hi"); result = 40 + 2'],
            env_override=self.env,
        )
        self.assertEqual(rc, 0, err)
        wf_res = json.loads(out)
        self.assertTrue(wf_res["ok"])
        self.assertEqual(wf_res["result"], 42)

    def test_check_all_docs_consistency_passes(self):
        res = check_all._check_docs_consistency()
        self.assertTrue(res["passed"], f"docs_consistency failed: {res}")
        self.assertEqual(res["version"], "1.0.0")
        self.assertEqual(res["missing_trust_in_agents_md"], [])
        self.assertEqual(res["static_tools_count"], 5)
        self.assertEqual(res["fom_top_py_count"], 16)


if __name__ == "__main__":
    unittest.main()
