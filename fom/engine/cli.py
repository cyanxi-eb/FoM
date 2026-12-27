"""CLI subcommand registrations for FoM v0.5 (mcp, skills, checkpoint, epoch-gc, memory)."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fom import artifacts, catalog
from fom.engine.gateway import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_KEY_ACCESS_MODES,
    GatewayKeyManager,
    SpineGateway,
    gateway_state_path,
    gateway_status,
    stop_in_process_gateway,
)
from fom.engine.registry import (
    SUPPORTED_PROTOCOLS,
    NoRedirectHandler,
    ProviderRegistry,
    update_spine_config,
)
from fom.engine.router import ROUTING_STRATEGIES, STAYS_MODES, ModelRouter
from fom.engine.sessions_hub import SessionsHub
from fom.engine.usage_ledger import UsageLedger
from fom.protocol import (
    EpochGC,
    LayeredMemory,
    LimbWorkshop,
    MCPManager,
    ProprioceptionStore,
    ReflexRegistry,
    SkillsLoader,
)
from fom.protocol.reflexes import REFLEX_CATEGORIES, REFLEX_EFFECTS, REFLEX_EVENTS
from fom.runtime.checkpoint import CheckpointManager
from fom.runtime.db import read_json
from fom.runtime.redact import (
    REDACTION_MODES,
    load_redaction_settings,
    preview_redaction,
    save_redaction_settings,
)


def _parse_json_arg(raw: str | None, default: Any = None) -> Any:
    if not raw:
        return default
    return json.loads(raw)


def _cmd_mcp(args: argparse.Namespace) -> Any:
    with MCPManager(args.root) as mgr:
        if args.mcp_command == "list":
            return {"servers": mgr.list_servers()}
        if args.mcp_command == "discover":
            return {
                "tools": mgr.discover_tools(
                    query=args.query or "",
                    server=args.server,
                    limit=args.limit,
                )
            }
        if args.mcp_command == "call":
            call_args = _parse_json_arg(args.args, {})
            if not isinstance(call_args, dict):
                raise ValueError("--args must be a JSON object")
            return mgr.call_tool(args.server, args.tool, call_args)
    raise ValueError(f"Unknown mcp command: {args.mcp_command}")


def _cmd_skills(args: argparse.Namespace) -> Any:
    loader = SkillsLoader(args.root)
    if args.skills_command == "list":
        return {"skills": loader.list_skills()}
    if args.skills_command == "search":
        return {"skills": loader.search_skills(args.query, limit=args.limit)}
    if args.skills_command == "show":
        return loader.load_skill(args.name)
    raise ValueError(f"Unknown skills command: {args.skills_command}")


def _cmd_checkpoint(args: argparse.Namespace) -> Any:
    mgr = CheckpointManager(args.root)
    if args.cp_command == "list":
        return {"checkpoints": mgr.list_checkpoints()}
    if args.cp_command == "snapshot":
        paths = args.path if args.path else None
        return mgr.snapshot(args.label or "manual", paths=paths)
    if args.cp_command == "diff":
        return mgr.diff(args.checkpoint_id)
    if args.cp_command == "rollback":
        return mgr.rollback(args.checkpoint_id)
    if args.cp_command == "side-effects":
        return {"side_effects": mgr.list_side_effects(limit=args.limit)}
    raise ValueError(f"Unknown checkpoint command: {args.cp_command}")


def _cmd_epoch_gc(args: argparse.Namespace) -> Any:
    gc = EpochGC(args.root)
    if args.gc_command == "plan":
        patches = _parse_json_arg(args.patches, [])
        if not isinstance(patches, list):
            raise ValueError("--patches must be a JSON list")

        def _noop_replay(_patch, _entry, mode="minimal"):
            return {"passed": True, "score": 1.0}

        return gc.plan(args.model, patches, replay_fn=_noop_replay)
    if args.gc_command == "audit":
        res = gc.audit_workspace(args.model)
        if getattr(args, "apply", False) and res.get("retire_candidates"):
            ids = [c["id"] for c in res["retire_candidates"] if c.get("id")]
            if ids:
                res["retired"] = gc.retire(
                    ids, reason=f"epoch-gc audit {args.model}", apply_live=True
                )
        return res
    if args.gc_command == "retire":
        return gc.retire(args.patch_ids, reason=args.reason or "")
    if args.gc_command == "restore":
        return gc.restore(args.archive_id)
    if args.gc_command == "status":
        return gc._read_state()
    raise ValueError(f"Unknown epoch-gc command: {args.gc_command}")


def _parse_pairs(raw_pairs: list[str] | None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in raw_pairs or []:
        if "=" not in item:
            raise ValueError(f"Expected QUERY=TOOL pair, got {item!r}")
        q, t = item.rsplit("=", 1)
        q, t = q.strip(), t.strip()
        if not q or not t:
            raise ValueError(f"Expected non-empty QUERY=TOOL pair, got {item!r}")
        out.append((q, t))
    return out


def _cmd_limb(args: argparse.Namespace) -> Any:
    cmd = args.limb_command
    workshop = LimbWorkshop(args.root)
    if cmd == "status":
        proprio = ProprioceptionStore(args.root)
        reflexes = ReflexRegistry(args.root)
        gc = EpochGC(args.root)
        arts = [a for a in artifacts.list_artifacts(args.root) if a.get("kind") == "tool"]
        return {
            "tool_stats": proprio.get_tool_stats(),
            "recent_signals": len(proprio.list_signals(limit=200)),
            "friction_clusters": proprio.cluster_frictions(min_sessions=1),
            "artifact_tools": arts,
            "reflexes": reflexes.list_reflexes(active_only=False),
            "reranker": catalog.load_reranker(args.root),
            "epoch_gc": gc._read_state(),
        }
    if cmd == "diagnose":
        return workshop.diagnose(query=args.query, target_tool=args.target or "")
    if cmd == "reflect":
        return workshop.reflect(min_sessions=args.min_sessions, auto_apply=bool(args.apply))
    if cmd == "forge-table":
        return workshop.forge_structural_tool(name=args.name, adopt_now=bool(args.adopt))
    if cmd == "rerank":
        if args.disable:
            return {"disabled": catalog.disable_reranker(args.root)}
        train_pairs = _parse_pairs(args.pair)
        if not train_pairs:
            raise ValueError("rerank requires at least one --pair QUERY=TOOL (or --disable)")
        holdout_pairs = _parse_pairs(args.holdout) if args.holdout else None
        neg_pairs = _parse_pairs(args.negative) if args.negative else None
        return workshop.fit_reranker(
            train_pairs,
            holdout_pairs=holdout_pairs,
            negative_pairs=neg_pairs,
            apply_if_better=bool(args.apply),
        )
    if cmd == "reflex-add":
        match: dict[str, Any] = {}
        if args.tool:
            match["tool"] = args.tool
        if args.arg_field:
            match["arg_field"] = args.arg_field
        if args.contains is not None:
            match["contains"] = args.contains
        if args.regex is not None:
            match["regex"] = args.regex
        return ReflexRegistry(args.root).add_reflex(
            title=args.title,
            event=args.event,
            match=match,
            effect=args.effect,
            message=args.message,
            category=args.category,
            origin=args.origin,
        )
    if cmd == "reflex-list":
        return {"reflexes": ReflexRegistry(args.root).list_reflexes(active_only=bool(args.active))}
    if cmd == "reflex-toggle":
        return ReflexRegistry(args.root).set_enabled(args.id, enabled=bool(args.enable))
    raise ValueError(f"Unknown limb command: {cmd}")


def _cmd_memory(args: argparse.Namespace) -> Any:
    mem = LayeredMemory(args.root)
    if args.mem_command == "remember":
        return mem.remember(
            content=args.content,
            scope=args.scope,
            kind=args.kind,
            key=args.key or "",
            origin=args.origin,
            source_refs=args.source or [],
        )
    if args.mem_command == "search":
        return {"items": mem.search_all(args.query, scope=args.scope, limit=args.limit)}
    if args.mem_command == "device-facts":
        return {"facts": mem.detect_device_facts()}
    if args.mem_command == "aesthetic-add":
        return mem.add_aesthetic_sample(
            title=args.title,
            asset_ref=args.asset_ref or "",
            polarity=args.polarity,
            context=args.context or "",
            reason=args.reason or "",
            origin=args.origin,
        )
    if args.mem_command == "aesthetic-search":
        return {"samples": mem.search_aesthetic_samples(args.query, limit=args.limit)}
    if args.mem_command == "taint":
        return mem.taint_source(args.source_ref)
    raise ValueError(f"Unknown memory command: {args.mem_command}")


def _split_csv_items(raw: list[str] | str | None) -> list[str]:
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        for part in str(item).split(","):
            s = part.strip()
            if s:
                out.append(s)
    return out


def _parse_days_arg(raw: str | None, default: float | str | None = None) -> float | str | None:
    if raw is None:
        return default
    s = str(raw).strip()
    if not s:
        return default
    if s.lower() in ("today", "all"):
        return s.lower()
    return float(s)


def _cmd_provider(args: argparse.Namespace) -> Any:
    reg = ProviderRegistry()
    cmd = args.provider_command
    if cmd == "presets":
        presets = reg.list_presets()
        return {"count": len(presets), "presets": presets}
    if cmd == "list":
        provs = reg.list_providers(include_disabled=not bool(getattr(args, "enabled_only", False)))
        return {"count": len(provs), "providers": provs}
    if cmd == "add":
        return reg.add_provider(
            args.preset_or_id,
            provider_id=args.id,
            api_key=args.key or "",
            api_key_env=args.key_env or "",
            api_base=args.api_base or "",
            protocol=args.protocol or "",
            label=args.label or "",
            addresses=_split_csv_items(args.address) or None,
            models=_split_csv_items(args.model) or None,
            fallback=_split_csv_items(args.fallback) or None,
            unmasked=bool(args.unmasked),
            local=True if args.local else None,
            free=True if args.free else None,
            budget_daily_usd=args.budget_daily_usd,
            budget_monthly_usd=args.budget_monthly_usd,
            budget_daily_tokens=args.budget_daily_tokens,
        )
    if cmd == "set":
        patch: dict[str, Any] = {}
        if args.key is not None:
            patch["api_key"] = args.key
        if args.key_env is not None:
            patch["api_key_env"] = args.key_env
        if args.api_base is not None:
            patch["api_base"] = args.api_base
        if args.protocol is not None:
            patch["protocol"] = args.protocol
        if args.label is not None:
            patch["label"] = args.label
        if args.fallback is not None:
            patch["fallback"] = _split_csv_items(args.fallback)
        if args.unmasked:
            patch["unmasked"] = True
        elif args.masked:
            patch["unmasked"] = False
        if args.budget_daily_usd is not None:
            patch["budget_daily_usd"] = args.budget_daily_usd
        if args.budget_monthly_usd is not None:
            patch["budget_monthly_usd"] = args.budget_monthly_usd
        if args.budget_daily_tokens is not None:
            patch["budget_daily_tokens"] = args.budget_daily_tokens
        return reg.update_provider(args.id, **patch)
    if cmd == "fallback":
        fb = [] if args.clear else _split_csv_items(args.models)
        return reg.update_provider(args.id, fallback=fb)
    if cmd == "key-add":
        return reg.add_key(
            args.id,
            args.key,
            label=args.label or "",
            weight=args.weight,
            daily_usd_cap=args.daily_usd_cap,
        )
    if cmd == "key-rm":
        return reg.remove_key(args.id, args.key_id)
    if cmd == "test":
        return reg.test_provider(args.id, model=args.model, timeout=args.timeout)
    if cmd == "sync":
        return reg.sync_models(args.id, timeout=args.timeout)
    if cmd == "on":
        return reg.set_enabled(args.id, True)
    if cmd == "off":
        return reg.set_enabled(args.id, False, off_for_seconds=args.for_seconds)
    if cmd == "rm":
        return {"id": args.id, "removed": reg.remove_provider(args.id)}
    if cmd == "select":
        if not args.clear and not (args.model_id and str(args.model_id).strip()):
            raise ValueError("Specify a model_id (e.g. provider/model or group/id) or --clear")
        clean_sel: str | None = None
        if not args.clear and args.model_id is not None:
            raw_sel = str(args.model_id).strip()
            if raw_sel.startswith("native:"):
                raw_sel = raw_sel[len("native:") :].strip()
            clean_sel = raw_sel or None
        setter = getattr(reg, "set_selected_model", None)
        if callable(setter):
            res = setter(clean_sel)
            if isinstance(res, dict) and "selected_model" in res:
                return res
            return {"selected_model": clean_sel}

        def _mutate_selected(cfg: dict[str, Any]) -> str | None:
            if clean_sel is None:
                cfg.pop("selected_model", None)
            else:
                cfg["selected_model"] = clean_sel
            return clean_sel

        saved_sel = update_spine_config(_mutate_selected, reg.global_dir)
        return {"selected_model": saved_sel}
    raise ValueError(f"Unknown provider command: {cmd}")


def _cmd_group(args: argparse.Namespace) -> Any:
    reg = ProviderRegistry()
    router = ModelRouter(reg)
    cmd = args.group_command
    if cmd == "list":
        groups = router.list_groups()
        return {"count": len(groups), "groups": groups}
    if cmd == "add":
        models = _split_csv_items(args.models)
        fallbacks = _split_csv_items(args.fallback)
        return router.add_group(
            args.name,
            group_id=args.id,
            models=models,
            routing=args.routing,
            stays=args.stays,
            fallback=fallbacks or None,
            note=args.note or "",
        )
    if cmd == "show":
        grp = router.get_group(args.id)
        if grp is None:
            raise KeyError(f"Unknown group: {args.id!r}")
        return grp
    if cmd == "set":
        patch: dict[str, Any] = {}
        if args.name is not None:
            patch["name"] = args.name
        if args.models is not None:
            patch["models"] = _split_csv_items(args.models)
        if args.routing is not None:
            patch["routing"] = args.routing
        if args.stays is not None:
            patch["stays"] = args.stays
        if args.fallback is not None:
            patch["fallback"] = _split_csv_items(args.fallback)
        if args.note is not None:
            patch["note"] = args.note
        return router.update_group(args.id, **patch)
    if cmd == "rm":
        return {"id": args.id, "removed": router.remove_group(args.id)}
    raise ValueError(f"Unknown group command: {cmd}")


def _cmd_route(args: argparse.Namespace) -> Any:
    ledger = UsageLedger()
    try:
        trace = ledger.get_route(args.route_id, reveal_keys=bool(args.reveal_keys))
        if trace is None:
            raise KeyError(f"Route trace not found: {args.route_id!r}")
        return trace
    finally:
        ledger.close()


def _cmd_gateway(args: argparse.Namespace) -> Any:
    cmd = args.gw_command
    km = GatewayKeyManager()
    if cmd == "key-list":
        keys = km.list_keys()
        return {"count": len(keys), "keys": keys}
    if cmd == "key-add":
        models = _split_csv_items(args.models) or ["all"]
        return km.create_key(
            args.name,
            access=args.access,
            allowed_models=models,
            max_usd=args.max_usd,
            max_tokens=args.max_tokens,
            max_concurrency=args.max_concurrency,
            ttl_seconds=args.ttl_seconds,
        )
    if cmd == "key-rotate":
        return km.rotate_key(args.id)
    if cmd == "key-rm":
        return {"id": args.id, "removed": km.remove_key(args.id)}
    if cmd == "status":
        return gateway_status()
    if cmd == "healthcheck":
        st = gateway_status()
        healthy = bool(st.get("running"))
        clean = {k: v for k, v in st.items() if k != "ok"}
        return {"healthy": healthy, **clean}
    if cmd == "serve":
        eff_host = (
            "0.0.0.0"
            if getattr(args, "lan", False) and args.host == DEFAULT_GATEWAY_HOST
            else args.host
        )
        gw = SpineGateway(
            host=eff_host,
            port=args.port,
            root=args.root,
            require_auth=bool(args.require_auth),
        )
        gw.start()
        try:
            while gw.is_running:
                time.sleep(0.25)
        except KeyboardInterrupt:
            pass
        finally:
            gw.stop()
        return {"running": False, "stopped": True, "host": eff_host, "port": gw.port}
    if cmd == "start":
        eff_host = (
            "0.0.0.0"
            if getattr(args, "lan", False) and args.host == DEFAULT_GATEWAY_HOST
            else args.host
        )
        if eff_host not in ("127.0.0.1", "localhost", "::1", "[::1]") and not km.has_enabled_keys():
            raise PermissionError(
                "Non-loopback gateway requires at least one enabled gateway key"
            )
        cur = gateway_status()
        if cur.get("running") and (args.port == 0 or cur.get("port") == args.port) and cur.get("host") == eff_host:
            return cur
        argv = [
            sys.executable,
            "-m",
            "fom",
            "--root",
            str(args.root),
            "gateway",
            "serve",
            "--host",
            str(eff_host),
            "--port",
            str(args.port),
        ]
        if args.require_auth:
            argv.append("--require-auth")
        child_env = os.environ.copy()
        if not getattr(sys, "frozen", False):
            repo_root = str(Path(__file__).resolve().parents[2])
            prev_pp = child_env.get("PYTHONPATH", "")
            child_env["PYTHONPATH"] = (
                f"{repo_root}{os.pathsep}{prev_pp}" if prev_pp else repo_root
            )
        popen_kw: dict[str, Any] = {
            "cwd": str(args.root),
            "env": child_env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kw["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            popen_kw["start_new_session"] = True
        proc = subprocess.Popen(argv, **popen_kw)
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            st = gateway_status()
            if st.get("running"):
                return st
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        raise RuntimeError("Gateway background process failed to start within 4.0s")
    if cmd == "stop":
        in_proc = stop_in_process_gateway()
        spath = gateway_state_path()
        saved = read_json(spath, default=None)
        st = gateway_status()
        if not st.get("running"):
            if not st.get("port_open"):
                spath.unlink(missing_ok=True)
            if in_proc.get("stopped"):
                return {k: v for k, v in in_proc.items() if k != "ok"}
            if st.get("is_fom_gateway") is False:
                return {
                    "running": False,
                    "stopped": False,
                    "is_fom_gateway": False,
                    "reason": "not_fom_gateway",
                }
            return {"running": False, "stopped": False}

        port = int(st.get("port") or (saved.get("port") if isinstance(saved, dict) else 0) or 0)
        raw_host = str(
            (saved.get("host") if isinstance(saved, dict) else None)
            or st.get("host")
            or DEFAULT_GATEWAY_HOST
        ).strip()
        shutdown_host = (
            "[::1]"
            if raw_host in ("::1", "[::1]", "::", "[::]")
            else "127.0.0.1"
        )

        # Prefer graceful authenticated loopback HTTP shutdown before any OS signal.
        if isinstance(saved, dict) and saved.get("shutdown_token") and port > 0:
            shutdown_url = f"http://{shutdown_host}:{port}/v1/fom/shutdown"
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                NoRedirectHandler,
            )
            req = urllib.request.Request(
                shutdown_url,
                data=b"",
                headers={
                    "X-FoM-Shutdown-Token": str(saved["shutdown_token"]),
                    "Content-Length": "0",
                },
                method="POST",
            )
            try:
                with opener.open(req, timeout=2.5) as resp:
                    _ = resp.read()
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    if not gateway_status().get("running"):
                        spath.unlink(missing_ok=True)
                        return {
                            "running": False,
                            "stopped": True,
                            "pid": st.get("pid") or saved.get("pid"),
                            "port": port,
                        }
                    time.sleep(0.08)
            except Exception:
                pass
            st = gateway_status()
            if not st.get("running"):
                spath.unlink(missing_ok=True)
                return {
                    "running": False,
                    "stopped": True,
                    "pid": saved.get("pid"),
                    "port": port,
                }

        can_kill = False
        target_pid: int | None = None
        if (
            isinstance(saved, dict)
            and saved.get("pid") is not None
            and st.get("pid") is not None
            and st.get("pid_matches_file") is True
            and bool(saved.get("instance_id"))
            and saved.get("instance_id") == st.get("instance_id")
        ):
            try:
                if int(saved["pid"]) == int(st["pid"]):
                    target_pid = int(saved["pid"])
                    can_kill = True
            except (TypeError, ValueError):
                can_kill = False

        if not can_kill or target_pid is None:
            return {
                "running": bool(st.get("running", True)),
                "stopped": False,
                "reason": "pid_or_instance_mismatch",
            }

        if target_pid != os.getpid():
            try:
                os.kill(target_pid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if not gateway_status().get("running"):
                    break
                time.sleep(0.08)
        spath.unlink(missing_ok=True)
        return {
            "running": False,
            "stopped": True,
            "pid": target_pid,
            "port": port,
        }
    raise ValueError(f"Unknown gateway command: {cmd}")


def _cmd_sessions(args: argparse.Namespace) -> Any:
    hub = SessionsHub(root=args.root)
    cmd = args.sess_command
    if cmd == "list":
        return hub.list_sessions(
            agent=args.agent,
            days=_parse_days_arg(args.days),
            model=args.model,
            folder=args.folder,
            limit=args.limit,
        )
    if cmd == "stats":
        return hub.usage_by_day(
            days=_parse_days_arg(args.days, default=7),
            agent=args.agent,
            model=args.model,
            folder=args.folder,
        )
    if cmd == "read":
        perms = hub.set_permissions(args.agents, enabled=(args.state == "on"))
        return {"permissions": perms}
    if cmd == "search":
        return hub.search(
            args.words,
            agent=args.agent,
            days=_parse_days_arg(args.days),
            limit=args.limit,
        )
    if cmd == "show":
        return hub.show(
            args.ref,
            find=args.find,
            from_index=args.from_index,
            max_chars=args.max_chars,
            full=bool(args.full),
        )
    raise ValueError(f"Unknown sessions command: {cmd}")


def _cmd_redact(args: argparse.Namespace) -> Any:
    cmd = args.redact_command
    if cmd == "status":
        return load_redaction_settings(root=args.root)
    if cmd == "set":
        patch: dict[str, Any] = {}
        if args.mode is not None:
            patch["mode"] = args.mode
        if args.personal is not None:
            patch["redact_personal"] = args.personal == "on"
        if args.paths is not None:
            patch["redact_paths"] = args.paths == "on"
        if args.reversible is not None:
            patch["reversible"] = args.reversible == "on"
        if args.storage is not None:
            patch["redact_storage"] = args.storage == "on"
        if args.words is not None:
            patch["redact_words"] = _split_csv_items(args.words)
        return save_redaction_settings(patch, root=args.root)
    if cmd == "test":
        eff = load_redaction_settings(root=args.root).get("effective") or {}
        return preview_redaction(args.text, config=eff)
    raise ValueError(f"Unknown redact command: {cmd}")


def _cmd_spine_usage(args: argparse.Namespace) -> Any:
    ledger = UsageLedger()
    try:
        filters: dict[str, Any] = {
            "window": args.window,
            "days": args.days,
            "last": args.last,
            "provider": args.provider,
            "model": args.model,
            "source": args.source,
            "workspace": args.workspace,
        }
        if args.csv:
            return {"window": args.window, "csv": ledger.export_csv(**filters)}
        return ledger.summarize(**filters)
    finally:
        ledger.close()


def register(subparsers) -> None:
    """Register ``mcp``, ``skills``, ``checkpoint``, ``epoch-gc``, and ``memory`` groups."""
    mcp_p = subparsers.add_parser("mcp", help="Manage and query MCP servers")
    mcp_sub = mcp_p.add_subparsers(dest="mcp_command", required=True)
    mcp_sub.add_parser("list", help="List configured MCP servers").set_defaults(func=_cmd_mcp)
    p = mcp_sub.add_parser("discover", help="Discover MCP tools on demand")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--server", default=None)
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=_cmd_mcp)
    p = mcp_sub.add_parser("call", help="Invoke an MCP tool")
    p.add_argument("server")
    p.add_argument("tool")
    p.add_argument("--args", default="{}", help="JSON arguments object")
    p.set_defaults(func=_cmd_mcp)

    sk_p = subparsers.add_parser("skills", help="List, search, and inspect Agent Skills")
    sk_sub = sk_p.add_subparsers(dest="skills_command", required=True)
    sk_sub.add_parser("list", help="List available skills and presets").set_defaults(func=_cmd_skills)
    p = sk_sub.add_parser("search", help="Search skills by query")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=5)
    p.set_defaults(func=_cmd_skills)
    p = sk_sub.add_parser("show", help="Load full skill content")
    p.add_argument("name")
    p.set_defaults(func=_cmd_skills)

    cp_p = subparsers.add_parser("checkpoint", help="Workspace snapshots, diffs, rollbacks, and side effects")
    cp_sub = cp_p.add_subparsers(dest="cp_command", required=True)
    cp_sub.add_parser("list", help="List checkpoints").set_defaults(func=_cmd_checkpoint)
    p = cp_sub.add_parser("snapshot", help="Create a content-addressed snapshot")
    p.add_argument("--label", default="manual")
    p.add_argument("--path", action="append", default=[], metavar="PATH")
    p.set_defaults(func=_cmd_checkpoint)
    p = cp_sub.add_parser("diff", help="Diff current workspace against a checkpoint")
    p.add_argument("checkpoint_id")
    p.set_defaults(func=_cmd_checkpoint)
    p = cp_sub.add_parser("rollback", help="Restore workspace to a checkpoint")
    p.add_argument("checkpoint_id")
    p.set_defaults(func=_cmd_checkpoint)
    p = cp_sub.add_parser("side-effects", help="List recorded side effects")
    p.add_argument("--limit", type=int, default=100)
    p.set_defaults(func=_cmd_checkpoint)

    gc_p = subparsers.add_parser("epoch-gc", help="Plan, retire, or restore model-workaround patches")
    gc_sub = gc_p.add_subparsers(dest="gc_command", required=True)
    gc_sub.add_parser("status", help="Show epoch GC state").set_defaults(func=_cmd_epoch_gc)
    p = gc_sub.add_parser("plan", help="Evaluate patches against regret ledger")
    p.add_argument("--model", required=True)
    p.add_argument("--patches", default="[]", help="JSON list of patch objects")
    p.set_defaults(func=_cmd_epoch_gc)
    p = gc_sub.add_parser("audit", help="Discover live workspace patches and evaluate retirement candidates")
    p.add_argument("--model", required=True)
    p.add_argument("--apply", action="store_true", help="Retire safe candidates live with reversible backups")
    p.set_defaults(func=_cmd_epoch_gc)
    p = gc_sub.add_parser("retire", help="Archive and deactivate model_workaround patches")
    p.add_argument("patch_ids", nargs="+")
    p.add_argument("--reason", default="")
    p.set_defaults(func=_cmd_epoch_gc)
    p = gc_sub.add_parser("restore", help="Restore an archived patch retirement")
    p.add_argument("archive_id")
    p.set_defaults(func=_cmd_epoch_gc)

    mem_p = subparsers.add_parser("memory", help="Manage global + project layered memory")
    mem_sub = mem_p.add_subparsers(dest="mem_command", required=True)
    p = mem_sub.add_parser("remember", help="Store a memory entry")
    p.add_argument("content")
    p.add_argument("--scope", default="project")
    p.add_argument("--kind", default="fact")
    p.add_argument("--key", default="")
    p.add_argument("--origin", default="user")
    p.add_argument("--source", action="append", default=[], metavar="REF")
    p.set_defaults(func=_cmd_memory)
    p = mem_sub.add_parser("search", help="Search global and project memories")
    p.add_argument("query")
    p.add_argument("--scope", default=None)
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=_cmd_memory)
    mem_sub.add_parser("device-facts", help="Probe and store local device facts").set_defaults(
        func=_cmd_memory
    )
    p = mem_sub.add_parser("aesthetic-add", help="Add an aesthetic reference sample")
    p.add_argument("title")
    p.add_argument("--polarity", choices=("positive", "negative"), default="positive")
    p.add_argument("--asset-ref", default="")
    p.add_argument("--context", default="")
    p.add_argument("--reason", default="")
    p.add_argument("--origin", default="user")
    p.set_defaults(func=_cmd_memory)
    p = mem_sub.add_parser("aesthetic-search", help="Search aesthetic samples")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=6)
    p.set_defaults(func=_cmd_memory)
    p = mem_sub.add_parser("taint", help="Mark memories referencing a source as tainted")
    p.add_argument("source_ref")
    p.set_defaults(func=_cmd_memory)

    lb_p = subparsers.add_parser("limb", help="Cybernetic limb workshop: diagnose, reflect, forge, rerank, reflexes")
    lb_sub = lb_p.add_subparsers(dest="limb_command", required=True)
    lb_sub.add_parser("status", help="Show proprioception, artifact tools, reflexes, reranker, and epoch GC state").set_defaults(func=_cmd_limb)
    p = lb_sub.add_parser("diagnose", help="Run 5-step root-cause diagnosis")
    p.add_argument("query")
    p.add_argument("--target", default="")
    p.set_defaults(func=_cmd_limb)
    p = lb_sub.add_parser("reflect", help="Cluster friction signals and propose/apply safe adaptations")
    p.add_argument("--min-sessions", type=int, default=1)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=_cmd_limb)
    p = lb_sub.add_parser("forge-table", help="Forge the built-in stdlib read-only table-outline inspector")
    p.add_argument("--name", default="table-outline")
    p.add_argument("--adopt", action="store_true")
    p.set_defaults(func=_cmd_limb)
    p = lb_sub.add_parser("rerank", help="Fit or disable the live 7-feature catalog reranker overlay")
    p.add_argument("--pair", action="append", default=[], metavar="QUERY=TOOL")
    p.add_argument("--holdout", action="append", default=[], metavar="QUERY=TOOL")
    p.add_argument("--negative", action="append", default=[], metavar="QUERY=TOOL")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--disable", action="store_true")
    p.set_defaults(func=_cmd_limb)
    p = lb_sub.add_parser("reflex-add", help="Register a declarative Trust-Lattice-guarded reflex")
    p.add_argument("--title", required=True)
    p.add_argument("--event", required=True, choices=REFLEX_EVENTS)
    p.add_argument("--effect", required=True, choices=REFLEX_EFFECTS)
    p.add_argument("--message", required=True)
    p.add_argument("--tool", default="")
    p.add_argument("--arg-field", default="")
    p.add_argument("--contains", default=None)
    p.add_argument("--regex", default=None)
    p.add_argument("--category", default="env_fact", choices=REFLEX_CATEGORIES)
    p.add_argument("--origin", default="user")
    p.set_defaults(func=_cmd_limb)
    p = lb_sub.add_parser("reflex-list", help="List declarative reflexes")
    p.add_argument("--active", action="store_true")
    p.set_defaults(func=_cmd_limb)
    p = lb_sub.add_parser("reflex-toggle", help="Enable or disable a reflex by ID")
    p.add_argument("id")
    tog = p.add_mutually_exclusive_group(required=True)
    tog.add_argument("--enable", action="store_true")
    tog.add_argument("--disable", action="store_true")
    p.set_defaults(func=_cmd_limb)

    # --- FoM v0.9 Native Model Spine CLI groups ---
    pv_p = subparsers.add_parser("provider", help="Manage native model providers, presets, and keys")
    pv_sub = pv_p.add_subparsers(dest="provider_command", required=True)
    pv_sub.add_parser("presets", help="List built-in vendor presets").set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("list", help="List configured providers (masked credentials)")
    p.add_argument("--enabled-only", action="store_true")
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("add", help="Add a provider from preset or custom spec")
    p.add_argument("preset_or_id")
    p.add_argument("--id", default=None)
    p.add_argument("--key", default="")
    p.add_argument("--key-env", default="")
    p.add_argument("--api-base", default="")
    p.add_argument("--protocol", default="", choices=("", *SUPPORTED_PROTOCOLS))
    p.add_argument("--label", default="")
    p.add_argument("--address", nargs="+", default=None)
    p.add_argument("--model", nargs="+", default=None)
    p.add_argument("--fallback", nargs="+", default=None)
    p.add_argument("--unmasked", action="store_true")
    p.add_argument("--local", action="store_true")
    p.add_argument("--free", action="store_true")
    p.add_argument("--budget-daily-usd", type=float, default=None)
    p.add_argument("--budget-monthly-usd", type=float, default=None)
    p.add_argument("--budget-daily-tokens", type=int, default=None)
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("set", help="Update an existing provider")
    p.add_argument("id")
    p.add_argument("--key", default=None)
    p.add_argument("--key-env", default=None)
    p.add_argument("--api-base", default=None)
    p.add_argument("--protocol", default=None, choices=SUPPORTED_PROTOCOLS)
    p.add_argument("--label", default=None)
    p.add_argument("--fallback", nargs="+", default=None)
    mask_grp = p.add_mutually_exclusive_group()
    mask_grp.add_argument("--unmasked", action="store_true")
    mask_grp.add_argument("--masked", action="store_true")
    p.add_argument("--budget-daily-usd", type=float, default=None)
    p.add_argument("--budget-monthly-usd", type=float, default=None)
    p.add_argument("--budget-daily-tokens", type=int, default=None)
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("fallback", help="Configure fallback models for a provider")
    p.add_argument("id")
    p.add_argument("models", nargs="*", default=[])
    p.add_argument("--clear", action="store_true")
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("key-add", help="Add an API key to a provider key pool")
    p.add_argument("id")
    p.add_argument("key")
    p.add_argument("--label", default="")
    p.add_argument("--weight", type=int, default=1)
    p.add_argument("--daily-usd-cap", type=float, default=None)
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("key-rm", help="Remove a key slot from a provider")
    p.add_argument("id")
    p.add_argument("key_id")
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("test", help="Probe provider connectivity")
    p.add_argument("id")
    p.add_argument("--model", default=None)
    p.add_argument("--timeout", type=float, default=6.0)
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("sync", help="Fetch and merge upstream /models metadata")
    p.add_argument("id")
    p.add_argument("--timeout", type=float, default=4.0)
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("on", help="Enable a provider")
    p.add_argument("id")
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("off", help="Disable or temporarily pause a provider")
    p.add_argument("id")
    p.add_argument("--for-seconds", type=float, default=None)
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("rm", help="Remove a provider")
    p.add_argument("id")
    p.set_defaults(func=_cmd_provider)
    p = pv_sub.add_parser("select", help="Set or clear the default selected Spine model or group")
    p.add_argument("model_id", nargs="?", default=None)
    p.add_argument("--clear", action="store_true")
    p.set_defaults(func=_cmd_provider)

    gr_p = subparsers.add_parser("group", help="Manage smart model routing groups")
    gr_sub = gr_p.add_subparsers(dest="group_command", required=True)
    gr_sub.add_parser("list", help="List routing groups").set_defaults(func=_cmd_group)
    p = gr_sub.add_parser("add", help="Create or replace a routing group")
    p.add_argument("name")
    p.add_argument("--models", nargs="+", required=True)
    p.add_argument("--id", default=None)
    p.add_argument("--routing", default="order", choices=ROUTING_STRATEGIES)
    p.add_argument("--stays", default="session", choices=STAYS_MODES)
    p.add_argument("--fallback", nargs="+", default=None)
    p.add_argument("--note", default="")
    p.set_defaults(func=_cmd_group)
    p = gr_sub.add_parser("show", help="Show routing group details")
    p.add_argument("id")
    p.set_defaults(func=_cmd_group)
    p = gr_sub.add_parser("set", help="Update a routing group")
    p.add_argument("id")
    p.add_argument("--name", default=None)
    p.add_argument("--models", nargs="+", default=None)
    p.add_argument("--routing", default=None, choices=ROUTING_STRATEGIES)
    p.add_argument("--stays", default=None, choices=STAYS_MODES)
    p.add_argument("--fallback", nargs="+", default=None)
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_group)
    p = gr_sub.add_parser("rm", help="Remove a routing group")
    p.add_argument("id")
    p.set_defaults(func=_cmd_group)

    rt_p = subparsers.add_parser("route", help="Inspect an explainable route trace by route_id")
    rt_p.add_argument("route_id")
    rt_p.add_argument("--reveal-keys", action="store_true")
    rt_p.set_defaults(func=_cmd_route)

    gw_p = subparsers.add_parser("gateway", help="Manage embedded multi-protocol SpineGateway and keys")
    gw_sub = gw_p.add_subparsers(dest="gw_command", required=True)
    p = gw_sub.add_parser("serve", help="Run gateway in foreground until Ctrl+C")
    p.add_argument("--host", default=DEFAULT_GATEWAY_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_GATEWAY_PORT)
    p.add_argument("--lan", action="store_true")
    p.add_argument("--require-auth", action="store_true")
    p.set_defaults(func=_cmd_gateway)
    p = gw_sub.add_parser("start", help="Start detached background gateway process")
    p.add_argument("--host", default=DEFAULT_GATEWAY_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_GATEWAY_PORT)
    p.add_argument("--lan", action="store_true")
    p.add_argument("--require-auth", action="store_true")
    p.set_defaults(func=_cmd_gateway)
    gw_sub.add_parser("stop", help="Stop active background or in-process gateway").set_defaults(func=_cmd_gateway)
    gw_sub.add_parser("status", help="Inspect gateway status").set_defaults(func=_cmd_gateway)
    gw_sub.add_parser("healthcheck", help="Probe gateway health").set_defaults(func=_cmd_gateway)
    gw_sub.add_parser("key-list", help="List scoped gateway keys (masked)").set_defaults(func=_cmd_gateway)
    p = gw_sub.add_parser("key-add", help="Issue a new scoped fom-gk-* gateway key")
    p.add_argument("name")
    p.add_argument("--access", default="full", choices=GATEWAY_KEY_ACCESS_MODES)
    p.add_argument("--models", nargs="+", default=None)
    p.add_argument("--max-usd", type=float, default=None)
    p.add_argument("--max-tokens", type=int, default=None)
    p.add_argument("--max-concurrency", type=int, default=None)
    p.add_argument("--ttl-seconds", type=float, default=None)
    p.set_defaults(func=_cmd_gateway)
    p = gw_sub.add_parser("key-rotate", help="Rotate secret token for a gateway key")
    p.add_argument("id")
    p.set_defaults(func=_cmd_gateway)
    p = gw_sub.add_parser("key-rm", help="Revoke and remove a gateway key")
    p.add_argument("id")
    p.set_defaults(func=_cmd_gateway)

    ss_p = subparsers.add_parser("sessions", help="Search and inspect native + opt-in cross-agent sessions")
    ss_sub = ss_p.add_subparsers(dest="sess_command", required=True)
    p = ss_sub.add_parser("list", help="List sessions across permitted agents")
    p.add_argument("--agent", default=None)
    p.add_argument("--days", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--folder", default=None)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=_cmd_sessions)
    p = ss_sub.add_parser("stats", help="Summarize daily session usage and spend")
    p.add_argument("--days", default="7")
    p.add_argument("--agent", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--folder", default=None)
    p.set_defaults(func=_cmd_sessions)
    p = ss_sub.add_parser("read", help="Grant or revoke read permission for external local agents")
    p.add_argument("state", choices=("on", "off"))
    p.add_argument("agents", nargs="+")
    p.set_defaults(func=_cmd_sessions)
    p = ss_sub.add_parser("search", help="Search conversation transcripts across permitted agents")
    p.add_argument("words", nargs="+")
    p.add_argument("--agent", default=None)
    p.add_argument("--days", default=None)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_cmd_sessions)
    p = ss_sub.add_parser("show", help="Read a session transcript by ref (e.g. fom:<id> or claude:<id>)")
    p.add_argument("ref")
    p.add_argument("--find", default=None)
    p.add_argument("--from-index", type=int, default=0)
    p.add_argument("--max-chars", type=int, default=20000)
    p.add_argument("--full", action="store_true")
    p.set_defaults(func=_cmd_sessions)

    rd_p = subparsers.add_parser("redact", help="Inspect, configure, and preview outbound/storage redaction")
    rd_sub = rd_p.add_subparsers(dest="redact_command", required=True)
    rd_sub.add_parser("status", help="Show active redaction config and policy floor").set_defaults(func=_cmd_redact)
    p = rd_sub.add_parser("set", help="Update redaction settings")
    p.add_argument("--mode", default=None, choices=REDACTION_MODES)
    p.add_argument("--personal", default=None, choices=("on", "off"))
    p.add_argument("--paths", default=None, choices=("on", "off"))
    p.add_argument("--reversible", default=None, choices=("on", "off"))
    p.add_argument("--storage", default=None, choices=("on", "off"))
    p.add_argument("--words", default=None)
    p.set_defaults(func=_cmd_redact)
    p = rd_sub.add_parser("test", help="Preview reversible redaction on sample text")
    p.add_argument("text")
    p.set_defaults(func=_cmd_redact)

    su_p = subparsers.add_parser("spine-usage", help="Query unified request usage ledger or export CSV")
    su_p.add_argument("--window", default="30d", choices=("today", "7d", "30d", "month", "all"))
    su_p.add_argument("--last", default=None)
    su_p.add_argument("--days", type=float, default=None)
    su_p.add_argument("--provider", default=None)
    su_p.add_argument("--model", default=None)
    su_p.add_argument("--source", default=None)
    su_p.add_argument("--workspace", default=None)
    su_p.add_argument("--csv", action="store_true")
    su_p.set_defaults(func=_cmd_spine_usage)
