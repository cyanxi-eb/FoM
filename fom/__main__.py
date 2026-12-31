import argparse
import inspect
import json
import sqlite3
import sys
from pathlib import Path

from . import (
    __version__,
    artifacts,
    catalog,
    experiment,
    host,
    improve,
    policy,
    reconcile,
    selfmod,
    state,
    trial,
    work,
)
from .engine import cli as engine_cli

PRIMARY_COMMANDS: tuple[tuple[str, str], ...] = (
    ("exec", "Run a prompt non-interactively [aliases: run, e]"),
    ("review", "Inspect workspace checkpoint diffs (and optional AI review)"),
    ("resume", "Resume a previous agent session (--last or <session_id>)"),
    ("fork", "Fork a session into an independent branch"),
    ("sessions", "Search and inspect native + opt-in cross-agent sessions"),
    ("mcp", "Discover and invoke MCP server tools"),
    ("plugin", "Manage namespaced plugins and migrate external settings/workflows"),
    ("vector", "Search, manage, and promote Dual-Tier Vector KB entries"),
    ("translate", "Translate text via Bing, Google, or configured Spine model"),
    ("gateway", "Manage embedded multi-protocol SpineGateway and API keys"),
    ("provider", "Manage native model providers, presets, and key pools"),
    ("doctor", "Diagnose workspace health, policy, and orphaned sessions"),
    ("init", "Initialize a FoM workspace without replacing existing config"),
    ("help", "Show this help (use `fom help --all` for all subcommands)"),
)

_ALL_COMMAND_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Primary",
        (
            "exec",
            "run",
            "e",
            "review",
            "resume",
            "fork",
            "sessions",
            "mcp",
            "plugin",
            "vector",
            "translate",
            "gateway",
            "provider",
            "doctor",
            "init",
            "help",
        ),
    ),
    (
        "Workspace & Tasks",
        ("task", "work", "batch", "handoff", "db", "checkpoint", "runs", "usage"),
    ),
    (
        "Knowledge & Artifacts",
        ("search", "remember", "register", "memory", "skills", "artifact", "inspect", "history"),
    ),
    (
        "Evolution & Lab",
        ("lab", "limb", "epoch-gc", "experiment", "trial", "improve", "selfmod"),
    ),
    (
        "Model Spine & Security",
        ("group", "route", "redact", "spine-usage"),
    ),
    (
        "Orchestration & Automation",
        ("workflow", "swarm", "schedule"),
    ),
)

_TOP_VALUE_FLAGS = frozenset(
    {"--root", "-C", "--cd", "-m", "--model", "-i", "--image", "-p", "--profile", "-s", "--sandbox"}
)
_NO_WORKSPACE_REQUIRED = frozenset(
    {"init", "doctor", "selfmod", "help", "translate", "plugin", "vector"}
)
_SANDBOX_CHOICES = ("read-only", "workspace-write", "full")


def format_version() -> str:
    return f"FoM CLI · v{__version__}"


def format_first_screen_help() -> str:
    lines = [
        f"{format_version()} — Freedom of Movement (local-first engineering agent harness)",
        "",
        "Usage: fom [OPTIONS] [PROMPT]",
        "       fom [OPTIONS] <COMMAND> [ARGS]",
        "",
        "Commands:",
    ]
    for name, desc in PRIMARY_COMMANDS:
        lines.append(f"  {name:<12} {desc}")
    lines.extend(
        [
            "",
            "Options:",
            "  -m, --model <MODEL>            Override target model for this run",
            "  -C, --cd, --root <DIR>         Workspace root directory (default: cwd)",
            "  -i, --image <PATH>             Attach image file(s) to the prompt",
            "  -p, --profile <PROFILE>        Apply policy profile overlay",
            "  -s, --sandbox <MODE>           Sandbox mode: read-only | workspace-write | full",
            "  -V, --version                  Print version and exit",
            "  -h, --help                     Show this help message",
            "",
            "Run `fom help --all` to list all 40+ workspace, lab, and Spine subcommands.",
        ]
    )
    return "\n".join(lines)


