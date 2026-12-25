"""State-machine regression tests for FoM v0.5.1 (SM-1 Engine fixes)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from fom import __main__ as fom_main
from fom import state, work
from fom.engine import (
    AgentLoop,
    ContextManager,
    SessionStore,
    StaticToolRouter,
    service,
)
from fom.engine.providers import ModelResponse
from fom.protocol.trust import TrustLevel
from fom.runtime.budget import BudgetExceededError, BudgetTracker, DoomLoopDetector, DoomLoopError


def _make_resp(
    text: str = "",
    tool_calls: list[dict] | None = None,
    usage: dict | None = None,
    finish_reason: str = "stop",
) -> ModelResponse:
    return ModelResponse(
        text=text,
        tool_calls=list(tool_calls or []),
        usage=usage
        or {
            "model_calls": 1,
            "tool_calls": len(tool_calls or []),
            "input_tokens": 100,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 20,
            "cost_usd": 0.001,
        },
        finish_reason=finish_reason,
    )


class _EngineTestBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="fom-sm-engine-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)
        (self.root / ".fom" / "config.toml").write_text(
            '[autonomy]\napproval = "manual"\n', encoding="utf-8"
        )
        self.user_cfg = self.root / "user_policy.toml"
        env_patch = mock.patch.dict(
            os.environ,
            {
                "FOM_USER_CONFIG": str(self.user_cfg),
                "FOM_GLOBAL_HOME": str(self.root / "global_home"),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        state.init(self.root)
        self.store = SessionStore(self.root)
        self.addCleanup(self.store.close)
        self.ctx = ContextManager(self.root, self.store)
        self.sess = self.store.create_session(title="sm-test")
        self.sid = self.sess["id"]

    def _make_loop(self, provider_client, **kwargs) -> AgentLoop:
        approval_mode = kwargs.pop("approval_mode", "manual")
        router = kwargs.pop(
            "router",
            StaticToolRouter(
                self.root,
                self.store,
                self.ctx,
                session_id=self.sid,
                approval_mode=approval_mode,
            ),
        )
        return AgentLoop(
            root=self.root,
            store=self.store,
            context_mgr=self.ctx,
            provider_client=provider_client,
            router=router,
            approval_mode=approval_mode,
            **kwargs,
        )


class TestD1HeadlessApprovalAndTimeoutClamp(_EngineTestBase):
    def test_non_interactive_manual_leaves_approval_fn_none_and_fails_closed(self):
        client = mock.Mock()
        loop = self._make_loop(
            client,
            approval_mode="manual",
            auto_approve_tools=False,
            interactive_approval=False,
            approval_timeout=300.0,
        )
        self.assertIsNone(loop.router.approval_fn)

        hi_cmd = "del /Q nonexistent_sm_file" if os.name == "nt" else "rm -f nonexistent_sm_file"
        t0 = time.monotonic()
        res = loop.router.execute("shell", {"command": hi_cmd})
        elapsed = time.monotonic() - t0

        self.assertFalse(res["ok"])
        self.assertIn("requires approval", res["output"])
        self.assertLess(elapsed, 2.0)

        events = self.store.events_since(0, session_id=self.sid)
        self.assertFalse(any(e["type"] == "approval_requested" for e in events))

    def test_non_interactive_full_or_auto_approve_keeps_handler(self):
        loop_full = self._make_loop(
            mock.Mock(),
            approval_mode="full",
            auto_approve_tools=False,
            interactive_approval=False,
        )
        self.assertIsNotNone(loop_full.router.approval_fn)

        loop_auto = self._make_loop(
            mock.Mock(),
            approval_mode="manual",
            auto_approve_tools=True,
            interactive_approval=False,
        )
        self.assertIsNotNone(loop_auto.router.approval_fn)
        self.assertTrue(loop_auto._request_approval("shell", "test", "echo hi"))

    def test_request_approval_clamps_timeout_to_run_deadline_and_budget(self):
        captured: list[float] = []

        def fake_wait(approval_id, timeout=300.0, poll_interval=0.05, cancel=None):
            captured.append(timeout)
            return {"status": "timeout", "decision": "timeout"}

        loop = self._make_loop(
            mock.Mock(),
            approval_mode="manual",
            approval_timeout=300.0,
            budget_tracker=BudgetTracker(max_seconds=4.0),
        )
        loop.router.session_id = self.sid

        with mock.patch.object(self.store, "wait_approval", side_effect=fake_wait):
            # Case 1: _run_deadline explicitly set to +2.5s
            loop._run_deadline = time.monotonic() + 2.5
            self.assertFalse(loop._request_approval("shell", "s", "rm x"))
            self.assertLessEqual(captured[-1], 2.6)
            self.assertGreaterEqual(captured[-1], 0.5)

            # Case 2: _run_deadline already passed -> clamped floor 0.5s
            loop._run_deadline = time.monotonic() - 10.0
            self.assertFalse(loop._request_approval("shell", "s", "rm x"))
            self.assertEqual(captured[-1], 0.5)

            # Case 3: _run_deadline cleared -> falls back to budget_tracker.max_seconds
            loop._run_deadline = None
            self.assertFalse(loop._request_approval("shell", "s", "rm x"))
            self.assertLessEqual(captured[-1], 4.1)
            self.assertGreaterEqual(captured[-1], 0.5)

    def test_cli_launch_and_work_pass_interactive_approval_false(self):
        run_args = Namespace(
            root=self.root,
            prompt="hello",
            host="native",
            model="200/qwen3.8",
            resume=None,
            magpie=False,
            profile=None,
            bare=True,
            context=False,
            approve=True,
            timeout=30,
        )
        with mock.patch("fom.engine.service.execute", return_value={"returncode": 0, "run_id": "r1"}) as m_exec:
            fom_main.launch(run_args)
            self.assertIs(m_exec.call_args.kwargs.get("interactive_approval"), False)

        item = state.task_new(self.root, "native-job")
        work_args = Namespace(
            root=self.root,
            task_id=item["id"],
            host="native",
            model="200/qwen3.8",
            magpie=False,
            profile=None,
            context=False,
            approve=True,
            timeout=30,
            limit=1,
        )
        with mock.patch(
            "fom.engine.service.execute",
            return_value={"returncode": 0, "run_id": "r2", "text": "done"},
        ) as m_exec:
            res = work.process(work_args)
            self.assertEqual(len(res["submitted"]), 1)
            self.assertIs(m_exec.call_args.kwargs.get("interactive_approval"), False)


class TestI1CloseDanglingToolCalls(_EngineTestBase):
    def _three_calls(self) -> list[dict]:
        return [
            {"id": "tc_1", "name": "fom_context", "arguments_json": '{"action":"meter"}'},
            {"id": "tc_2", "name": "fom_context", "arguments_json": '{"action":"meter"}'},
            {"id": "tc_3", "name": "fom_context", "arguments_json": '{"action":"meter"}'},
        ]

    def _assert_all_closed(self, expected_abort_tag: str, real_count: int):
        msgs = self.store.get_active_messages(self.sid)
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["tc_1", "tc_2", "tc_3"])
        for m in tool_msgs[:real_count]:
            self.assertNotIn("[aborted:", str(m["content"]))
        for m in tool_msgs[real_count:]:
            self.assertEqual(m["content"], f"[aborted: {expected_abort_tag}]")
            self.assertEqual(m["origin"], "system")
            self.assertEqual(m["trust_level"], int(TrustLevel.LOCAL_VERIFIED))

    def test_cancel_mid_tool_batch_closes_remaining(self):
        cancel = threading.Event()
        client = mock.Mock()
        client.chat_stream.return_value = _make_resp(tool_calls=self._three_calls(), finish_reason="tool_calls")
        router = mock.Mock()
        router.why_this_log = []

        def exec_side_effect(name, args):
            cancel.set()
            return {"ok": True, "output": "ok-1", "spill_path": None, "origin": "tool", "trust_level": 1}

        router.execute.side_effect = exec_side_effect
        loop = self._make_loop(client, router=router, cancel=cancel)
        res = loop.run(session_id=self.sid, prompt="go", model="m")
        self.assertEqual(res["status"], "cancelled")
        self._assert_all_closed("cancelled", real_count=1)

    def test_doom_loop_mid_tool_batch_closes_remaining(self):
        client = mock.Mock()
        client.chat_stream.return_value = _make_resp(tool_calls=self._three_calls(), finish_reason="tool_calls")
        router = mock.Mock()
        router.why_this_log = []
        router.execute.return_value = {"ok": False, "output": "fail", "spill_path": None, "origin": "tool", "trust_level": 1}
        doom = DoomLoopDetector(window=1)
        loop = self._make_loop(client, router=router, doom_detector=doom)
        res = loop.run(session_id=self.sid, prompt="go", model="m")
        self.assertEqual(res["status"], "doom_loop")
        self._assert_all_closed("doom_loop", real_count=1)

    def test_budget_exceeded_mid_tool_batch_closes_remaining(self):
        client = mock.Mock()
        client.chat_stream.return_value = _make_resp(tool_calls=self._three_calls(), finish_reason="tool_calls")
        router = mock.Mock()
        router.why_this_log = []
        router.execute.return_value = {"ok": True, "output": "ok-1", "spill_path": None, "origin": "tool", "trust_level": 1}
        budget = BudgetTracker()
        # First check() happens inside budget.record() before tools run; raise on the second check() after tc_1.
        budget.check = mock.Mock(
            side_effect=[None, BudgetExceededError("seconds", "time up")]
        )
        loop = self._make_loop(client, router=router, budget_tracker=budget)
        res = loop.run(session_id=self.sid, prompt="go", model="m")
        self.assertEqual(res["status"], "budget_exceeded")
        self.assertTrue(res["timed_out"])
        self._assert_all_closed("budget_exceeded", real_count=1)

    def test_unexpected_tool_exception_closes_current_and_remaining(self):
        client = mock.Mock()
        client.chat_stream.return_value = _make_resp(tool_calls=self._three_calls(), finish_reason="tool_calls")
        router = mock.Mock()
        router.why_this_log = []
        router.execute.side_effect = [
            {"ok": True, "output": "ok-1", "spill_path": None, "origin": "tool", "trust_level": 1},
            RuntimeError("boom in tc_2"),
        ]
        loop = self._make_loop(client, router=router)
        res = loop.run(session_id=self.sid, prompt="go", model="m")
        self.assertEqual(res["status"], "error")
        self.assertIn("boom in tc_2", res["error"])
        self._assert_all_closed("error", real_count=1)


class TestI2ResolveApprovalTerminalGuard(_EngineTestBase):
    def test_resolve_approval_rejects_overwrite_of_terminal_status(self):
        rec = self.store.create_approval(self.sid, "shell", "rm foo", "rm foo")
        first = self.store.resolve_approval(rec["id"], "approve")
        self.assertEqual(first["status"], "approved")

        with self.assertRaisesRegex(RuntimeError, "already resolved \\(status=approved\\)"):
            self.store.resolve_approval(rec["id"], "deny")

        with self.assertRaisesRegex(RuntimeError, "already resolved \\(status=approved\\)"):
            self.store.resolve_approval(rec["id"], "timeout", status="timeout")

        self.assertEqual(self.store.get_approval(rec["id"])["status"], "approved")

    def test_wait_approval_returns_latest_on_concurrent_resolve_race(self):
        rec = self.store.create_approval(self.sid, "shell", "rm bar", "rm bar")
        cancel = threading.Event()
        cancel.set()

        orig_resolve = self.store.resolve_approval

        def racing_resolve(aid, decision, status=None):
            # Simulate external thread approving just before our cancel UPDATE lands.
            orig_resolve(aid, "approve")
            return orig_resolve(aid, decision, status=status)

        with mock.patch.object(self.store, "resolve_approval", side_effect=racing_resolve):
            got = self.store.wait_approval(rec["id"], timeout=5.0, cancel=cancel)
        self.assertEqual(got["status"], "approved")


class TestE3ExceptionPreservesUsageAndRunEnd(_EngineTestBase):
    def test_turn2_network_exception_keeps_turn1_usage_and_emits_run_end(self):
        client = mock.Mock()
        client.chat_stream.side_effect = [
            _make_resp(
                text="",
                tool_calls=[{"id": "tc_1", "name": "fom_context", "arguments_json": '{"action":"meter"}'}],
                usage={
                    "model_calls": 1,
                    "tool_calls": 1,
                    "input_tokens": 250,
                    "cached_tokens": 50,
                    "cache_write_tokens": 0,
                    "output_tokens": 40,
                    "cost_usd": 0.0125,
                },
                finish_reason="tool_calls",
            ),
            ConnectionError("upstream reset"),
        ]
        loop = self._make_loop(client)
        res = loop.run(session_id=self.sid, prompt="do work", model="200/qwen3.8")

        self.assertEqual(res["status"], "error")
        self.assertIn("upstream reset", res["error"])
        self.assertEqual(res["usage"]["model_calls"], 1)
        self.assertEqual(res["usage"]["input_tokens"], 250)
        self.assertEqual(res["usage"]["cached_tokens"], 50)
        self.assertEqual(res["usage"]["output_tokens"], 40)
        self.assertAlmostEqual(res["usage"]["cost_usd"], 0.0125, places=6)

        self.assertEqual(self.store.get_session(self.sid)["status"], "error")
        events = self.store.events_since(0, session_id=self.sid)
        run_ends = [e for e in events if e["type"] == "run_end"]
        self.assertEqual(len(run_ends), 1)
        self.assertEqual(run_ends[0]["payload"]["status"], "error")
        self.assertIn("upstream reset", run_ends[0]["payload"]["error"])


class TestI5ReuseLastUser(_EngineTestBase):
    def test_reuse_last_user_skips_duplicate_and_appends_when_different(self):
        first_msg = self.store.append_message(
            self.sid,
            role="user",
            content="retry me",
            origin="user",
            trust_level=int(TrustLevel.USER_EXPLICIT),
        )
        client = mock.Mock()
        client.chat_stream.return_value = _make_resp(text="ok")
        loop = self._make_loop(client)

        res = loop.run(
            session_id=self.sid,
            prompt="retry me",
            model="200/qwen3.8",
            reuse_last_user=True,
        )
        self.assertEqual(res["status"], "done")
        msgs = self.store.get_active_messages(self.sid)
        users = [m for m in msgs if m["role"] == "user"]
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["seq"], first_msg["seq"])

        # After assistant reply, last active message is not user -> must append.
        res2 = loop.run(
            session_id=self.sid,
            prompt="retry me",
            model="200/qwen3.8",
            reuse_last_user=True,
        )
        self.assertEqual(res2["status"], "done")
        users2 = [m for m in self.store.get_active_messages(self.sid) if m["role"] == "user"]
        self.assertEqual(len(users2), 2)

        # Prompt differs from last user message -> must append.
        res3 = loop.run(
            session_id=self.sid,
            prompt="different prompt",
            model="200/qwen3.8",
            reuse_last_user=True,
        )
        self.assertEqual(res3["status"], "done")
        users3 = [m for m in self.store.get_active_messages(self.sid) if m["role"] == "user"]
        self.assertEqual(len(users3), 3)

    def test_service_execute_forwards_reuse_last_user(self):
        self.store.append_message(
            self.sid,
            role="user",
            content="same prompt",
            origin="user",
            trust_level=int(TrustLevel.USER_EXPLICIT),
        )
        with mock.patch("fom.engine.providers.ProviderClient.chat_stream", return_value=_make_resp(text="done")):
            res = service.execute(
                self.root,
                "same prompt",
                model="200/qwen3.8",
                session_id=self.sid,
                magpie=False,
                api_base="http://127.0.0.1:3425/v1",
                reuse_last_user=True,
            )
        self.assertEqual(res["returncode"], 0)
        users = [m for m in self.store.get_active_messages(self.sid) if m["role"] == "user"]
        self.assertEqual(len(users), 1)


class TestE2SubagentExecFailurePropagation(_EngineTestBase):
    def test_subagent_exec_raises_when_child_returncode_nonzero(self):
        captured_exec = {}

        class FakeSubagentRunner:
            def __init__(self, root, engine_exec_fn=None):
                captured_exec["fn"] = engine_exec_fn

        call_count = [0]

        def fake_chat_stream(**kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return _make_resp(text="parent-ok")
            raise RuntimeError("child exploded")

        with (
            mock.patch("fom.engine.service.SubagentRunner", FakeSubagentRunner),
            mock.patch("fom.engine.providers.ProviderClient.chat_stream", side_effect=fake_chat_stream),
        ):
            parent_res = service.execute(
                self.root,
                "parent",
                model="200/qwen3.8",
                magpie=False,
                api_base="http://127.0.0.1:3425/v1",
            )
            self.assertEqual(parent_res["returncode"], 0)
            with self.assertRaisesRegex(RuntimeError, "child exploded"):
                captured_exec["fn"]({"prompt": "child task"})

    def test_subagent_exec_raises_status_fallback_when_error_empty(self):
        captured_exec = {}

        class FakeSubagentRunner:
            def __init__(self, root, engine_exec_fn=None):
                captured_exec["fn"] = engine_exec_fn

        def fake_child_execute(*args, **kwargs):
            return {"returncode": 1, "status": "budget_exceeded", "error": "", "text": ""}

        with (
            mock.patch("fom.engine.service.SubagentRunner", FakeSubagentRunner),
            mock.patch("fom.engine.providers.ProviderClient.chat_stream", return_value=_make_resp(text="parent-ok")),
        ):
            parent_res = service.execute(
                self.root,
                "parent",
                model="200/qwen3.8",
                magpie=False,
                api_base="http://127.0.0.1:3425/v1",
            )
            self.assertEqual(parent_res["returncode"], 0)
            with mock.patch("fom.engine.service.execute", side_effect=fake_child_execute):
                with self.assertRaisesRegex(RuntimeError, "Subagent failed \\(status=budget_exceeded\\)"):
                    captured_exec["fn"]({"prompt": "child task"})


if __name__ == "__main__":
    unittest.main()
