"""State machine and orchestrator regression tests (FoM v0.5.1 SM-2)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from fom import state
from fom.orchestrator import (
    AutonomousScheduler,
    SubagentRunner,
    create_task_graph,
    run_verifier,
)


def make_parser():
    parser = argparse.ArgumentParser(prog="fom")
    sub = parser.add_subparsers(dest="command", required=True)
    state.register(sub)
    return parser


class StateCancellationAndLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def cli(self, *argv):
        parser = make_parser()
        ns = parser.parse_args(list(argv))
        ns.root = self.root
        out = ns.func(ns)
        json.dumps(out, ensure_ascii=False)
        return out

    def _claimed(self, title="t", lease_seconds=60):
        t = state.task_new(self.root, title, source_refs=["ref:1"])
        return state.task_claim(self.root, t["id"], owner="alice", lease_seconds=lease_seconds)

    def _submitted(self, title="t"):
        c = self._claimed(title)
        return state.task_submit(self.root, c["id"], c["token"], handoff="handoff")

    def _needs_revision(self, title="t"):
        s = self._submitted(title)
        return state.task_verify(self.root, s["id"], evidence="fix me", verifier="rev", reject=True)

    def test_cancel_from_all_cancellable_statuses_and_guards(self):
        pending = state.task_new(self.root, "pending")
        claimed = self._claimed("claimed")
        submitted = self._submitted("submitted")
        needs_rev = self._needs_revision("needs_rev")
        paused_src = state.task_new(self.root, "paused")
        paused = state.task_pause(self.root, paused_src["id"], reason="hold")

        for task, from_status in (
            (pending, "pending"),
            (claimed, "claimed"),
            (submitted, "submitted"),
            (needs_rev, "needs_revision"),
            (paused, "paused"),
        ):
            with self.subTest(from_status=from_status):
                cancelled = state.task_cancel(self.root, task["id"], reason=f"cancel {from_status}")
                self.assertEqual(cancelled["status"], "cancelled")
                self.assertIsNone(cancelled["claim_token"])
                self.assertIsNone(cancelled["lease_until"])
                shown = state.task_show(self.root, task["id"])
                self.assertEqual(shown["history"][-1]["event"], "cancelled")
                self.assertEqual(shown["history"][-1]["detail"]["from"], from_status)
                self.assertEqual(shown["history"][-1]["detail"]["reason"], f"cancel {from_status}")
                with self.assertRaisesRegex(RuntimeError, "already cancelled"):
                    state.task_cancel(self.root, task["id"], reason="again")

        # Claimed task's old token can no longer submit after cancellation.
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, claimed["id"], claimed["token"], handoff="late")

        # Verified task requires force=True.
        v_sub = self._submitted("verified")
        verified = state.task_verify(self.root, v_sub["id"], evidence="good")
        with self.assertRaisesRegex(RuntimeError, "force=True"):
            state.task_cancel(self.root, verified["id"], reason="nope")
        self.assertEqual(state.task_show(self.root, verified["id"])["status"], "verified")

        forced = state.task_cancel(self.root, verified["id"], reason="override", force=True)
        self.assertEqual(forced["status"], "cancelled")
        self.assertTrue(state.task_show(self.root, verified["id"])["history"][-1]["detail"]["force"])

    def test_cli_task_cancel(self):
        t1 = self.cli("task", "new", "cli-cancel")
        c1 = self.cli("task", "cancel", t1["id"], "--reason", "obsolete")
        self.assertEqual(c1["status"], "cancelled")

        t2 = self._submitted("cli-verified")
        state.task_verify(self.root, t2["id"], evidence="ok")
        with self.assertRaisesRegex(RuntimeError, "force=True"):
            self.cli("task", "cancel", t2["id"])
        c2 = self.cli("task", "cancel", t2["id"], "--reason", "admin", "--force")
        self.assertEqual(c2["status"], "cancelled")

    def test_needs_revision_pause_resume_preserves_status(self):
        t = self._needs_revision("revise-me")
        paused = state.task_pause(self.root, t["id"], reason="waiting")
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["paused_from"], "needs_revision")

        resumed = state.task_resume(self.root, t["id"])
        self.assertEqual(resumed["status"], "needs_revision")
        self.assertIsNone(resumed["paused_from"])
        self.assertEqual(resumed["pause_reason"], "")
        last_event = state.task_show(self.root, t["id"])["history"][-1]
        self.assertEqual(last_event["event"], "resumed")
        self.assertEqual(last_event["detail"]["previous_status"], "needs_revision")
        self.assertEqual(last_event["detail"]["restored_status"], "needs_revision")

        # Pending and claimed still resume to pending.
        c = self._claimed("claimed-pause")
        state.task_pause(self.root, c["id"], token=c["token"])
        self.assertEqual(state.task_resume(self.root, c["id"])["status"], "pending")

    def test_task_pause_require_token_and_force(self):
        c = self._claimed("active-lease", lease_seconds=60)
        with self.assertRaisesRegex(RuntimeError, "actively claimed"):
            state.task_pause(self.root, c["id"], reason="steal", require_token=True)
        with self.assertRaisesRegex(RuntimeError, "invalid claim token"):
            state.task_pause(self.root, c["id"], reason="wrong", token="bad", require_token=True)
        self.assertEqual(state.task_show(self.root, c["id"])["status"], "claimed")

        # Valid token succeeds.
        p1 = state.task_pause(self.root, c["id"], reason="self-pause", token=c["token"], require_token=True)
        self.assertEqual(p1["status"], "paused")

        # force=True bypasses missing token even when require_token=True.
        c2 = self._claimed("force-pause", lease_seconds=60)
        p2 = state.task_pause(self.root, c2["id"], reason="admin", force=True, require_token=True)
        self.assertEqual(p2["status"], "paused")
        self.assertTrue(state.task_show(self.root, c2["id"])["history"][-1]["detail"]["force"])

        # Expired lease can be paused without token even when require_token=True.
        c3 = self._claimed("expired-pause", lease_seconds=0.05)
        time.sleep(0.12)
        p3 = state.task_pause(self.root, c3["id"], reason="reclaim", require_token=True)
        self.assertEqual(p3["status"], "paused")

        # CLI --force works cleanly.
        c4 = self._claimed("cli-force", lease_seconds=60)
        p4 = self.cli("task", "pause", c4["id"], "--reason", "ops", "--force")
        self.assertEqual(p4["status"], "paused")

    def test_task_new_self_reference_and_cycle_validation(self):
        fixed = uuid.UUID("11111111-1111-1111-1111-111111111111")
        self_id = "task-" + fixed.hex[:12]

        # Self-reference rejected even when validate_deps=False.
        with mock.patch("fom.state.uuid.uuid4", return_value=fixed):
            with self.assertRaisesRegex(ValueError, "cannot depend on itself"):
                state.task_new(self.root, "self", depends_on=[self_id], validate_deps=False)

        # Cycle involving existing task and newly created task id is rejected.
        u_a = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        id_a = "task-" + u_a.hex[:12]
        u_b = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        id_b = "task-" + u_b.hex[:12]

        # Pre-register A depending on future virtual id_b (allowed since missing dep ids are compatible).
        with mock.patch("fom.state.uuid.uuid4", return_value=u_a):
            state.task_new(self.root, "node-a", depends_on=[id_b])

        with mock.patch("fom.state.uuid.uuid4", return_value=u_b):
            with self.assertRaisesRegex(ValueError, "cycle"):
                state.task_new(self.root, "node-b", depends_on=[id_a], validate_deps=True)


class SubagentFailureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_spawn_ok_false_pauses_task_releases_lease_and_worktree(self):
        task = state.task_new(self.root, "fail-ok", source_refs=["ref:1"])
        worktree_paths = []

        def bad_engine(ctx):
            worktree_paths.append(Path(ctx["workdir"]))
            return {"ok": False, "error": "provider timeout"}

        runner = SubagentRunner(self.root, engine_exec_fn=bad_engine)
        with self.assertRaisesRegex(RuntimeError, "provider timeout"):
            runner.spawn(task["id"], isolate_worktree=True)

        shown = state.task_show(self.root, task["id"])
        self.assertEqual(shown["status"], "paused")
        self.assertIn("Subagent failed: provider timeout", shown["pause_reason"])
        self.assertIsNone(shown["claim_token"])
        self.assertIsNone(shown["lease_until"])
        self.assertFalse(worktree_paths[0].exists())

    def test_spawn_nonzero_returncode_fails_without_submitted(self):
        task = state.task_new(self.root, "fail-rc", source_refs=["ref:1"])
        runner = SubagentRunner(
            self.root,
            engine_exec_fn=lambda ctx: {"returncode": 2, "handoff": "fake done"},
        )
        with self.assertRaisesRegex(RuntimeError, "subagent execution failed"):
            runner.spawn(task["id"])

        shown = state.task_show(self.root, task["id"])
        self.assertEqual(shown["status"], "paused")
        self.assertNotEqual(shown["status"], "submitted")

    def test_spawn_exception_with_preempted_lease_rethrows_original(self):
        task = state.task_new(self.root, "preempt", source_refs=["ref:1"])

        def exploding_engine(ctx):
            # Simulate lease preemption before worker crashes.
            state.task_pause(self.root, task["id"], reason="admin override", force=True)
            raise ValueError("worker crashed")

        runner = SubagentRunner(self.root, engine_exec_fn=exploding_engine)
        with self.assertRaisesRegex(ValueError, "worker crashed"):
            runner.spawn(task["id"])


class SchedulerFaultToleranceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_drain_isolates_spawn_failure_and_advances_independent_branch(self):
        graph = create_task_graph(
            self.root,
            [
                {"key": "bad", "title": "Bad Task", "source_refs": ["ref:bad"]},
                {
                    "key": "downstream",
                    "title": "Blocked Downstream",
                    "depends_on": ["bad"],
                    "source_refs": ["ref:d"],
                },
                {
                    "key": "good",
                    "title": "Good Branch",
                    "source_refs": ["ref:good"],
                    "verifier_spec": {"type": "independent_review"},
                },
            ],
        )
        calls = []

        def flaky_engine(ctx):
            title = ctx["task"]["title"]
            calls.append(title)
            if title == "Bad Task":
                return {"ok": False, "error": "boom"}
            return {"handoff": "good output", "cost_usd": 0.1}

        scheduler = AutonomousScheduler(
            self.root,
            engine_exec_fn=flaky_engine,
            reviewer_fn=lambda t: {"passed": True, "evidence": "ok"},
        )
        res = scheduler.drain(max_tasks=5)

        self.assertIn("Bad Task", calls)
        self.assertIn("Good Branch", calls)
        self.assertNotIn("Blocked Downstream", calls)
        self.assertEqual(len(res["failed"]), 1)
        self.assertEqual(res["failed"][0]["task_id"], graph["id_map"]["bad"])
        self.assertEqual(res["failed"][0]["stage"], "spawn")
        self.assertEqual(len(res["verified"]), 1)
        self.assertEqual(res["verified"][0]["task_id"], graph["id_map"]["good"])
        self.assertEqual(res["stop_reason"], "blocked")

    def test_drain_isolates_verifier_exception(self):
        graph = create_task_graph(
            self.root,
            [
                {
                    "key": "bad_ver",
                    "title": "Bad Verifier",
                    "source_refs": ["ref:1"],
                    "verifier_spec": {"type": "independent_review"},
                },
                {
                    "key": "ok",
                    "title": "Ok Task",
                    "source_refs": ["ref:2"],
                    "verifier_spec": {"type": "independent_review"},
                },
            ],
        )

        def reviewer(task):
            if task["id"] == graph["id_map"]["bad_ver"]:
                raise RuntimeError("reviewer unavailable")
            return {"passed": True, "evidence": "fine"}

        scheduler = AutonomousScheduler(
            self.root,
            engine_exec_fn=lambda ctx: {"handoff": "done"},
            reviewer_fn=reviewer,
        )
        res = scheduler.drain(max_tasks=5)

        self.assertEqual(len(res["executed"]), 2)
        self.assertEqual(len(res["verified"]), 1)
        self.assertEqual(len(res["failed"]), 1)
        self.assertEqual(res["failed"][0]["stage"], "verify")
        self.assertIn("reviewer unavailable", res["failed"][0]["error"])
        self.assertEqual(res["stop_reason"], "blocked")

    def test_drain_returns_awaiting_verification_for_submitted_blocker(self):
        create_task_graph(
            self.root,
            [
                {"key": "a", "title": "Step A", "source_refs": ["ref:a"]},
                {
                    "key": "b",
                    "title": "Step B",
                    "depends_on": ["a"],
                    "source_refs": ["ref:b"],
                },
            ],
        )
        scheduler = AutonomousScheduler(
            self.root,
            engine_exec_fn=lambda ctx: {"handoff": "submitted without verifier"},
        )
        res = scheduler.drain(max_tasks=5)
        self.assertEqual(len(res["executed"]), 1)
        self.assertEqual(res["stop_reason"], "awaiting_verification")

        # Calling drain() again with no new ready tasks still reports awaiting_verification.
        res2 = scheduler.drain(max_tasks=5)
        self.assertEqual(res2["executed"], [])
        self.assertEqual(res2["stop_reason"], "awaiting_verification")


class VerifierStatusGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_run_verifier_rejects_non_submitted_with_zero_side_effects(self):
        marker = self.root / "ran.txt"
        cmd_spec = {
            "type": "command",
            "command": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"],
        }
        review_calls = []

        def spy_reviewer(task):
            review_calls.append(task["id"])
            return {"passed": True, "evidence": "should not run"}

        pending = state.task_new(self.root, "pending", source_refs=["ref:1"], verifier_spec=cmd_spec)
        claimed_src = state.task_new(
            self.root,
            "claimed",
            source_refs=["ref:1"],
            verifier_spec={"type": "independent_review"},
        )
        state.task_claim(self.root, claimed_src["id"], owner="alice")

        paused_src = state.task_new(
            self.root,
            "paused",
            source_refs=["ref:1"],
            verifier_spec={"type": "file_check", "path": "missing.txt"},
        )
        state.task_pause(self.root, paused_src["id"], reason="wait")

        cancelled_src = state.task_new(self.root, "cancelled", source_refs=["ref:1"], verifier_spec=cmd_spec)
        state.task_cancel(self.root, cancelled_src["id"], reason="drop")

        for task, expected_status in (
            (pending, "pending"),
            (claimed_src, "claimed"),
            (paused_src, "paused"),
            (cancelled_src, "cancelled"),
        ):
            with self.subTest(status=expected_status):
                with self.assertRaisesRegex(RuntimeError, f"not awaiting verification \\(status={expected_status}\\)"):
                    run_verifier(self.root, task["id"], reviewer_fn=spy_reviewer)
                self.assertEqual(state.task_show(self.root, task["id"])["status"], expected_status)

        self.assertFalse(marker.exists())
        self.assertEqual(review_calls, [])


if __name__ == "__main__":
    unittest.main()
