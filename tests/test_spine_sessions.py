"""Deterministic offline tests for FoM v0.9 SessionsHub (native + opt-in cross-agent)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fom.engine.sessions_hub import EXTERNAL_SESSION_AGENTS, SessionsHub
from fom.engine.store import SessionStore


class TestSpineSessionsHub(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fom-spine-sessions-")
        self.base = Path(self._tmp.name).resolve()
        self.global_dir = self.base / "global"
        self.ws = self.base / "workspace"
        self.ws.mkdir(parents=True)
        (self.ws / ".fom").mkdir()

        self.claude_dir = self.base / "claude_projects"
        self.codex_dir = self.base / "codex_sessions"
        self.gemini_dir = self.base / "gemini_tmp"
        self.dsh_dir = self.base / "dsh_sessions"
        for d in (self.claude_dir, self.codex_dir, self.gemini_dir, self.dsh_dir):
            d.mkdir(parents=True)

        # 1. Seed a native FoM session
        with SessionStore(self.ws) as store:
            sess = store.create_session(
                title="Fix settlement reconciliation decimal bug",
                model="gs-ds/deepseek-flash",
                session_id="sess-fom001",
            )
            store.append_message(
                sess["id"],
                "user",
                "Please audit monthly_settlement.xlsx with token sk-supersecretkey99887766",
            )
            store.append_message(
                sess["id"],
                "assistant",
                "Found hidden sheet HiddenDiscrepancy and adjustment ADJ-2026-9918.",
            )
            store.update_usage(
                sess["id"],
                input_tokens=1200,
                cached_tokens=800,
                output_tokens=150,
                cost_usd=0.0025,
            )

        # 2. Seed a Claude Code JSONL session
        c_proj = self.claude_dir / "proj-alpha"
        c_proj.mkdir()
        (c_proj / "claude-sess-42.jsonl").write_text(
            "\n".join([
                json.dumps({
                    "type": "user",
                    "sessionId": "claude-sess-42",
                    "cwd": str(self.ws),
                    "timestamp": "2026-12-27T08:00:00Z",
                    "message": {"role": "user", "content": "Why did rate limiting trigger on gateway?"},
                }),
                json.dumps({
                    "type": "assistant",
                    "sessionId": "claude-sess-42",
                    "cwd": str(self.ws),
                    "timestamp": "2026-12-27T08:01:00Z",
                    "message": {
                        "role": "assistant",
                        "model": "claude-sonnet-4-5",
                        "content": [{"type": "text", "text": "The exponential cooldown rested the key for 60s."}],
                        "usage": {"input_tokens": 500, "cache_read_input_tokens": 300, "output_tokens": 90, "cost_usd": 0.004},
                    },
                }),
            ]) + "\n",
            encoding="utf-8",
        )

        # 3. Seed a Codex CLI rollout JSONL session
        cx_day = self.codex_dir / "2026" / "12" / "27"
        cx_day.mkdir(parents=True)
        (cx_day / "rollout-codex-99.jsonl").write_text(
            "\n".join([
                json.dumps({
                    "timestamp": "2026-12-27T08:30:00Z",
                    "type": "session_meta",
                    "payload": {"id": "codex-99", "cwd": "D:/repo-codex", "model": "gpt-6-luna"},
                }),
                json.dumps({
                    "timestamp": "2026-12-27T08:30:05Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "检查跨协议路由切换逻辑"}],
                    },
                }),
                json.dumps({
                    "timestamp": "2026-12-27T08:30:12Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "跨协议网关已完成流式 SSE 转换验证。"}],
                    },
                }),
                json.dumps({
                    "timestamp": "2026-12-27T08:30:13Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 900, "cached_input_tokens": 600, "output_tokens": 110}},
                    },
                }),
            ]) + "\n",
            encoding="utf-8",
        )

        # 4. Seed a Gemini CLI JSON session + a zstd binary file in dsh_dir (must not crash!)
        g_chats = self.gemini_dir / "hash123" / "chats"
        g_chats.mkdir(parents=True)
        (g_chats / "session-gem-7.json").write_text(
            json.dumps({
                "sessionId": "gem-7",
                "startTime": "2026-12-27T07:00:00Z",
                "lastUpdated": "2026-12-27T07:05:00Z",
                "messages": [
                    {"type": "user", "content": "Verify Gemini native functionCall support"},
                    {
                        "type": "gemini",
                        "model": "gemini-2.5-pro",
                        "content": "Gemini v1beta SSE functionCall verified.",
                        "tokens": {"input": 400, "cached": 100, "output": 60},
                    },
                ],
            }),
            encoding="utf-8",
        )
        (self.dsh_dir / "session-compressed.json").write_bytes(b"\x28\xb5\x2f\xfdfake-zstd-payload")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _hub(self) -> SessionsHub:
        return SessionsHub(
            self.ws,
            global_dir=self.global_dir,
            include_known_roots=False,
            agent_homes={
                "claude": self.claude_dir,
                "codex": self.codex_dir,
                "gemini": self.gemini_dir,
                "dsh": self.dsh_dir,
            },
        )

    def test_default_permissions_block_external_agents_until_opted_in(self) -> None:
        hub = self._hub()
        perms = hub.get_permissions()
        self.assertTrue(perms["fom"])
        for ext in EXTERNAL_SESSION_AGENTS:
            self.assertFalse(perms[ext], f"{ext} must default to False")

        # Default list only returns FoM's own session
        listed = hub.list_sessions()
        self.assertEqual([s["ref"] for s in listed["sessions"]], ["fom:sess-fom001"])
        self.assertCountEqual(listed["unpermitted_agents"], EXTERNAL_SESSION_AGENTS)

        # Explicit query for unpermitted external agent raises PermissionError
        with self.assertRaises(PermissionError):
            hub.list_sessions(agent="claude")
        with self.assertRaises(PermissionError):
            hub.search("cooldown", agent="claude")
        with self.assertRaises(PermissionError):
            hub.show("claude:claude-sess-42")

    def test_opt_in_cross_agent_search_show_redaction_and_daily_stats(self) -> None:
        hub = self._hub()
        updated = hub.set_permissions(["cc", "codex", "gemini", "dsh"], True)
        self.assertTrue(updated["claude"])
        self.assertTrue(updated["codex"])
        self.assertTrue(updated["gemini"])
        self.assertTrue(updated["dsh"])

        listed = hub.list_sessions()
        refs = {s["ref"] for s in listed["sessions"]}
        self.assertEqual(
            refs,
            {"fom:sess-fom001", "claude:claude-sess-42", "codex:codex-99", "gemini:gem-7"},
        )

        # Prefix word search across Claude
        res_en = hub.search("rate cool")
        self.assertEqual(len(res_en["hits"]), 1)
        self.assertEqual(res_en["hits"][0]["ref"], "claude:claude-sess-42")

        # CJK search across Codex
        res_zh = hub.search("跨协议 SSE")
        self.assertEqual(len(res_zh["hits"]), 1)
        self.assertEqual(res_zh["hits"][0]["ref"], "codex:codex-99")

        # Redaction masks secret inside FoM session transcript by default
        shown = hub.show("fom:sess-fom001", find="HiddenDiscrepancy")
        self.assertNotIn("sk-supersecretkey99887766", shown["formatted"])
        self.assertIn("ADJ-2026-9918", shown["formatted"])

        # Opting out redact=False reveals raw text when caller explicitly requests unredacted local read
        shown_raw = hub.show("fom:sess-fom001", redact=False)
        self.assertIn("sk-supersecretkey99887766", shown_raw["formatted"])

        # Daily usage rollup
        stats = hub.usage_by_day(days="all")
        self.assertGreaterEqual(len(stats["days"]), 1)
        total_sessions = sum(d["sessions"] for d in stats["days"])
        self.assertEqual(total_sessions, 4)

        # Revoking all external permissions restores FoM-only isolation
        revoked = hub.set_permissions("all", False)
        self.assertTrue(revoked["fom"])
        self.assertFalse(revoked["claude"])
        self.assertEqual([s["ref"] for s in hub.list_sessions()["sessions"]], ["fom:sess-fom001"])

    def test_pagination_truncation_and_ambiguous_id_handling(self) -> None:
        # Add an opencode session sharing prefix "shared-01" and a freehand session "shared-01"
        oc_dir = self.base / "opencode_store"
        fh_dir = self.base / "freehand_store"
        oc_dir.mkdir()
        fh_dir.mkdir()
        long_msg = "HEADER_MARKER " + ("x" * 9000) + " TAIL_MARKER"
        (oc_dir / "shared-01.json").write_text(
            json.dumps({
                "id": "shared-01",
                "title": "OpenCode pagination test",
                "directory": "D:/oc-work",
                "messages": [
                    {"role": "user", "content": f"Message {i}: alpha beta gamma"} for i in range(6)
                ] + [{"role": "assistant", "content": long_msg}],
            }),
            encoding="utf-8",
        )
        (fh_dir / "shared-01.jsonl").write_text(
            json.dumps({"role": "user", "content": "Freehand twin session"}) + "\n",
            encoding="utf-8",
        )
        hub = SessionsHub(
            self.ws,
            global_dir=self.global_dir,
            include_known_roots=False,
            agent_homes={
                "opencode": oc_dir,
                "freehand": fh_dir,
            },
        )
        hub.set_permissions(["oc", "freehand"], True)

        # Bare id "shared-01" is ambiguous across opencode and freehand
        with self.assertRaises(ValueError):
            hub.show("shared-01")

        # Qualified ref works; without full=True the 9000-char message is truncated at 8000 chars
        trunc_res = hub.show("opencode:shared-01", from_index=6, full=False)
        self.assertEqual(trunc_res["returned_messages"], 1)
        self.assertTrue(trunc_res["messages"][0]["truncated"])
        self.assertNotIn("TAIL_MARKER", trunc_res["formatted"])

        full_res = hub.show("opencode:shared-01", from_index=6, full=True, max_chars=25000)
        self.assertFalse(full_res["messages"][0]["truncated"])
        self.assertIn("TAIL_MARKER", full_res["formatted"])

        # Pagination sets next_from when max_chars is reached
        paged = hub.show("opencode:shared-01", from_index=0, max_chars=500, full=False)
        self.assertIsNotNone(paged["next_from"])
        self.assertGreater(paged["next_from"], 0)

    def test_invalid_agent_name_rejected(self) -> None:
        hub = self._hub()
        with self.assertRaises(ValueError):
            hub.set_permissions(["unknown-agent"], True)
        with self.assertRaises(ValueError):
            hub.list_sessions(agent="unknown-agent")


if __name__ == "__main__":
    unittest.main()
