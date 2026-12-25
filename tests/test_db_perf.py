"""Unit and performance tests for FoM v0.6 shared runtime primitives."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fom import catalog
from fom.runtime import (
    ApprovalNotifier,
    CheckpointManager,
    IndexCache,
    MemoryInvertedIndex,
    approval_notifier,
    atomic_write_json,
    configure_conn,
    mark_initialized,
    needs_init,
    now_iso,
    open_conn,
    pooled,
    read_json,
    reset_init_cache,
    stat_sig,
    tokenize,
    use_conn,
)


class TestJsonAndTimeHelpers(unittest.TestCase):
    def test_now_iso_format(self):
        ts = now_iso()
        self.assertTrue(ts.endswith("Z"))
        self.assertIn("T", ts)
        self.assertEqual(len(ts), 24)  # YYYY-MM-DDTHH:MM:SS.mmmZ

    def test_read_and_atomic_write_json(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sub" / "data.json"
            self.assertEqual(read_json(p, default={"missing": True}), {"missing": True})
            payload = {"name": "中文测试", "values": [1, 2, 3]}
            atomic_write_json(p, payload)
            self.assertEqual(read_json(p), payload)
            # Corrupt JSON falls back to default
            p.write_text("{not valid json", encoding="utf-8")
            self.assertIsNone(read_json(p))
            self.assertEqual(read_json(p, default=[]), [])
            # Serialization error leaves no stray temp files
            bad_path = Path(td) / "sub" / "bad.json"
            with self.assertRaises(TypeError):
                atomic_write_json(bad_path, {"bad": object()})
            self.assertFalse(bad_path.exists())
            tmps = list((Path(td) / "sub").glob("*.tmp"))
            self.assertEqual(tmps, [])


class TestDbPoolAndStatSig(unittest.TestCase):
    def test_pooled_nested_reuse_and_windows_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "nested.db"
            with pooled(db) as c1:
                c1.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
                c1.execute("INSERT INTO t(v) VALUES('a')")
                c1.commit()
                with pooled(db) as c2:
                    self.assertIs(c1, c2)
                    c2.execute("INSERT INTO t(v) VALUES('b')")
                    c2.commit()
                    reused, should_close = open_conn(db)
                    self.assertIs(reused, c1)
                    self.assertFalse(should_close)
                    with use_conn(db) as c3:
                        self.assertIs(c3, c1)
                        rows = c3.execute("SELECT v FROM t ORDER BY id").fetchall()
                        self.assertEqual([r["v"] for r in rows], ["a", "b"])
            # After outermost exit, c1 must be closed deterministically.
            with self.assertRaises(sqlite3.ProgrammingError):
                c1.execute("SELECT 1")
            # Outside pooled(), open_conn returns a fresh connection with should_close=True.
            fresh, should_close = open_conn(db)
            self.assertTrue(should_close)
            self.assertIsNot(fresh, c1)
            fresh.close()
        # Exiting TemporaryDirectory with no WinError 32 confirms handles are closed.

    def test_pooled_authorizer_scoped_and_not_wiped_by_nested_call(self):
        def deny_insert(action, *_args):
            if action == sqlite3.SQLITE_INSERT:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "auth.db"
            with pooled(db) as c:
                c.execute("CREATE TABLE t(v TEXT)")
                c.commit()
            with pooled(db, authorizer=deny_insert) as c1:
                with pooled(db) as c2:
                    self.assertIs(c1, c2)
                    with self.assertRaises(sqlite3.DatabaseError):
                        c2.execute("INSERT INTO t(v) VALUES('blocked')")
                with use_conn(db) as c3:
                    self.assertIs(c1, c3)
                    with self.assertRaises(sqlite3.DatabaseError):
                        c3.execute("INSERT INTO t(v) VALUES('blocked2')")

    def test_pooled_thread_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "threads.db"
            ids: list[int] = []
            lock = threading.Lock()
            barrier = threading.Barrier(2)

            def worker():
                with pooled(db) as c:
                    with lock:
                        ids.append(id(c))
                    barrier.wait(timeout=5)
                    c.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY)")
                    c.commit()

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(len(ids), 2)
            self.assertNotEqual(ids[0], ids[1])

    def test_configure_conn_validates_synchronous(self):
        conn = sqlite3.connect(":memory:")
        try:
            with self.assertRaises(ValueError):
                configure_conn(conn, synchronous="BOGUS")
            configure_conn(conn, wal=False, synchronous="NORMAL", foreign_keys=True)
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA temp_store").fetchone()[0], 2)  # MEMORY
            self.assertEqual(conn.execute("PRAGMA cache_size").fetchone()[0], -16000)
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 10000)
        finally:
            conn.close()

    def test_needs_init_detects_missing_empty_and_recreated_inode(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "init.db"
            reset_init_cache(db)
            self.assertTrue(needs_init(db))

            # Empty file must still require init even if mark_initialized is called.
            db.write_bytes(b"")
            self.assertTrue(needs_init(db))
            mark_initialized(db)
            self.assertTrue(needs_init(db))

            # Populated SQLite DB becomes initialized.
            with pooled(db) as c:
                c.execute("CREATE TABLE items(id INTEGER PRIMARY KEY)")
                c.commit()
            mark_initialized(db, tag="schema_v1")
            self.assertFalse(needs_init(db, tag="schema_v1"))
            self.assertTrue(needs_init(db, tag="schema_v2"))

            # Delete and recreate empty -> True
            db.unlink()
            self.assertTrue(needs_init(db, tag="schema_v1"))
            db.write_bytes(b"")
            self.assertTrue(needs_init(db, tag="schema_v1"))

            # Delete and recreate as a fresh non-empty DB (keep old file alive so OS
            # cannot reuse the inode!).
            db.unlink()
            with pooled(db) as c:
                c.execute("CREATE TABLE other(id INTEGER PRIMARY KEY)")
                c.commit()
            # Also explicitly verify a guaranteed distinct inode via a different file.
            # Write to db2 while db still exists, then replace or verify reset.
            db2 = Path(td) / "init_keep.db"
            with pooled(db2) as c:
                c.execute("CREATE TABLE k(id INTEGER PRIMARY KEY)")
                c.commit()
            # Swap via rename after holding original file so inode is guaranteed distinct.
            old_inode = Path(td) / "init_old.db"
            db.replace(old_inode)
            db2.replace(db)
            self.assertTrue(needs_init(db, tag="schema_v1"))
            mark_initialized(db, tag="schema_v1")
            self.assertFalse(needs_init(db, tag="schema_v1"))
            reset_init_cache(db)
            self.assertTrue(needs_init(db, tag="schema_v1"))

    def test_stat_sig_changes_on_db_and_wal_writes(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "sig.db"
            self.assertEqual(stat_sig(db), (-1, -1, -1, -1))
            with pooled(db, wal=True) as c:
                c.execute("CREATE TABLE logs(id INTEGER PRIMARY KEY, msg TEXT)")
                c.commit()
            sig1 = stat_sig(db)
            self.assertNotEqual(sig1[:2], (-1, -1))

            # Write a batch while keeping a WAL file active (or changing DB/WAL).
            with pooled(db, wal=True) as c:
                c.executemany(
                    "INSERT INTO logs(msg) VALUES(?)",
                    [(f"entry-{i}-" + ("x" * 64),) for i in range(50)],
                )
                c.commit()
                sig2 = stat_sig(db)
            sig3 = stat_sig(db)
            self.assertNotEqual(sig1, sig2)
            # WAL was written during sig2 (or checkpointed into main DB by sig3)
            self.assertTrue(sig2 != sig1 or sig3 != sig1)
            # Closing should keep DB signature valid (non-negative size)
            self.assertGreater(sig3[1], 0)


class TestApprovalNotifier(unittest.TestCase):
    def test_cross_thread_wakeup_latency(self):
        notifier = ApprovalNotifier()
        self.assertIsInstance(approval_notifier, ApprovalNotifier)
        ready = threading.Event()
        sent_at = [0.0]
        woke_at = [0.0]
        result = [False]

        def waiter():
            ready.set()
            result[0] = notifier.wait("appr-1", timeout=1.0)
            woke_at[0] = time.perf_counter()

        t = threading.Thread(target=waiter)
        t.start()
        self.assertTrue(ready.wait(timeout=1.0))
        time.sleep(0.01)
        sent_at[0] = time.perf_counter()
        notifier.notify("appr-1")
        t.join(timeout=1.0)
        self.assertTrue(result[0])
        latency_ms = (woke_at[0] - sent_at[0]) * 1000.0
        self.assertLess(latency_ms, 20.0, f"Wakeup too slow: {latency_ms:.3f}ms")
        # Waiter entry must be cleaned up when no threads are waiting.
        self.assertEqual(len(notifier._entries), 0)

    def test_timeout_and_cancel(self):
        notifier = ApprovalNotifier()
        self.assertFalse(notifier.wait("missing", timeout=0.015))
        cancel = threading.Event()
        cancel.set()
        self.assertFalse(notifier.wait("already-cancelled", timeout=0.5, cancel=cancel))

        cancel2 = threading.Event()
        t = threading.Timer(0.01, cancel2.set)
        t.start()
        start = time.perf_counter()
        res = notifier.wait("cancelled-midflight", timeout=1.0, cancel=cancel2)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        t.join(timeout=1.0)
        self.assertFalse(res)
        self.assertLess(elapsed_ms, 100.0)


class TestTextIndexAndCache(unittest.TestCase):
    def test_tokenize_matches_catalog_terms(self):
        samples = [
            "Everything 文件检索 es.exe",
            "snake_case_tool_v2 中文混合测试",
            "单",
            "数据库查询与索引优化 SQLite",
            "",
        ]
        for s in samples:
            for inc in (False, True):
                self.assertEqual(
                    tokenize(s, include_chars=inc),
                    catalog._terms(s, include_chars=inc),
                    f"Mismatch on {s!r} include_chars={inc}",
                )

    def test_memory_inverted_index_accuracy_and_speed(self):
        idx = MemoryInvertedIndex()
        idx.add(
            "tool:everything",
            "tool",
            [
                ("everything", 3.0),
                ("Everything 文件检索", 3.0),
                ("快速查找本机已索引文件与表格", 2.0),
            ],
        )
        idx.add(
            "tool:sqlite_ops",
            "tool",
            [
                ("sqlite_ops", 3.0),
                ("SQLite 数据库查询", 3.0),
                ("持久化结构化表格数据", 2.0),
            ],
        )
        idx.add(
            "mem:1",
            "memory",
            [("文件检索偏好", 3.0), ("优先使用 Everything 查找本机文件", 2.0)],
        )
        for i in range(120):
            idx.add(
                f"tool:extra_{i}",
                "tool",
                [(f"extra_tool_{i}", 3.0), (f"辅助工具节点 {i} 处理日志与报告", 2.0)],
            )

        res_cjk = idx.score("文件检索", kind="tool", limit=5)
        self.assertGreater(len(res_cjk), 0)
        self.assertEqual(res_cjk[0][0], "tool:everything")

        res_ascii = idx.score("sqlite", kind="tool", limit=5)
        self.assertGreater(len(res_ascii), 0)
        self.assertEqual(res_ascii[0][0], "tool:sqlite_ops")

        res_allowed = idx.score("文件", kind="tool", allowed_ids={"tool:sqlite_ops"})
        self.assertEqual(res_allowed, [])

        # Remove works cleanly
        idx.remove("tool:sqlite_ops")
        self.assertEqual(idx.score("sqlite", kind="tool"), [])

        # Empty query returns sorted 0.0 scores
        empty_res = idx.score("", kind="memory")
        self.assertEqual(empty_res, [("mem:1", 0.0)])

        # Performance: 100 queries over >120 docs must finish under 50ms
        start = time.perf_counter()
        for q in ("文件检索", "辅助工具", "extra_tool_42", "日志处理", "everything") * 20:
            idx.score(q, kind="tool", limit=10)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        self.assertLess(elapsed_ms, 50.0, f"100 queries took {elapsed_ms:.2f}ms")

    def test_index_cache_lru_and_sig_validation(self):
        cache = IndexCache(max_entries=2)
        i1, i2, i3 = MemoryInvertedIndex(), MemoryInvertedIndex(), MemoryInvertedIndex()
        sig_a = (1, 10, -1, -1)
        sig_b = (2, 20, -1, -1)
        cache.put("a", sig_a, i1)
        cache.put("b", sig_a, i2)
        self.assertIs(cache.get("a", sig_a), i1)  # refreshes "a" as MRU
        self.assertIsNone(cache.get("a", sig_b))  # mismatched sig misses
        cache.put("c", sig_a, i3)  # evicts LRU ("b")
        self.assertIsNone(cache.get("b", sig_a))
        self.assertIs(cache.get("a", sig_a), i1)
        self.assertIs(cache.get("c", sig_a), i3)
        cache.invalidate("a")
        self.assertIsNone(cache.get("a", sig_a))
        cache.invalidate()
        self.assertIsNone(cache.get("c", sig_a))


class TestCheckpointStatCache(unittest.TestCase):
    def test_stat_cache_hit_and_single_byte_change_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mgr = CheckpointManager(root)
            f1 = root / "alpha.txt"
            f2 = root / "sub" / "beta.txt"
            f2.parent.mkdir(parents=True)
            f1.write_text("hello world", encoding="utf-8")
            f2.write_text("second file", encoding="utf-8")

            snap1 = mgr.snapshot("first")
            self.assertTrue(mgr.stat_cache_path.is_file())
            cache_data = json.loads(mgr.stat_cache_path.read_text(encoding="utf-8"))
            self.assertEqual(set(cache_data.keys()), {"alpha.txt", "sub/beta.txt"})
            for val in cache_data.values():
                self.assertEqual(len(val), 3)
                self.assertIsInstance(val[0], int)
                self.assertIsInstance(val[1], int)
                self.assertIsInstance(val[2], str)

            # Second unchanged snapshot must hit stat_cache and never call _store_object.
            with mock.patch.object(mgr, "_store_object", wraps=mgr._store_object) as spy:
                snap2 = mgr.snapshot("second-unchanged")
                self.assertEqual(spy.call_count, 0)
            self.assertEqual(snap2["file_count"], 2)
            self.assertEqual(snap2["total_bytes"], snap1["total_bytes"])

            # Mutate exactly 1 byte (same size!) and snapshot again.
            f1.write_text("Hallo world", encoding="utf-8")
            with mock.patch.object(mgr, "_store_object", wraps=mgr._store_object) as spy:
                snap3 = mgr.snapshot("after-1byte-edit")
                self.assertEqual(spy.call_count, 1)
            self.assertEqual(mgr.diff(snap1["id"])["modified"], ["alpha.txt"])
            self.assertEqual(mgr.diff(snap3["id"])["modified"], [])

            # Roll back to snap1 and verify original byte is restored.
            res = mgr.rollback(snap1["id"])
            self.assertEqual(res["restored"], ["alpha.txt"])
            self.assertEqual(f1.read_text(encoding="utf-8"), "hello world")

    def test_stat_cache_missing_object_forces_recompute(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mgr = CheckpointManager(root)
            f1 = root / "doc.txt"
            f1.write_text("content-123", encoding="utf-8")
            mgr.snapshot("s1")
            # Remove backing object while leaving stat_cache.json intact.
            for obj in mgr.objects_dir.iterdir():
                obj.unlink()
            with mock.patch.object(mgr, "_store_object", wraps=mgr._store_object) as spy:
                mgr.snapshot("s2")
                self.assertEqual(spy.call_count, 1)
            self.assertEqual(len(list(mgr.objects_dir.iterdir())), 1)

    def test_scoped_snapshot_preserves_other_cache_entries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mgr = CheckpointManager(root)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1", encoding="utf-8")
            (root / "notes.md").write_text("outside", encoding="utf-8")
            mgr.snapshot("full")
            mgr.snapshot("scoped", paths=["src"])
            cache_data = json.loads(mgr.stat_cache_path.read_text(encoding="utf-8"))
            self.assertIn("src/a.py", cache_data)
            self.assertIn("notes.md", cache_data)


if __name__ == "__main__":
    unittest.main()
