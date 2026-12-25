"""FoM v0.6 performance, pooling, rollback, and migration tests for state/dag."""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from fom import state
from fom.orchestrator import dag
from fom.runtime import db

_LEGACY_SCHEMA_SQL = """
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
VALUES ('task-legacy-sameino', 'Legacy Same Inode', 'pending', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
"""


def _ten_node_dag() -> list[dict]:
    return [
        {"key": "n0", "title": "Init root"},
        {"key": "n1", "title": "Fetch A", "depends_on": ["n0"]},
        {"key": "n2", "title": "Fetch B", "depends_on": ["n0"]},
        {"key": "n3", "title": "Fetch C", "depends_on": ["n0"]},
        {"key": "n4", "title": "Parse A", "depends_on": ["n1"]},
        {"key": "n5", "title": "Parse B", "depends_on": ["n2"]},
        {"key": "n6", "title": "Parse C", "depends_on": ["n3"]},
        {"key": "n7", "title": "Merge AB", "depends_on": ["n4", "n5"]},
        {"key": "n8", "title": "Merge BC", "depends_on": ["n5", "n6"]},
        {"key": "n9", "title": "Finalize", "depends_on": ["n7", "n8"]},
    ]


class StatePerfAndPoolingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        state.init(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_pooled_50x_task_new_speedup_and_clean_close(self):
        unpooled_root = self.root / "unpooled"
        pooled_root = self.root / "pooled"
        state.init(unpooled_root)
        state.init(pooled_root)

        # Warm up both workspaces once.
        state.task_new(unpooled_root, "warm")
        with db.pooled(state._control_path(pooled_root)):
            state.task_new(pooled_root, "warm")

        t0 = time.perf_counter()
        for i in range(50):
            state.task_new(unpooled_root, f"u-{i}")
        unpooled_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        with db.pooled(state._control_path(pooled_root)):
            for i in range(50):
                state.task_new(pooled_root, f"p-{i}")
        pooled_ms = (time.perf_counter() - t1) * 1000.0

        self.assertEqual(len(state.task_list(unpooled_root)), 51)
        self.assertEqual(len(state.task_list(pooled_root)), 51)
        # Pooled batch should be meaningfully faster than 50 open/close cycles.
        self.assertLess(pooled_ms * 2.0, unpooled_ms, f"pooled={pooled_ms:.2f}ms, unpooled={unpooled_ms:.2f}ms")

        # Outer pooled exit must release the file lock immediately (zero WinError 32).
        cpath = state._control_path(pooled_root)
        backup = cpath.with_suffix(".moved.sqlite3")
        cpath.rename(backup)
        backup.rename(cpath)

    def test_create_task_graph_10_nodes_pooled_fast_and_valid(self):
        nodes = _ten_node_dag()
        warm_ws = self.root / "dag_warm"
        state.init(warm_ws)
        dag.create_task_graph(warm_ws, nodes)

        run_ws = self.root / "dag_run"
        state.init(run_ws)
        t0 = time.perf_counter()
        out = dag.create_task_graph(run_ws, nodes)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.assertEqual(len(out["order"]), 10)
        self.assertEqual(len(out["id_map"]), 10)
        self.assertEqual(len(state.task_list(run_ws)), 10)
        order = out["order"]
        id_map = out["id_map"]
        self.assertLess(order.index(id_map["n0"]), order.index(id_map["n1"]))
        self.assertLess(order.index(id_map["n7"]), order.index(id_map["n9"]))
        self.assertLess(order.index(id_map["n8"]), order.index(id_map["n9"]))
        # Sanity ceiling well below the v0.5 baseline (~32 ms).
        self.assertLess(elapsed_ms, 20.0, f"dag_create_10 took {elapsed_ms:.2f}ms")

    def test_transaction_rollback_integrity_inside_pooled(self):
        cpath = state._control_path(self.root)
        u_a = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        id_a = "task-" + u_a.hex[:12]
        u_b = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        id_b = "task-" + u_b.hex[:12]

        with db.pooled(cpath):
            with mock.patch("fom.state.uuid.uuid4", return_value=u_a):
                state.task_new(self.root, "node-a", depends_on=[id_b])
            before = len(state.task_list(self.root))

            # Cycle error must roll back cleanly without poisoning the pooled connection.
            with mock.patch("fom.state.uuid.uuid4", return_value=u_b):
                with self.assertRaisesRegex(ValueError, "cycle"):
                    state.task_new(self.root, "node-b", depends_on=[id_a], validate_deps=True)
            self.assertEqual(len(state.task_list(self.root)), before)

            # Forced error mid-transaction must roll back partial INSERT/UPDATE.
            with self.assertRaisesRegex(RuntimeError, "boom"):
                with state._control_tx(self.root) as conn:
                    conn.execute(
                        "INSERT INTO tasks(id, title, status, created_at, updated_at) "
                        "VALUES ('task-rolledback', 'nope', 'pending', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
                    )
                    raise RuntimeError("boom")
            self.assertEqual(len(state.task_list(self.root)), before)

            # Subsequent write on the same pooled connection succeeds cleanly.
            ok = state.task_new(self.root, "after-rollback", source_refs=["ref:ok"])
            self.assertEqual(ok["status"], "pending")
            self.assertEqual(len(state.task_list(self.root)), before + 1)

    def test_create_task_graph_without_prior_init_closes_cleanly(self):
        fresh = self.root / "fresh_no_init"
        fresh.mkdir()
        out = dag.create_task_graph(fresh, _ten_node_dag())
        self.assertEqual(len(out["order"]), 10)
        # Verify directory cleanup does not hit WinError 32.
        with tempfile.TemporaryDirectory() as td2:
            sub = Path(td2) / "ws"
            dag.create_task_graph(sub, _ten_node_dag())

    def test_same_inode_legacy_schema_migration_via_user_version(self):
        cpath = state._control_path(self.root)
        # Ensure initialized & cached in db._INIT_DONE.
        state.task_new(self.root, "initial")
        self.assertFalse(db.needs_init(cpath, "control"))
        orig_ino = cpath.stat().st_ino

        # Replace schema IN-PLACE on the exact same inode with legacy schema and user_version=0.
        conn = sqlite3.connect(str(cpath))
        try:
            conn.executescript(
                "DROP TABLE IF EXISTS task_events; DROP TABLE IF EXISTS tasks; PRAGMA user_version = 0;"
                + _LEGACY_SCHEMA_SQL
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(cpath.stat().st_ino, orig_ino)

        # Even though needs_init is False for this inode, user_version=0 triggers migration!
        shown = state.task_show(self.root, "task-legacy-sameino")
        self.assertEqual(shown["title"], "Legacy Same Inode")
        self.assertIsNone(shown["parent_id"])
        self.assertEqual(shown["depends_on"], [])
        self.assertEqual(shown["verifier_spec"], {})
        self.assertIsNone(shown["budget_usd"])
        self.assertIsNone(shown["heartbeat_at"])

        claimed = state.task_claim(self.root, "task-legacy-sameino", owner="migrated-worker")
        self.assertEqual(claimed["status"], "claimed")
        self.assertIsNotNone(claimed["heartbeat_at"])


if __name__ == "__main__":
    unittest.main()
