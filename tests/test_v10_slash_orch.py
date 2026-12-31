"""Tests for FoM v1.0 Slash Command Library, ScheduleStore, Dynamic Workflow, and Swarm Board."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fom.engine.slash import (
    BUILTIN_SLASH_COMMANDS,
    ScheduleStore,
    list_slash_commands,
    next_cron_time,
    parse_schedule_spec,
    parse_slash_input,
    resolve_slash_command,
)
from fom.orchestrator import (
    BudgetExceeded,
    SchemaValidationError,
    SwarmManager,
    WorkflowContext,
    run_workflow_script,
)


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )
    (root / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(root), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )


class SlashCommandLibraryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ws"
        self.global_home = Path(self._tmp.name) / "global"
        self.root.mkdir(parents=True, exist_ok=True)
        self.global_home.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_exact_15_builtin_commands_specs(self):
        expected = [
            ("btw", "message-square-plus", "提出快速问题，而不打扰主对话。"),
            ("goal", "timer", "持续运行，直到指定的目标完全完成。"),
            ("compact", "minimize-2", "立即压缩当前对话（总结历史记录以释放上下文窗口）。"),
            ("schedule", "clock", "按周期计划或作为一次性定时器运行指令。"),
            ("browser", "globe", "调用浏览器代理执行网页任务。"),
            ("plan", "list-todo", "在执行任务前仔细制定计划。"),
            ("grill-me", "messages-square", "通过访谈与我对齐方案。"),
            ("teamwork", "network", "调用智能体团队自主应对大型项目。"),
            (
                "learn",
                "lightbulb",
                "反思近期成功的解决经验或用户的纠正提示，将其总结为可复用的技能或规则。",
            ),
            ("boost", "zap", "调用 Boost 多智能体编排器以应对复杂任务。"),
            (
                "migrate-agent-settings",
                "code-xml",
                "将用户在其他编程助手（Claude Code、Codex、Cursor、Gemini CLI）中的 MCP 服务器、技能、斜杠命令、子智能体和指令迁移为独立 FoM 插件。",
            ),
            (
                "migrate-workflows",
                "code-xml",
                "在全局和工作区配置中自动将旧版工作流（Workflows）迁移为现代技能（Skills）并安全归档。",
            ),
            (
                "plugin",
                "code-xml",
                "管理和创建插件——将技能、智能体、规则、MCP 服务器和钩子打包为带命名空间的独立单元，支持整体安装、启用和禁用。",
            ),
            (
                "run-workflow",
                "code-xml",
                "使用动态工作流脚本：通过 agent、parallel、pipeline 与 phase 编排多智能体并行与流水线。",
            ),
            (
                "swarm",
                "bug",
                "（预览版·较高配额消耗）启动 Swarm 协作群：多个智能体在各自会话中并行处理同一任务，并通过共享消息看板协作。",
            ),
        ]
        self.assertEqual(len(BUILTIN_SLASH_COMMANDS), 15)
        listed = list_slash_commands()
        self.assertEqual(len(listed), 15)
        actual = [(c["name"], c["icon"], c["description"]) for c in listed]
        self.assertEqual(actual, expected)
        for item in listed:
            self.assertEqual(item["source"], "builtin")
            self.assertEqual(item["command"], f"/{item['name']}")

    def test_parse_slash_input(self):
        self.assertEqual(parse_slash_input("hello world"), (None, "hello world"))
        self.assertEqual(parse_slash_input("/"), (None, "/"))
        self.assertEqual(parse_slash_input("// comment"), (None, "// comment"))
        self.assertEqual(parse_slash_input("/btw what is GIL?"), ("btw", "what is GIL?"))
        self.assertEqual(parse_slash_input("  /Plan  line1\nline2  "), ("plan", "line1\nline2"))
        self.assertEqual(parse_slash_input("/compact"), ("compact", ""))

    def test_resolve_all_15_builtins(self):
        required_keys = {
            "command",
            "args_text",
            "mode",
            "read_only",
            "ephemeral",
            "max_turns_override",
            "system_directive",
            "effective_prompt",
            "immediate_action",
            "parsed_args",
        }
        # Non-slash input
        normal = resolve_slash_command(self.root, "Fix bug #42", global_home=self.global_home)
        self.assertEqual(set(normal.keys()), required_keys)
        self.assertIsNone(normal["command"])
        self.assertEqual(normal["mode"], "normal")
        self.assertEqual(normal["effective_prompt"], "Fix bug #42")

        cases = [
            ("/btw quick question", "btw", True, True, None),
            ("/goal ship v1.0", "goal", False, False, None),
            ("/compact --keep 4", "compact", True, True, "compact"),
            ("/schedule every 10m run tests", "schedule", False, True, "schedule"),
            ("/browser check docs", "browser", False, False, None),
            ("/plan refactor auth", "plan", True, False, None),
            ("/grill-me API design", "grill-me", True, False, None),
            ("/teamwork build dashboard", "teamwork", False, False, None),
            ("/learn pytest tips", "learn", False, False, None),
            ("/boost optimize parser", "boost", False, False, None),
            ("/migrate-agent-settings --apply --plugin custom", "migrate-agent-settings", False, False, "migrate_agent_settings"),
            ("/migrate-workflows", "migrate-workflows", True, False, "migrate_workflows"),
            ("/plugin disable demo", "plugin", False, False, "plugin"),
            ("/run-workflow scripts/wf.py", "run-workflow", False, False, "run_workflow"),
            ("/swarm build feature", "swarm", False, False, "swarm"),
        ]
        for raw, name, read_only, ephemeral, immediate in cases:
            res = resolve_slash_command(self.root, raw, global_home=self.global_home)
            self.assertEqual(set(res.keys()), required_keys, f"missing keys for {name}")
            self.assertEqual(res["command"], name)
            self.assertEqual(res["mode"], name)
            self.assertEqual(res["read_only"], read_only, f"read_only mismatch for {name}")
            self.assertEqual(res["ephemeral"], ephemeral, f"ephemeral mismatch for {name}")
            self.assertEqual(res["immediate_action"], immediate, f"immediate_action mismatch for {name}")

        # Verify specific parsed_args details
        sched = resolve_slash_command(self.root, "/schedule every 10m run tests", global_home=self.global_home)
        self.assertEqual(sched["parsed_args"]["subaction"], "add")
        self.assertEqual(sched["parsed_args"]["interval_seconds"], 600)
        self.assertEqual(sched["parsed_args"]["prompt"], "run tests")

        mig = resolve_slash_command(
            self.root,
            "/migrate-agent-settings --apply --plugin my-mig --sources claude,codex",
            global_home=self.global_home,
        )
        self.assertTrue(mig["parsed_args"]["apply"])
        self.assertEqual(mig["parsed_args"]["plugin_name"], "my-mig")
        self.assertEqual(mig["parsed_args"]["sources"], ["claude", "codex"])

        plug = resolve_slash_command(self.root, "/plugin list", global_home=self.global_home)
        self.assertTrue(plug["read_only"])
        self.assertEqual(plug["parsed_args"]["subaction"], "list")

        rw = resolve_slash_command(self.root, "/run-workflow scripts/audit.py", global_home=self.global_home)
        self.assertEqual(rw["parsed_args"]["script_path"], "scripts/audit.py")

    def test_dynamic_skill_discovery_and_no_builtin_collision(self):
        # Create a custom project SKILL.md
        custom_dir = self.root / ".fom" / "skills" / "release-check"
        custom_dir.mkdir(parents=True)
        (custom_dir / "SKILL.md").write_text(
            "---\nname: release-check\ndescription: Run pre-release checklist\n---\nAlways check changelog and tag.\n",
            encoding="utf-8",
        )
        # Create a colliding skill named 'plan' (must NOT override built-in 'plan')
        collide_dir = self.root / ".fom" / "skills" / "plan"
        collide_dir.mkdir(parents=True)
        (collide_dir / "SKILL.md").write_text(
            "---\nname: plan\ndescription: Fake override\n---\nDo not override.\n",
            encoding="utf-8",
        )
        # Create a .toml preset (should NOT be exposed as a SKILL.md slash command)
        (self.root / ".fom" / "skills" / "strict.toml").write_text(
            "# name: strict-preset\n# description: Preset only\n[policy]\nremote_data = false\n",
            encoding="utf-8",
        )

        cmds = list_slash_commands(self.root, global_home=self.global_home)
        by_name = {c["name"]: c for c in cmds}

        self.assertIn("release-check", by_name)
        self.assertEqual(by_name["release-check"]["source"], "skill")
        self.assertEqual(by_name["release-check"]["icon"], "code-xml")
        self.assertEqual(by_name["release-check"]["description"], "Run pre-release checklist")

        # Built-in 'plan' preserved, no duplicate
        self.assertEqual(sum(1 for c in cmds if c["name"] == "plan"), 1)
        self.assertEqual(by_name["plan"]["source"], "builtin")
        self.assertEqual(by_name["plan"]["icon"], "list-todo")

        # .toml preset excluded
        self.assertNotIn("strict-preset", by_name)

        # Resolving /release-check loads its SKILL.md body
        resolved = resolve_slash_command(
            self.root,
            "/release-check v1.0.0",
            global_home=self.global_home,
        )
        self.assertEqual(resolved["command"], "release-check")
        self.assertEqual(resolved["mode"], "skill")
        self.assertIn("Always check changelog and tag.", resolved["system_directive"])
        self.assertEqual(resolved["effective_prompt"], "v1.0.0")

        # Unknown slash command
        unknown = resolve_slash_command(self.root, "/not-a-real-cmd arg1", global_home=self.global_home)
        self.assertEqual(unknown["command"], "not-a-real-cmd")
        self.assertEqual(unknown["mode"], "unknown")
        self.assertTrue(unknown["parsed_args"]["unknown"])


class ScheduleStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = ScheduleStore(self.root)
        self.t0 = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)  # Monday

    def tearDown(self):
        self._tmp.cleanup()

    def test_parse_all_schedule_formats(self):
        p_sec = parse_schedule_spec("in 30s ping health", now=self.t0)
        self.assertEqual(p_sec["kind"], "once")
        self.assertEqual(p_sec["delay_seconds"], 30)
        self.assertEqual(p_sec["next_run_at"], "2026-06-15T10:00:30.000Z")
        self.assertEqual(p_sec["prompt"], "ping health")

        p_min = parse_schedule_spec("in 5m", now=self.t0)
        self.assertEqual(p_min["next_run_at"], "2026-06-15T10:05:00.000Z")

        p_hr = parse_schedule_spec("in 2h deploy", now=self.t0)
        self.assertEqual(p_hr["next_run_at"], "2026-06-15T12:00:00.000Z")

        # Future time today
        p_at_today = parse_schedule_spec("at 14:30 review PRs", now=self.t0)
        self.assertEqual(p_at_today["kind"], "once")
        self.assertEqual(p_at_today["next_run_at"], "2026-06-15T14:30:00.000Z")
        self.assertEqual(p_at_today["prompt"], "review PRs")

        # Past time today -> tomorrow
        p_at_tomorrow = parse_schedule_spec("at 09:15 daily standup", now=self.t0)
        self.assertEqual(p_at_tomorrow["next_run_at"], "2026-06-16T09:15:00.000Z")

        # Recurring intervals
        p_ev10 = parse_schedule_spec("every 10m check CI", now=self.t0)
        self.assertEqual(p_ev10["kind"], "interval")
        self.assertEqual(p_ev10["interval_seconds"], 600)
        self.assertEqual(p_ev10["next_run_at"], "2026-06-15T10:10:00.000Z")

        p_ev1h = parse_schedule_spec("every 1h sync", now=self.t0)
        self.assertEqual(p_ev1h["interval_seconds"], 3600)

        # 5-field cron
        p_cron = parse_schedule_spec("*/5 * * * * run smoke", now=self.t0)
        self.assertEqual(p_cron["kind"], "cron")
        self.assertEqual(p_cron["cron"], "*/5 * * * *")
        self.assertEqual(p_cron["next_run_at"], "2026-06-15T10:05:00.000Z")
        self.assertEqual(p_cron["prompt"], "run smoke")

        # Weekday cron (0 9 * * 1-5) from Monday 10:00 -> Tuesday 09:00
        nxt = next_cron_time("0 9 * * 1-5", after=self.t0)
        self.assertEqual(nxt, datetime(2026, 6, 16, 9, 0, tzinfo=timezone.utc))

        # Invalid spec raises ValueError
        with self.assertRaises(ValueError):
            parse_schedule_spec("sometime next week", now=self.t0)

    def test_schedule_persistence_firing_and_cancellation(self):
        j_once = self.store.add("in 30s", "check build", now=self.t0)
        j_int = self.store.add("every 10m check logs", now=self.t0)
        j_cron = self.store.add("*/15 * * * *", "cron ping", now=self.t0)

        self.assertTrue((self.root / ".fom" / "schedules.json").is_file())
        self.assertEqual(len(self.store.list_jobs()), 3)
        self.assertEqual(self.store.due_jobs(now=self.t0 + timedelta(seconds=10)), [])

        # At +30s, only j_once is due
        due_30 = self.store.due_jobs(now=self.t0 + timedelta(seconds=30))
        self.assertEqual([j["id"] for j in due_30], [j_once["id"]])

        done_once = self.store.mark_run(j_once["id"], now=self.t0 + timedelta(seconds=30), result="ok")
        self.assertEqual(done_once["status"], "completed")
        self.assertEqual(done_once["run_count"], 1)
        self.assertIsNone(done_once["next_run_at"])

        # At +10m, interval job is due and advances to +20m after mark_run
        t10 = self.t0 + timedelta(minutes=10)
        due_10 = self.store.due_jobs(now=t10)
        self.assertEqual([j["id"] for j in due_10], [j_int["id"]])
        updated_int = self.store.mark_run(j_int["id"], now=t10, result="green")
        self.assertEqual(updated_int["status"], "active")
        self.assertEqual(updated_int["run_count"], 1)
        self.assertEqual(updated_int["next_run_at"], "2026-06-15T10:20:00.000Z")

        # At +15m, cron job is due and advances to +30m
        t15 = self.t0 + timedelta(minutes=15)
        due_15 = self.store.due_jobs(now=t15)
        self.assertEqual([j["id"] for j in due_15], [j_cron["id"]])
        updated_cron = self.store.mark_run(j_cron["id"], now=t15)
        self.assertEqual(updated_cron["next_run_at"], "2026-06-15T10:30:00.000Z")

        # Cancel interval job
        cancelled = self.store.cancel(j_int["id"], now=t15)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(len(self.store.list_jobs()), 1)  # only j_cron active
        self.assertEqual(len(self.store.list_jobs(include_inactive=True)), 3)

        # Fresh store instance reloads persisted JSON cleanly
        reloaded = ScheduleStore(self.root)
        self.assertEqual([j["id"] for j in reloaded.list_jobs()], [j_cron["id"]])

        # max_runs cap transitions recurring job to completed
        j_cap = reloaded.add("every 5m", "capped job", now=t15, max_runs=2)
        r1 = reloaded.mark_run(j_cap["id"], now=t15 + timedelta(minutes=5))
        self.assertEqual(r1["status"], "active")
        r2 = reloaded.mark_run(j_cap["id"], now=t15 + timedelta(minutes=10))
        self.assertEqual(r2["status"], "completed")
        self.assertIsNone(r2["next_run_at"])


class WorkflowOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_parallel_concurrency_and_pipeline_order(self):
        active_lock = threading.Lock()
        active_now = 0
        max_seen = 0
        pipeline_order: list[str] = []

        def mock_runner(prompt, *, role, model, workspace_path, schema):
            nonlocal active_now, max_seen
            if role == "par":
                with active_lock:
                    active_now += 1
                    max_seen = max(max_seen, active_now)
                time.sleep(0.05)
                with active_lock:
                    active_now -= 1
                return {"item": prompt, "tokens": 25}
            pipeline_order.append(prompt)
            return {"step": prompt, "tokens": 10}

        events: list[dict] = []
        script = """
