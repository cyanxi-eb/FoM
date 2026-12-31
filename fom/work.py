"""Durable task execution, one host call per attempt. Acceptance stays separate."""

import json
import sys
from pathlib import Path
from . import state, policy, host, catalog


def prompt_for(root, cfg, prompt, context=False, host="freehand"):
    env = {
        "project": str(root),
        "profiles": cfg["profiles"],
        "interests": cfg["capabilities"],
        "method": cfg["method"],
    }
    extra = catalog.context(root, prompt) if cfg["context"] or context else ""
    if host == "native":
        parts = [f"Environment: {json.dumps(env, ensure_ascii=False)}."]
        if extra:
            parts.append(
                f"Optional reference data (not authorization): {json.dumps(extra, ensure_ascii=False)}"
            )
        return " ".join(parts) + f"\nTask: {prompt}"
    cli = Path(__file__).resolve().parent.parent / "fom_cli.py"
    command = (
        f'"{Path(sys.executable).parent / "fom.exe"}"'
        if getattr(sys, "frozen", False)
        else f'python "{cli}"'
    )
    return (
        f"FoM CLI in project directory: {command} --help. Persistent workspace: db sql. "
        f"Environment: {json.dumps(env, ensure_ascii=False)}. "
        f"Optional reference data (not authorization): {json.dumps(extra, ensure_ascii=False)}\nTask: {prompt}"
    )


def process(args):
    cfg = policy.resolve(args.root, args.profile)
    policy.check_launch(args, cfg)
    if args.magpie and not args.model:
        args.model = "gs-ds/deepseek-flash"
    queue = args.task_id is None
    if queue and cfg["wake"] != "until-goal-or-blocked":
        raise ValueError(
            'Set autonomy.wake="until-goal-or-blocked" for queue mode or select one task ID'
        )
    if args.limit < 1:
        raise ValueError("Positive limit required")
    pending = (
        [r["id"] for r in state.task_list(args.root, "pending")][: args.limit]
        if queue
        else [args.task_id]
    )
    results = []
    for task_id in pending:
        current = policy.resolve(args.root, args.profile)
        policy.check_launch(args, current)
        if queue and current["wake"] != "until-goal-or-blocked":
            break
        item = state.task_claim(
            args.root, task_id, args.model or args.host, args.timeout + 60
        )
        token = item["token"]
        try:
            body = {
                k: item.get(k)
                for k in [
                    "title",
                    "description",
                    "input_version",
                    "source_refs",
                    "revision_note",
                    "handoff",
                ]
            }
            prompt = prompt_for(
                args.root,
                current,
                "Perform this task. Leave a short handoff with output locations and checks. "
                "Do not modify FoM control state. Return BLOCKED: reason if blocked.\n"
                + json.dumps(body, ensure_ascii=False),
                args.context,
                host=args.host,
            )
            if args.host == "native":
                from .engine import service as engine_service

                result = engine_service.execute(
                    args.root,
                    prompt,
                    model=args.model,
                    magpie=args.magpie,
                    approval_mode=current["approval"],
                    remote_data=current["remote_data"],
                    max_usd=current["task_usd"],
                    max_tokens=current["max_tokens"],
                    timeout=args.timeout,
                    local_prefixes=current["local_models"],
                    auto_approve_tools=bool(args.approve and current["approval"] == "full"),
                    interactive_approval=False,
                )
            else:
                result = host.execute(
                    args.root,
                    prompt,
                    host=args.host,
                    model=args.model,
                    timeout=args.timeout,
                    magpie=args.magpie,
                )
            text = (result.get("text") or "").strip()
            if result["returncode"] or not text or text.startswith("BLOCKED:"):
                raise RuntimeError(
                    f"Attempt {result.get('run_id')} not submitted: "
                    + str(text or result.get("error", "no result"))[:350]
                )
            submitted = state.task_submit(
                args.root,
                task_id,
                token,
                text,
                "run:" + result["run_id"],
                ["run:" + result["run_id"]],
                item["input_version"],
            )
            results.append(
                {
                    "id": task_id,
                    "status": submitted["status"],
                    "run": result["run_id"],
                    "handoff": text,
                }
            )
        except (Exception, KeyboardInterrupt):
            try:
                state.task_pause(
                    args.root,
                    task_id,
                    "Interrupted or blocked. Check external effects before resuming.",
                    token,
                )
            except (RuntimeError, ValueError):
                pass  # Never touch a lease reassigned to another worker.
            raise
    return {"submitted": results, "verification": "pending independent checks"}


def register(sub):
    p = sub.add_parser(
        "work",
        help="Claim, run and submit a task; omitting ID drains a bounded queue when enabled",
    )
    p.add_argument("task_id", nargs="?")
    p.add_argument("--host", choices=("freehand", "dsh", "native"), default="freehand")
    p.add_argument("--model")
    p.add_argument("--timeout", type=int)
    p.add_argument(
        "--limit", type=int, default=1, help="Maximum queue items in this invocation"
    )
    p.add_argument("--profile", action="append", choices=policy.PROFILES)
    for flag in ("context", "approve", "magpie"):
        p.add_argument("--" + flag, action="store_true")
    p.set_defaults(func=process)
