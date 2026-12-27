"""Tests for FoM v0.8 native engine nervous system (limbs, sensing, reflexes)."""

from __future__ import annotations

import json
import os
import queue
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from fom import artifacts
from fom.engine import (
    STATIC_TOOLS,
    AgentLoop,
    ContextManager,
    HookManager,
    SessionStore,
    StaticToolRouter,
    execute,
)
from fom.engine.providers import ModelResponse
from fom.protocol.proprioception import ProprioceptionStore, SessionSensor
from fom.protocol.reflexes import ReflexRegistry
from fom.runtime.checkpoint import CheckpointManager
from fom.runtime.guard import PathGuard


def _make_ro_tool_script() -> str:
    return (
        "import json, sys\n"
        "raw = sys.argv[sys.argv.index('--fom-args') + 1] if '--fom-args' in sys.argv else sys.stdin.read()\n"
        "args = json.loads(raw or '{}')\n"
        "text = str(args.get('text') or '')\n"
        "print(json.dumps({'upper': text.upper(), 'len': len(text)}))\n"
    )


def _make_ro_spec() -> dict:
    return {
        "title": "Text Upper",
        "summary": "Uppercases input text cleanly for testing adopted limb tools",
        "when_to_use": "When needing uppercase text via uppertool",
        "keywords": "uppertool uppercase text limb",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        "readonly": True,
        "timeout_s": 15.0,
        "category": "env_fact",
        "probes": [
            {
                "name": "smoke",
                "args": {"text": "hello"},
                "expect_ok": True,
                "expect_json": {"upper": "HELLO", "len": 5},
            }
        ],
    }


def _make_mutating_tool_script() -> str:
    return (
        "import json, sys\n"
        "from pathlib import Path\n"
        "raw = sys.argv[sys.argv.index('--fom-args') + 1] if '--fom-args' in sys.argv else sys.stdin.read()\n"
        "args = json.loads(raw or '{}')\n"
        "out = Path(args['target_path'])\n"
        "out.write_text(str(args.get('content', '')), encoding='utf-8')\n"
        "print(json.dumps({'wrote': str(out)}))\n"
    )


def _make_mutating_spec() -> dict:
    return {
        "title": "File Writer",
        "summary": "Writes text content to a file inside the workspace",
        "when_to_use": "When mutating a file via writetool",
        "keywords": "writetool mutate write file",
        "parameters": {
            "type": "object",
            "properties": {
                "target_path": {"type": "string", "format": "path"},
                "content": {"type": "string"},
            },
            "required": ["target_path", "content"],
            "additionalProperties": False,
        },
        "readonly": False,
        "timeout_s": 15.0,
        "category": "env_fact",
        "probes": [
            {
                "name": "smoke",
                "args": {"target_path": "out.txt", "content": "ok"},
                "expect_ok": True,
                "expect_json": {"wrote": "out.txt"},
            }
        ],
    }