def format_all_commands_help(sub: argparse._SubParsersAction) -> str:
    sub_choices = sub.choices
    help_by_name: dict[str, str] = {}
    for action in getattr(sub, "_choices_actions", []):
        dest_name = str(getattr(action, "dest", "") or "")
        help_txt = str(getattr(action, "help", "") or "").strip()
        if dest_name and help_txt and help_txt != argparse.SUPPRESS:
            help_by_name[dest_name] = help_txt

    lines = [
        f"{format_version()} — Complete Command Reference",
        "",
        "Usage: fom [OPTIONS] <COMMAND> [ARGS]",
    ]
    listed: set[str] = set()
    primary_map = dict(PRIMARY_COMMANDS)
    for group_name, names in _ALL_COMMAND_GROUPS:
        group_rows: list[tuple[str, str]] = []
        for name in names:
            parser_obj = sub_choices.get(name)
            if parser_obj is None:
                continue
            listed.add(name)
            desc = (
                primary_map.get(name)
                or help_by_name.get(name)
                or (parser_obj.description or "").strip()
            )
            if not desc and name in ("run", "e"):
                desc = "Alias for `exec`"
            group_rows.append((name, desc))
        if group_rows:
            lines.append("")
            lines.append(f"{group_name}:")
            for name, desc in group_rows:
                lines.append(f"  {name:<14} {desc}")

    extras = sorted(k for k in sub_choices.keys() if k not in listed)
    if extras:
        lines.append("")
        lines.append("Additional:")
        for name in extras:
            desc = help_by_name.get(name) or (sub_choices[name].description or "").strip()
            lines.append(f"  {name:<14} {desc}")
    return "\n".join(lines)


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
        args.prompt = work.prompt_for(args.root, cfg, args.prompt, args.context, host=args.host)
    if args.host == "native":
        from .engine import service as engine_service

        exec_kwargs = {
            "model": args.model,
            "session_id": args.resume,
            "magpie": args.magpie,
            "approval_mode": cfg["approval"],
            "remote_data": cfg["remote_data"],
            "max_usd": cfg["task_usd"],
            "max_tokens": cfg["max_tokens"],
            "timeout": args.timeout,
            "local_prefixes": cfg["local_models"],
            "auto_approve_tools": bool(args.approve and cfg["approval"] == "full"),
            "interactive_approval": False,
        }
        images = getattr(args, "images", None) or []
        if images:
            exec_kwargs["images"] = images
        sandbox = getattr(args, "sandbox", None)
        if sandbox == "read-only" and "read_only" in inspect.signature(engine_service.execute).parameters:
            exec_kwargs["read_only"] = True
        return engine_service.execute(args.root, args.prompt, **exec_kwargs)
    return host.execute(
        args.root,
        args.prompt,
        host=args.host,
        model=args.model,
        timeout=args.timeout,
        resume=args.resume,
        magpie=args.magpie,
    )


def _decorate_run_parser(parser_obj: argparse.ArgumentParser) -> None:
    parser_obj.add_argument(
        "--approve",
        action="store_true",
        help="Authorize this host invocation, including its tool calls",
    )
    parser_obj.add_argument("--magpie", action="store_true", help="Use local Magpie with DeepSeek")
    parser_obj.add_argument("--profile", action="append", choices=policy.PROFILES)
    parser_obj.add_argument("--bare", action="store_true", help="Do not inject FoM workspace instructions")
    parser_obj.add_argument(
        "--context", action="store_true", help="Retrieve project tool and memory references"
    )
    parser_obj.add_argument("-i", "--image", dest="images", action="append", default=[])
    parser_obj.add_argument("-s", "--sandbox", choices=_SANDBOX_CHOICES, default=None)


