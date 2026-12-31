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
WAKE_ORDER = ["interactive", "until-goal-or-blocked"]
EVOLUTION_ORDER = ["off", "observe", "propose", "lab-isolated", "auto-local", "auto"]
REDACTION_ORDER = ["off", "secrets", "strict"]
DEFAULT_HOSTS = {"native", "freehand", "dsh"}
FIELDS = {
    "environment": {"profiles", "capabilities"},
    "autonomy": {"approval", "method", "wake", "evolution"},
    "adaptation": {"context"},
    "budget": {"max_seconds", "task_usd", "max_tokens"},
    "access": {"remote_data", "read", "write", "hosts", "local_models"},
    "privacy": {
        "redaction",
        "redact_personal",
        "redact_paths",
        "redact_words",
        "reversible",
        "redact_storage",
    },
}
_BASE_ENFORCED = ["FoM launch approval", "host selection", "per-call timeout"]
_BASE_ADVISORY = ["host shell and filesystem rights", "workspace preferences", "not an OS sandbox"]
_CONSTRAINT_ORDER = ("task_usd", "max_tokens", "remote_data", "read", "write")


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


def _positive_number(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{field} must be a positive finite number")
    return float(value)


def _privacy_floor_active(cfg):
    privacy = cfg.get("privacy")
    if not isinstance(privacy, dict):
        return False
    if privacy.get("redaction") in ("secrets", "strict"):
        return True
    if privacy.get("redact_personal") is True or privacy.get("redact_paths") is True:
        return True
    if privacy.get("redact_words"):
        return True
    if privacy.get("reversible") is False:
        return True
    origins = cfg.get("origins")
    if privacy.get("redact_storage") is True:
        if not isinstance(origins, dict) or "privacy.redact_storage" in origins:
            return True
    return False


def enforcement_matrix(cfg, host="freehand"):
    """Return {enforced, advisory, unsupported} for the given resolved *cfg* and *host*."""
    enforced = list(_BASE_ENFORCED)
    advisory = list(_BASE_ADVISORY)
    unsupported = []
    sources = cfg.get("constraint_sources")
    privacy_active = _privacy_floor_active(cfg)
    if host == "native":
        if cfg.get("remote_data") is False:
            enforced.append("local data only")
        if cfg.get("task_usd") is not None:
            enforced.append("hard USD budget")
        if cfg.get("max_tokens") is not None:
            enforced.append("hard token budget")
        for field in ("read", "write"):
            if cfg.get(field) is not None:
                enforced.append(f"path limit {field}")
                advisory.append(f"path limit {field} (general shell may bypass)")
        if privacy_active:
            enforced.append("outbound privacy redaction")
    else:
        if privacy_active:
            advisory.append("outbound privacy redaction (host CLI manages its own wire redaction)")
        if isinstance(sources, dict):
            for key in _CONSTRAINT_ORDER:
                unsupported.extend(sources.get(key, ()))
        else:
            existing = cfg.get("unsupported")
            if existing:
                unsupported.extend(existing)
            else:
                if cfg.get("task_usd") is not None:
                    unsupported.append("policy: hard USD budget")
                if cfg.get("max_tokens") is not None:
                    unsupported.append("policy: hard token budget")
                if cfg.get("remote_data") is False:
                    unsupported.append("policy: local data only")
                for field in ("read", "write"):
                    if cfg.get(field) is not None:
                        unsupported.append(f"policy: OS path limit {field}")
    return {
        "enforced": enforced,
        "advisory": advisory,
        "unsupported": unsupported,
    }


def resolve(root, profiles=None):
    pref = tomllib.loads(DEFAULT)
    origins = {}
    ceiling = "full"
    wake_ceiling = WAKE_ORDER[-1]
    wake_origin = None
    evolution_ceiling = None
    evolution_origin = None
    seconds = None
    task_usd = None
    max_tokens = None
    remote_data = True
    hosts = set(DEFAULT_HOSTS)
    local_models = None
    path_limits = {"read": None, "write": None}
    constraint_sources = {k: [] for k in _CONSTRAINT_ORDER}
    privacy_redaction = None
    privacy_redaction_origin = None
    privacy_personal = False
    privacy_personal_origin = None
    privacy_paths = False
    privacy_paths_origin = None
    privacy_storage = None
    privacy_storage_origin = None
    privacy_reversible = None
    privacy_reversible_origin = None
    privacy_words = []
    privacy_words_origin = None
    for name, path in [("user", user_path()), ("project", root / ".fom" / "config.toml")]:
        layer = load(path)
        for section, items in layer.items():
            for k, v in items.items():
                origins[f"{section}.{k}"] = name
                pref.setdefault(section, {})[k] = v
        autonomy_layer = layer.get("autonomy", {})
        auth = autonomy_layer.get("approval", "full")
        if auth not in ORDER:
            raise ValueError("approval must be manual/auto/full")
        ceiling = ORDER[min(ORDER.index(auth), ORDER.index(ceiling))]
        if "wake" in autonomy_layer:
            w = autonomy_layer["wake"]
            if not isinstance(w, str) or w not in WAKE_ORDER:
                raise ValueError(f"wake must be one of {'/'.join(WAKE_ORDER)}")
            if wake_origin is None or WAKE_ORDER.index(w) < WAKE_ORDER.index(wake_ceiling):
                wake_ceiling = w
                wake_origin = name
        if "evolution" in autonomy_layer:
            ev = autonomy_layer["evolution"]
            if not isinstance(ev, str) or ev not in EVOLUTION_ORDER:
                raise ValueError(f"evolution must be one of {'/'.join(EVOLUTION_ORDER)}")
            if evolution_ceiling is None or EVOLUTION_ORDER.index(ev) < EVOLUTION_ORDER.index(evolution_ceiling):
                evolution_ceiling = ev
                evolution_origin = name
        budget = layer.get("budget", {})
        if "max_seconds" in budget:
            n = budget["max_seconds"]
            if type(n) is not int or n <= 0:
                raise ValueError("max_seconds must be a positive integer")
            seconds = n if seconds is None else min(n, seconds)
        if "task_usd" in budget:
            u = _positive_number(budget["task_usd"], "task_usd")
            task_usd = u if task_usd is None else min(u, task_usd)
            constraint_sources["task_usd"].append(name + ": hard USD budget")
        if "max_tokens" in budget:
            t = budget["max_tokens"]
            if type(t) is not int or t <= 0:
                raise ValueError("max_tokens must be a positive integer")
            max_tokens = t if max_tokens is None else min(t, max_tokens)
            constraint_sources["max_tokens"].append(name + ": hard token budget")
        access = layer.get("access", {})
        if "remote_data" in access:
            if type(access["remote_data"]) is not bool:
                raise ValueError("remote_data expects boolean")
            remote_data = remote_data and access["remote_data"]
            if not access["remote_data"]:
                constraint_sources["remote_data"].append(name + ": local data only")
        for field in ("read", "write"):
            if field in access:
                vals = strings(access[field])
                if path_limits[field] is None:
                    path_limits[field] = list(vals)
                else:
                    path_limits[field] = [v for v in path_limits[field] if v in vals]
                constraint_sources[field].append(name + ": OS path limit " + field)
        if "hosts" in access:
            hosts.intersection_update(strings(access["hosts"]))
        if "local_models" in access:
            lm = strings(access["local_models"])
            if local_models is None:
                local_models = list(lm)
            else:
                local_models = [v for v in local_models if v in lm]
        privacy = layer.get("privacy", {})
        if "redaction" in privacy:
            r = privacy["redaction"]
            if not isinstance(r, str) or r not in REDACTION_ORDER:
                raise ValueError(f"redaction must be one of {'/'.join(REDACTION_ORDER)}")
            if privacy_redaction is None or REDACTION_ORDER.index(r) > REDACTION_ORDER.index(privacy_redaction):
                privacy_redaction = r
                privacy_redaction_origin = name
        if "redact_personal" in privacy:
            v = privacy["redact_personal"]
            if type(v) is not bool:
                raise ValueError("redact_personal expects boolean")
            if not privacy_personal and v:
                privacy_personal = True
                privacy_personal_origin = name
            elif privacy_personal_origin is None:
                privacy_personal_origin = name
        if "redact_paths" in privacy:
            v = privacy["redact_paths"]
            if type(v) is not bool:
                raise ValueError("redact_paths expects boolean")
            if not privacy_paths and v:
                privacy_paths = True
                privacy_paths_origin = name
            elif privacy_paths_origin is None:
                privacy_paths_origin = name
        if "redact_storage" in privacy:
            v = privacy["redact_storage"]
            if type(v) is not bool:
                raise ValueError("redact_storage expects boolean")
            if privacy_storage is True:
                pass
            elif v is True:
                privacy_storage = True
                privacy_storage_origin = name
            elif privacy_storage is None:
                privacy_storage = False
                privacy_storage_origin = name
        if "reversible" in privacy:
            v = privacy["reversible"]
            if type(v) is not bool:
                raise ValueError("reversible expects boolean")
            if privacy_reversible is False:
                pass
            elif v is False:
                privacy_reversible = False
                privacy_reversible_origin = name
            else:
                privacy_reversible = True
                privacy_reversible_origin = name
        if "redact_words" in privacy:
            words = strings(privacy["redact_words"])
            added = False
            for w in words:
                if w not in privacy_words:
                    privacy_words.append(w)
                    added = True
            if privacy_words_origin is None or added:
                privacy_words_origin = name
    env = pref["environment"]
    selected = strings(profiles or env["profiles"])
    caps = strings(env["capabilities"])[:]
    for p in selected:
        if p not in PROFILES:
            raise ValueError("Unknown profile: " + p)
        caps.extend(PROFILES[p])
    auth = pref["autonomy"]
    if auth["wake"] not in WAKE_ORDER or not isinstance(
        auth["method"], str
    ):
        raise ValueError("Unknown wake policy or method")
    eff_wake = WAKE_ORDER[min(WAKE_ORDER.index(wake_ceiling), WAKE_ORDER.index(auth["wake"]))]
    if wake_origin is not None:
        origins["autonomy.wake"] = wake_origin
    evolution = evolution_ceiling
    if evolution is not None:
        origins["autonomy.evolution"] = evolution_origin
    if privacy_redaction_origin is not None:
        origins["privacy.redaction"] = privacy_redaction_origin
    if privacy_personal_origin is not None:
        origins["privacy.redact_personal"] = privacy_personal_origin
    if privacy_paths_origin is not None:
        origins["privacy.redact_paths"] = privacy_paths_origin
    if privacy_storage_origin is not None:
        origins["privacy.redact_storage"] = privacy_storage_origin
    if privacy_reversible_origin is not None:
        origins["privacy.reversible"] = privacy_reversible_origin
    if privacy_words_origin is not None:
        origins["privacy.redact_words"] = privacy_words_origin
    if type(pref["adaptation"]["context"]) is not bool:
        raise ValueError("context expects boolean")
    privacy_cfg = {
        "redaction": privacy_redaction,
        "redact_personal": privacy_personal,
        "redact_paths": privacy_paths,
        "redact_words": list(privacy_words),
        "reversible": True if privacy_reversible is None else privacy_reversible,
        "redact_storage": True if privacy_storage is None else privacy_storage,
    }
    cfg = dict(
        profiles=selected,
        capabilities=sorted(set(caps)),
        approval=ORDER[min(ORDER.index(ceiling), ORDER.index(auth["approval"]))],
        method=auth["method"],
        wake=eff_wake,
        evolution=evolution,
        context=pref["adaptation"]["context"],
        hosts=sorted(hosts),
        max_seconds=seconds or 3600,
        task_usd=task_usd,
        max_tokens=max_tokens,
        remote_data=remote_data,
        read=path_limits["read"],
        write=path_limits["write"],
        local_models=local_models,
        privacy=privacy_cfg,
        origins=origins,
        constraint_sources=constraint_sources,
    )
    matrix = enforcement_matrix(cfg, "freehand")
    cfg["enforced"] = matrix["enforced"]
    cfg["advisory"] = matrix["advisory"]
    cfg["unsupported"] = matrix["unsupported"]
    return cfg


def check_launch(args, cfg):
    matrix = enforcement_matrix(cfg, args.host)
    if matrix["unsupported"]:
        raise ValueError("Unsupported hard constraints: " + ", ".join(matrix["unsupported"]))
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
    root = Path(args.root).resolve()
    orphan_runs = 0
    orphan_tool_calls = 0
    issues = []
    sessions_db = root / ".fom" / "sessions.sqlite3"
    if sessions_db.is_file():
        from fom.engine.store import SessionStore

        with SessionStore(root) as store:
            rec = store.reconcile_orphans(apply=False)
        orphan_runs = int(rec.get("orphaned_runs", 0))
        orphan_tool_calls = int(rec.get("orphaned_tool_calls", 0))
        if orphan_runs > 0:
            issues.append(f"{orphan_runs} orphaned run(s) detected in sessions.sqlite3")
        if orphan_tool_calls > 0:
            issues.append(f"{orphan_tool_calls} orphaned tool call(s) detected in sessions.sqlite3")
    return {
        "policy": resolve(args.root, args.profile),
        "user_config": str(user_path()),
        "unattended_ceiling": load(user_path()).get("autonomy", {}).get("approval", "manual"),
        "host_paths": {s: shutil.which(s) for s in ["freehand", "dsh"]},
        "python": shutil.which("python"),
        "orphan_runs": orphan_runs,
        "orphan_tool_calls": orphan_tool_calls,
        "issues": issues,
    }


def register(sub):
    p = sub.add_parser("doctor", help="Check hosts, effective policy and unsupported limits")
    p.add_argument("--profile", action="append", choices=PROFILES)
    p.set_defaults(func=doctor)
