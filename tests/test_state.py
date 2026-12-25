"""Independent tests for fom.state (control tasks + workspace SQL)."""

import argparse
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from fom import state


def make_parser():
    parser = argparse.ArgumentParser(prog="fom")
    sub = parser.add_subparsers(dest="command", required=True)
    state.register(sub)
    return parser


class StateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.info = state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------

    def new_task(self, title="task", **kwargs):
        return state.task_new(self.root, title, **kwargs)

    def claimed_task(self, title="task", owner="alice", lease_seconds=60, **kwargs):
        task = self.new_task(title, **kwargs)
        return state.task_claim(self.root, task["id"], owner=owner, lease_seconds=lease_seconds)

    def submitted_task(self, **kwargs):
        task = self.claimed_task(**kwargs)
        return state.task_submit(
            self.root, task["id"], task["token"], handoff="see output", result="done"
        )

    def cli(self, *argv):
        parser = make_parser()
        ns = parser.parse_args(list(argv))
        ns.root = self.root
        result = ns.func(ns)
        json.dumps(result, ensure_ascii=False)
        return result

    def control_path(self):
        return self.root / ".fom" / "control.sqlite3"

    def tamper_task(self, task_id, **fields):
        conn = sqlite3.connect(str(self.control_path()))
        try:
            cols = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*fields.values(), task_id))
            conn.commit()
        finally:
            conn.close()

    # -- init / new / list / show ---------------------------------------

    def test_init_layout_and_idempotent_with_chinese_path(self):
        base = self.root / "中文 项目"
        root = base / "工作区"
        first = state.init(root)
        second = state.init(root)
        self.assertEqual(first, second)
        fom = root / ".fom"
        self.assertEqual([p.name for p in root.iterdir()], [".fom"])
        self.assertTrue((fom / "control.sqlite3").is_file())
        self.assertTrue((fom / "workspace").is_dir())
        self.assertEqual(Path(first["control"]), fom / "control.sqlite3")
        self.assertEqual(Path(first["spaces"]["private"]), fom / "workspace" / "private.sqlite3")
        self.assertEqual(Path(first["spaces"]["shared"]), fom / "workspace" / "shared.sqlite3")
        self.assertEqual(set(first), {"root", "fom", "control", "spaces"})

    def test_new_defaults_show_and_json(self):
        task = self.new_task(
            "  整理 数据  ",
            description="  desc  ",
            source_refs=[" file:a ", "file:b", "file:a"],
            input_version="v2",
        )
        json.dumps(task, ensure_ascii=False)
        self.assertRegex(task["id"], r"^task-[0-9a-f]{12}$")
        self.assertEqual(task["title"], "整理 数据")
        self.assertEqual(task["description"], "desc")
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["source_refs"], ["file:a", "file:b"])
        self.assertEqual(task["input_version"], "v2")
        self.assertEqual(task["result"], "")
        self.assertEqual(task["handoff"], "")
        self.assertIsNone(task["claim_token"])
        self.assertIsNone(task["lease_until"])
        self.assertTrue(task["created_at"])
        self.assertTrue(task["updated_at"])

        shown = state.task_show(self.root, task["id"])
        self.assertEqual(shown["id"], task["id"])
        self.assertEqual([e["event"] for e in shown["history"]], ["created"])
        self.assertEqual(shown["history"][0]["detail"], {"input_version": "v2"})

    def test_new_rejects_empty_title_and_refs(self):
        with self.assertRaises(ValueError):
            state.task_new(self.root, "")
        with self.assertRaises(ValueError):
            state.task_new(self.root, "   ")
        with self.assertRaises(ValueError):
            state.task_new(self.root, "x", source_refs=["ok", "  "])

    def test_show_missing_task(self):
        with self.assertRaises(ValueError):
            state.task_show(self.root, "task-doesnotexist")

    def test_list_and_status_filter(self):
        a = self.new_task("a")
        b = self.new_task("b")
        c = self.claimed_task("c")
        all_tasks = state.task_list(self.root)
        self.assertEqual({t["id"] for t in all_tasks}, {a["id"], b["id"], c["id"]})
        pending = state.task_list(self.root, status="pending")
        self.assertEqual({t["id"] for t in pending}, {a["id"], b["id"]})
        claimed = state.task_list(self.root, status="CLAIMED")
        self.assertEqual([t["id"] for t in claimed], [c["id"]])
        self.assertEqual(state.task_list(self.root, status="verified"), [])

    # -- claim / lease / token ------------------------------------------

    def test_claim_atomic_and_second_claim_rejected(self):
        task = self.new_task("claim me")
        claimed = state.task_claim(self.root, task["id"], owner="alice", lease_seconds=120)
        json.dumps(claimed)
        self.assertEqual(claimed["status"], "claimed")
        self.assertEqual(claimed["owner"], "alice")
        self.assertTrue(claimed["token"])
        self.assertEqual(claimed["claim_token"], claimed["token"])
        self.assertGreater(claimed["lease_until"], time.time())
        self.assertTrue(claimed["claimed_at"])
        with self.assertRaises(RuntimeError):
            state.task_claim(self.root, task["id"], owner="bob")
        shown = state.task_show(self.root, task["id"])
        self.assertEqual(shown["owner"], "alice")
        self.assertEqual([e["event"] for e in shown["history"]], ["created", "claimed"])

    def test_claim_requires_existing_task_and_valid_lease(self):
        with self.assertRaises(ValueError):
            state.task_claim(self.root, "task-nope")
        task = self.new_task("x")
        for bad in (0, -5, "abc", float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                state.task_claim(self.root, task["id"], lease_seconds=bad)
        shown = state.task_show(self.root, task["id"])
        self.assertEqual(shown["status"], "pending")

    def test_claim_concurrent_only_one_winner(self):
        task = self.new_task("race")
        n = 8
        barrier = threading.Barrier(n)
        winners = []
        errors = []
        lock = threading.Lock()

        def worker(i):
            barrier.wait()
            try:
                res = state.task_claim(self.root, task["id"], owner=f"w{i}", lease_seconds=30)
                with lock:
                    winners.append(res)
            except Exception as exc:  # noqa: BLE001 - test collects all failures
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(winners), 1)
        self.assertEqual(len(errors), n - 1)
        self.assertTrue(all(isinstance(e, RuntimeError) for e in errors))
        shown = state.task_show(self.root, task["id"])
        self.assertEqual(shown["owner"], winners[0]["owner"])
        self.assertEqual([e["event"] for e in shown["history"]], ["created", "claimed"])

    def test_expired_lease_blocks_submit_and_allows_reclaim(self):
        task = state.task_claim(
            self.root,
            self.new_task("lease", source_refs=["ref:a"])["id"],
            owner="alice",
            lease_seconds=0.08,
        )
        time.sleep(0.2)
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, task["id"], task["token"], handoff="late")
        self.assertEqual(state.task_show(self.root, task["id"])["status"], "claimed")

        bob = state.task_claim(self.root, task["id"], owner="bob", lease_seconds=60)
        self.assertNotEqual(bob["token"], task["token"])
        self.assertEqual(bob["owner"], "bob")
        # Alice's stale token can no longer overwrite the new claim.
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, task["id"], task["token"], handoff="stale")
        submitted = state.task_submit(self.root, task["id"], bob["token"], handoff="fresh")
        self.assertEqual(submitted["status"], "submitted")
        self.assertEqual(submitted["owner"], "bob")
        self.assertEqual(submitted["handoff"], "fresh")

    # -- submit ----------------------------------------------------------

    def test_submit_requires_claimed_status_and_token(self):
        task = self.new_task("s", source_refs=["ref:1"])
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, task["id"], "whatever", handoff="h")
        with self.assertRaises(ValueError):
            state.task_submit(self.root, "task-missing", "whatever", handoff="h")
        claimed = state.task_claim(self.root, task["id"], owner="alice")
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, task["id"], "wrong-token", handoff="h")
        self.assertEqual(state.task_show(self.root, task["id"])["status"], "claimed")
        submitted = state.task_submit(self.root, task["id"], claimed["token"], handoff="h")
        self.assertEqual(submitted["status"], "submitted")
        self.assertIsNone(submitted["claim_token"])
        self.assertIsNone(submitted["lease_until"])
        self.assertTrue(submitted["submitted_at"])
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, task["id"], claimed["token"], handoff="again")

    def test_submit_requires_handoff_and_source_refs(self):
        claimed = self.claimed_task("no refs")
        with self.assertRaises(ValueError):
            state.task_submit(self.root, claimed["id"], claimed["token"], handoff="   ")
        with self.assertRaises(ValueError):
            state.task_submit(self.root, claimed["id"], claimed["token"], handoff="h")
        # Failed attempts rolled back: still claimed, can submit with a source.
        self.assertEqual(state.task_show(self.root, claimed["id"])["status"], "claimed")
        done = state.task_submit(
            self.root,
            claimed["id"],
            claimed["token"],
            handoff="h",
            result="answer",
            source_refs=["ref:new", "ref:new"],
        )
        self.assertEqual(done["source_refs"], ["ref:new"])
        self.assertEqual(done["result"], "answer")

        claimed2 = self.claimed_task("existing refs", source_refs=["ref:a"])
        done2 = state.task_submit(
            self.root,
            claimed2["id"],
            claimed2["token"],
            handoff="h2",
            source_refs=["ref:a", "ref:b"],
        )
        self.assertEqual(done2["source_refs"], ["ref:a", "ref:b"])

    def test_submit_input_version_mismatch(self):
        claimed = self.claimed_task("versioned", input_version="v1", source_refs=["ref:a"])
        with self.assertRaises(RuntimeError):
            state.task_submit(
                self.root, claimed["id"], claimed["token"], handoff="h", input_version="v2"
            )
        self.assertEqual(state.task_show(self.root, claimed["id"])["status"], "claimed")
        ok = state.task_submit(
            self.root, claimed["id"], claimed["token"], handoff="h", input_version="v1"
        )
        self.assertEqual(ok["status"], "submitted")

    # -- verify ----------------------------------------------------------

    def test_verify_requires_submitted_status_and_evidence(self):
        pending = self.new_task("p")
        with self.assertRaises(RuntimeError):
            state.task_verify(self.root, pending["id"], evidence="ev")
        submitted = self.submitted_task(title="v", source_refs=["ref:a"])
        for bad in ("", "   ", None):
            with self.assertRaises(ValueError):
                state.task_verify(self.root, submitted["id"], evidence=bad)
        verified = state.task_verify(
            self.root, submitted["id"], evidence="row counts match", verifier="auditor"
        )
        json.dumps(verified)
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["evidence"], "row counts match")
        self.assertEqual(verified["verified_by"], "auditor")
        self.assertTrue(verified["verified_at"])
        self.assertEqual(verified["source_refs"], ["ref:a"])
        self.assertEqual(verified["handoff"], "see output")
        self.assertEqual(verified["result"], "done")

    def test_verify_requires_handoff_and_source_refs_even_if_tampered(self):
        task = self.submitted_task(title="guards", source_refs=["ref:a"])
        self.tamper_task(task["id"], handoff="")
        with self.assertRaises(ValueError):
            state.task_verify(self.root, task["id"], evidence="ev")
        self.assertEqual(state.task_show(self.root, task["id"])["status"], "submitted")
        self.tamper_task(task["id"], handoff="restored", source_refs="[]")
        with self.assertRaises(ValueError):
            state.task_verify(self.root, task["id"], evidence="ev")
        self.assertEqual(state.task_show(self.root, task["id"])["status"], "submitted")
        self.tamper_task(task["id"], source_refs='["ref:restored"]')
        verified = state.task_verify(self.root, task["id"], evidence="ok")
        self.assertEqual(verified["status"], "verified")

    def test_reject_requests_revision_and_reclaim_cycle(self):
        claimed = self.claimed_task("revise", owner="alice", source_refs=["ref:a"])
        submitted = state.task_submit(
            self.root, claimed["id"], claimed["token"], handoff="v1", result="bad"
        )
        with self.assertRaises(ValueError):
            state.task_verify(self.root, submitted["id"], evidence="   ", reject=True)
        rejected = state.task_verify(
            self.root, submitted["id"], evidence="missing totals", verifier="boss", reject=True
        )
        self.assertEqual(rejected["status"], "needs_revision")
        self.assertEqual(rejected["revision_note"], "missing totals")
        self.assertEqual(rejected["verified_by"], "boss")
        self.assertIsNone(rejected["verified_at"])

        claimed2 = state.task_claim(self.root, claimed["id"], owner="bob")
        self.assertEqual(claimed2["status"], "claimed")
        fixed = state.task_submit(
            self.root, claimed["id"], claimed2["token"], handoff="v2", result="good"
        )
        self.assertEqual(fixed["status"], "submitted")
        self.assertEqual(fixed["revision_note"], "")
        self.assertEqual(fixed["handoff"], "v2")
        self.assertEqual(fixed["result"], "good")
        verified = state.task_verify(self.root, claimed["id"], evidence="totals match", verifier="boss")
        self.assertEqual(verified["status"], "verified")

    def test_history_events_order_and_actors(self):
        t = self.claimed_task("events", owner="alice", source_refs=["ref:a"])
        sub = state.task_submit(self.root, t["id"], t["token"], handoff="v1")
        state.task_verify(self.root, sub["id"], evidence="no", verifier="rev1", reject=True)
        c2 = state.task_claim(self.root, t["id"], owner="bob")
        state.task_submit(self.root, t["id"], c2["token"], handoff="v2")
        state.task_verify(self.root, t["id"], evidence="yes", verifier="rev2")
        history = state.task_show(self.root, t["id"])["history"]
        self.assertEqual(
            [e["event"] for e in history],
            [
                "created",
                "claimed",
                "submitted",
                "revision_requested",
                "claimed",
                "submitted",
                "verified",
            ],
        )
        self.assertEqual(
            [e["actor"] for e in history[1:]], ["alice", "alice", "rev1", "bob", "bob", "rev2"]
        )
        self.assertEqual(history[3]["detail"], {"evidence": "no"})
        self.assertEqual(history[6]["detail"], {"evidence": "yes"})
        seqs = [e["seq"] for e in history]
        self.assertEqual(seqs, sorted(seqs))
        json.dumps(history, ensure_ascii=False)

    def test_verified_is_terminal(self):
        task = self.submitted_task(title="final", source_refs=["ref:a"])
        state.task_verify(self.root, task["id"], evidence="ok")
        with self.assertRaises(RuntimeError):
            state.task_claim(self.root, task["id"], owner="bob")
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, task["id"], "any", handoff="h")
        with self.assertRaises(RuntimeError):
            state.task_verify(self.root, task["id"], evidence="again")
        with self.assertRaises(RuntimeError):
            state.task_pause(self.root, task["id"], reason="no")
        with self.assertRaises(RuntimeError):
            state.task_resume(self.root, task["id"])

    # -- pause / resume --------------------------------------------------

    def test_pause_resume_pending(self):
        task = self.new_task("p")
        paused = state.task_pause(self.root, task["id"], reason="waiting for input")
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["paused_from"], "pending")
        self.assertEqual(paused["pause_reason"], "waiting for input")
        with self.assertRaises(RuntimeError):
            state.task_claim(self.root, task["id"], owner="alice")
        with self.assertRaises(RuntimeError):
            state.task_pause(self.root, task["id"], reason="again")
        resumed = state.task_resume(self.root, task["id"])
        self.assertEqual(resumed["status"], "pending")
        self.assertIsNone(resumed["paused_from"])
        self.assertEqual(resumed["pause_reason"], "")
        again = state.task_claim(self.root, task["id"], owner="alice")
        self.assertEqual(again["status"], "claimed")

    def test_pause_claimed_token_and_stale_claimant(self):
        task = self.claimed_task("p2", owner="alice")
        with self.assertRaises(RuntimeError):
            state.task_pause(self.root, task["id"], reason="bad", token="wrong")
        self.assertEqual(state.task_show(self.root, task["id"])["status"], "claimed")
        paused = state.task_pause(self.root, task["id"], reason="hold", token=task["token"])
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["paused_from"], "claimed")
        self.assertIsNone(paused["claim_token"])
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, task["id"], task["token"], handoff="h")
        state.task_resume(self.root, task["id"])
        with self.assertRaises(RuntimeError):
            state.task_submit(self.root, task["id"], task["token"], handoff="h")
        bob = state.task_claim(self.root, task["id"], owner="bob")
        self.assertNotEqual(bob["token"], task["token"])

    def test_pause_without_token_and_invalid_states(self):
        task = self.claimed_task("p3", owner="alice")
        paused = state.task_pause(self.root, task["id"], reason="admin")
        self.assertEqual(paused["status"], "paused")
        submitted = self.submitted_task(title="p4", source_refs=["ref:a"])
        with self.assertRaises(RuntimeError):
            state.task_pause(self.root, submitted["id"], reason="too late")
        with self.assertRaises(ValueError):
            state.task_pause(self.root, "task-missing", reason="x")
        with self.assertRaises(ValueError):
            state.task_resume(self.root, "task-missing")
        with self.assertRaises(RuntimeError):
            state.task_resume(self.root, submitted["id"])

    # -- workspace SQL ---------------------------------------------------

    def test_workspace_crud_private_and_shared_separate(self):
        out = state.db_sql(self.root, "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT)")
        self.assertEqual(out["space"], "private")
        self.assertEqual(Path(out["database"]), self.root / ".fom" / "workspace" / "private.sqlite3")
        self.assertEqual(out["statements"], 1)
        out = state.db_sql(
            self.root,
            "INSERT INTO t(name) VALUES ('甲'), ('乙'); "
            "UPDATE t SET name = '丙' WHERE id = 1; "
            "SELECT id, name FROM t ORDER BY id;",
        )
        json.dumps(out, ensure_ascii=False)
        self.assertEqual(out["statements"], 3)
        self.assertEqual(out["columns"], ["id", "name"])
        self.assertEqual(out["rows"], [[1, "丙"], [2, "乙"]])
        self.assertEqual(out["rowcount"], 2)
        self.assertEqual(len(out["results"]), 3)
        self.assertEqual(out["results"][0]["rowcount"], 2)
        self.assertEqual(out["results"][0]["last_insert_rowid"], 2)

        shared = state.db_sql(
            self.root,
            "CREATE TABLE t(v TEXT); INSERT INTO t VALUES ('shared'); SELECT * FROM t",
            space="project",
        )
        self.assertEqual(shared["space"], "shared")
        self.assertEqual(Path(shared["database"]), self.root / ".fom" / "workspace" / "shared.sqlite3")
        self.assertEqual(shared["rows"], [["shared"]])
        private = state.db_sql(self.root, "SELECT * FROM t ORDER BY id")
        self.assertEqual(private["rows"], [[1, "丙"], [2, "乙"]])
        shared2 = state.db_sql(self.root, "SELECT * FROM t", space="shared")
        self.assertEqual(shared2["rows"], [["shared"]])

        # Control database is separate and contains control tables.
        control = state.db_sql(
            self.root, "SELECT name FROM sqlite_master WHERE type='table' AND name='tasks'"
        )
        self.assertEqual(control["rows"], [])
        with self.assertRaises(RuntimeError):
            state.db_sql(self.root, "SELECT * FROM tasks")
        conn = sqlite3.connect(str(self.control_path()))
        try:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertIn("tasks", names)
        self.assertIn("task_events", names)

    def test_workspace_value_types_and_json(self):
        out = state.db_sql(self.root, "SELECT NULL AS n, 42 AS i, 2.5 AS f, '中文' AS s, x'00ff' AS b")
        json.dumps(out, ensure_ascii=False)
        self.assertEqual(out["rows"], [[None, 42, 2.5, "中文", "hex:00ff"]])
        self.assertEqual(out["columns"], ["n", "i", "f", "s", "b"])

    def test_workspace_trigger_and_quoted_semicolons(self):
        out = state.db_sql(
            self.root,
            """
            CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT, total INTEGER DEFAULT 0);
            CREATE TABLE audit(msg TEXT);
            CREATE TRIGGER tr AFTER INSERT ON items
            BEGIN
                INSERT INTO audit(msg) VALUES ('new:' || new.name);
                UPDATE items SET total = total + 1 WHERE id = new.id;
            END;
            INSERT INTO items(name) VALUES ('a;b--c');
            SELECT name, total FROM items;
            SELECT msg FROM audit;
            """,
        )
        self.assertEqual(out["statements"], 6)
        self.assertEqual(out["rows"], [["new:a;b--c"]])
        self.assertEqual(out["results"][4]["rows"], [["a;b--c", 1]])

    def test_workspace_blocks_attach_detach_and_control_access(self):
        control = str(self.control_path()).replace("'", "''")
        attacks = [
            f"ATTACH DATABASE '{control}' AS ctl",
            f"attach database '{control}' as ctl; SELECT * FROM ctl.tasks",
            "DETACH DATABASE main",
            f"VACUUM INTO '{control}'",
            f"VACUUM /* comment */ INTO '{self.root / 'evil.db'}'",
            f"SELECT 1; ATTACH DATABASE '{control}' AS ctl",
            "PRAGMA writable_schema = ON",
            "PRAGMA temp_store_directory = 'C:/'",
        ]
        for sql in attacks:
            with self.subTest(sql=sql):
                with self.assertRaises((RuntimeError, ValueError)):
                    state.db_sql(self.root, sql)
        self.assertFalse((self.root / "evil.db").exists())
        # Control database still intact and fully usable.
        task = self.new_task("still works")
        self.assertEqual(state.task_show(self.root, task["id"])["status"], "pending")

    def test_workspace_errors_and_spaces(self):
        for sql in ("", "   ", "-- just a comment\n", "/* block */"):
            with self.assertRaises(ValueError):
                state.db_sql(self.root, sql)
        with self.assertRaises(ValueError):
            state.db_sql(self.root, "SELECT 1", space="control")
        with self.assertRaises(RuntimeError):
            state.db_sql(self.root, "SELECT * FROM missing_table")
        with self.assertRaises(ValueError):
            state.db_sql(self.root, None)

    # -- CLI registration ------------------------------------------------

    def test_cli_task_and_db_flow(self):
        created = self.cli(
            "task",
            "new",
            "CLI 任务",
            "--description",
            "from cli",
            "--source",
            "file:a",
            "--input-version",
            "v2",
        )
        tid = created["id"]
        self.assertEqual(created["status"], "pending")
        self.assertEqual(created["source_refs"], ["file:a"])

        listed = self.cli("task", "list", "--status", "pending")
        self.assertEqual([t["id"] for t in listed], [tid])
        shown = self.cli("task", "show", tid)
        self.assertEqual(shown["history"][0]["event"], "created")

        claimed = self.cli("task", "claim", tid, "--owner", "cli-owner", "--lease-seconds", "60")
        self.assertEqual(claimed["status"], "claimed")
        self.assertTrue(claimed["token"])

        submitted = self.cli(
            "task",
            "submit",
            tid,
            "--token",
            claimed["token"],
            "--handoff",
            "handoff text",
            "--result",
            "r1",
            "--source",
            "file:b",
            "--input-version",
            "v2",
        )
        self.assertEqual(submitted["status"], "submitted")
        self.assertEqual(submitted["source_refs"], ["file:a", "file:b"])
        self.assertEqual(submitted["handoff"], "handoff text")
        self.assertEqual(submitted["result"], "r1")

        rejected = self.cli(
            "task", "verify", tid, "--evidence", "fix it", "--verifier", "auditor", "--reject"
        )
        self.assertEqual(rejected["status"], "needs_revision")
        self.assertEqual(rejected["revision_note"], "fix it")

        claimed2 = self.cli("task", "claim", tid, "--owner", "owner2")
        self.cli("task", "submit", tid, "--token", claimed2["token"], "--handoff", "fixed")
        verified = self.cli("task", "verify", tid, "--evidence", "checked", "--verifier", "auditor")
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["verified_by"], "auditor")

        t2 = self.cli("task", "new", "pause me")
        paused = self.cli("task", "pause", t2["id"], "--reason", "waiting")
        self.assertEqual(paused["status"], "paused")
        resumed = self.cli("task", "resume", t2["id"])
        self.assertEqual(resumed["status"], "pending")

        db = self.cli("db", "sql", "CREATE TABLE k(x); INSERT INTO k VALUES (7); SELECT x FROM k")
        self.assertEqual(db["space"], "private")
        self.assertEqual(db["rows"], [[7]])
        self.assertTrue(Path(db["database"]).is_file())
        proj = self.cli(
            "db",
            "sql",
            "CREATE TABLE k(y); INSERT INTO k VALUES ('p'); SELECT y FROM k",
            "--space",
            "project",
        )
        self.assertEqual(proj["space"], "shared")
        self.assertEqual(proj["rows"], [["p"]])
        shared = self.cli("db", "sql", "SELECT * FROM k", "--space", "shared")
        self.assertEqual(shared["rows"], [["p"]])
        private = self.cli("db", "sql", "SELECT * FROM k")
        self.assertEqual(private["rows"], [[7]])


if __name__ == "__main__":
    unittest.main()
