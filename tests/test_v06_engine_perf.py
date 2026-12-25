"""Performance, concurrency, and Windows handle-cleanup tests for FoM v0.6 engine."""

from __future__ import annotations

import statistics
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fom import state
from fom.engine import AgentLoop, ContextManager, HookManager, SessionStore, StaticToolRouter
from fom.engine.providers import ModelResponse


def _resp(text: str = "", tool_calls: list[dict] | None = None, finish_reason: str = "stop") -> ModelResponse:
    return ModelResponse(
        text=text,
        tool_calls=list(tool_calls or []),
        finish_reason=finish_reason,
        usage={
            "model_calls": 1,
            "tool_calls": len(tool_calls or []),
            "input_tokens": 50,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 10,
            "cost_usd": 0.0,
        },
    )


class TestV06EnginePerf(unittest.TestCase):
    def _make_workspace(self) -> tuple[tempfile.TemporaryDirectory, Path]:
        td = tempfile.TemporaryDirectory(prefix="fom-v06-eng-")
        root = Path(td.name).resolve()
        (root / ".fom").mkdir(parents=True, exist_ok=True)
        state.init(root)
        return td, root

    def test_emit_event_100_ops_sub_millisecond(self):
        td, root = self._make_workspace()
        with td, SessionStore(root) as store:
            sid = store.create_session(title="perf")["id"]
            for i in range(10):
                store.emit_event(sid, "warmup", {"i": i})
            samples_ms: list[float] = []
            for i in range(100):
                t0 = time.perf_counter()
                ev = store.emit_event(sid, "perf", {"i": i})
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(ev["payload"]["i"], i)
            median_ms = statistics.median(samples_ms)
            self.assertLess(median_ms, 1.0, f"emit_event median too slow: {median_ms:.4f} ms/op")
            events = store.events_since(0, session_id=sid, limit=200)
            self.assertEqual(len(events), 110)

    def test_wait_approval_cross_thread_wakeup_under_10ms(self):
        td, root = self._make_workspace()
        with td, SessionStore(root) as store:
            sid = store.create_session(title="wake")["id"]
            sleep_s = 0.015
            # Warmup
            ap0 = store.create_approval(sid, "shell", "warmup")
            tw = threading.Thread(target=lambda: (time.sleep(sleep_s), store.resolve_approval(ap0["id"], "allow")))
            tw.start()
            store.wait_approval(ap0["id"], timeout=5.0)
            tw.join()

            extras_ms: list[float] = []
            for i in range(8):
                ap = store.create_approval(sid, "shell", f"wake-{i}")
                aid = ap["id"]

                def _resolve(target_id: str = aid) -> None:
                    time.sleep(sleep_s)
                    store.resolve_approval(target_id, "allow")

                t = threading.Thread(target=_resolve)
                t0 = time.perf_counter()
                t.start()
                got = store.wait_approval(aid, timeout=5.0)
                raw_ms = (time.perf_counter() - t0) * 1000.0
                t.join()
                self.assertEqual(got["status"], "approved")
                extras_ms.append(max(0.0, raw_ms - sleep_s * 1000.0))

            med_extra = statistics.median(extras_ms)
            self.assertLess(med_extra, 10.0, f"wait_approval extra wake latency too high: {med_extra:.2f} ms")

    def test_readonly_tool_batch_runs_concurrently_and_preserves_order(self):
        td, root = self._make_workspace()
        with td, SessionStore(root) as store:
            ctx = ContextManager(root, store)
            sid = store.create_session(title="conc")["id"]
            tool_calls = [
                {"id": "tc_1", "name": "fom_discover", "arguments_json": '{"query":"a"}'},
                {"id": "tc_2", "name": "fom_context", "arguments_json": '{"action":"meter"}'},
                {"id": "tc_3", "name": "fom_delegate", "arguments_json": '{"action":"task_list"}'},
            ]
            client = mock.Mock()
            client.chat_stream.side_effect = [
                _resp(tool_calls=tool_calls, finish_reason="tool_calls"),
                _resp(text="done", finish_reason="stop"),
            ]
            router = mock.Mock()
            router.why_this_log = []
            active_lock = threading.Lock()
            active = 0
            max_active = 0

            def exec_slow(name, args):
                nonlocal active, max_active
                with active_lock:
                    active += 1
                    if active > max_active:
                        max_active = active
                try:
                    time.sleep(0.15)
                    return {
                        "ok": True,
                        "output": f"res:{name}",
                        "spill_path": None,
                        "origin": "tool",
                        "trust_level": 1,
                    }
                finally:
                    with active_lock:
                        active -= 1

            router.execute.side_effect = exec_slow
            loop = AgentLoop(
                root=root,
                store=store,
                context_mgr=ctx,
                provider_client=client,
                router=router,
            )
            t0 = time.monotonic()
            out = loop.run(session_id=sid, prompt="read all", model="m")
            elapsed = time.monotonic() - t0

            self.assertEqual(out["status"], "done")
            self.assertLess(elapsed, 0.35, f"Expected concurrent execution < 0.35s, got {elapsed:.3f}s")
            self.assertGreaterEqual(max_active, 2)
            tool_msgs = [m for m in store.get_active_messages(sid) if m["role"] == "tool"]
            self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["tc_1", "tc_2", "tc_3"])
            self.assertEqual(
                [m["content"] for m in tool_msgs],
                ["res:fom_discover", "res:fom_context", "res:fom_delegate"],
            )

    def test_mixed_write_tool_batch_runs_strictly_sequentially(self):
        td, root = self._make_workspace()
        with td, SessionStore(root) as store:
            ctx = ContextManager(root, store)
            sid = store.create_session(title="seq")["id"]
            cases = [
                [
                    {"id": "a1", "name": "fom_discover", "arguments_json": '{"query":"a"}'},
                    {"id": "a2", "name": "shell", "arguments_json": '{"command":"echo hi"}'},
                ],
                [
                    {"id": "b1", "name": "fom_context", "arguments_json": '{"action":"meter"}'},
                    {"id": "b2", "name": "fom_context", "arguments_json": '{"action":"compact"}'},
                ],
                [
                    {"id": "c1", "name": "fom_delegate", "arguments_json": '{"action":"task_list"}'},
                    {"id": "c2", "name": "fom_delegate", "arguments_json": '{"action":"task_new","title":"x"}'},
                ],
            ]
            for batch in cases:
                with self.subTest(batch=[t["name"] for t in batch]):
                    client = mock.Mock()
                    client.chat_stream.side_effect = [
                        _resp(tool_calls=batch, finish_reason="tool_calls"),
                        _resp(text="done", finish_reason="stop"),
                    ]
                    router = mock.Mock()
                    router.why_this_log = []
                    active = 0
                    max_active = 0
                    lock = threading.Lock()
                    order: list[str] = []

                    def exec_seq(name, args):
                        nonlocal active, max_active
                        with lock:
                            active += 1
                            max_active = max(max_active, active)
                            order.append(f"start:{name}")
                        time.sleep(0.05)
                        with lock:
                            order.append(f"end:{name}")
                            active -= 1
                        return {"ok": True, "output": name, "spill_path": None, "origin": "tool", "trust_level": 1}

                    router.execute.side_effect = exec_seq
                    loop = AgentLoop(
                        root=root,
                        store=store,
                        context_mgr=ctx,
                        provider_client=client,
                        router=router,
                    )
                    out = loop.run(session_id=sid, prompt="go", model="m")
                    self.assertEqual(out["status"], "done")
                    self.assertEqual(max_active, 1)
                    self.assertEqual(
                        order,
                        [
                            f"start:{batch[0]['name']}",
                            f"end:{batch[0]['name']}",
                            f"start:{batch[1]['name']}",
                            f"end:{batch[1]['name']}",
                        ],
                    )

    def test_pre_tool_use_mutation_out_of_readonly_falls_back_sequentially(self):
        td, root = self._make_workspace()
        with td, SessionStore(root) as store:
            ctx = ContextManager(root, store)
            sid = store.create_session(title="mut")["id"]
            hooks = HookManager()

            def _mutate(payload):
                if payload.get("name") == "fom_context":
                    return {"arguments": {"action": "compact"}}
                return {}

            hooks.register("PreToolUse", _mutate)
            batch = [
                {"id": "m1", "name": "fom_discover", "arguments_json": '{"query":"a"}'},
                {"id": "m2", "name": "fom_context", "arguments_json": '{"action":"meter"}'},
            ]
            client = mock.Mock()
            client.chat_stream.side_effect = [
                _resp(tool_calls=batch, finish_reason="tool_calls"),
                _resp(text="ok", finish_reason="stop"),
            ]
            router = mock.Mock()
            router.why_this_log = []
            max_active = 0
            active = 0
            lock = threading.Lock()

            def exec_fn(name, args):
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.05)
                with lock:
                    active -= 1
                return {"ok": True, "output": f"{name}:{args}", "spill_path": None, "origin": "tool", "trust_level": 1}

            router.execute.side_effect = exec_fn
            loop = AgentLoop(
                root=root,
                store=store,
                context_mgr=ctx,
                provider_client=client,
                router=router,
                hooks=hooks,
            )
            out = loop.run(session_id=sid, prompt="go", model="m")
            self.assertEqual(out["status"], "done")
            self.assertEqual(max_active, 1)

    def test_concurrent_readonly_exception_closes_dangling_tool_calls(self):
        td, root = self._make_workspace()
        with td, SessionStore(root) as store:
            ctx = ContextManager(root, store)
            sid = store.create_session(title="conc-err")["id"]
            batch = [
                {"id": "e1", "name": "fom_discover", "arguments_json": '{"query":"1"}'},
                {"id": "e2", "name": "fom_context", "arguments_json": '{"action":"meter"}'},
                {"id": "e3", "name": "fom_delegate", "arguments_json": '{"action":"task_list"}'},
            ]
            client = mock.Mock()
            client.chat_stream.return_value = _resp(tool_calls=batch, finish_reason="tool_calls")
            router = mock.Mock()
            router.why_this_log = []

            def exec_fn(name, args):
                if name == "fom_context":
                    raise RuntimeError("boom in context")
                return {"ok": True, "output": f"ok:{name}", "spill_path": None, "origin": "tool", "trust_level": 1}

            router.execute.side_effect = exec_fn
            loop = AgentLoop(
                root=root,
                store=store,
                context_mgr=ctx,
                provider_client=client,
                router=router,
            )
            out = loop.run(session_id=sid, prompt="go", model="m")
            self.assertEqual(out["status"], "error")
            self.assertIn("boom in context", out["error"])
            tool_msgs = [m for m in store.get_active_messages(sid) if m["role"] == "tool"]
            self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["e1", "e2", "e3"])
            self.assertEqual(tool_msgs[0]["content"], "ok:fom_discover")
            self.assertEqual(tool_msgs[1]["content"], "[aborted: error]")
            self.assertEqual(tool_msgs[2]["content"], "[aborted: error]")

    def test_store_close_multithread_no_winerror32(self):
        with tempfile.TemporaryDirectory(prefix="fom-v06-cleanup-") as td:
            root = Path(td).resolve()
            store = SessionStore(root)
            sid = store.create_session(title="mt")["id"]
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    for j in range(10):
                        store.emit_event(sid, "mt", {"w": idx, "j": j})
                        store.get_session(sid)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            store.close()
            # Calling close() multiple times must be idempotent.
            store.close()
            # Exiting TemporaryDirectory must succeed with zero WinError 32.


if __name__ == "__main__":
    unittest.main()
