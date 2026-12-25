import argparse
import json
import sqlite3
import sys
from pathlib import Path
from . import policy, state, host, catalog, reconcile, artifacts, experiment, trial, work, improve, selfmod
from .engine import cli as engine_cli


def initialize(args):
    cfg = args.root / ".fom" / "config.toml"
    if not cfg.exists():
        cfg.write_text(policy.DEFAULT, encoding="utf8")
    state.init(args.root)
    return {"project": str(args.root), "config": str(cfg), "policy": policy.resolve(args.root)}


def launch(args):
    cfg = policy.resolve(args.root, args.profile)
    policy.check_launch(args, cfg)
    if args.magpie:
        args.model = args.model or "gs-ds/deepseek-flash"
    if not args.bare:
        args.prompt = work.prompt_for(args.root, cfg, args.prompt, args.context)
    if args.host == "native":
        from .engine import service as engine_service

        return engine_service.execute(
            args.root,
            args.prompt,
            model=args.model,
            session_id=args.resume,
            magpie=args.magpie,
            approval_mode=cfg["approval"],
            remote_data=cfg["remote_data"],
            max_usd=cfg["task_usd"],
            max_tokens=cfg["max_tokens"],
            timeout=args.timeout,
            local_prefixes=cfg["local_models"],
            auto_approve_tools=bool(args.approve and cfg["approval"] == "full"),
            interactive_approval=False,
        )
    return host.execute(
        args.root,
        args.prompt,
        host=args.host,
        model=args.model,
        timeout=args.timeout,
        resume=args.resume,
        magpie=args.magpie,
    )


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="fom", description="Freedom of Movement · v0.4")
    p.add_argument("--root", type=Path, default=Path.cwd(), help="workspace directory")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Create workspace without replacing existing config").set_defaults(
        func=initialize
    )
    for module in [
        policy,
        state,
        host,
        reconcile,
        catalog,
        artifacts,
        experiment,
        trial,
        work,
        improve, selfmod, engine_cli,
    ]:
        module.register(sub)
    for cmd_name in ("run", "usage", "runs"):
        parser_obj = sub.choices.get(cmd_name)
        if parser_obj is not None and "--host" in parser_obj._option_string_actions:
            parser_obj._option_string_actions["--host"].choices = ("freehand", "dsh", "native")
    run = sub.choices["run"]
    run.add_argument(
        "--approve",
        action="store_true",
        help="Authorize this host invocation, including its tool calls",
    )
    run.add_argument("--magpie", action="store_true", help="Use local Magpie with DeepSeek")
    run.add_argument("--profile", action="append", choices=policy.PROFILES)
    run.add_argument("--bare", action="store_true", help="Do not inject FoM workspace instructions")
    run.add_argument(
        "--context", action="store_true", help="Retrieve project tool and memory references"
    )
    args = p.parse_args(argv)
    try:
        args.root = args.root.resolve()
        if args.command == "init":
            (args.root / ".fom").mkdir(parents=True, exist_ok=True)
        elif args.command not in ("doctor", "selfmod") and not (args.root / ".fom" / "config.toml").is_file():
            raise ValueError("No workspace. Run fom init first.")
        result = launch(args) if args.command == "run" else args.func(args)
        print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
        if (args.command == "run" and result.get("returncode") != 0) or (
            isinstance(result, dict) and (result.get("passed") is False or result.get("ok") is False)
        ):
            return 1
        return 0
    except (RuntimeError, ValueError, OSError, sqlite3.Error, KeyError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