with phase("fanout"):
    log("starting parallel")
    par_res = await parallel(args["items"], lambda x: agent(f"item-{x}", role="par"), max_concurrency=2)

async with phase("stages"):
    pipe_res = await pipeline(["s1", "s2", "s3"], lambda s: agent(s, role="pipe"))

print("done-print")
result = {
    "par": [r["item"] for r in par_res],
    "pipe": [r["step"] for r in pipe_res],
    "tokens": tokens_used(),
}
"""
        out = run_workflow_script(
            self.root,
            script=script,
            args={"items": [1, 2, 3, 4, 5]},
            agent_runner=mock_runner,
            on_event=events.append,
        )
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(out["result"]["par"], ["item-1", "item-2", "item-3", "item-4", "item-5"])
        self.assertEqual(out["result"]["pipe"], ["s1", "s2", "s3"])
        self.assertEqual(pipeline_order, ["s1", "s2", "s3"])
        self.assertLessEqual(max_seen, 2)
        self.assertGreaterEqual(max_seen, 2)
        self.assertEqual(out["tokens_used"], 5 * 25 + 3 * 10)
        self.assertEqual(out["agents_used"], 8)
        self.assertIn("starting parallel", out["logs"])
        self.assertIn("done-print", out["output"])
        self.assertEqual([p["name"] for p in out["phases"]], ["fanout", "stages"])
        self.assertTrue(any(e["type"] == "phase_start" for e in events))

    def test_budget_limits_tokens_agents_and_seconds(self):
        def mock_runner(prompt, *, role, model, workspace_path, schema):
            if "slow" in prompt:
                time.sleep(0.3)
            return {"text": prompt, "tokens": 60}

        # 1. max_agents exceeded
        res_agents = run_workflow_script(
            self.root,
            script="""
