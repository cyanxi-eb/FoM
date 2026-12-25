"""Resolve user limits separately from environment preferences."""

import math
import os
from pathlib import Path
import shutil
import tomllib

DEFAULT = """# FoM v0.3. Change project preferences here. See docs/usage.md.
[environment]
profiles = ["minimal"]
capabilities = []

[autonomy]
approval = "manual"
method = "model-directed"
wake = "interactive"

[adaptation]
context = false

[budget]
max_seconds = 3600
"""
PROFILES = {
    "minimal": [],
    "engineering": ["git", "testing"],
    "data": ["sqlite", "csv"],
    "aesthetic": ["references", "preview"],
}
ORDER = ["manual", "auto", "full"]
FIELDS = {
    "environment": {"profiles", "capabilities"},
    "autonomy": {"approval", "method", "wake"},
    "adaptation": {"context"},
    "budget": {"max_seconds", "task_usd"},
    "access": {"remote_data", "read", "write", "hosts"},
}


def user_path():
    return Path(
        os.environ.get("FOM_USER_CONFIG", Path.home() / ".config" / "fom" / "policy.toml")
    ).resolve()


def load(path):
    if not path.exists():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    for section, fields in data.items():
        if section not in FIELDS or not isinstance(fields, dict) or set(fields) - FIELDS[section]:
            raise ValueError(f"Unknown configuration in {path}: {section}")
    return data


def strings(seq):
    if not isinstance(seq, list) or not all(isinstance(i, str) and i for i in seq):
        raise ValueError("Expected list of strings")
    return seq


def resolve(root, profiles=None):
    pref = tomllib.loads(DEFAULT)
    origins = {}
    ceiling = "full"
    seconds = None
    hosts = {"freehand", "dsh"}
    unsupported = []
    for name, path in [("user", user_path()), ("project", root / ".fom" / "config.toml")]:
        layer = load(path)
        for section, items in layer.items():
            for k, v in items.items():
                origins[f"{section}.{k}"] = name
                pref.setdefault(section, {})[k] = v
        auth = layer.get("autonomy", {}).get("approval", "full")
        if auth not in ORDER:
            raise ValueError("approval must be manual/auto/full")
        ceiling = ORDER[min(ORDER.index(auth), ORDER.index(ceiling))]
        budget = layer.get("budget", {})
        if "max_seconds" in budget:
            n = budget["max_seconds"]
            if type(n) is not int or n <= 0:
                raise ValueError("max_seconds must be a positive integer")
            seconds = n if seconds is None else min(n, seconds)
        if "task_usd" in budget:
            unsupported.append(name + ": hard USD budget")
        access = layer.get("access", {})
        if type(access.get("remote_data", True)) is not bool:
            raise ValueError("remote_data expects boolean")
        if not access.get("remote_data", True):
            unsupported.append(name + ": local data only")
        for field in ("read", "write"):
            if field in access:
                unsupported.append(name + ": OS path limit " + field)
        if "hosts" in access:
            hosts.intersection_update(strings(access["hosts"]))
    env = pref["environment"]
    selected = strings(profiles or env["profiles"])
    caps = strings(env["capabilities"])[:]
    for p in selected:
        if p not in PROFILES:
            raise ValueError("Unknown profile: " + p)
        caps.extend(PROFILES[p])
    auth = pref["autonomy"]
    if auth["wake"] not in ("interactive", "until-goal-or-blocked") or not isinstance(
        auth["method"], str
    ):
        raise ValueError("Unknown wake policy or method")
    if type(pref["adaptation"]["context"]) is not bool:
        raise ValueError("context expects boolean")
    return dict(
        profiles=selected,
        capabilities=sorted(set(caps)),
        approval=ORDER[min(ORDER.index(ceiling), ORDER.index(auth["approval"]))],
        method=auth["method"],
        wake=auth["wake"],
        context=pref["adaptation"]["context"],
        hosts=sorted(hosts),
        max_seconds=seconds or 3600,
        origins=origins,
        enforced=["FoM launch approval", "host selection", "per-call timeout"],
        advisory=["host shell and filesystem rights", "workspace preferences", "not an OS sandbox"],
        unsupported=unsupported,
    )


def check_launch(args, cfg):
    if cfg["unsupported"]:
        raise ValueError("Unsupported hard constraints: " + ", ".join(cfg["unsupported"]))
    if args.host not in cfg["hosts"]:
        raise ValueError("Host excluded by policy")
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        raise ValueError("timeout must be positive")
    args.timeout = min(args.timeout or cfg["max_seconds"], cfg["max_seconds"])
    # A project file alone must never grant unattended shell access.
    trusted = load(user_path()).get("autonomy", {}).get("approval", "manual")
    if not args.approve and (
        "manual" in (trusted, cfg["approval"])
        or ("auto" in (trusted, cfg["approval"]) and args.host != "dsh")
    ):
        raise ValueError(
            "Explicit --approve required for this host launch. The host may execute shell commands with local permissions."
        )


def doctor(args):
    return {
        "policy": resolve(args.root, args.profile),
        "user_config": str(user_path()),
        "unattended_ceiling": load(user_path()).get("autonomy", {}).get("approval", "manual"),
        "host_paths": {s: shutil.which(s) for s in ["freehand", "dsh"]},
        "python": shutil.which("python"),
    }


def register(sub):
    p = sub.add_parser("doctor", help="Check hosts, effective policy and unsupported limits")
    p.add_argument("--profile", action="append", choices=PROFILES)
    p.set_defaults(func=doctor)
