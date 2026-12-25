import argparse
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fom import host


def event_bytes(events):
    return b"".join(json.dumps(e, ensure_ascii=False).encode("utf-8") + b"\n" for e in events)


class FakeStdin:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, data):
        if self.closed:
            raise ValueError("closed")
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.data.extend(data)
        return len(data)

    def close(self):
        self.closed = True

    def getvalue(self):
        return bytes(self.data)


class FakeStream:
    def __init__(self, data=b""):
        self.buf = io.BytesIO(data)
        self.closed = False

    def readline(self):
        return self.buf.readline()

    def read(self, size=-1):
        return self.buf.read(size)

    def close(self):
        self.closed = True


def make_popen(stdout=b"", stderr=b"", returncode=0, timeout_event=False):
    holder = {}

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            holder["cmd"] = cmd
            holder["kwargs"] = kwargs
            self.cmd = cmd
            self.kwargs = kwargs
            self.stdin = FakeStdin()
            self.stdout = FakeStream(stdout)
            self.stderr = FakeStream(stderr)
            self.pid = 4242
            self.returncode = None
            self._rc = returncode
            self._timeout_event = timeout_event
            self.killed = False
            self.wait_calls = 0

        def wait(self, timeout=None):
            self.wait_calls += 1
            if self._timeout_event and not self.killed:
                raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=timeout)
            self.returncode = -9 if self.killed else self._rc
            return self.returncode

        def kill(self):
            self.killed = True
            self.returncode = -9

        def poll(self):
            return self.returncode

    return FakePopen, holder


class HostTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / ".fom").mkdir()
        self.exe = self.root / "freehand.exe"
        self.exe.write_bytes(b"")
        self.dsh = self.root / "dsh.exe"
        self.dsh.write_bytes(b"")

    def tearDown(self):
        self._td.cleanup()

    def which(self, mapping=None):
        table = {"freehand": str(self.exe), "dsh": str(self.dsh)}
        if mapping:
            table.update(mapping)
        return lambda name: table.get(name)

    def test_freehand_run_streams_ledger_without_text(self):
        prompt = "PROMPT_SECRET 请处理中文任务"
        events = [
            {"type": "session", "id": "sess-123", "path": "C:/somewhere/sess-123"},
            {"type": "reasoning", "delta": "REASONING_SECRET"},
            {"type": "text", "delta": "draft "},
            {"type": "tool_start", "name": "shell", "args": "ARGS_SECRET"},
            {"type": "tool_end", "name": "shell", "result": "RESULT_SECRET"},
            {"type": "model_call", "turn": 1},
            {"type": "text", "delta": "TEXT_SECRET"},
            {
                "type": "result",
                "status": "done",
                "summary": "OK",
                "session": "C:/somewhere/sess-123",
                "model": "m1",
                "usage": {
                    "model_calls": 1,
                    "tool_calls": 1,
                    "input_tokens": 1121,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 81,
                    "cost_usd": 0.0,
                },
            },
        ]
        fake, holder = make_popen(event_bytes(events))
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
        ):
            result = host.execute(
                self.root, prompt, host="freehand", model="m1", timeout=30, magpie=False
            )

        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["session_id"], "sess-123")
        self.assertEqual(result["text"], "OK")
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["host"], "freehand")
        self.assertEqual(result["model"], "m1")
        self.assertFalse(result["timed_out"])
        self.assertEqual(
            result["usage"],
            {
                "model_calls": 1,
                "tool_calls": 1,
                "input_tokens": 1121,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 81,
                "cost_usd": 0.0,
            },
        )
        cmd = holder["cmd"]
        self.assertEqual(cmd, [str(self.exe), "-p", "-", "--json", "--model", "m1"])
        self.assertNotIn(prompt, " ".join(cmd))
        self.assertEqual(Path(holder["kwargs"]["cwd"]), self.root.resolve())
        self.assertEqual(holder["kwargs"]["stdin"], subprocess.PIPE)
        ledger_path = self.root / result["ledger"]
        self.assertTrue(ledger_path.is_file())
        raw = ledger_path.read_text(encoding="utf-8")
        for secret in (
            "PROMPT_SECRET",
            "REASONING_SECRET",
            "ARGS_SECRET",
            "RESULT_SECRET",
            "TEXT_SECRET",
            '"summary"',
            "OK",
        ):
            self.assertNotIn(secret, raw)
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        self.assertEqual(records[0]["type"], "run_start")
        self.assertEqual(records[0]["seq"], 0)
        self.assertEqual([r["seq"] for r in records], list(range(len(records))))
        types = [r["type"] for r in records]
        self.assertNotIn("reasoning", types)
        self.assertEqual(types.count("text"), 2)
        self.assertIn("tool_start", types)
        self.assertIn("tool_end", types)
        self.assertEqual(records[-1]["type"], "result")
        self.assertEqual(records[-1]["usage"]["input_tokens"], 1121)

        record = json.loads((self.root / result["run_file"]).read_text(encoding="utf-8"))
        self.assertEqual(record["run_id"], result["run_id"])
        self.assertEqual(record["session_id"], "sess-123")
        self.assertEqual(record["events"], len(records) - 1)
        self.assertEqual(record["text_chars"], len("OK"))
        self.assertEqual(record["prompt_chars"], len(prompt))
        self.assertNotIn(prompt, json.dumps(record, ensure_ascii=False))
        self.assertNotIn("OK", json.dumps(record, ensure_ascii=False))

    def test_stdin_receives_prompt_bytes(self):
        captured = {}

        class CapturePopen:
            def __init__(self, cmd, **kwargs):
                self.stdin = FakeStdin()
                self.stdout = FakeStream(
                    event_bytes([{"type": "result", "status": "done", "summary": "x"}])
                )
                self.stderr = FakeStream(b"")
                self.pid = 1
                self.returncode = None
                captured["stdin"] = self.stdin
                captured["cmd"] = cmd

            def wait(self, timeout=None):
                self.returncode = 0
                return 0

            def kill(self):
                self.returncode = -9

        prompt = '  multi\nline 中文 & | "quotes" %PATH%  '
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", CapturePopen),
        ):
            result = host.execute(self.root, prompt, host="freehand")
        self.assertEqual(captured["stdin"].getvalue(), prompt.encode("utf-8"))
        self.assertEqual(result["text"], "x")

    def test_magpie_freehand_dot_cmd_wrapper(self):
        cmd_file = self.root / "bin" / "freehand.cmd"
        cmd_file.parent.mkdir()
        cmd_file.write_text("@echo off\r\n", encoding="ascii")
        fake, holder = make_popen(
            event_bytes(
                [
                    {"type": "session", "id": "s-m"},
                    {
                        "type": "result",
                        "status": "done",
                        "summary": "MAGPIE_OK",
                        "session": "C:/x/s-m",
                        "model": "gs-ds/deepseek-flash",
                        "usage": {
                            "model_calls": 1,
                            "tool_calls": 0,
                            "input_tokens": 10,
                            "cached_tokens": 0,
                            "cache_write_tokens": 0,
                            "output_tokens": 2,
                            "cost_usd": 0.0,
                        },
                    },
                ]
            )
        )
        prompt = 'prompt & echo INJECTED | "x" %PATH% 中文'
        with (
            mock.patch.object(host.shutil, "which", lambda name: str(cmd_file)),
            mock.patch.object(host.subprocess, "Popen", fake),
            mock.patch.dict(os.environ, {"COMSPEC": r"C:\Windows\system32\cmd.exe"}),
        ):
            result = host.execute(self.root, prompt, host="freehand", resume="sess-1", magpie=True)
        cmd = holder["cmd"]
        self.assertIsInstance(cmd, str)
        self.assertTrue(cmd.lower().startswith('"c:\\windows\\system32\\cmd.exe"'))
        self.assertIn("/d /v:off /s /c", cmd)
        self.assertIn(f'"{cmd_file}"', cmd)
        for flag in (
            "-p",
            "-",
            "--json",
            "--provider",
            "openai-chat",
            "--api-base",
            "http://127.0.0.1:3425/v1",
            "--api-key-env",
            "FOM_LOCAL_KEY",
            "--model",
            "gs-ds/deepseek-flash",
            "--resume",
            "sess-1",
        ):
            self.assertIn(flag, cmd)
        self.assertNotIn("INJECTED", cmd)
        self.assertNotIn("%PATH%", cmd)
        self.assertNotIn("中文", cmd)
        self.assertEqual(holder["kwargs"]["env"]["FOM_LOCAL_KEY"], "local")
        self.assertEqual(result["model"], "gs-ds/deepseek-flash")
        self.assertEqual(result["text"], "MAGPIE_OK")
        record = json.loads((self.root / result["run_file"]).read_text(encoding="utf-8"))
        self.assertTrue(record["magpie"])

        # A passed model overrides the Magpie default.
        fake2, holder2 = make_popen(
            event_bytes([{"type": "result", "status": "done", "summary": "ok"}])
        )
        with (
            mock.patch.object(host.shutil, "which", lambda name: str(cmd_file)),
            mock.patch.object(host.subprocess, "Popen", fake2),
            mock.patch.dict(os.environ, {"COMSPEC": r"C:\Windows\system32\cmd.exe"}),
        ):
            host.execute(self.root, "task", host="freehand", model="gs-ds/custom", magpie=True)
        self.assertIn('"gs-ds/custom"', holder2["cmd"])
        self.assertNotIn("deepseek-flash", holder2["cmd"])

        # Batch launchers refuse shell-expanding characters in non-prompt arguments.
        with mock.patch.object(host.shutil, "which", lambda name: str(cmd_file)):
            with self.assertRaises(ValueError):
                host._command("freehand", "bad%MODEL", None, False)

    def test_reasoning_events_never_reach_ledger(self):
        events = [
            {"type": "thinking", "text": "THINK_SECRET"},
            {"type": "reasoning", "delta": "REASON_SECRET"},
            {
                "type": "result",
                "status": "done",
                "summary": "visible",
                "session": "C:/x/id1",
                "usage": {
                    "model_calls": 1,
                    "tool_calls": 0,
                    "input_tokens": 1,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 1,
                    "cost_usd": 0.0,
                },
            },
        ]
        fake, holder = make_popen(event_bytes(events))
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
        ):
            result = host.execute(self.root, "task", host="freehand")
        raw = (self.root / result["ledger"]).read_text(encoding="utf-8")
        self.assertNotIn("THINK_SECRET", raw)
        self.assertNotIn("REASON_SECRET", raw)
        self.assertNotIn("visible", raw)
        self.assertEqual(result["session_id"], "id1")
        self.assertEqual(result["text"], "visible")

    def test_dsh_run_command_usage_and_ledger(self):
        events = [
            {"type": "session", "sessionId": "session-abc", "cwd": str(self.root)},
            {"type": "thinking", "text": "DSH_THINK_SECRET"},
            {"type": "status", "phase": "turn_start", "turn": 1},
            {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
            {"type": "text", "text": "DSH_TEXT_SECRET"},
            {
                "type": "tool_call",
                "callId": "c1",
                "tool": "shell",
                "input": {"command": "TOOL_INPUT_SECRET"},
            },
            {
                "type": "tool_result",
                "callId": "c1",
                "status": "completed",
                "result": "TOOL_RESULT_SECRET",
            },
            {
                "type": "status",
                "phase": "step_end",
                "turn": 1,
                "step": 1,
                "usage": {
                    "inputTokens": 100,
                    "outputTokens": 20,
                    "cacheReadTokens": 30,
                    "cacheWriteTokens": 5,
                    "totalTokens": 155,
                },
            },
            {"type": "status", "phase": "step_start", "turn": 1, "step": 2},
            {
                "type": "status",
                "phase": "step_end",
                "turn": 1,
                "step": 2,
                "usage": {
                    "inputTokens": 50,
                    "outputTokens": 10,
                    "cacheReadTokens": 10,
                    "cacheWriteTokens": 2,
                },
            },
            {"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}},
            {
                "type": "final",
                "sessionId": "session-abc",
                "reason": {"kind": "completed"},
                "text": "Final answer 中文",
            },
        ]
        fake, holder = make_popen(event_bytes(events))
        prompt = "dsh prompt secret"
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
        ):
            result = host.execute(self.root, prompt, host="dsh", timeout=20, resume="session-abc")

        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["session_id"], "session-abc")
        self.assertEqual(result["text"], "Final answer 中文")
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["model"], None)
        self.assertEqual(
            result["usage"],
            {
                "model_calls": 2,
                "tool_calls": 1,
                "input_tokens": 150,
                "cached_tokens": 40,
                "cache_write_tokens": 7,
                "output_tokens": 30,
                "cost_usd": None,
            },
        )
        cmd = holder["cmd"]
        self.assertEqual(cmd[0], str(self.dsh))
        self.assertEqual(
            cmd[1:],
            [
                "--profile",
                "headless",
                "--json",
                "--permission-mode",
                "workspace-write",
                "--approval-policy",
                "never",
                "--session-id",
                "session-abc",
                "-",
            ],
        )
        self.assertNotIn("danger-full-access", " ".join(cmd))
        self.assertNotIn(prompt, " ".join(cmd))
        self.assertEqual(Path(holder["kwargs"]["cwd"]), self.root.resolve())

        raw = (self.root / result["ledger"]).read_text(encoding="utf-8")
        for secret in (
            "dsh prompt secret",
            "DSH_THINK_SECRET",
            "DSH_TEXT_SECRET",
            "TOOL_INPUT_SECRET",
            "TOOL_RESULT_SECRET",
            "Final answer",
        ):
            self.assertNotIn(secret, raw)
        entries = [json.loads(line) for line in raw.splitlines() if line.strip()]
        types = [e["type"] for e in entries]
        self.assertNotIn("thinking", types)
        self.assertEqual(entries[-1]["type"], "final")
        self.assertEqual(entries[-1]["text_chars"], len("Final answer 中文"))
        record = json.loads((self.root / result["run_file"]).read_text(encoding="utf-8"))
        self.assertNotIn("Final answer", json.dumps(record, ensure_ascii=False))
        self.assertEqual(record["usage"]["input_tokens"], 150)

    def test_dsh_magpie_and_model_rejected(self):
        with self.assertRaisesRegex(ValueError, "freehand"):
            host.execute(self.root, "t", host="dsh", magpie=True)
        with self.assertRaisesRegex(ValueError, "profile"):
            host.execute(self.root, "t", host="dsh", model="x")
        fake, holder = make_popen()
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
        ):
            with self.assertRaises(ValueError):
                host.execute(self.root, "t", host="dsh", magpie=True)
        self.assertNotIn("cmd", holder)

    def test_missing_usage_stays_none(self):
        events = [{"type": "session", "id": "s1"}, {"type": "result", "status": "done", "summary": "x"}]
        fake, holder = make_popen(event_bytes(events))
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
        ):
            result = host.execute(self.root, "t", host="freehand")
        self.assertIsNone(result["usage"])
        record = json.loads((self.root / result["run_file"]).read_text(encoding="utf-8"))
        self.assertIsNone(record["usage"])

        dsh_events = [
            {"type": "session", "sessionId": "s2"},
            {"type": "final", "sessionId": "s2", "text": "ok"},
        ]
        fake2, _ = make_popen(event_bytes(dsh_events))
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake2),
        ):
            result2 = host.execute(self.root, "t", host="dsh")
        self.assertIsNone(result2["usage"])
        self.assertEqual(result2["status"], "done")
        self.assertEqual(result2["returncode"], 0)

        # Partial dsh step usage is treated as unknown, not summed as exact.
        partial = [
            {"type": "session", "sessionId": "s3"},
            {"type": "status", "phase": "step_end", "usage": {"inputTokens": 5, "outputTokens": 2}},
            {"type": "status", "phase": "step_end"},
            {"type": "final", "sessionId": "s3", "text": "ok", "reason": {"kind": "completed"}},
        ]
        fake3, _ = make_popen(event_bytes(partial))
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake3),
        ):
            result3 = host.execute(self.root, "t", host="dsh")
        self.assertIsNone(result3["usage"])

    def test_timeout_kills_and_marks_run(self):
        events = [{"type": "session", "id": "slow"}]
        fake, holder = make_popen(event_bytes(events), timeout_event=True)
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
            mock.patch.object(host, "_kill_tree") as kill,
        ):
            result = host.execute(self.root, "slow task", host="freehand", timeout=0.05)
        kill.assert_called_once()
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["returncode"], 124)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["session_id"], "slow")
        record = json.loads((self.root / result["run_file"]).read_text(encoding="utf-8"))
        self.assertTrue(record["timed_out"])
        self.assertEqual(record["returncode"], 124)
        self.assertEqual(record["status"], "timeout")

    def test_host_failures_and_argument_validation(self):
        with mock.patch.object(host.shutil, "which", lambda name: None):
            with self.assertRaisesRegex(RuntimeError, "not found"):
                host.execute(self.root, "t", host="freehand")
        with self.assertRaises(ValueError):
            host.execute(self.root, "t", host="other")
        with self.assertRaises(ValueError):
            host.execute(self.root, 123, host="freehand")
        with self.assertRaises(ValueError):
            host.execute(self.root, "t", host="freehand", timeout=0)
        with self.assertRaises(ValueError):
            host.execute(self.root, "t", host="freehand", timeout=True)
        with self.assertRaises(ValueError):
            host.execute(self.root, "t", host="freehand", model="--evil")
        with self.assertRaises(ValueError):
            host.execute(self.root, "t", host="freehand", resume="-x")
        with self.assertRaises(ValueError):
            host.execute(self.root, "t", host="freehand", model="bad\nmodel")

    def test_spawn_error_writes_failed_record_and_raises(self):
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", side_effect=OSError("boom")),
        ):
            with self.assertRaisesRegex(RuntimeError, "Failed to start freehand host"):
                host.execute(self.root, "t", host="freehand")
        records = list((self.root / ".fom" / "runs").glob("*.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "error")
        self.assertEqual(record["returncode"], -1)
        self.assertIn("boom", record["error"])
        ledger = records[0].with_suffix(".jsonl").read_text(encoding="utf-8")
        self.assertIn("spawn_error", ledger)

    def test_unparsed_and_error_events(self):
        raw = b"not json\n" + event_bytes([{"type": "error", "message": "host exploded"}])
        fake, holder = make_popen(raw, returncode=1)
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
        ):
            result = host.execute(self.root, "t", host="freehand")
        self.assertEqual(result["returncode"], 1)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], "host exploded")
        entries = [
            json.loads(line)
            for line in (self.root / result["ledger"]).read_text(encoding="utf-8").splitlines()
        ]
        types = [e["type"] for e in entries]
        self.assertIn("unparsed", types)
        self.assertIn("error", types)

    def test_usage_and_runs_commands_and_parser(self):
        usages = [
            {
                "model_calls": 1,
                "tool_calls": 2,
                "input_tokens": 100,
                "cached_tokens": 20,
                "cache_write_tokens": 5,
                "output_tokens": 30,
                "cost_usd": 0.25,
            },
            {
                "model_calls": 2,
                "tool_calls": 0,
                "input_tokens": 50,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 10,
                "cost_usd": 0.5,
            },
        ]
        run_ids = []
        for i, usage in enumerate(usages):
            events = [
                {"type": "session", "id": f"s{i}"},
                {"type": "result", "status": "done", "summary": f"ok{i}", "usage": usage},
            ]
            fake, _ = make_popen(event_bytes(events))
            with (
                mock.patch.object(host.shutil, "which", self.which()),
                mock.patch.object(host.subprocess, "Popen", fake),
            ):
                res = host.execute(self.root, f"task{i}", host="freehand", model="m")
            run_ids.append(res["run_id"])
            time.sleep(0.02)
        # A run without usage must not be counted as zero.
        fake, _ = make_popen(event_bytes([{"type": "result", "status": "done", "summary": "none"}]))
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
        ):
            none_res = host.execute(self.root, "no usage", host="freehand")
        run_ids.append(none_res["run_id"])

        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        host.register(sub)
        parsed = parser.parse_args(
            [
                "run",
                "hello world",
                "--host",
                "freehand",
                "--model",
                "m1",
                "--timeout",
                "12.5",
                "--resume",
                "r1",
            ]
        )
        self.assertIs(parsed.func, host.run)
        self.assertEqual(parsed.prompt, "hello world")
        self.assertEqual(parsed.timeout, 12.5)
        self.assertEqual(parsed.resume, "r1")
        parsed.root = self.root
        fake, holder = make_popen(event_bytes([{"type": "result", "status": "done", "summary": "hi"}]))
        with (
            mock.patch.object(host.shutil, "which", self.which()),
            mock.patch.object(host.subprocess, "Popen", fake),
        ):
            callback_result = parsed.func(parsed)
        self.assertEqual(callback_result["text"], "hi")
        self.assertEqual(
            holder["cmd"], [str(self.exe), "-p", "-", "--json", "--model", "m1", "--resume", "r1"]
        )

        u = parser.parse_args(["usage"])
        u.root = self.root
        summary = u.func(u)
        self.assertEqual(summary["runs"], 4)
        self.assertEqual(summary["with_usage"], 2)
        self.assertEqual(summary["missing_usage"], 2)
        self.assertFalse(summary["all_reported"])
        self.assertEqual(
            summary["totals"],
            {
                "model_calls": 3,
                "tool_calls": 2,
                "input_tokens": 150,
                "cached_tokens": 20,
                "cache_write_tokens": 5,
                "output_tokens": 40,
                "cost_usd": 0.75,
            },
        )
        self.assertEqual(summary["missing_fields"], {k: 0 for k in host.USAGE_FIELDS})

        one = parser.parse_args(["usage", "--run", run_ids[0]])
        one.root = self.root
        record = one.func(one)
        self.assertEqual(record["run_id"], run_ids[0])
        self.assertEqual(record["usage"]["input_tokens"], 100)

        missing = parser.parse_args(["usage", "--run", "nope"])
        missing.root = self.root
        with self.assertRaises(ValueError):
            missing.func(missing)

        r = parser.parse_args(["runs", "--limit", "2"])
        r.root = self.root
        listed = r.func(r)
        self.assertEqual(listed["count"], 4)
        self.assertEqual(listed["returned"], 2)
        self.assertEqual(len(listed["runs"]), 2)
        self.assertEqual(listed["runs"][0]["run_id"], callback_result["run_id"])

        bad = parser.parse_args(["runs", "--limit", "0"])
        bad.root = self.root
        with self.assertRaises(ValueError):
            bad.func(bad)

    def test_cmd_wrapper_uses_original_tokens(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        cmd_file = self.root / "dir with space" / "freehand.cmd"
        cmd_file.parent.mkdir()
        cmd_file.write_text("@echo off\r\n", encoding="ascii")
        with (
            mock.patch.object(host.shutil, "which", lambda name: str(cmd_file)),
            mock.patch.dict(os.environ, {"COMSPEC": r"C:\Windows\system32\cmd.exe"}),
        ):
            cmd = host._command("freehand", "model-x", "resume-y", False)
        self.assertIsInstance(cmd, str)
        self.assertIn(f'"{cmd_file}"', cmd)
        self.assertIn('"-p" "-" "--json" "--model" "model-x" "--resume" "resume-y"', cmd)
        self.assertTrue(cmd.endswith('""'))


if __name__ == "__main__":
    unittest.main()
