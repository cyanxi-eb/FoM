"""Tests for FoM v0.5 Track D: upgraded state blackboard, DAG, verifiers, worktree, subagent, scheduler."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fom import state
from fom.orchestrator import (
    VERIFIER_TYPES,
    AutonomousScheduler,
    SubagentRunner,
    WorktreeManager,
    create_task_graph,
    detect_cycle,
    graph_summary,
    ready_tasks,
    run_verifier,
    set_verifier_spec,
)


def make_parser():
    parser = argparse.ArgumentParser(prog="fom")
    sub = parser.add_subparsers(dest="command", required=True)
    state.register(sub)
    return parser


def _claim_submit_verify(root: Path, task_id: str, owner: str = "tester", evidence: str = "ok"):
    claimed = state.task_claim(root, task_id, owner=owner, lease_seconds=60)
    state.task_submit(
        root,
        task_id,
        claimed["token"],
        handoff=f"handoff for {task_id}",
        result="done",
        source_refs=["ref:test"],
    )
    return state.task_verify(root, task_id, evidence=evidence, verifier="reviewer")


class StateUpgradeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def cli(self, *argv):
        parser = make_parser()
        ns = parser.parse_args(list(argv))
        ns.root = self.root
        out = ns.func(ns)
        json.dumps(out, ensure_ascii=False)
        return out

    def test_legacy_control_db_auto_migration_preserves_data(self):
        fom_dir = self.root / ".fom"
        (fom_dir / "workspace").mkdir(parents=True, exist_ok=True)
        cpath = fom_dir / "control.sqlite3"
        # Create a legacy tasks table WITHOUT the 5 new v0.5 columns.
        conn = sqlite3.connect(str(cpath))
        try:
            conn.executescript(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    input_version TEXT NOT NULL DEFAULT '1',
                    source_refs TEXT NOT NULL DEFAULT '[]',
                    handoff TEXT NOT NULL DEFAULT '',
                    result TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    revision_note TEXT NOT NULL DEFAULT '',
                    owner TEXT,
                    claim_token TEXT,
                    lease_until REAL,
                    pause_reason TEXT NOT NULL DEFAULT '',
                    paused_from TEXT,
                    verified_by TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    claimed_at TEXT,
                    submitted_at TEXT,
                    verified_at TEXT
                );
                CREATE TABLE task_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    at TEXT NOT NULL,
                    event TEXT NOT NULL,
                    actor TEXT,
                    detail TEXT NOT NULL DEFAULT '{}'
                );
                INSERT INTO tasks(id, title, status, created_at, updated_at)
                VALUES ('task-legacy000001', 'Legacy Task', 'pending', '2026-01-01T00:00:00.000+00:00', '2026-01-01T00:00:00.000+00:00');
                INSERT INTO task_events(task_id, at, event, actor, detail)
                VALUES ('task-legacy000001', '2026-01-01T00:00:00.000+00:00', 'created', 'old-user', '{"input_version":"1"}');
                """
            )
            conn.commit()
        finally:
            conn.close()

        # Reading via state API triggers idempotent migration without losing data.
        shown = state.task_show(self.root, "task-legacy000001")
        self.assertEqual(shown["title"], "Legacy Task")
        self.assertEqual(shown["status"], "pending")
        self.assertIsNone(shown["parent_id"])
        self.assertEqual(shown["depends_on"], [])
        self.assertEqual(shown["verifier_spec"], {})
        self.assertIsNone(shown["budget_usd"])
        self.assertIsNone(shown["heartbeat_at"])
        self.assertEqual(len(shown["history"]), 1)

        # Calling init() and claiming again must be idempotent.
        state.init(self.root)
        claimed = state.task_claim(self.root, "task-legacy000001", owner="new-worker")
        self.assertEqual(claimed["status"], "claimed")
        self.assertIsNotNone(claimed["heartbeat_at"])

    def test_depends_on_gating_in_task_claim(self):
        state.init(self.root)
        t_a = state.task_new(self.root, "Step A", source_refs=["ref:a"])
        t_b = state.task_new(
            self.root,
            "Step B",
            depends_on=[t_a["id"], "task-missing000"],
            source_refs=["ref:b"],
        )
        with self.assertRaisesRegex(RuntimeError, "dependencies not verified"):
            state.task_claim(self.root, t_b["id"], owner="bob")

        t_c = state.task_new(
            self.root,
            "Step C",
            depends_on=[t_a["id"]],
            source_refs=["ref:c"],
        )
        # Blocked while A is pending
        with self.assertRaisesRegex(RuntimeError, "dependencies not verified"):
            state.task_claim(self.root, t_c["id"], owner="bob")

        # Claim + submit A -> still blocked (not verified yet)
        ca = state.task_claim(self.root, t_a["id"], owner="alice")
        state.task_submit(self.root, t_a["id"], ca["token"], handoff="done a")
        with self.assertRaisesRegex(RuntimeError, "dependencies not verified"):
            state.task_claim(self.root, t_c["id"], owner="bob")

        # Verify A -> C becomes claimable!
        state.task_verify(self.root, t_a["id"], evidence="verified a")
        cc = state.task_claim(self.root, t_c["id"], owner="bob")
        self.assertEqual(cc["status"], "claimed")

    def test_task_renew_extends_lease_and_rejects_expired(self):
        state.init(self.root)
        task = state.task_new(self.root, "Long task", source_refs=["ref:1"])
        claimed = state.task_claim(self.root, task["id"], owner="worker-1", lease_seconds=10)
        old_lease = claimed["lease_until"]
        time.sleep(0.02)

        renewed = state.task_renew(self.root, task["id"], claimed["token"], extend_seconds=120)
        self.assertIsNone(renewed["claim_token"])  # must NOT leak token
        self.assertGreater(renewed["lease_until"], old_lease + 100)
        self.assertTrue(renewed["heartbeat_at"])

        # Wrong token rejected
        with self.assertRaisesRegex(RuntimeError, "invalid claim token"):
            state.task_renew(self.root, task["id"], "bad-token", extend_seconds=60)

        # Invalid extend_seconds rejected
        with self.assertRaises(ValueError):
            state.task_renew(self.root, task["id"], claimed["token"], extend_seconds=0)

        # History includes renewed event
        events = [e["event"] for e in state.task_show(self.root, task["id"])["history"]]
        self.assertIn("renewed", events)

        # Expired lease rejected
        t2 = state.task_new(self.root, "Expiring task", source_refs=["ref:2"])
        c2 = state.task_claim(self.root, t2["id"], owner="worker-2", lease_seconds=0.05)
        time.sleep(0.15)
        with self.assertRaisesRegex(RuntimeError, "expired"):
            state.task_renew(self.root, t2["id"], c2["token"], extend_seconds=60)

    def test_handoff_refs_cross_session_and_isolation(self):
        state.init(self.root)
        # Empty list before any publish
        self.assertEqual(state.list_handoff_refs(self.root, space="shared"), [])

        p1 = state.publish_handoff_ref(
            self.root,
            "summary.parquet",
            "duckdb://summary.parquet",
            input_version="v2",
            space="shared",
            created_by_model="gpt-x",
            source_refs=["file:in.csv"],
            status="active",
        )
        self.assertEqual(p1["space"], "shared")
        self.assertEqual(p1["source_refs"], ["file:in.csv"])

        # Upsert updates existing pointer
        state.publish_handoff_ref(
            self.root,
            "summary.parquet",
            "duckdb://summary_v3.parquet",
            input_version="v3",
            space="project",
            created_by_model="claude-y",
            source_refs=["file:in_v3.csv"],
            status="archived",
        )
        state.publish_handoff_ref(
            self.root,
            "private.draft",
            "note://draft",
            space="private",
            status="active",
        )

        # Fresh read sees updated shared ref, filtered by status
        all_shared = state.list_handoff_refs(self.root, space="shared")
        self.assertEqual(len(all_shared), 1)
        self.assertEqual(all_shared[0]["read_hint"], "duckdb://summary_v3.parquet")
        self.assertEqual(all_shared[0]["input_version"], "v3")
        self.assertEqual(all_shared[0]["status"], "archived")
        self.assertEqual(state.list_handoff_refs(self.root, space="shared", status="active"), [])
        self.assertEqual(len(state.list_handoff_refs(self.root, space="shared", status="archived")), 1)
        self.assertEqual(len(state.list_handoff_refs(self.root, space="private")), 1)

        # Confirm handoff_refs is NOT in control.sqlite3
        conn = sqlite3.connect(str(self.root / ".fom" / "control.sqlite3"))
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertNotIn("handoff_refs", tables)

    def test_cli_new_options_renew_and_handoff(self):
        state.init(self.root)
        t1 = self.cli(
            "task",
            "new",
            "Parent task",
            "--source",
            "ref:p",
            "--budget-usd",
            "1.5",
            "--verifier-spec",
            json.dumps({"type": "independent_review"}),
        )
        self.assertEqual(t1["budget_usd"], 1.5)
        self.assertEqual(t1["verifier_spec"], {"type": "independent_review"})

        t2 = self.cli(
            "task",
            "new",
            "Child task",
            "--parent-id",
            t1["id"],
            "--depends-on",
            t1["id"],
            "--source",
            "ref:c",
        )
        self.assertEqual(t2["parent_id"], t1["id"])
        self.assertEqual(t2["depends_on"], [t1["id"]])

        c1 = self.cli("task", "claim", t1["id"], "--owner", "cli", "--lease-seconds", "30")
        r1 = self.cli("task", "renew", t1["id"], "--token", c1["token"], "--extend-seconds", "90")
        self.assertIsNone(r1["claim_token"])
        self.assertGreater(r1["lease_until"], c1["lease_until"])

        pub = self.cli(
            "handoff",
            "publish",
            "report.json",
            "--read-hint",
            "out/report.json",
            "--input-version",
            "v1",
            "--space",
            "shared",
            "--model",
            "m1",
            "--source",
            "ref:r",
        )
        self.assertEqual(pub["object_name"], "report.json")
        listed = self.cli("handoff", "list", "--space", "shared", "--status", "active")
        self.assertEqual([x["object_name"] for x in listed], ["report.json"])


class DagTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_detect_cycle(self):
        self.assertIsNone(detect_cycle({"a": ["b", "c"], "b": ["d"], "c": ["d"], "d": []}))
        self.assertIsNone(detect_cycle({}))

        self_loop = detect_cycle({"a": ["a"]})
        self.assertIsNotNone(self_loop)
        self.assertEqual(self_loop[0], self_loop[-1])
        self.assertIn("a", self_loop)

        cyc = detect_cycle({"root": ["a"], "a": ["b"], "b": ["c"], "c": ["a"]})
        self.assertIsNotNone(cyc)
        self.assertEqual(cyc[0], cyc[-1])
        self.assertEqual(set(cyc[:-1]), {"a", "b", "c"})

    def test_create_task_graph_ready_and_summary(self):
        existing = state.task_new(self.root, "Existing prereq", source_refs=["ref:ext"])

        # Cycle rejected with zero newly created tasks
        before_count = len(state.task_list(self.root))
        with self.assertRaisesRegex(ValueError, "cycle"):
            create_task_graph(
                self.root,
                [
                    {"key": "x", "title": "X", "depends_on": ["y"]},
                    {"key": "y", "title": "Y", "depends_on": ["x"]},
                ],
            )
        self.assertEqual(len(state.task_list(self.root)), before_count)

        # Unknown dependency rejected
        with self.assertRaisesRegex(ValueError, "unknown dependency"):
            create_task_graph(
                self.root,
                [{"key": "x", "title": "X", "depends_on": ["nope"]}],
            )

        graph = create_task_graph(
            self.root,
            [
                {
                    "key": "agg",
                    "title": "Aggregate",
                    "parent_id": "epic",
                    "depends_on": ["left", "right"],
                    "source_refs": ["ref:agg"],
                    "budget_usd": 0.5,
                },
                {
                    "key": "left",
                    "title": "Left Branch",
                    "parent_id": "epic",
                    "depends_on": [existing["id"]],
                    "source_refs": ["ref:l"],
                    "budget_usd": 0.25,
                },
                {
                    "key": "right",
                    "title": "Right Branch",
                    "parent_id": "epic",
                    "depends_on": ["epic"],
                    "source_refs": ["ref:r"],
                    "budget_usd": 0.25,
                },
                {
                    "key": "epic",
                    "title": "Epic Root",
                    "source_refs": ["ref:epic"],
                    "budget_usd": 1.0,
                },
            ],
        )
        id_map = graph["id_map"]
        order = graph["order"]
        self.assertLess(order.index(id_map["epic"]), order.index(id_map["right"]))
        self.assertLess(order.index(id_map["left"]), order.index(id_map["agg"]))
        self.assertLess(order.index(id_map["right"]), order.index(id_map["agg"]))

        # Initially only existing and epic are ready
        ready_ids = {t["id"] for t in ready_tasks(self.root)}
        self.assertEqual(ready_ids, {existing["id"], id_map["epic"]})

        # Verify epic -> right becomes ready; left still waits for existing
        _claim_submit_verify(self.root, id_map["epic"])
        ready_ids = {t["id"] for t in ready_tasks(self.root)}
        self.assertEqual(ready_ids, {existing["id"], id_map["right"]})

        # Summary scoped to epic parent_id
        summary = graph_summary(self.root, parent_id=id_map["epic"])
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["ready_count"], 1)
        self.assertAlmostEqual(summary["total_budget_usd"], 1.0)
        self.assertEqual(len(summary["blocked_edges"]), 3)  # left->ext, agg->left, agg->right

        # Verify existing & left & right -> agg becomes ready
        _claim_submit_verify(self.root, existing["id"])
        _claim_submit_verify(self.root, id_map["left"])
        _claim_submit_verify(self.root, id_map["right"])
        self.assertEqual([t["id"] for t in ready_tasks(self.root)], [id_map["agg"]])


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def _submitted(self, title="verify me", spec=None):
        t = state.task_new(self.root, title, source_refs=["ref:v"], verifier_spec=spec)
        c = state.task_claim(self.root, t["id"], owner="worker")
        state.task_submit(self.root, t["id"], c["token"], handoff="ready for check")
        return t

    def test_verifier_types_and_anti_tamper_lock(self):
        self.assertEqual(VERIFIER_TYPES, ("command", "file_check", "independent_review"))
        task = state.task_new(self.root, "Locked task", source_refs=["ref:l"])
        # Model can attach initial spec when none exists? Wait: once set, model cannot modify.
        set_verifier_spec(
            self.root,
            task["id"],
            {"type": "file_check", "path": "out.json"},
            actor="user",
        )
        with self.assertRaises(PermissionError):
            set_verifier_spec(
                self.root,
                task["id"],
                {"type": "command", "command": "exit 0"},
                actor="model",
            )
        # User can still update it.
        updated = set_verifier_spec(
            self.root,
            task["id"],
            {"type": "independent_review", "criteria": "accuracy"},
            actor="user",
        )
        self.assertEqual(updated["verifier_spec"]["type"], "independent_review")

    def test_command_verifier_pass_and_fail(self):
        py = sys.executable
        t_pass = self._submitted(
            "cmd pass",
            spec={
                "type": "command",
                "command": [py, "-c", "print('ALL_GOOD_42')"],
                "expect_exit": 0,
                "contains": ["ALL_GOOD_42"],
                "not_contains": ["ERROR"],
            },
        )
        res = run_verifier(self.root, t_pass["id"])
        self.assertTrue(res["passed"])
        self.assertEqual(res["verifier_type"], "command")
        self.assertEqual(state.task_show(self.root, t_pass["id"])["status"], "verified")

        t_fail = self._submitted(
            "cmd fail",
            spec={
                "type": "command",
                "command": [py, "-c", "print('ERROR happened')"],
                "expect_exit": 0,
                "contains": "OK",
                "not_contains": "ERROR",
            },
        )
        res2 = run_verifier(self.root, t_fail["id"])
        self.assertFalse(res2["passed"])
        self.assertEqual(state.task_show(self.root, t_fail["id"])["status"], "needs_revision")

    def test_file_check_verifier_sha256_and_json_keys(self):
        out_file = self.root / "result.json"
        content = json.dumps({"status": "ok", "count": 3}).encode("utf-8")
        out_file.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()

        t_ok = self._submitted(
            "file ok",
            spec={
                "type": "file_check",
                "path": "result.json",
                "min_bytes": 10,
                "sha256": digest,
                "required_json_keys": ["status", "count"],
            },
        )
        res = run_verifier(self.root, t_ok["id"])
        self.assertTrue(res["passed"])
        self.assertEqual(res["detail"]["sha256"], digest)
        self.assertEqual(state.task_show(self.root, t_ok["id"])["status"], "verified")

        t_bad = self._submitted(
            "file bad",
            spec={
                "type": "file_check",
                "path": "result.json",
                "sha256": "0" * 64,
                "required_json_keys": ["status", "missing_key"],
            },
        )
        res_bad = run_verifier(self.root, t_bad["id"])
        self.assertFalse(res_bad["passed"])
        self.assertIn("missing_key", res_bad["detail"]["missing_keys"])
        self.assertEqual(state.task_show(self.root, t_bad["id"])["status"], "needs_revision")

    def test_independent_review_pass_and_reject(self):
        t_ok = self._submitted("rev ok", spec={"type": "independent_review"})
        with self.assertRaises(ValueError):
            run_verifier(self.root, t_ok["id"], reviewer_fn=None)
        res = run_verifier(
            self.root,
            t_ok["id"],
            reviewer_fn=lambda task: {"passed": True, "evidence": "looks solid"},
        )
        self.assertTrue(res["passed"])
        self.assertEqual(state.task_show(self.root, t_ok["id"])["status"], "verified")

        t_rej = self._submitted("rev reject", spec={"type": "independent_review"})
        res2 = run_verifier(
            self.root,
            t_rej["id"],
            reviewer_fn=lambda task: {"passed": False, "evidence": "missing edge case"},
        )
        self.assertFalse(res2["passed"])
        self.assertEqual(state.task_show(self.root, t_rej["id"])["status"], "needs_revision")
        self.assertEqual(state.task_show(self.root, t_rej["id"])["revision_note"], "missing edge case")


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_non_git_dir_isolation_and_release(self):
        mgr = WorktreeManager(self.root)
        alloc = mgr.allocate("worker-01", mode="auto")
        self.assertEqual(alloc["mode"], "dir")
        self.assertFalse(alloc["is_git"])
        p = Path(alloc["path"])
        self.assertTrue(p.is_dir())
        self.assertEqual(p, self.root.resolve() / ".fom" / "runs" / "worker-01" / "out")

        with self.assertRaises(RuntimeError):
            mgr.allocate("worker-02", mode="worktree")
        with self.assertRaises(ValueError):
            mgr.allocate("../escape", mode="dir")

        rel = mgr.release("worker-01", keep=False)
        self.assertTrue(rel["removed"])
        self.assertFalse(p.exists())

    def test_real_git_repo_worktree_create_and_cleanup(self):
        subprocess.run(["git", "init"], cwd=str(self.root), check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(self.root),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=str(self.root),
            check=True,
            capture_output=True,
        )
        (self.root / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(self.root), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=str(self.root),
            check=True,
            capture_output=True,
        )

        mgr = WorktreeManager(self.root)
        alloc = mgr.allocate("wt-alpha", mode="auto")
        self.assertEqual(alloc["mode"], "worktree")
        self.assertTrue(alloc["is_git"])
        wt_path = Path(alloc["path"])
        self.assertTrue((wt_path / "README.md").is_file())

        # Edits inside worktree do not affect main working copy.
        (wt_path / "worker_only.txt").write_text("isolated\n", encoding="utf-8")
        self.assertFalse((self.root / "worker_only.txt").exists())

        rel = mgr.release("wt-alpha", keep=False)
        self.assertTrue(rel["removed"])
        self.assertFalse(wt_path.exists())


class SubagentAndSchedulerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_subagent_spawn_prompt_and_handoff_ref(self):
        seen_contexts = []

        def fake_engine(ctx):
            seen_contexts.append(ctx)
            out_file = Path(ctx["workdir"]) / "artifact.txt"
            out_file.write_text("subagent-ok", encoding="utf-8")
            return {
                "handoff": "produced artifact.txt",
                "result": "ok",
                "cost_usd": 0.12,
                "object_name": "artifact.txt",
                "read_hint": str(out_file),
            }

        runner = SubagentRunner(self.root, engine_exec_fn=fake_engine)
        res = runner.spawn(
            "Generate summary artifact",
            model="test-model-v1",
            budget_usd=0.5,
            isolate_worktree=True,
            role="builder",
        )
        self.assertEqual(res["status"], "submitted")
        self.assertEqual(res["model"], "test-model-v1")
        self.assertEqual(res["cost_usd"], 0.12)
        self.assertEqual(seen_contexts[0]["model"], "test-model-v1")
        self.assertEqual(seen_contexts[0]["budget_usd"], 0.5)
        self.assertTrue(res["worktree"] is not None)
        # Worktree cleaned up after completion
        self.assertFalse(Path(res["worktree"]["path"]).exists())

        refs = state.list_handoff_refs(self.root, space="shared")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["object_name"], "artifact.txt")
        self.assertEqual(refs[0]["created_by_model"], "test-model-v1")

    def test_scheduler_idle_zero_calls_and_dag_drain(self):
        calls = []

        def fake_engine(ctx):
            calls.append(ctx["task"]["title"])
            if ctx["task"]["title"] == "Step 1":
                (self.root / "step1.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
            elif ctx["task"]["title"] == "Step 2":
                (self.root / "step2.txt").write_text("good", encoding="utf-8")
            return {"handoff": f"completed {ctx['task']['title']}", "cost_usd": 0.1}

        scheduler = AutonomousScheduler(
            self.root,
            engine_exec_fn=fake_engine,
            reviewer_fn=lambda t: {"passed": True, "evidence": "review ok"},
        )

        # Idle board -> zero calls!
        idle = scheduler.drain(max_tasks=5)
        self.assertEqual(idle["stop_reason"], "idle")
        self.assertEqual(idle["executed"], [])
        self.assertEqual(calls, [])

        # Build a 3-node DAG with all 3 verifier types.
        create_task_graph(
            self.root,
            [
                {
                    "key": "s1",
                    "title": "Step 1",
                    "source_refs": ["ref:1"],
                    "verifier_spec": {
                        "type": "file_check",
                        "path": "step1.json",
                        "required_json_keys": ["ok"],
                    },
                },
                {
                    "key": "s2",
                    "title": "Step 2",
                    "depends_on": ["s1"],
                    "source_refs": ["ref:2"],
                    "verifier_spec": {
                        "type": "command",
                        "command": [sys.executable, "-c", "print('STEP2_OK')"],
                        "contains": ["STEP2_OK"],
                    },
                },
                {
                    "key": "s3",
                    "title": "Step 3",
                    "depends_on": ["s2"],
                    "source_refs": ["ref:3"],
                    "verifier_spec": {"type": "independent_review"},
                },
            ],
        )

        res = scheduler.drain(max_tasks=5, max_usd=1.0, model="sched-model")
        self.assertEqual(calls, ["Step 1", "Step 2", "Step 3"])
        self.assertEqual(len(res["executed"]), 3)
        self.assertEqual(len(res["verified"]), 3)
        self.assertEqual(res["failed"], [])
        self.assertAlmostEqual(res["spent_usd"], 0.3)
        self.assertEqual(res["stop_reason"], "idle")
        self.assertEqual(res["summary"]["counts"]["verified"], 3)

    def test_scheduler_stops_on_budget_cap_and_handles_failed_verifier(self):
        calls = []

        def expensive_engine(ctx):
            calls.append(ctx["task"]["title"])
            return {"handoff": "done", "cost_usd": 0.4}

        create_task_graph(
            self.root,
            [
                {
                    "key": "a",
                    "title": "Task A",
                    "source_refs": ["ref:a"],
                    "verifier_spec": {"type": "file_check", "path": "never_created.bin"},
                },
                {"key": "b", "title": "Task B", "source_refs": ["ref:b"]},
                {"key": "c", "title": "Task C", "source_refs": ["ref:c"]},
            ],
        )

        scheduler = AutonomousScheduler(self.root, engine_exec_fn=expensive_engine)
        res = scheduler.drain(max_tasks=5, max_usd=0.7)
        self.assertEqual(res["stop_reason"], "budget_exhausted")
        self.assertEqual(len(res["executed"]), 2)
        self.assertEqual(len(res["failed"]), 1)
        self.assertAlmostEqual(res["spent_usd"], 0.8)
        self.assertEqual(calls, ["Task A", "Task B"])


if __name__ == "__main__":
    unittest.main()