def _build_parser():
    p = argparse.ArgumentParser(
        prog="fom",
        description=format_version(),
        add_help=False,
    )
    p.add_argument("-C", "--cd", "--root", dest="root", type=Path, default=Path.cwd(), help="workspace directory")
    p.add_argument("-m", "--model", dest="top_model", default=None, help="override model")
    p.add_argument("-i", "--image", dest="top_images", action="append", default=[], help="attach image path")
    p.add_argument("-p", "--profile", dest="top_profile", action="append", choices=policy.PROFILES, default=None)
    p.add_argument("-s", "--sandbox", dest="top_sandbox", choices=_SANDBOX_CHOICES, default=None)
    p.add_argument("-V", "--version", action="store_true", dest="show_version")
    p.add_argument("-h", "--help", action="store_true", dest="show_help")

    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Create workspace without replacing existing config").set_defaults(
        func=initialize
    )
    help_p = sub.add_parser("help", help="Show CLI help (use --all for full command list)")
    help_p.add_argument("--all", action="store_true", dest="show_all")
    help_p.add_argument("topic", nargs="?", default=None)
    help_p.set_defaults(func=None)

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
        improve,
        selfmod,
        engine_cli,
    ]:
        module.register(sub)

    for cmd_name in ("run", "usage", "runs"):
        parser_obj = sub.choices.get(cmd_name)
        if parser_obj is not None and "--host" in parser_obj._option_string_actions:
            parser_obj._option_string_actions["--host"].choices = ("freehand", "dsh", "native")

    run_p = sub.choices["run"]
    if "--model" in run_p._option_string_actions:
        run_p._option_string_actions["--model"].option_strings = ["-m", "--model"]
        run_p._option_string_actions["-m"] = run_p._option_string_actions["--model"]
    _decorate_run_parser(run_p)

    # Register `exec` (and `e`) as first-class primary alias of `run`
    exec_p = sub.add_parser(
        "exec",
        aliases=["e"],
        help="Run a prompt non-interactively [aliases: run, e]",
    )
    exec_p.add_argument("prompt", help="task prompt")
    exec_p.add_argument("--host", choices=("freehand", "dsh", "native"), default="freehand")
    exec_p.add_argument("-m", "--model", default=None)
    exec_p.add_argument("--timeout", type=float, default=None)
    exec_p.add_argument("--resume", default=None)
    _decorate_run_parser(exec_p)
    exec_p.set_defaults(func=launch)

    return p, sub


def _find_first_positional(argv: list[str]) -> tuple[int | None, str | None, bool, bool]:
    """Scan leading top-level options; return ``(pos_idx, pos_token, saw_help, saw_version)``."""
    i = 0
    saw_help = False
    saw_version = False
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            return (i + 1, argv[i + 1], saw_help, saw_version) if i + 1 < n else (None, None, saw_help, saw_version)
        if tok in ("-h", "--help"):
            saw_help = True
            i += 1
            continue
        if tok in ("-V", "--version"):
            saw_version = True
            i += 1
            continue
        if tok in _TOP_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-") and "=" in tok and tok.split("=", 1)[0] in _TOP_VALUE_FLAGS:
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return i, tok, saw_help, saw_version
    return None, None, saw_help, saw_version


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    p, sub = _build_parser()
    known_commands = set(sub.choices.keys())

    pos_idx, pos_tok, saw_help, saw_version = _find_first_positional(raw_argv)
    if saw_version and pos_tok is None:
        print(format_version())
        return 0
    if saw_help or pos_tok is None:
        print(format_first_screen_help())
        return 0

    rewritten_argv = list(raw_argv)
    if pos_tok not in known_commands:
        # Direct prompt shorthand: `fom [OPTIONS] "prompt..."` -> `fom [OPTIONS] exec "prompt..."`
        rewritten_argv.insert(pos_idx, "exec")

    args = p.parse_args(rewritten_argv)

    # Merge top-level options into subcommand namespace without shadowing explicit subcommand flags
    if getattr(args, "top_model", None) is not None and getattr(args, "model", None) is None:
        args.model = args.top_model
    if getattr(args, "top_profile", None):
        existing_prof = list(getattr(args, "profile", None) or [])
        args.profile = list(args.top_profile) + existing_prof
    if getattr(args, "top_images", None):
        existing_imgs = list(getattr(args, "images", None) or [])
        args.images = list(args.top_images) + existing_imgs
    if getattr(args, "top_sandbox", None) is not None and getattr(args, "sandbox", None) is None:
        args.sandbox = args.top_sandbox

    if args.command == "help":
        if getattr(args, "show_all", False):
            print(format_all_commands_help(sub))
        elif getattr(args, "topic", None):
            topic = str(args.topic).strip()
            target_p = sub.choices.get(topic)
            if target_p is None:
                print(json.dumps({"error": f"Unknown command: {topic}"}, ensure_ascii=False), file=sys.stderr)
                return 1
            target_p.print_help()
        else:
            print(format_first_screen_help())
        return 0

    try:
        args.root = args.root.resolve()
        if args.command == "init":
            (args.root / ".fom").mkdir(parents=True, exist_ok=True)
        elif args.command not in _NO_WORKSPACE_REQUIRED and not (args.root / ".fom" / "config.toml").is_file():
            raise ValueError("No workspace. Run fom init first.")

        is_exec = args.command in ("run", "exec", "e")
        result = launch(args) if is_exec else args.func(args)
        print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
        if (is_exec and result.get("returncode") != 0) or (
            isinstance(result, dict) and (result.get("passed") is False or result.get("ok") is False)
        ):
            return 1
        return 0
    except (RuntimeError, ValueError, OSError, sqlite3.Error, KeyError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
