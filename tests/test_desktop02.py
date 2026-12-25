from pathlib import Path
import tempfile, time, unittest, zipfile
from unittest.mock import patch
from desktop.bridge import Bridge, retry_allowed
from desktop import attachments
from fom import magpie, host


class DesktopUpgrade(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "work"
        self.api = Bridge(self.base / "data", self.root)

    def test_attached_text_docx_image(self):
        doc = self.base / "file.docx"
        with zipfile.ZipFile(doc, "w") as z:
            z.writestr(
                "word/document.xml",
                '<w:document xmlns:w="urn:test"><w:p><w:t>编号842</w:t></w:p></w:document>',
            )
        items = [
            attachments.stage(self.root, "文档.docx", doc.read_bytes()),
            attachments.stage(self.root, "文档.txt", b"ABC"),
            attachments.stage(self.root, "sample.png", b"123"),
        ]
        text, images = attachments.prepare(self.root, items)
        self.assertIn("编号842", text)
        self.assertIn("ABC", text)
        self.assertEqual(images[0]["data"], "MTIz")
        with self.assertRaises(ValueError):
            attachments.locate(self.root, dict(id="../../", name="a"))

    def test_retries(self):
        self.assertTrue(
            retry_allowed({"returncode": 1, "error": "503"}, 0, False, 0, 1)
        )
        for result, calls, output, n in [
            ({"returncode": 124, "idle_expired": True}, 1, False, 0),
            ({"returncode": 124}, 0, False, 0),
            ({"returncode": 1, "error": "429"}, 0, True, 0),
            ({"returncode": 1, "error": "503"}, 0, False, 1),
            ({"returncode": 1, "error": "credential failure"}, 0, False, 0),
        ]:
            self.assertFalse(retry_allowed(result, calls, output, n, 1))

    def test_timeout_retry_then_stream(self):
        def fake(*args, **kw):
            if len(log) == 0:
                log.append(args)
                return dict(
                    returncode=124,
                    idle_expired=True,
                    run_id="a",
                    status="timeout",
                    text="",
                )
            kw["on_event"]({"type": "text", "delta": "Test"})
            log.append(args)
            return dict(
                returncode=0, run_id="b", session_id="s2", status="done", text="Test"
            )

        log = []
        with patch("desktop.bridge.host.execute", side_effect=fake):
            self.api._start({"model": "freehand", "text": "Task", "approved": True})
            for _ in range(60):
                if not self.api._running:
                    break
                time.sleep(0.05)
        out = self.api.request("poll")["value"]["events"]
        self.assertEqual([e["type"] for e in out], ["retry", "text", "finished"])
        self.assertEqual(len(log), 2)
        self.assertEqual(out[-1]["chat"]["messages"][-1]["attempts"], ["a", "b"])

    def test_no_tool_replay(self):
        def fake(*args, **kw):
            kw["on_event"]({"type": "tool_start", "name": "shell"})
            return dict(
                returncode=124, run_id="a", status="timeout", idle_expired=True, text=""
            )

        with patch("desktop.bridge.host.execute", side_effect=fake) as f:
            self.api._start({"model": "freehand", "text": "Task", "approved": True})
            for _ in range(20):
                if not self.api._running:
                    break
                time.sleep(0.05)
            self.assertEqual(f.call_count, 1)
        msg = self.api._data["chats"][0]["messages"][-1]
        self.assertEqual(msg["calls"], 1)

    def test_config(self):
        with patch(
            "fom.magpie.config",
            return_value={"api_base": "https://not-local.invalid/v1"},
        ):
            with self.assertRaises(ValueError):
                magpie.base()
        self.assertEqual(
            self.api.request("limits", dict(total=3601, idle=60, retries=2))["value"][
                "policy"
            ]["max_seconds"],
            3601,
        )
        self.assertIn(
            "error", self.api.request("limits", dict(total=0, idle=2, retries=9))
        )

    def test_follow(self):
        with (
            patch("fom.magpie.config", return_value={"model": "test/vision"}),
            patch(
                "desktop.bridge.host.execute",
                return_value=dict(returncode=0, run_id="id", session_id="s", text="x"),
            ) as call,
        ):
            self.api._start({"model": "magpie", "text": "hello", "approved": True})
            for _ in range(20):
                if not self.api._running:
                    break
                time.sleep(0.05)
            self.assertEqual(call.call_args.args[3], "test/vision")
            self.assertTrue(call.call_args.args[6])

    def test_idle_budget_and_streamed_activity(self):
        import sys, threading

        with patch(
            "fom.host._command",
            return_value=[sys.executable, "-c", "import time;time.sleep(5)"],
        ):
            r = host.execute(
                self.root, "test", cancel=threading.Event(), timeout=6, idle_timeout=0.3
            )
            self.assertTrue(r["idle_expired"])
            self.assertEqual(r["returncode"], 124)
        cmd = "import time,json;\nfor i in range(6):\n print(json.dumps(dict(type='text',delta='X')),flush=True); time.sleep(.16)\nprint(json.dumps(dict(type='result',status='done',summary='OK')))"
        with patch("fom.host._command", return_value=[sys.executable, "-c", cmd]):
            r = host.execute(
                self.root,
                "test",
                cancel=threading.Event(),
                timeout=5,
                idle_timeout=0.65,
            )
            self.assertFalse(r["timed_out"])
            self.assertEqual(r["text"], "OK")
