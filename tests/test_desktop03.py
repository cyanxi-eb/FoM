from pathlib import Path
import tempfile, time, unittest, uuid
from unittest.mock import patch
from desktop.bridge import Bridge, read, write
from desktop import attachments
from fom import activity


class ConcurrencyAndTransfer(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "alpha"
        self.root.mkdir()
        self.dest = self.base / "beta"
        self.dest.mkdir()
        self.api = Bridge(self.base / "profile", self.root)

    def settle(self):
        for _ in range(250):
            if not self.api._running:
                break
            time.sleep(0.01)

    def test_two_jobs_routes_and_stop(self):
        entered = __import__("threading").Event()
        gate = __import__("threading").Event()

        def fake(
            root,
            prompt,
            backend,
            model,
            timeout,
            resume,
            gateway,
            on_event=None,
            cancel=None,
            **kw,
        ):
            on_event({"type": "session", "session_id": "s-" + root.name})
            on_event(
                {
                    "type": "tool_call",
                    "name": "bash",
                    "args": {"command": "echo " + str(root)[-2:]},
                    "label": "echo test",
                }
            )
            on_event({"type": "tool_result", "output": "ready", "size": 5})
            if "slow" in prompt:
                entered.set()
            gate.wait(3)
            if cancel.is_set():
                return dict(
                    returncode=130,
                    text="",
                    status="cancelled",
                    session_id="s",
                    run_id="x",
                )
            on_event({"type": "text", "delta": prompt})
            return dict(
                returncode=0,
                text=prompt,
                status="done",
                session_id="s",
                run_id="y",
                duration_s=0.1,
                usage=None,
            )

        with patch("desktop.bridge.host.execute", side_effect=fake):
            fast = self.api._start(dict(model="freehand", text="fast", approved=True))
            slow = self.api._start(dict(model="freehand", text="slow", approved=True))
            with self.assertRaises(ValueError):
                self.api._start(
                    dict(id=fast, model="freehand", text="duplicate", approved=True)
                )
            self.assertIn(fast, self.api._jobs)
            self.assertTrue(entered.wait(2))
            self.assertTrue(self.api._running)
            data = self.api.request("poll")["value"]["events"]
            self.assertEqual({e["id"] for e in data}, {fast, slow})
            joined = [m for m in data if m["type"] == "tool_call"][0]["steps"][0]
            self.assertEqual(joined["state"], "执行中")
            self.assertIn("echo", joined["command"])
            end = next(m for m in data if m["type"] == "tool_result")
            self.assertEqual(end["steps"][0]["state"], "已返回")
            self.assertIn("ready", end["steps"][0]["output"])
            self.api.request("stop", fast)
            gate.set()
            self.settle()
            time.sleep(0.1)
            final = next(c for c in self.api._data["chats"] if c["id"] == fast)
            self.assertEqual(final["messages"][-1]["steps"][0]["state"], "已返回")
            self.assertEqual(len(final["messages"]), 2)

    def test_transfer_copy_and_move(self):
        c = {
            "id": "old",
            "title": "Keep exact",
            "model": "magpie",
            "resolved": "gs-ds/deepseek-flash",
            "session": "20261224-111111-aabbcc",
            "messages": [
                {
                    "role": "user",
                    "text": "编号739",
                    "files": [attachments.stage(self.root, "a.txt", b"12345")],
                },
                {
                    "role": "assistant",
                    "text": "reply",
                    "error": "timeout",
                    "steps": [{"label": "echo"}],
                },
            ],
        }
        self.api._data["chats"].append(c)
        self.api._open(self.root)
        out = self.api.request(
            "transfer", dict(id="old", dest=str(self.dest), move=False)
        )["value"]
        new = out["id"]
        self.assertEqual(self.api._root, self.dest)
        self.assertNotEqual(new, "old")
        self.assertNotIn("session", self.api._data["chats"][0])
        self.assertIsNotNone(c.get("session"))
        self.assertEqual(len(read(self.api._store, {})["chats"]), 1)
        self.assertNotIn("session", read(self.api._store, {})["chats"][0])
        old_file = attachments.locate(self.root, c["messages"][0]["files"][0])
        new_file = attachments.locate(
            self.dest, self.api._data["chats"][0]["messages"][0]["files"][0]
        )
        self.assertNotEqual(old_file, new_file)
        old_file.unlink()
        self.assertEqual(new_file.read_bytes(), b"12345")
        self.assertIn(
            "error",
            self.api.request("transfer", dict(id=new, dest=str(self.dest), move=True)),
        )

    def test_partial_copy_rolls_back_new_files(self):
        f = attachments.stage(self.root, "a.txt", b"a")
        c = {
            "id": "1",
            "title": "x",
            "messages": [
                {
                    "role": "user",
                    "text": "x",
                    "files": [f, {"name": "gone.txt", "id": "a" * 32, "size": 1}],
                }
            ],
        }
        self.api._data["chats"].append(c)
        self.api._open(self.root)
        n = len(list(attachments.folder(self.dest).glob("*")))
        with self.assertRaises(ValueError):
            self.api._transfer(dict(id="1", dest=str(self.dest), move=True))
        self.assertEqual(len(list(attachments.folder(self.dest).glob("*"))), n)
        self.assertEqual(self.api._root, self.root)
        self.assertTrue(any(x["id"] == "1" for x in self.api._data["chats"]))

    def test_running_edit_protected(self):
        import threading

        entered = threading.Event()
        release = threading.Event()

        def wait_job(*a, **k):
            entered.set()
            release.wait(3)
            return dict(returncode=0, text="x", run_id="x")

        with patch("desktop.bridge.host.execute", side_effect=wait_job):
            cid = self.api._start(dict(model="freehand", text="long", approved=True))
            self.assertTrue(entered.wait(2))
            self.api._data["chats"].append(
                {"id": "other", "title": "old", "messages": []}
            )
            self.assertIn(
                "error", self.api.request("edit", dict(id=cid, delete=True, title="x"))
            )
            self.assertIn(cid, self.api._jobs)
            self.assertNotIn(
                "error",
                self.api.request(
                    "edit", dict(id="other", delete=False, title="renamed")
                ),
            )
            release.set()
            self.settle()

    def test_project_load_does_not_resurrect_stale_memory(self):
        s1 = self.api.request("snapshot")["value"]
        self.api._data["chats"].append({"id": "a", "title": "first", "messages": []})
        write(self.api._store, self.api._data)
        self.api._open(self.root)
        self.assertEqual(self.api.request("snapshot")["value"]["chats"][0]["id"], "a")
        other = self.base / "gamma"
        other.mkdir()
        snap = self.api.request("transfer", dict(id="a", dest=str(other), move=True))[
            "value"
        ]["snapshot"]
        self.assertEqual(len(snap["chats"]), 1)

    def test_crash_busy_marker_not_loaded(self):
        self.api._data["chats"].append(
            {"id": "x", "title": "恢复对话", "_busy": True, "messages": []}
        )
        write(self.api._store, self.api._data)
        restarted = Bridge(self.base / "profile", self.root)
        self.assertNotIn("_busy", restarted._data["chats"][0])
        self.assertNotIn("_busy", self.api.request("snapshot")["value"]["chats"][0])
