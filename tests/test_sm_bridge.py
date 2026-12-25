"""State-machine regression tests for desktop.bridge (D-2 & I-5)."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.bridge import Bridge
from fom.engine.store import SessionStore


class DesktopBridgeSMTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.home = self.base / "home"
        self.work_a = self.base / "work_a"
        self.work_b = self.base / "work_b"
        self.global_dir = self.base / "global"
        self.work_a.mkdir(parents=True)
        self.work_b.mkdir(parents=True)
        self.env = patch.dict(
            os.environ,
            {
                "FOM_GLOBAL_HOME": str(self.global_dir),
                "FOM_USER_CONFIG": str(self.base / "no_user_policy.toml"),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.api = Bridge(self.home, self.work_a)
        self.addCleanup(self.api.close)

    def _settle(self, timeout=4.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.api._running:
                return
            time.sleep(0.02)
        self.fail("Background job did not settle in time")

    def test_cross_workspace_pending_and_approve_without_root(self):
        """D-2: Pending approvals in workspace A stay visible and resolvable after switching to B."""
        entered = threading.Event()
        release = threading.Event()
        apr_holder = {}

        def fake_execute(**kw):
            on_event = kw["on_event"]
            sid = "sess-ws-a"
            store = SessionStore(kw["root"])
            try:
                store.create_session(title="ws-a", model="m1", session_id=sid)
                apr = store.create_approval(sid, "shell", "run check", "echo ok")
            finally:
                store.close()
            apr_holder["id"] = apr["id"]
            on_event({"type": "session_start", "session_id": sid})
            on_event(
                {
                    "type": "approval_requested",
                    "session_id": sid,
                    "approval_id": apr["id"],
                }
            )
            entered.set()
            release.wait(3)
            return {
                "run_id": "run-ws-a",
                "session_id": sid,
                "text": "done",
                "returncode": 0,
                "status": "done",
                "model": "m1",
            }

        with (
            patch("fom.magpie.config", return_value={"model": "m1"}),
            patch("desktop.bridge.engine_service.execute", side_effect=fake_execute),
        ):
            start_res = self.api.request(
                "start", {"model": "native", "text": "task in A", "approved": True}
            )
            self.assertNotIn("error", start_res)
            cid_a = start_res["value"]
            self.assertTrue(entered.wait(2))

            # Switch active workspace from A to B while A's job is still running
            with self.api._lock:
                self.api._open(self.work_b)
            self.assertEqual(self.api._root, self.work_b.resolve())

            # Create an unrelated pending approval in B as well
            store_b = SessionStore(self.work_b)
            self.addCleanup(store_b.close)
            store_b.create_session(title="ws-b", model="m1", session_id="sess-ws-b")
            apr_b = store_b.create_approval("sess-ws-b", "shell", "b cmd", "pwd")

            pending = self.api.request("pending_approvals")["value"]
            by_id = {p["id"]: p for p in pending}
            self.assertIn(apr_holder["id"], by_id)
            self.assertIn(apr_b["id"], by_id)

            pa = by_id[apr_holder["id"]]
            self.assertEqual(pa["root"], str(self.work_a.resolve()))
            self.assertEqual(pa["chat_id"], cid_a)

            # Filtered lookup by session_id also finds A's approval while in B
            filtered = self.api.request("pending_approvals", {"session_id": "sess-ws-a"})[
                "value"
            ]
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0]["id"], apr_holder["id"])
            self.assertEqual(filtered[0]["root"], str(self.work_a.resolve()))

            # Approve A's request WITHOUT passing root
            res = self.api.request(
                "approve_tool",
                {"approval_id": apr_holder["id"], "decision": "allow"},
            )
            self.assertNotIn("error", res)
            self.assertEqual(res["value"]["status"], "approved")
            self.assertEqual(res["value"]["decision"], "allow")

            # Verify event carries A's root and chat_id
            events = self.api.request("poll")["value"]["events"]
            resolved_ev = next(e for e in events if e["type"] == "approval_resolved")
            self.assertEqual(resolved_ev["root"], str(self.work_a.resolve()))
            self.assertEqual(resolved_ev["id"], cid_a)
            self.assertEqual(resolved_ev["approval_id"], apr_holder["id"])
            self.assertTrue(resolved_ev["approved"])

            # Verify explicit root resolves B's approval properly
            res_b = self.api.request(
                "approve_tool",
                {
                    "approval_id": apr_b["id"],
                    "decision": "deny",
                    "root": str(self.work_b),
                },
            )
            self.assertNotIn("error", res_b)
            self.assertEqual(res_b["value"]["status"], "denied")

            # Missing approval id still reports Approval not found
            missing = self.api.request(
                "approve_tool",
                {"approval_id": "apr-nonexistent", "decision": "allow"},
            )
            self.assertIn("error", missing)
            self.assertIn("Approval not found", missing["error"])

            release.set()
            self._settle()

    def test_session_allow_auto_approve_runs_outside_bridge_lock(self):
        """D-2: _session_allow auto-approval must release self._lock before SQLite write."""
        sid = "sess-auto-lock"
        store = SessionStore(self.work_a)
        self.addCleanup(store.close)
        store.create_session(title="auto", model="m1", session_id=sid)
        apr = store.create_approval(sid, "shell", "echo auto", "echo auto")
        self.api._session_allow.add(sid)

        lock_probe = {}
        orig_resolve = SessionStore.resolve_approval

        def wrapped_resolve(self_store, approval_id, decision, status=None):
            # Probe from another thread whether Bridge._lock is currently held.
            # (RLock is re-entrant on the same thread, so probing from a peer thread is exact.)
            acquired = []

            def probe():
                got = self.api._lock.acquire(blocking=False)
                acquired.append(got)
                if got:
                    self.api._lock.release()

            t = threading.Thread(target=probe)
            t.start()
            t.join(timeout=2)
            lock_probe["acquired_from_other_thread"] = acquired[0]
            lock_probe["approval_id"] = approval_id
            return orig_resolve(self_store, approval_id, decision, status=status)

        def fake_execute(**kw):
            kw["on_event"]({"type": "session_start", "session_id": sid})
            kw["on_event"](
                {
                    "type": "approval_requested",
                    "session_id": sid,
                    "approval_id": apr["id"],
                }
            )
            return {
                "run_id": "run-auto",
                "session_id": sid,
                "text": "ok",
                "returncode": 0,
                "status": "done",
                "model": "m1",
            }

        with (
            patch("fom.magpie.config", return_value={"model": "m1"}),
            patch("desktop.bridge.engine_service.execute", side_effect=fake_execute),
            patch.object(SessionStore, "resolve_approval", new=wrapped_resolve),
        ):
            res = self.api.request(
                "start", {"model": "native", "text": "auto test", "approved": True}
            )
            self.assertNotIn("error", res)
            self._settle()

        self.assertTrue(lock_probe.get("acquired_from_other_thread"))
        self.assertEqual(lock_probe.get("approval_id"), apr["id"])
        rec = store.get_approval(apr["id"])
        self.assertEqual(rec["status"], "approved")
        self.assertEqual(rec["decision"], "allow_session")
        events = self.api.request("poll")["value"]["events"]
        self.assertFalse(any(e["type"] == "approval_requested" for e in events))

    def test_native_retry_reuse_last_user_with_kwargs_mock(self):
        """I-5: Native retry passes reuse_last_user=False on n=0 and True on n>0 (**kwargs)."""
        seen = []

        def fake_execute(**kw):
            seen.append(kw.get("reuse_last_user"))
            if len(seen) == 1:
                return {
                    "run_id": "r1",
                    "session_id": "s1",
                    "text": "",
                    "returncode": 1,
                    "status": "error",
                    "error": "503 Service Unavailable",
                }
            kw["on_event"]({"type": "text", "delta": "recovered"})
            return {
                "run_id": "r2",
                "session_id": "s1",
                "text": "recovered",
                "returncode": 0,
                "status": "done",
            }

        with (
            patch("fom.magpie.config", return_value={"model": "m1"}),
            patch("desktop.bridge.engine_service.execute", side_effect=fake_execute),
        ):
            res = self.api.request(
                "start", {"model": "native", "text": "retry me", "approved": True}
            )
            self.assertNotIn("error", res)
            self._settle()

        self.assertEqual(seen, [False, True])

    def test_native_retry_reuse_last_user_explicit_param(self):
        """I-5: Native retry passes reuse_last_user when explicitly declared (no **kwargs)."""
        seen = []

        def explicit_execute(
            root,
            prompt,
            model=None,
            session_id=None,
            magpie=True,
            provider=None,
            approval_mode="manual",
            remote_data=True,
            max_usd=None,
            max_tokens=None,
            timeout=360,
            on_event=None,
            cancel=None,
            steering_queue=None,
            images=None,
            reuse_last_user=False,
        ):
            seen.append(reuse_last_user)
            if len(seen) == 1:
                return {
                    "run_id": "e1",
                    "session_id": "se1",
                    "text": "",
                    "returncode": 1,
                    "status": "error",
                    "error": "429 rate limited",
                }
            return {
                "run_id": "e2",
                "session_id": "se1",
                "text": "ok",
                "returncode": 0,
                "status": "done",
            }

        with (
            patch("fom.magpie.config", return_value={"model": "m1"}),
            patch("desktop.bridge.engine_service.execute", side_effect=explicit_execute),
        ):
            res = self.api.request(
                "start", {"model": "native", "text": "explicit param", "approved": True}
            )
            self.assertNotIn("error", res)
            self._settle()

        self.assertEqual(seen, [False, True])

    def test_native_retry_compatible_with_strict_legacy_mock(self):
        """I-5: Mocks without reuse_last_user or **kwargs still run and retry cleanly."""
        calls = []

        def strict_execute(
            root,
            prompt,
            model=None,
            session_id=None,
            magpie=True,
            provider=None,
            approval_mode="manual",
            remote_data=True,
            max_usd=None,
            max_tokens=None,
            timeout=360,
            on_event=None,
            cancel=None,
            steering_queue=None,
            images=None,
        ):
            calls.append(prompt)
            if len(calls) == 1:
                return {
                    "run_id": "l1",
                    "session_id": "sl1",
                    "text": "",
                    "returncode": 1,
                    "status": "error",
                    "error": "502 Bad Gateway",
                }
            return {
                "run_id": "l2",
                "session_id": "sl1",
                "text": "legacy ok",
                "returncode": 0,
                "status": "done",
            }

        with (
            patch("fom.magpie.config", return_value={"model": "m1"}),
            patch("desktop.bridge.engine_service.execute", side_effect=strict_execute),
        ):
            res = self.api.request(
                "start", {"model": "native", "text": "legacy mock", "approved": True}
            )
            self.assertNotIn("error", res)
            self._settle()

        self.assertEqual(len(calls), 2)
        events = self.api.request("poll")["value"]["events"]
        finished = next(e for e in events if e["type"] == "finished")
        self.assertEqual(finished["chat"]["messages"][-1]["attempts"], ["l1", "l2"])
        self.assertEqual(finished["chat"]["messages"][-1]["text"], "legacy ok")


if __name__ == "__main__":
    unittest.main()
