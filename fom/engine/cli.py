"""CLI subcommand registrations for FoM v0.5 (mcp, skills, checkpoint, epoch-gc, memory)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fom.protocol import EpochGC, LayeredMemory, MCPManager, SkillsLoader
from fom.runtime.checkpoint import CheckpointManager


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
    if args.gc_command == "retire":
        return gc.retire(args.patch_ids, reason=args.reason or "")
    if args.gc_command == "restore":
        return gc.restore(args.archive_id)
    if args.gc_command == "status":
        return gc._read_state()
    raise ValueError(f"Unknown epoch-gc command: {args.gc_command}")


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