await with_budget(
    pipeline(["a", "b", "c"], lambda x: agent(x)),
    max_agents=2,
)
""",
            agent_runner=mock_runner,
        )
        self.assertFalse(res_agents["ok"])
        self.assertEqual(res_agents["error_type"], "BudgetExceeded")
        self.assertIn("max_agents", res_agents["error"])

        # 2. max_tokens exceeded
        res_tokens = run_workflow_script(
            self.root,
            script="""
await with_budget(
    pipeline(["a", "b"], lambda x: agent(x)),
    max_tokens=100,
)
""",
            agent_runner=mock_runner,
        )
        self.assertFalse(res_tokens["ok"])
        self.assertEqual(res_tokens["error_type"], "BudgetExceeded")
        self.assertIn("max_tokens", res_tokens["error"])

        # 3. max_seconds exceeded
        res_sec = run_workflow_script(
            self.root,
            script="""
await with_budget(agent("slow-job"), max_seconds=0.05)
""",
            agent_runner=mock_runner,
        )
        self.assertFalse(res_sec["ok"])
        self.assertEqual(res_sec["error_type"], "BudgetExceeded")
        self.assertIn("max_seconds", res_sec["error"])

        # 4. Script catches BudgetExceeded cleanly
        res_caught = run_workflow_script(
            self.root,
            script="""
