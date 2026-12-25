import tempfile
from pathlib import Path
import json, unittest
from unittest.mock import patch
from contextlib import redirect_stdout
import io
from fom import activity, host


class ActivityTests(unittest.TestCase):
    def test_public_sequence(self):
        trace = []
        for e in [
            dict(type="tool_call", name="bash", args={"command": "python a.py"}),
            dict(type="tool_result", output="file-preview"),
            dict(type="tool_call", args={"file_path": "D:/a b.txt"}),
            dict(type="tool_result", output="fail", exit_code=2),
        ]:
            activity.update(trace, e, 2.5)
            if e["type"] == "tool_call":
                self.assertEqual(trace[-1]["state"], "执行中")
            else:
                self.assertIn(trace[-1]["state"], ("已返回", "失败"))
        self.assertEqual(trace[1]["state"], "失败")
        activity.update(
            trace, dict(type="tool_call", args={"command": "echo pending"}), 4
        )
        activity.finish(trace)
        self.assertEqual(trace[2]["state"], "未收到结果")
        self.assertIn("a b.txt", trace[1]["paths"][0])

    def test_sensitive_never_retained(self):
        for s in [
            "Authorization: Bearer ghp_abcdefghijklmnop",
            "sk-secret1234567890",
            '{"reasoning_content":"private"}',
            "-----BEGIN PRIVATE KEY----- abc",
            "https://user:pass@example.org/a?token=abc",
        ]:
            out = activity.details(dict(type="tool_result", output=s))["output"]
            for banned in ("abcdefghijklmnop", "secret1234567890", "private", "pass@"):
                self.assertNotIn(banned, out)

    def test_no_private_events_in_trace(self):
        events = [
            dict(type="session", id="x"),
            dict(type="thinking", text="隐藏思路"),
            dict(type="reasoning", delta="隐藏思路"),
            dict(type="tool_start", name="bash", args={"command": "echo A"}),
            dict(type="result", status="done", summary="ok"),
        ]
        seen = []
        trace = []
        from tests.test_host import event_bytes
        from unittest import mock

        p, _ = __import__("tests.test_host", fromlist=["make_popen"]).make_popen(
            event_bytes(events)
        )
        with (
            mock.patch.object(host, "_command", return_value=["cmd"]),
            mock.patch.object(host.subprocess, "Popen", p),
        ):
            with redirect_stdout(io.StringIO()):
                host.execute(
                    ".",
                    "test",
                    on_event=lambda e: (seen.append(e), activity.update(trace, e, 1)),
                    timeout=4,
                )
        self.assertNotIn("隐藏思路", json.dumps([seen, trace], ensure_ascii=False))
        self.assertIn("echo A", json.dumps(trace))

    def test_history_scope(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        r = Path(temp.name)
        d = r / ".fom/runs"
        d.mkdir(parents=True)
        sid = "20261224-123456-abc"
        j = d / (sid + ".json")
        j.write_text(
            json.dumps(
                dict(
                    started_at="2026-12-24T00:00:00Z",
                    finished_at="2026-12-24T00:01:00Z",
                    session_id=sid,
                )
            )
        )
        with self.assertRaises(ValueError):
            activity.historical(r, "../evil")
        with self.assertRaises((ValueError, FileNotFoundError)):
            activity.historical(r, "20261224-123456-abcdef12")