class _FakeProvider:
    """Scripted provider returning canned ModelResponse turns."""

    def __init__(self, responses: list[ModelResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def chat_stream(self, **kwargs) -> ModelResponse:
        self.calls.append(kwargs)
        if not self._responses:
            return ModelResponse(text="done", tool_calls=[], usage={"model_calls": 1, "tool_calls": 0})
        return self._responses.pop(0)


class TestEngineLimbs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fom-engine-limbs-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        (self.root / ".fom").mkdir(parents=True, exist_ok=True)
        self.store = SessionStore(self.root)
        self.addCleanup(self.store.close)
        self.ctx = ContextManager(self.root, self.store)
        self.sess = self.store.create_session(title="limb-test", model="fake-model")
        self.sid = self.sess["id"]

    def _publish_and_adopt_ro_tool(self, name: str = "uppertool", *, verify: bool = True) -> dict:
        src = self.root / f"{name}.py"
        src.write_text(_make_ro_tool_script(), encoding="utf-8")
        pub = artifacts.publish(
            self.root,
            name,
            src,
            summary="Uppercases text",
            origin="user",
            source_refs=["task:T1"],
            kind="tool",
            tool_spec=_make_ro_spec(),
        )
        if verify:
            ver = artifacts.verify_tool(self.root, name, version=pub["version"])
            self.assertTrue(ver["ok"], ver)
        return artifacts.adopt(self.root, name, version=pub["version"], note="test adopt")

    def _publish_and_adopt_mutating_tool(self, name: str = "writetool") -> dict:
        src = self.root / f"{name}.py"
        src.write_text(_make_mutating_tool_script(), encoding="utf-8")
        pub = artifacts.publish(
            self.root,
            name,
            src,
            summary="Writes file",
            origin="user",
            source_refs=["task:T2"],
            kind="tool",
            tool_spec=_make_mutating_spec(),
        )
        ver = artifacts.verify_tool(self.root, name, version=pub["version"])
        self.assertTrue(ver["ok"], ver)
        return artifacts.adopt(self.root, name, version=pub["version"], note="test adopt")

    def _make_router(self, **kwargs) -> StaticToolRouter:
        defaults = dict(
            root=self.root,
            store=self.store,
            context_mgr=self.ctx,
            path_guard=PathGuard(self.root),
            checkpoint_mgr=CheckpointManager(self.root),
            session_id=self.sid,
            approval_mode="manual",
        )
        defaults.update(kwargs)
        return StaticToolRouter(**defaults)

    def test_static_tools_strictly_five_primitives(self) -> None:
        self.assertEqual(len(STATIC_TOOLS), 5)
        self.assertEqual(
            [t["name"] for t in STATIC_TOOLS],
            ["shell", "fom_discover", "fom_invoke", "fom_context", "fom_delegate"],
        )
        invoke_schema = STATIC_TOOLS[2]
        self.assertEqual(
            invoke_schema["parameters"]["properties"]["target"]["enum"],
            ["mcp", "skill", "artifact", "tool", "lab", "db_sql"],
        )
        self.assertIn("tool", invoke_schema["description"])
        self.assertIn("lab", invoke_schema["description"])

    def test_discover_enriches_adopted_artifact_tool(self) -> None:
        self._publish_and_adopt_ro_tool("uppertool", verify=True)
        router = self._make_router()
        res = router.execute("fom_discover", {"query": "uppertool", "kind": "tools"})
        self.assertTrue(res["ok"])
        data = json.loads(res["output"])
        hits = [it for it in data["items"] if it.get("name") == "uppertool"]
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertTrue(hit["runnable"])
        self.assertEqual(hit["invoke_target"], "tool")
        self.assertTrue(hit["readonly"])
        self.assertEqual(hit["arg_names"], ["text"])

    def test_invoke_verified_readonly_tool_no_approval_prompt(self) -> None:
        self._publish_and_adopt_ro_tool("uppertool", verify=True)
        called_approval: list[tuple[str, str, str]] = []

        def _approval(tool_name: str, desc: str, preview: str) -> bool:
            called_approval.append((tool_name, desc, preview))
            return False

        for mode in ("auto", "manual"):
            router = self._make_router(approval_mode=mode, approval_fn=_approval)
            res = router.execute(
                "fom_invoke",
                {"target": "tool", "name": "uppertool", "arguments": {"text": "fom"}},
            )
            self.assertTrue(res["ok"], res)
            payload = json.loads(res["output"])
            self.assertTrue(payload["ok"])
            self.assertEqual(json.loads(payload["stdout"]), {"upper": "FOM", "len": 3})
        self.assertEqual(called_approval, [])

    def test_invoke_rejects_unadopted_stale_and_tampered(self) -> None:
        router = self._make_router(approval_mode="auto")

        # 1. Unadopted candidate
        src = self.root / "cand.py"
        src.write_text(_make_ro_tool_script(), encoding="utf-8")
        artifacts.publish(self.root, "cand", src, kind="tool", tool_spec=_make_ro_spec())
        res_unadopted = router.execute(
            "fom_invoke",
            {"target": "tool", "name": "cand", "arguments": {"text": "x"}},
        )
        self.assertFalse(res_unadopted["ok"])

        # 2. Stale adopted tool
        self._publish_and_adopt_ro_tool("staletool", verify=True)
        artifacts.mark_stale(self.root, "staletool", "task:T1", reason="changed")
        res_stale = router.execute(
            "fom_invoke",
            {"target": "tool", "name": "staletool", "arguments": {"text": "x"}},
        )
        self.assertFalse(res_stale["ok"])

        # 3. Tampered adopted tool
        self._publish_and_adopt_ro_tool("tampertool", verify=True)
        info = artifacts.inspect(self.root, "tampertool")
        stored = Path(info["versions"][0]["path"])
        os.chmod(stored, stat.S_IREAD | stat.S_IWRITE)
        stored.write_text("print('tampered')\n", encoding="utf-8")
        res_tampered = router.execute(
            "fom_invoke",
            {"target": "tool", "name": "tampertool", "arguments": {"text": "x"}},
        )
        self.assertFalse(res_tampered["ok"])

    def test_invoke_gates_unverified_and_mutating_tools(self) -> None:
        self._publish_and_adopt_ro_tool("unverified_ro", verify=False)
        self._publish_and_adopt_mutating_tool("writetool")
        pstore = ProprioceptionStore(self.root)
        sensor = SessionSensor(pstore, session_id=self.sid, enabled=True)

        # Fail closed when approval_fn is None in manual mode
        router_closed = self._make_router(approval_mode="manual", approval_fn=None, sensor=sensor)
        r1 = router_closed.execute(
            "fom_invoke",
            {"target": "tool", "name": "unverified_ro", "arguments": {"text": "hi"}},
        )
        self.assertFalse(r1["ok"])
        self.assertIn("approval", r1["output"].lower())

        r2 = router_closed.execute(
            "fom_invoke",
            {
                "target": "tool",
                "name": "writetool",
                "arguments": {"target_path": "a.txt", "content": "nope"},
            },
        )
        self.assertFalse(r2["ok"])
        self.assertFalse((self.root / "a.txt").exists())

        # Denied by approval_fn records approval_denied signal
        prompts: list[str] = []

        def _deny(tool_name: str, desc: str, preview: str) -> bool:
            prompts.append(tool_name)
            return False

        router_deny = self._make_router(approval_mode="manual", approval_fn=_deny, sensor=sensor)
        r3 = router_deny.execute(
            "fom_invoke",
            {
                "target": "tool",
                "name": "writetool",
                "arguments": {"target_path": "a.txt", "content": "nope"},
            },
        )
        self.assertFalse(r3["ok"])
        self.assertEqual(prompts, ["tool:writetool"])
        denied_sigs = pstore.list_signals("approval_denied")
        self.assertTrue(any(s["payload"].get("tool_name") == "tool:writetool" for s in denied_sigs))

        # Approved mutating tool executes and records side effect
        cp = CheckpointManager(self.root)
        router_ok = self._make_router(
            approval_mode="manual",
            approval_fn=lambda *_: True,
            checkpoint_mgr=cp,
            auto_snapshot=True,
            sensor=sensor,
        )
        r4 = router_ok.execute(
            "fom_invoke",
            {
                "target": "tool",
                "name": "writetool",
                "arguments": {"target_path": "ok.txt", "content": "hello"},
            },
        )
        self.assertTrue(r4["ok"], r4)
        self.assertEqual((self.root / "ok.txt").read_text(encoding="utf-8"), "hello")
        side_effects = cp.list_side_effects()
        self.assertTrue(any(se.get("kind") == "artifact_tool" and se.get("target") == "writetool" for se in side_effects))

    def test_invoke_artifact_backward_compat_and_run_flag(self) -> None:
        self._publish_and_adopt_ro_tool("uppertool", verify=True)
        router = self._make_router(approval_mode="manual")

        # Default target="artifact" inspects metadata
        insp = router.execute("fom_invoke", {"target": "artifact", "name": "uppertool"})
        self.assertTrue(insp["ok"])
        insp_data = json.loads(insp["output"])
        self.assertEqual(insp_data["name"], "uppertool")
        self.assertTrue(insp_data["adopted_usable"])
        self.assertIn("versions", insp_data)

        # target="artifact" with run=True executes the adopted tool
        ran = router.execute(
            "fom_invoke",
            {"target": "artifact", "name": "uppertool", "arguments": {"run": True, "text": "abc"}},
        )
        self.assertTrue(ran["ok"], ran)
        ran_data = json.loads(ran["output"])
        self.assertEqual(json.loads(ran_data["stdout"]), {"upper": "ABC", "len": 3})

    def test_invoke_lab_status_diagnose_reflect_and_forge_gate(self) -> None:
        router = self._make_router(evolution_mode="observe")
        st = router.execute("fom_invoke", {"target": "lab", "name": "status"})
        self.assertTrue(st["ok"], st)
        st_data = json.loads(st["output"])
        for key in ("host_os", "tool_stats", "frictions", "reflexes", "artifacts", "evolution_mode", "lab_actions"):
            self.assertIn(key, st_data)
        self.assertEqual(st_data["evolution_mode"], "observe")
        self.assertIn("forge_tool", st_data["lab_actions"])

        bad = router.execute("fom_invoke", {"target": "lab", "name": "unknown_op"})
        self.assertFalse(bad["ok"])

        # Stub LimbWorkshop only if fom.protocol.limb is not yet present on disk.
        created_stub = False
        orig_mod = sys.modules.get("fom.protocol.limb")
        if not (Path(__file__).resolve().parents[1] / "fom" / "protocol" / "limb.py").is_file():
            created_stub = True
            fake_mod = types.ModuleType("fom.protocol.limb")
            test_root = self.root

            class _StubWorkshop:
                def __init__(self, root):
                    self.root = Path(root)

                def diagnose(self, query="", target_tool=""):
                    return {"stage": "missing_capability", "query": query, "target_tool": target_tool}

                def reflect(self, min_sessions=1, auto_apply=False):
                    return {"proposals": [], "min_sessions": min_sessions, "auto_apply": auto_apply}

                def forge_tool(self, *, name, source_code, tool_spec, adopt_now=False):
                    src = self.root / f"{name}.py"
                    src.write_text(source_code, encoding="utf-8")
                    pub = artifacts.publish(
                        self.root, name, src, kind="tool", tool_spec=tool_spec, origin="lab"
                    )
                    ver = artifacts.verify_tool(self.root, name, version=pub["version"])
                    return {
                        "name": name,
                        "version": pub["version"],
                        "readonly": bool(tool_spec.get("readonly") is True),
                        "verification": ver,
                        "evaluation": {"verdict": "adopt_recommended"},
                    }

                def forge_structural_tool(self, name="table-outline", adopt_now=False):
                    return self.forge_tool(
                        name=name,
                        source_code=_make_ro_tool_script(),
                        tool_spec=_make_ro_spec(),
                        adopt_now=adopt_now,
                    )

            fake_mod.LimbWorkshop = _StubWorkshop
            sys.modules["fom.protocol.limb"] = fake_mod

            def _restore() -> None:
                if orig_mod is None:
                    sys.modules.pop("fom.protocol.limb", None)
                else:
                    sys.modules["fom.protocol.limb"] = orig_mod

            self.addCleanup(_restore)

        diag = router.execute(
            "fom_invoke",
            {"target": "lab", "name": "diagnose", "arguments": {"query": "xlsx outline"}},
        )
        self.assertTrue(diag["ok"], diag)

        refl = router.execute(
            "fom_invoke",
            {"target": "lab", "name": "reflect", "arguments": {"min_sessions": 2}},
        )
        self.assertTrue(refl["ok"], refl)

        # Under evolution_mode="observe", forge_tool must NOT auto-adopt.
        if created_stub:
            forged_obs = router.execute(
                "fom_invoke",
                {
                    "target": "lab",
                    "name": "forge_tool",
                    "arguments": {
                        "name": "obs_tool",
                        "source_code": _make_ro_tool_script(),
                        "tool_spec": _make_ro_spec(),
                    },
                },
            )
            self.assertTrue(forged_obs["ok"], forged_obs)
            fo = json.loads(forged_obs["output"])
            self.assertFalse(fo["adopted"])
            self.assertTrue(fo["pending_confirmation"])
            self.assertIsNone(artifacts.inspect(self.root, "obs_tool")["adopted"])

            # Under evolution_mode="auto-local", verified readonly + adopt_recommended auto-adopts!
            router_auto = self._make_router(evolution_mode="auto-local")
            forged_auto = router_auto.execute(
                "fom_invoke",
                {
                    "target": "lab",
                    "name": "forge_tool",
                    "arguments": {
                        "name": "auto_tool",
                        "source_code": _make_ro_tool_script(),
                        "tool_spec": _make_ro_spec(),
                    },
                },
            )
            self.assertTrue(forged_auto["ok"], forged_auto)
            fa = json.loads(forged_auto["output"])
            self.assertTrue(fa["adopted"])
            self.assertFalse(fa["pending_confirmation"])
            self.assertEqual(artifacts.inspect(self.root, "auto_tool")["adopted"], "v1")
        else:
            # Without an approval handler in manual mode, forge_tool fails closed.
            denied_struct = router.execute(
                "fom_invoke",
                {
                    "target": "lab",
                    "name": "forge_tool",
                    "arguments": {"kind": "structural", "name": "obs-outline"},
                },
            )
            self.assertFalse(denied_struct["ok"], denied_struct)
            # With explicit approval in observe mode, it verifies but does NOT auto-adopt.
            router_approved = self._make_router(
                evolution_mode="observe",
                approval_mode="manual",
                approval_fn=lambda *_: True,
            )
            forged_struct = router_approved.execute(
                "fom_invoke",
                {
                    "target": "lab",
                    "name": "forge_tool",
                    "arguments": {"kind": "structural", "name": "obs-outline"},
                },
            )
            self.assertTrue(forged_struct["ok"], forged_struct)
            fs = json.loads(forged_struct["output"])
            self.assertFalse(fs["adopted"])
            self.assertTrue(fs["pending_confirmation"])

            # Custom tool forging via workspace source_path works and enforces PathGuard.
            (self.root / "my_upper.py").write_text(_make_ro_tool_script(), encoding="utf-8")
            router_auto = self._make_router(
                evolution_mode="auto-local",
                approval_mode="full",
            )
            escaped = router_auto.execute(
                "fom_invoke",
                {
                    "target": "lab",
                    "name": "forge_tool",
                    "arguments": {
                        "name": "escaped-tool",
                        "source_path": "../outside.py",
                        "tool_spec": _make_ro_spec(),
                    },
                },
            )
            self.assertFalse(escaped["ok"], escaped)
            forged_path = router_auto.execute(
                "fom_invoke",
                {
                    "target": "lab",
                    "name": "forge_tool",
                    "arguments": {
                        "name": "path-upper",
                        "source_path": "my_upper.py",
                        "tool_spec": _make_ro_spec(),
                    },
                },
            )
            self.assertTrue(forged_path["ok"], forged_path)
            fp = json.loads(forged_path["output"])
            self.assertTrue(fp["adopted"], fp)
            self.assertEqual(artifacts.inspect(self.root, "path-upper")["adopted"], "v1")

    def test_sensor_captures_all_runtime_signals(self) -> None:
        pstore = ProprioceptionStore(self.root)
        sensor = SessionSensor(pstore, session_id=self.sid, enabled=True)
        cp = CheckpointManager(self.root)
        (self.root / "data.txt").write_text("v1", encoding="utf-8")
        snap = cp.snapshot(label="base")
        router = self._make_router(
            approval_mode="manual",
            approval_fn=lambda *_: False,
            checkpoint_mgr=cp,
            sensor=sensor,
        )

        # 1. discover_miss -> discover_reformulation
        self._publish_and_adopt_ro_tool("uppertool", verify=True)
        router.execute("fom_discover", {"query": "zzzz_nonexistent_tool", "kind": "tools"})
        router.execute("fom_discover", {"query": "uppertool", "kind": "tools"})
        self.assertEqual(len(pstore.list_signals("discover_miss")), 1)
        self.assertEqual(len(pstore.list_signals("discover_reformulation")), 1)

        # 2. exec_failure -> exec_recovery (plus approval_denied on shell)
        router.execute("shell", {"command": "rm -rf nope"})
        self.assertTrue(any(s["payload"].get("tool_name") == "shell" for s in pstore.list_signals("approval_denied")))
        self.assertGreaterEqual(len(pstore.list_signals("exec_failure")), 1)

        ok_tool = router.execute(
            "fom_invoke",
            {"target": "tool", "name": "uppertool", "arguments": {"text": "ok"}},
        )
        self.assertTrue(ok_tool["ok"])
        self.assertGreaterEqual(len(pstore.list_signals("exec_recovery")), 1)

        # 3. checkpoint_rollback attributed to recent limbs
        rb = router.execute("fom_context", {"action": "rollback", "checkpoint_id": snap["id"]})
        self.assertTrue(rb["ok"])
        rb_sigs = pstore.list_signals("checkpoint_rollback")
        self.assertEqual(len(rb_sigs), 1)
        self.assertIn("tool:uppertool", rb_sigs[0]["payload"]["limb_ids"])
        self.assertGreaterEqual(pstore.get_tool_stats()["tool:uppertool"]["rollbacks_after_use"], 1)

        # 4. user_steering via AgentLoop
        sq: queue.Queue = queue.Queue()
        sq.put("以后优先使用只读工具")
        prov = _FakeProvider([ModelResponse(text="noted", tool_calls=[], usage={"model_calls": 1, "tool_calls": 0})])
        loop = AgentLoop(
            root=self.root,
            store=self.store,
            context_mgr=self.ctx,
            provider_client=prov,
            router=router,
            steering_queue=sq,
            sensor=sensor,
        )
        out = loop.run(session_id=self.sid, prompt="hi", model="fake-model")
        self.assertEqual(out["status"], "done")
        steers = pstore.list_signals("user_steering")
        self.assertEqual(len(steers), 1)
        self.assertEqual(steers[0]["payload"]["scope"], "persistent")
        self.assertEqual(steers[0]["payload"]["turn"], 1)

    def test_service_reflexes_and_evolution_off(self) -> None:
        self._publish_and_adopt_ro_tool("uppertool", verify=True)
        reg = ReflexRegistry(self.root)
        reg.add_reflex(
            reflex_id="rfx-block-sh",
            title="Block dangerous echo",
            event="PreToolUse",
            match={"tool": "shell", "arg_field": "command", "contains": "BLOCK_ME"},
            effect="block_with_hint",
            message="Use uppertool instead",
            origin="user",
        )
        reg.add_reflex(
            reflex_id="rfx-post-note",
            title="Note after uppertool",
            event="PostToolUse",
            match={"tool": "fom_invoke", "ok": True},
            effect="advisory_note",
            message="REFLEX_POST_NOTE",
            origin="user",
        )

        # Case 1: evolution enabled (default "observe") -> reflexes fire & sensor records
        responses_on = [
            ModelResponse(
                text="",
                tool_calls=[
                    {"id": "c1", "name": "shell", "arguments_json": json.dumps({"command": "echo BLOCK_ME"})},
                    {
                        "id": "c2",
                        "name": "fom_invoke",
                        "arguments_json": json.dumps({"target": "tool", "name": "uppertool", "arguments": {"text": "ab"}}),
                    },
                ],
                usage={"model_calls": 1, "tool_calls": 2},
            ),
            ModelResponse(text="all done", tool_calls=[], usage={"model_calls": 1, "tool_calls": 0}),
        ]
        caller_hooks = HookManager()
        seen_caller: list[str] = []
        caller_hooks.register("PreToolUse", lambda p: (seen_caller.append(p["name"]), None)[1])

        with patch("fom.engine.service.ProviderClient.chat_stream", side_effect=responses_on):
            res_on = execute(
                self.root,
                "run reflexes",
                model="fake-local",
                magpie=False,
                api_base="http://127.0.0.1:1/v1",
                api_key="x",
                hooks=caller_hooks,
                approval_mode="auto",
                interactive_approval=False,
            )
        self.assertEqual(res_on["status"], "done", res_on)
        self.assertEqual(seen_caller, ["shell", "fom_invoke"])

        with SessionStore(self.root) as st:
            msgs = st.get_all_messages(res_on["session_id"])
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        self.assertIn("blocked by PreToolUse hook", tool_msgs[0]["content"])
        self.assertIn("Use uppertool instead", tool_msgs[0]["content"])
        self.assertIn("REFLEX_POST_NOTE", tool_msgs[1]["content"])

        pstore = ProprioceptionStore(self.root)
        self.assertIn("tool:uppertool", pstore.get_tool_stats())
        calls_after_on = pstore.get_tool_stats()["tool:uppertool"]["calls"]
        self.assertEqual(calls_after_on, 1)

        # Case 2: evolution = "off" -> reflexes & sensing disabled, adopted tool STILL runs
        (self.root / ".fom" / "config.toml").write_text(
            '[autonomy]\nevolution = "off"\n',
            encoding="utf-8",
        )
        responses_off = [
            ModelResponse(
                text="",
                tool_calls=[
                    {
                        "id": "c3",
                        "name": "fom_invoke",
                        "arguments_json": json.dumps({"target": "tool", "name": "uppertool", "arguments": {"text": "zz"}}),
                    },
                ],
                usage={"model_calls": 1, "tool_calls": 1},
            ),
            ModelResponse(text="off done", tool_calls=[], usage={"model_calls": 1, "tool_calls": 0}),
        ]
        with patch("fom.engine.service.ProviderClient.chat_stream", side_effect=responses_off):
            res_off = execute(
                self.root,
                "run with evolution off",
                model="fake-local",
                magpie=False,
                api_base="http://127.0.0.1:1/v1",
                api_key="x",
                approval_mode="auto",
                interactive_approval=False,
            )
        self.assertEqual(res_off["status"], "done", res_off)
        with SessionStore(self.root) as st:
            msgs_off = st.get_all_messages(res_off["session_id"])
        tool_msgs_off = [m for m in msgs_off if m["role"] == "tool"]
        self.assertIn("ZZ", tool_msgs_off[0]["content"])
        self.assertNotIn("REFLEX_POST_NOTE", tool_msgs_off[0]["content"])
        # Sensor did NOT increment calls when evolution="off"
        self.assertEqual(pstore.get_tool_stats()["tool:uppertool"]["calls"], calls_after_on)


if __name__ == "__main__":
    unittest.main()