caught = None
try:
    await with_budget(pipeline(["a", "b"], lambda x: agent(x)), max_agents=1)
except BudgetExceeded as exc:
    caught = exc.kind
result = caught
""",
            agent_runner=mock_runner,
        )
        self.assertTrue(res_caught["ok"])
        self.assertEqual(res_caught["result"], "max_agents")

    def test_schema_validation_json_and_shorthand(self):
        def runner_valid(prompt, *, role, model, workspace_path, schema):
            if role == "json-text":
                return {"text": '```json\n{"score": 9, "summary": "great"}\n```', "tokens": 12}
            if role == "bad-bool":
                return {"score": True, "summary": "oops", "tokens": 5}
            if role == "missing-key":
                return {"summary": "no score", "tokens": 5}
            return {"score": 7, "summary": "solid", "tags": ["a", "b"], "tokens": 15}

        ok_res = run_workflow_script(
            self.root,
            script="""
s_json = {
    "type": "object",
    "properties": {
        "score": {"type": "integer"},
        "summary": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["score", "summary"],
}
a = await agent("check", schema=s_json, role="direct")
b = await agent("check2", schema={"score": int, "summary": str}, role="json-text")
result = {"a_score": a["score"], "b_data": b["data"]}
""",
            agent_runner=runner_valid,
        )
        self.assertTrue(ok_res["ok"], ok_res.get("error"))
        self.assertEqual(ok_res["result"]["a_score"], 7)
        self.assertEqual(ok_res["result"]["b_data"], {"score": 9, "summary": "great"})

        # Bool should NOT satisfy integer schema
        bad_bool = run_workflow_script(
            self.root,
            script='await agent("x", schema={"score": int, "summary": str}, role="bad-bool")',
            agent_runner=runner_valid,
        )
        self.assertFalse(bad_bool["ok"])
        self.assertEqual(bad_bool["error_type"], "SchemaValidationError")

        # Missing required key fails
        bad_missing = run_workflow_script(
            self.root,
            script='await agent("x", schema={"type": "object", "required": ["score", "summary"]}, role="missing-key")',
            agent_runner=runner_valid,
        )
        self.assertFalse(bad_missing["ok"])
        self.assertEqual(bad_missing["error_type"], "SchemaValidationError")

    def test_worktree_isolation_and_cleanup_in_git_repo(self):
        _init_git_repo(self.root)
        observed_paths: list[str] = []

        def mock_runner(prompt, *, role, model, workspace_path, schema):
            observed_paths.append(workspace_path)
            p = Path(workspace_path)
            self.assertTrue((p / "README.md").is_file())
            # Write a temp marker inside worktree to prove it's isolated from main root
            (p / "isolated_only.txt").write_text("hi", encoding="utf-8")
            return {"workspace_path": workspace_path, "tokens": 10}

        wf_file = self.root / "wf.py"
        wf_file.write_text(
            """
async def main():
    r1 = await agent("edit in branch", role="dev1", workspace="branch")
    r2 = await agent("edit in share", role="dev2", workspace="share")
    return [r1["workspace_path"], r2["workspace_path"]]
""",
            encoding="utf-8",
        )
        res = run_workflow_script(self.root, script_path=str(wf_file), agent_runner=mock_runner)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(len(observed_paths), 2)
        for wt_path in observed_paths:
            self.assertNotEqual(Path(wt_path).resolve(), self.root.resolve())
            # Worktree must be cleaned up after agent finishes
            self.assertFalse(Path(wt_path).exists())
        # Main workspace untouched
        self.assertFalse((self.root / "isolated_only.txt").exists())

    def test_async_runner_and_multi_turn_agent_handle(self):
        async def async_runner(prompt, *, role, model, workspace_path, schema):
            await asyncio.sleep(0.01)
            return {"text": f"{role}:{prompt}", "usage": {"input_tokens": 10, "output_tokens": 20}}

        res = run_workflow_script(
            self.root,
            script="""
phase("review")
rev = agent("System prompt.", role="reviewer")
t1 = await rev("Check file A")
t2 = await rev("Check file B")
result = {"t1": t1["text"], "t2": t2["text"], "rev_tokens": tokens_used(rev)}
""",
            agent_runner=async_runner,
        )
        self.assertTrue(res["ok"], res.get("error"))
        self.assertIn("System prompt.", res["result"]["t1"])
        self.assertNotIn("System prompt.", res["result"]["t2"])
        self.assertEqual(res["result"]["rev_tokens"]["total_tokens"], 60)
        self.assertEqual(res["tokens"]["input_tokens"], 20)
        self.assertEqual(res["tokens"]["output_tokens"], 40)


class SwarmManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_extract_mentions(self):
        mentions = SwarmManager.extract_mentions(
            "Hey @Alice and @bob-1, cc @alice and @all; ignore email user@example.com!"
        )
        self.assertEqual(mentions, ["alice", "bob-1", "all"])

    def test_swarm_lifecycle_wal_board_mentions_and_model_switch(self):
        with SwarmManager(self.root) as mgr:
            created = mgr.create("Build v1.0", goal="Ship workflow + swarm")
            self.assertTrue(created["id"].startswith("swarm-"))
            self.assertEqual(created["title"], "Build v1.0")
            self.assertTrue(mgr.db_path.is_file())

            # Verify SQLite WAL mode & exact required tables
            conn = sqlite3.connect(str(mgr.db_path))
            try:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                self.assertTrue({"swarms", "members", "posts"}.issubset(tables))
            finally:
                conn.close()

            # list_swarms & set_title
            swarms = mgr.list_swarms()
            self.assertEqual(len(swarms), 1)
            self.assertEqual(swarms[0]["id"], created["id"])

            updated = mgr.set_title("FoM v1.0 Release")
            self.assertEqual(updated["title"], "FoM v1.0 Release")

            # Add single worker + sharded group
            dev = mgr.add_worker("dev", "Implement module A", model="sonnet")
            self.assertEqual(dev["name"], "dev")
            self.assertEqual(dev["state"], "waiting")

            verifiers = mgr.add_worker("ver", "Verify slice", tasks=["part1", "part2"])
            self.assertEqual([v["name"] for v in verifiers], ["ver-1", "ver-2"])

            # Switch model for single worker and sharded group
            sw_dev = mgr.switch_model("dev", "opus", reason="complex task")
            self.assertEqual(sw_dev["model"], "opus")

            sw_group = mgr.switch_model("ver", "haiku", reason="fast checks")
            self.assertEqual(len(sw_group), 2)
            self.assertTrue(all(m["model"] == "haiku" for m in sw_group))

            # Run pending mentions: dev hands off to @ver-1, ver-1 receives handoff in round 2
            calls: list[tuple[str, int]] = []
            ver1_saw_dev_handoff = False

            def worker_runner(member, unread_posts):
                nonlocal ver1_saw_dev_handoff
                name = member["name"]
                calls.append((name, len(unread_posts)))
                if name == "dev":
                    return "@ver-1 Implementation ready, please verify."
                if name == "ver-1":
                    if any(p["sender"] == "dev" and "Implementation ready" in p["text"] for p in unread_posts):
                        ver1_saw_dev_handoff = True
                        return {"text": "@coordinator [done] Verified dev handoff.", "state": "waiting"}
                    return {"text": "@coordinator [done] Initial part1 check.", "state": "waiting"}
                if name == "ver-2":
                    return "@coordinator [done] Verified part2."
                return ""

            run_res = mgr.run_pending_mentions(worker_runner, max_rounds=6)
            self.assertEqual(run_res["errors"], [])
            self.assertGreaterEqual(run_res["rounds"], 2)
            self.assertTrue(ver1_saw_dev_handoff)
            called_names = [c[0] for c in calls]
            self.assertIn("dev", called_names)
            self.assertIn("ver-1", called_names)
            self.assertIn("ver-2", called_names)

            # Second run with no new mentions does 0 rounds
            idle_res = mgr.run_pending_mentions(worker_runner, max_rounds=4)
            self.assertEqual(idle_res["rounds"], 0)

            # @all broadcast wakes all waiting workers
            p_all = mgr.post("coordinator", "@all Final status check?")
            self.assertIn("all", p_all["mentions"])
            board_after = mgr.read_board(since=p_all["seq"] - 1, limit=10)
            self.assertEqual(len(board_after), 1)
            self.assertEqual(board_after[0]["seq"], p_all["seq"])

            # Kill ver-2 before running @all; ver-2 must NOT wake
            k_res = mgr.kill_worker("ver-2")
            self.assertEqual(k_res["state"], "killed")
            with self.assertRaises(ValueError):
                mgr.switch_model("ver-2", "opus")

            calls.clear()
            all_res = mgr.run_pending_mentions(lambda m, posts: f"ack from {m['name']}", max_rounds=3)
            woken = [t["worker"] for t in all_res["turns"]]
            self.assertIn("dev", woken)
            self.assertIn("ver-1", woken)
            self.assertNotIn("ver-2", woken)

    def test_swarm_worker_worktree_allocation_and_kill_cleanup(self):
        _init_git_repo(self.root)
        with SwarmManager(self.root) as mgr:
            mgr.create("Isolated Swarm")
            w = mgr.add_worker("author", "Edit in worktree", workspace="share")
            wt_path = Path(w["workspace_path"])
            self.assertNotEqual(wt_path.resolve(), self.root.resolve())
            self.assertTrue(wt_path.is_dir())
            self.assertTrue((wt_path / "README.md").is_file())

            killed = mgr.kill_worker("author")
            self.assertEqual(killed["state"], "killed")
            self.assertTrue(killed["worktree_released"])
            self.assertFalse(wt_path.exists())

    def test_swarm_add_worker_collision_does_not_leak_worktrees(self):
        # Test both non-git (.fom/runs) and git (.fom/worktrees) rollback cleanliness
        with SwarmManager(self.root) as mgr:
            mgr.create("Collision Test")
            mgr.add_worker("w-2", "Existing worker", workspace="inherit")
            with self.assertRaises(ValueError):
                mgr.add_worker("w", "Batch brief", n=2, workspace="share")
            runs_dir = self.root / ".fom" / "runs"
            wt_dir = self.root / ".fom" / "worktrees"
            self.assertEqual(list(runs_dir.iterdir()) if runs_dir.exists() else [], [])
            self.assertEqual(list(wt_dir.iterdir()) if wt_dir.exists() else [], [])
            # Verify rollback also cleans up mid-batch allocation error
            orig_allocate = mgr.worktrees.allocate
            alloc_calls = 0

            def fail_on_second(worker_id, mode="auto"):
                nonlocal alloc_calls
                alloc_calls += 1
                if alloc_calls == 2:
                    raise RuntimeError("simulated worktree allocation failure")
                return orig_allocate(worker_id, mode=mode)

            mgr.worktrees.allocate = fail_on_second
            try:
                with self.assertRaises(RuntimeError):
                    mgr.add_worker("z", "Batch brief", n=2, workspace="share")
            finally:
                mgr.worktrees.allocate = orig_allocate
            self.assertEqual(list(runs_dir.iterdir()) if runs_dir.exists() else [], [])
            self.assertEqual(list(wt_dir.iterdir()) if wt_dir.exists() else [], [])

    def test_swarm_n_copies_switch_all_and_worker_error_isolation(self):
        with SwarmManager(self.root) as mgr:
            mgr.create("Homogeneous Swarm")
            copies = mgr.add_worker("rev", "Review code", n=3, model="flash")
            self.assertEqual([c["name"] for c in copies], ["rev-1", "rev-2", "rev-3"])

            switched = mgr.switch_model("all", "pro", reason="upgrade")
            self.assertEqual(len(switched), 3)
            self.assertTrue(all(m["model"] == "pro" for m in switched))

            def flaky_runner(member, posts):
                if member["name"] == "rev-2":
                    raise RuntimeError("transient runner failure")
                return f"ok from {member['name']}"

            res = mgr.run_pending_mentions(flaky_runner, max_rounds=2)
            self.assertEqual(len(res["errors"]), 1)
            self.assertEqual(res["errors"][0]["worker"], "rev-2")
            senders = {p["sender"] for p in res["posts_created"]}
            self.assertEqual(senders, {"rev-1", "rev-3"})
            # rev-2 returns cleanly to waiting state
            states = {m["name"]: m["state"] for m in mgr.status()["members"]}
            self.assertEqual(states["rev-2"], "waiting")


class InvariantTests(unittest.TestCase):
    def test_fom_top_level_py_count_is_16(self):
        fom_dir = Path(__file__).resolve().parents[1] / "fom"
        top_py = sorted(p.name for p in fom_dir.glob("*.py"))
        self.assertEqual(len(top_py), 16, f"Expected 16 top-level fom/*.py files, got {len(top_py)}: {top_py}")


if __name__ == "__main__":
    unittest.main()
