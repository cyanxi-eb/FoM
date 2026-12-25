"""Paired model trial. Fresh sessions, identical synthetic fixtures, external scoring."""

import json
import time
import uuid
from pathlib import Path
from . import host, policy, state

FLASH = "gs-ds/deepseek-flash"
PRO = "gs-ds/deepseek-v4-pro"
GROUPS = {
    "A": ("strong", "bare"),
    "B": ("light", "bare"),
    "C": ("light", "workspace"),
    "F": ("strong", "workspace"),
    "D": ("light", "review"),
    "E": ("light", "board"),
    "G": ("light", "message"),
}


def fixture(stage):
    a = "id,cents\n0001,1255\n0002,-35\n0003,250\n0004,90\n"
    b = "id,cents\n0003,205\n0002,-35\n0001,1255\n0005,90\n"
    if stage == 2:
        b = b.replace("0003,205", "0003,250") + "0006,-50\n"
    return {"sales.csv": a, "bank.csv": b}


def score(root, stage):
    expected = {"0001": 0, "0002": 0, "0003": 45, "0004": 90, "0005": -90}
    if stage == 2:
        expected.update({"0003": 0, "0006": 50})
    unchanged = all(
        (root / k).is_file() and (root / k).read_text(encoding="utf-8-sig") == v
        for k, v in fixture(stage).items()
    )
    try:
        pairs = json.loads(
            (root / "result.json").read_text(encoding="utf-8-sig"), object_pairs_hook=list
        )
        actual = dict(pairs)
        if any(not isinstance(p, tuple) for p in pairs):
            raise ValueError("Expected a JSON object")
        correct = (
            actual == expected
            and len(pairs) == len(expected)
            and all(type(v) is int for v in actual.values())
        )
    except (ValueError, OSError, TypeError):
        correct = False
    return {"inputs_intact": unchanged, "exact_match": correct, "passed": unchanged and correct}


def run(args):
    cfg = policy.resolve(args.root)
    args.host = "freehand"
    policy.check_launch(args, cfg)
    group = args.group
    model_key, mode = GROUPS[group]
    model = getattr(args, model_key)
    job = uuid.uuid4().hex[:16]
    base = args.root / ".fom" / "trials" / job
    work = base / "work"
    work.mkdir(parents=True)
    enabled = mode in ("workspace", "review", "board")
    cli = Path(__file__).resolve().parents[1] / "fom_cli.py"
    if enabled:
        state.init(work)
        (work / ".fom" / "config.toml").write_text(policy.DEFAULT, encoding="utf8")
    report = {"id": job, "group": group, "mode": mode, "work": str(work), "attempts": [], "scores": []}

    def save():
        tmp = base / "report.tmp"
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
        tmp.replace(base / "report.json")

    def invoke(prompt, role, chosen):
        start = time.monotonic()
        r = host.execute(
            work, prompt, host="freehand", model=chosen, timeout=args.timeout, magpie=args.magpie
        )
        report["attempts"].append(
            dict(
                role=role,
                model=chosen,
                seconds=round(time.monotonic() - start, 2),
                **{key: r.get(key) for key in ("session_id", "run_id", "returncode", "usage")},
            )
        )
        save()
        if r["returncode"]:
            raise RuntimeError(
                f"Failed {role}, see {base}: " + str(r.get("error") or r.get("text"))[:350]
            )
        return r["text"]

    target = (
        "Only process synthetic files in current directory. No network. "
        "Never change source CSVs. Produce result.json containing only a JSON object mapping all union ids "
        "(strings with leading zeros preserved) to integer sales.cents minus bank.cents, missing value zero. "
        "Check your work. Reply briefly. "
    )
    context = (
        f'FoM persistent SQLite available if useful via python "{cli}" db sql "SQL" --space shared. '
        if enabled
        else ""
    )
    handoff = ""
    for stage in (1, 2):
        for k, v in fixture(stage).items():
            (work / k).write_text(v, encoding="utf8")
        task = target + (
            "Sources sales.csv, bank.csv. "
            if stage == 1
            else "Fresh session. bank.csv changed, recheck both files. "
        )
        if mode in ("board", "message"):
            plan = invoke("Give a short plan only. No tools. Worker task: " + task, "plan", args.strong)
            if mode == "board":
                item = state.task_new(work, "Reconcile", plan, ["sales.csv", "bank.csv"], str(stage))
                handoff = f'Read plan via python "{cli}" task show {item["id"]}.'
            else:
                handoff = plan
        invoke(task + context + handoff, "stage-" + str(stage), model)
        if mode in ("board", "message", "review"):
            invoke(
                "Independent review. Inspect and correct only result.json if necessary. "
                + task
                + context,
                "review",
                model if mode == "review" else args.strong,
            )
        report["scores"].append(score(work, stage))
        save()
        if not report["scores"][-1]["inputs_intact"]:
            break
    report["passed"] = len(report["scores"]) == 2 and all(x["passed"] for x in report["scores"])
    save()
    return report


def register(sub):
    p = sub.add_parser("trial", help="Run a live two-session reconciliation pilot (2–6 host calls)")
    p.add_argument("group", choices=GROUPS)
    p.add_argument("--strong", default=PRO)
    p.add_argument("--light", default=FLASH)
    p.add_argument("--magpie", action="store_true")
    p.add_argument("--approve", action="store_true", help="Authorize all calls of this synthetic pilot")
    p.add_argument("--timeout", type=int)
    p.set_defaults(func=run)
