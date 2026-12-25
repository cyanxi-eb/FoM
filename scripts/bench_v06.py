#!/usr/bin/env python3
"""FoM v0.6 Baseline & Public API Contract Sentinel (QA-0).

Captures:
  1. Non-test LOC snapshot by subsystem and key target files.
  2. Public API contract (AST + runtime import + CLI subcommands + key class methods).
  3. Reproducible microbenchmarks in isolated TemporaryDirectory workspaces.

Usage:
  python scripts/bench_v06.py --save-baseline
  python scripts/bench_v06.py --compare
  python scripts/bench_v06.py --compare --json
"""
from __future__ import annotations

import argparse
import ast
import importlib
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_BASELINE = ROOT / "collab" / "reviews" / "v0.6-baseline-contract.json"

CODE_EXTS = {".py", ".js", ".css", ".html", ".ps1"}
EXCLUDED_DIRS = {"__pycache__", "vendor", "tests", "reports", "fixtures", ".git", ".venv", "venv"}

# Non-overlapping subsystem buckets.
# (bucket_name, rel_dir, recursive)
SUBSYSTEM_SPECS: list[tuple[str, str, bool]] = [
    ("fom", "fom", False),
    ("fom/engine", "fom/engine", False),
    ("fom/protocol", "fom/protocol", False),
    ("fom/runtime", "fom/runtime", False),
    ("fom/orchestrator", "fom/orchestrator", False),
    ("desktop", "desktop", False),
    ("desktop/ui", "desktop/ui", True),
    ("evals", "evals", True),
    ("scripts", "scripts", False),
]

TARGET_FILES: list[str] = [
    "fom/catalog.py",
    "fom/protocol/memory.py",
    "fom/engine/store.py",
    "fom/engine/providers.py",
    "fom/engine/loop.py",
    "fom/engine/service.py",
    "fom/state.py",
    "fom/artifacts.py",
    "fom/reconcile.py",
    "fom/experiment.py",
    "desktop/bridge.py",
]

CONTRACT_MODULES: list[str] = [
    "fom.catalog",
    "fom.state",
    "fom.artifacts",
    "fom.reconcile",
    "fom.experiment",
    "fom.engine.store",
    "fom.engine.loop",
    "fom.engine.service",
    "fom.engine.providers",
    "fom.protocol.memory",
    "desktop.bridge",
]

KEY_CLASSES: dict[str, str] = {
    "SessionStore": "fom.engine.store",
    "AgentLoop": "fom.engine.loop",
    "ProviderClient": "fom.engine.providers",
    "LayeredMemory": "fom.protocol.memory",
    "Bridge": "desktop.bridge",
}


def _count_lines(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return 0


def _git_head() -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        return out.strip()
    except Exception:
        return "unknown"


def _iter_subsystem_files(rel_dir: str, recursive: bool) -> list[Path]:
    base = ROOT / rel_dir
    if not base.is_dir():
        return []
    found: list[Path] = []
    if not recursive:
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            if entry.is_file() and entry.suffix.lower() in CODE_EXTS:
                found.append(entry)
    else:
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
            dp = Path(dirpath)
            for fname in sorted(filenames):
                fp = dp / fname
                if fp.suffix.lower() in CODE_EXTS:
                    found.append(fp)
    return found


def collect_loc() -> dict[str, Any]:
    subsystems: dict[str, dict[str, int]] = {}
    seen_files: set[Path] = set()
    total_loc = 0
    total_files = 0
    python_loc = 0

    for name, rel_dir, recursive in SUBSYSTEM_SPECS:
        files = _iter_subsystem_files(rel_dir, recursive)
        loc = 0
        py_loc = 0
        file_count = 0
        for fp in files:
            resolved = fp.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            n = _count_lines(fp)
            loc += n
            file_count += 1
            if fp.suffix.lower() == ".py":
                py_loc += n
        subsystems[name] = {
            "loc": loc,
            "files": file_count,
            "python_loc": py_loc,
        }
        total_loc += loc
        total_files += file_count
        python_loc += py_loc

    target_files: dict[str, int] = {}
    for rel in TARGET_FILES:
        fp = ROOT / rel
        target_files[rel] = _count_lines(fp) if fp.is_file() else 0

    return {
        "total_loc": total_loc,
        "total_files": total_files,
        "python_loc": python_loc,
        "subsystems": subsystems,
        "target_files": target_files,
        "note": "Non-test code files (.py,.js,.css,.html,.ps1); excludes __pycache__, vendor, tests, reports, fixtures.",
    }


def _module_source_path(mod_name: str) -> Path | None:
    rel = Path(*mod_name.split("."))
    py_file = ROOT / rel.with_suffix(".py")
    if py_file.is_file():
        return py_file
    pkg_init = ROOT / rel / "__init__.py"
    if pkg_init.is_file():
        return pkg_init
    return None


def _extract_ast_contract(src_path: Path | None) -> dict[str, Any]:
    if src_path is None or not src_path.is_file():
        return {
            "source_path": None,
            "functions": [],
            "classes": [],
            "class_methods": {},
            "dunder_all": None,
        }
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    functions: list[str] = []
    classes: list[str] = []
    class_methods: dict[str, list[str]] = {}
    dunder_all: list[str] | None = None

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                functions.append(node.name)
        elif isinstance(node, ast.ClassDef):
            if not node.name.startswith("_"):
                classes.append(node.name)
                methods = sorted(
                    {
                        item.name
                        for item in node.body
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and not item.name.startswith("_")
                    }
                )
                class_methods[node.name] = methods
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                        vals = [
                            elt.value
                            for elt in node.value.elts
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                        ]
                        dunder_all = sorted(vals)

    return {
        "source_path": src_path.relative_to(ROOT).as_posix(),
        "functions": sorted(set(functions)),
        "classes": sorted(set(classes)),
        "class_methods": class_methods,
        "dunder_all": dunder_all,
    }


def _dump_subcommands(parser: argparse.ArgumentParser, prefix: str = "") -> tuple[list[str], list[str]]:
    top: list[str] = []
    all_paths: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subp in sorted(action.choices.items()):
                full = f"{prefix} {name}".strip()
                if not prefix:
                    top.append(name)
                all_paths.append(full)
                _, nested = _dump_subcommands(subp, full)
                all_paths.extend(nested)
    return sorted(set(top)), sorted(set(all_paths))


def _extract_cli_commands(mod: Any) -> dict[str, list[str]]:
    reg = getattr(mod, "register", None)
    if not callable(reg):
        return {"top": [], "all": []}
    parser = argparse.ArgumentParser(prog="fom-contract")
    sub = parser.add_subparsers(dest="command")
    reg(sub)
    top, all_paths = _dump_subcommands(parser)
    return {"top": top, "all": all_paths}


def collect_api_contract() -> dict[str, Any]:
    modules: dict[str, Any] = {}
    key_classes: dict[str, dict[str, Any]] = {}

    for mod_name in CONTRACT_MODULES:
        src_path = _module_source_path(mod_name)
        ast_info = _extract_ast_contract(src_path)
        import_error: str | None = None
        mod = None
        try:
            mod = importlib.import_module(mod_name)
        except Exception as exc:
            import_error = f"{type(exc).__name__}: {exc}"

        cli_cmds = {"top": [], "all": []}
        runtime_all: list[str] | None = None
        pub_funcs = list(ast_info["functions"])
        pub_classes = list(ast_info["classes"])

        if mod is not None:
            cli_cmds = _extract_cli_commands(mod)
            mod_all = getattr(mod, "__all__", None)
            if isinstance(mod_all, (list, tuple, set)):
                runtime_all = sorted(str(x) for x in mod_all)
                for sym in runtime_all:
                    if sym.startswith("_") or not hasattr(mod, sym):
                        continue
                    obj = getattr(mod, sym)
                    if isinstance(obj, type):
                        if sym not in pub_classes:
                            pub_classes.append(sym)
                    elif callable(obj):
                        if sym not in pub_funcs:
                            pub_funcs.append(sym)

        modules[mod_name] = {
            "source_path": ast_info["source_path"],
            "import_error": import_error,
            "public_functions": sorted(set(pub_funcs)),
            "public_classes": sorted(set(pub_classes)),
            "class_methods": ast_info["class_methods"],
            "dunder_all": runtime_all if runtime_all is not None else ast_info["dunder_all"],
            "cli_top_commands": cli_cmds["top"],
            "cli_commands": cli_cmds["all"],
        }

    for cls_name, mod_name in KEY_CLASSES.items():
        entry: dict[str, Any] = {
            "module": mod_name,
            "exists": False,
            "methods": [],
            "properties": [],
        }
        try:
            mod = importlib.import_module(mod_name)
            cls = getattr(mod, cls_name, None)
            if isinstance(cls, type):
                entry["exists"] = True
                methods: list[str] = []
                props: list[str] = []
                for attr in sorted(dir(cls)):
                    if attr.startswith("_"):
                        continue
                    raw = getattr(cls, attr, None)
                    if isinstance(raw, property):
                        props.append(attr)
                    elif callable(raw):
                        methods.append(attr)
                entry["methods"] = methods
                entry["properties"] = props
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        key_classes[cls_name] = entry

    return {
        "modules": modules,
        "key_classes": key_classes,
    }


def _stats(samples_ms: list[float], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    ordered = sorted(samples_ms)
    n = len(ordered)
    p95_idx = min(n - 1, int(round(0.95 * (n - 1)))) if n else 0
    out: dict[str, Any] = {
        "median_ms": round(statistics.median(ordered), 4),
        "mean_ms": round(statistics.fmean(ordered), 4),
        "min_ms": round(ordered[0], 4),
        "max_ms": round(ordered[-1], 4),
        "p95_ms": round(ordered[p95_idx], 4),
        "iterations": n,
    }
    if extra:
        out.update(extra)
    return out


def _init_workspace(root: Path) -> None:
    from fom import state

    (root / ".fom").mkdir(parents=True, exist_ok=True)
    state.init(root)


def _seed_catalog(root: Path) -> None:
    from fom import catalog

    for i in range(20):
        topic = "查找表格与汇总报表" if i % 2 == 0 else "日志分析与系统诊断"
        kw = "表格,查找,excel,csv,汇总" if i % 2 == 0 else "日志,诊断,错误,监控"
        catalog.register_tool(
            root,
            f"tool_{i:02d}",
            title=f"{topic} 工具 {i}",
            summary=f"用于{topic}的专用工具脚本 #{i}",
            when_to_use=f"当需要执行{topic}相关任务时调用",
            keywords=kw,
        )
    for i in range(10):
        content = (
            f"查找表格时默认使用 UTF-8 编码并校验表头 #{i}"
            if i % 2 == 0
            else f"汇报结果前先检查空值与重复行 #{i}"
        )
        catalog.remember(root, content, key=f"pref_{i:02d}")


def _make_dag_nodes() -> list[dict[str, Any]]:
    return [
        {"key": "n0", "title": "Init root"},
        {"key": "n1", "title": "Fetch A", "depends_on": ["n0"]},
        {"key": "n2", "title": "Fetch B", "depends_on": ["n0"]},
        {"key": "n3", "title": "Fetch C", "depends_on": ["n0"]},
        {"key": "n4", "title": "Parse A", "depends_on": ["n1"]},
        {"key": "n5", "title": "Parse B", "depends_on": ["n2"]},
        {"key": "n6", "title": "Parse C", "depends_on": ["n3"]},
        {"key": "n7", "title": "Merge AB", "depends_on": ["n4", "n5"]},
        {"key": "n8", "title": "Merge BC", "depends_on": ["n5", "n6"]},
        {"key": "n9", "title": "Finalize", "depends_on": ["n7", "n8"]},
    ]


def collect_benchmarks() -> dict[str, Any]:
    from fom import catalog, state
    from fom.engine.store import SessionStore
    from fom.orchestrator import dag
    from fom.runtime.checkpoint import CheckpointManager

    results: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="fom_bench_v06_") as td:
        base = Path(td)

        # 1 & 2: catalog_search_tools_ms & catalog_context_ms (warm DB)
        cat_ws = base / "catalog_ws"
        _init_workspace(cat_ws)
        _seed_catalog(cat_ws)

        for _ in range(5):
            res = catalog.search_tools(cat_ws, "查找表格", 5)
            assert len(res) > 0, "catalog.search_tools returned empty"
        samples = []
        for _ in range(50):
            t0 = time.perf_counter()
            catalog.search_tools(cat_ws, "查找表格", 5)
            samples.append((time.perf_counter() - t0) * 1000.0)
        results["catalog_search_tools_ms"] = _stats(samples, {"warmup": 5, "seeded_tools": 20})

        for _ in range(5):
            ctx = catalog.context(cat_ws, "查找表格")
            assert isinstance(ctx, str) and len(ctx) > 0, "catalog.context returned empty"
        samples = []
        for _ in range(50):
            t0 = time.perf_counter()
            catalog.context(cat_ws, "查找表格")
            samples.append((time.perf_counter() - t0) * 1000.0)
        results["catalog_context_ms"] = _stats(samples, {"warmup": 5, "seeded_tools": 20, "seeded_prefs": 10})

        # 3: state_task_new_ms
        task_ws = base / "task_ws"
        _init_workspace(task_ws)
        for i in range(5):
            state.task_new(task_ws, f"warmup_{i}")
        samples = []
        for i in range(50):
            t0 = time.perf_counter()
            state.task_new(task_ws, f"t{i}")
            samples.append((time.perf_counter() - t0) * 1000.0)
        results["state_task_new_ms"] = _stats(samples, {"warmup": 5})

        # 4: dag_create_10_ms (each repeat in a clean workspace)
        nodes = _make_dag_nodes()
        dag_warm = base / "dag_warm"
        _init_workspace(dag_warm)
        dag.create_task_graph(dag_warm, nodes)
        samples = []
        for i in range(7):
            d_ws = base / f"dag_run_{i}"
            _init_workspace(d_ws)
            t0 = time.perf_counter()
            out = dag.create_task_graph(d_ws, nodes)
            samples.append((time.perf_counter() - t0) * 1000.0)
            assert len(out["order"]) == 10
        results["dag_create_10_ms"] = _stats(samples, {"warmup": 1, "nodes": 10})

        # 5: store_emit_event_ms
        store_ws = base / "store_ws"
        _init_workspace(store_ws)
        store = SessionStore(store_ws)
        sess = store.create_session(title="bench")
        sid = sess["id"]
        for i in range(10):
            store.emit_event(sid, "warmup", {"i": i})
        samples = []
        for i in range(100):
            t0 = time.perf_counter()
            store.emit_event(sid, "bench", {"i": i})
            samples.append((time.perf_counter() - t0) * 1000.0)
        results["store_emit_event_ms"] = _stats(samples, {"warmup": 10})

        # 6: store_approval_wake_ms (extra latency above 10ms background sleep)
        sleep_s = 0.010
        for _ in range(2):
            ap = store.create_approval(sid, "shell", "warmup")
            t = threading.Thread(target=lambda aid=ap["id"]: (time.sleep(sleep_s), store.resolve_approval(aid, "allow")))
            t.start()
            store.wait_approval(ap["id"], timeout=5.0)
            t.join()

        extra_samples = []
        raw_samples = []
        for i in range(15):
            ap = store.create_approval(sid, "shell", f"wake_{i}")
            aid = ap["id"]

            def _resolver(target_id: str = aid) -> None:
                time.sleep(sleep_s)
                store.resolve_approval(target_id, "allow")

            t = threading.Thread(target=_resolver)
            t0 = time.perf_counter()
            t.start()
            got = store.wait_approval(aid, timeout=5.0)
            raw_ms = (time.perf_counter() - t0) * 1000.0
            t.join()
            assert got.get("status") == "approved"
            raw_samples.append(raw_ms)
            extra_samples.append(max(0.0, raw_ms - sleep_s * 1000.0))

        store.close()
        results["store_approval_wake_ms"] = _stats(
            extra_samples,
            {
                "warmup": 2,
                "sleep_ms": sleep_s * 1000.0,
                "raw_median_ms": round(statistics.median(raw_samples), 4),
            },
        )

        # 7: checkpoint_repeat_snap_ms (80 small files, 2nd unchanged snapshot)
        ckpt_ws = base / "ckpt_ws"
        ckpt_ws.mkdir(parents=True, exist_ok=True)
        for i in range(80):
            (ckpt_ws / f"file_{i:03d}.txt").write_text(f"hello fom v0.6 bench {i}\n" * 8, encoding="utf-8")
        cm = CheckpointManager(ckpt_ws)
        cm.snapshot("init")
        for i in range(2):
            cm.snapshot(f"warmup_{i}")
        samples = []
        for i in range(10):
            t0 = time.perf_counter()
            snap = cm.snapshot(f"repeat_{i}")
            samples.append((time.perf_counter() - t0) * 1000.0)
            assert snap["file_count"] == 80
        results["checkpoint_repeat_snap_ms"] = _stats(samples, {"warmup": 2, "files": 80})

    return results


def collect_all() -> dict[str, Any]:
    return {
        "meta": {
            "schema_version": 1,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "git_head": _git_head(),
            "python": platform.python_version(),
            "os": f"{platform.system()} {platform.release()}",
        },
        "loc": collect_loc(),
        "api_contract": collect_api_contract(),
        "benchmarks": collect_benchmarks(),
    }


def _check_contract_diff(base_contract: dict[str, Any], cur_contract: dict[str, Any]) -> list[dict[str, str]]:
    """Return list of missing API/class/method/CLI items.

    For module functions/classes we verify live import presence (so re-exports via
    facade modules or split packages remain valid).
    """
    missing: list[dict[str, str]] = []
    base_mods = base_contract.get("modules", {})

    for mod_name, b_info in sorted(base_mods.items()):
        try:
            mod = importlib.import_module(mod_name)
        except Exception as exc:
            missing.append({"kind": "module", "target": mod_name, "detail": f"import failed: {exc}"})
            continue

        cur_info = cur_contract.get("modules", {}).get(mod_name, {})

        for fn in b_info.get("public_functions", []):
            obj = getattr(mod, fn, None)
            if obj is None or not callable(obj):
                missing.append({"kind": "function", "target": f"{mod_name}.{fn}", "detail": "missing or not callable"})

        for cls_name in b_info.get("public_classes", []):
            obj = getattr(mod, cls_name, None)
            if not isinstance(obj, type):
                missing.append({"kind": "class", "target": f"{mod_name}.{cls_name}", "detail": "missing or not a class"})

        for cls_name, methods in sorted(b_info.get("class_methods", {}).items()):
            cls_obj = getattr(mod, cls_name, None)
            if not isinstance(cls_obj, type):
                continue
            for m in methods:
                if not callable(getattr(cls_obj, m, None)):
                    missing.append({"kind": "method", "target": f"{mod_name}.{cls_name}.{m}", "detail": "missing method"})

        cur_cmds = set(cur_info.get("cli_commands", []))
        for cmd in b_info.get("cli_commands", []):
            if cmd not in cur_cmds:
                missing.append({"kind": "cli_command", "target": f"{mod_name}: {cmd}", "detail": "missing CLI subcommand"})

    for cls_name, b_cls in sorted(base_contract.get("key_classes", {}).items()):
        mod_name = b_cls["module"]
        try:
            mod = importlib.import_module(mod_name)
            cls_obj = getattr(mod, cls_name, None)
        except Exception:
            cls_obj = None
        if not isinstance(cls_obj, type):
            missing.append({"kind": "key_class", "target": f"{mod_name}.{cls_name}", "detail": "class missing"})
            continue
        for m in b_cls.get("methods", []):
            if not callable(getattr(cls_obj, m, None)):
                missing.append({"kind": "key_method", "target": f"{mod_name}.{cls_name}.{m}", "detail": "public method missing"})
        for p in b_cls.get("properties", []):
            if not hasattr(cls_obj, p):
                missing.append({"kind": "key_property", "target": f"{mod_name}.{cls_name}.{p}", "detail": "public property missing"})

    return missing


def build_comparison(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    bench_cmp: dict[str, Any] = {}
    for key, b_val in baseline.get("benchmarks", {}).items():
        c_val = current.get("benchmarks", {}).get(key)
        if not c_val:
            continue
        b_med = float(b_val["median_ms"])
        c_med = float(c_val["median_ms"])
        speedup = round(b_med / c_med, 2) if c_med > 0 else float("inf")
        delta_pct = round(((c_med - b_med) / b_med) * 100.0, 1) if b_med > 0 else 0.0
        bench_cmp[key] = {
            "baseline_median_ms": b_med,
            "current_median_ms": c_med,
            "baseline_mean_ms": b_val["mean_ms"],
            "current_mean_ms": c_val["mean_ms"],
            "speedup_x": speedup,
            "delta_pct": delta_pct,
        }

    b_loc = baseline["loc"]
    c_loc = current["loc"]

    def _loc_row(b_n: int, c_n: int) -> dict[str, Any]:
        diff = c_n - b_n
        pct = round((diff / b_n) * 100.0, 1) if b_n > 0 else 0.0
        return {"baseline": b_n, "current": c_n, "delta": diff, "delta_pct": pct}

    sub_cmp = {
        k: _loc_row(v["loc"], c_loc["subsystems"].get(k, {}).get("loc", 0))
        for k, v in b_loc["subsystems"].items()
    }
    target_cmp = {
        k: _loc_row(v, c_loc["target_files"].get(k, 0))
        for k, v in b_loc["target_files"].items()
    }
    missing = _check_contract_diff(baseline["api_contract"], current["api_contract"])

    return {
        "baseline_meta": baseline.get("meta", {}),
        "current_meta": current.get("meta", {}),
        "benchmarks": bench_cmp,
        "loc_total": _loc_row(b_loc["total_loc"], c_loc["total_loc"]),
        "loc_python": _loc_row(b_loc["python_loc"], c_loc["python_loc"]),
        "loc_subsystems": sub_cmp,
        "loc_targets": target_cmp,
        "missing_api": missing,
        "contract_ok": len(missing) == 0,
    }


def render_markdown(cmp_data: dict[str, Any]) -> str:
    lines: list[str] = []
    bm = cmp_data["baseline_meta"]
    cm = cmp_data["current_meta"]
    lines.append(f"# FoM v0.6 Baseline Comparison ({bm.get('git_head')} -> {cm.get('git_head')})")
    lines.append("")
    lines.append("## 1. Microbenchmarks (median ms/op)")
    lines.append("| Metric | Baseline (ms) | Current (ms) | Speedup | Delta |")
    lines.append("|---|---:|---:|---:|---:|")
    for key, row in cmp_data["benchmarks"].items():
        lines.append(
            f"| `{key}` | {row['baseline_median_ms']:.4f} | {row['current_median_ms']:.4f} "
            f"| {row['speedup_x']:.2f}x | {row['delta_pct']:+.1f}% |"
        )

    lines.append("")
    lines.append("## 2. LOC Summary")
    tot = cmp_data["loc_total"]
    py = cmp_data["loc_python"]
    lines.append(f"- **Total non-test LOC**: {tot['baseline']} -> {tot['current']} ({tot['delta']:+d}, {tot['delta_pct']:+.1f}%)")
    lines.append(f"- **Python LOC**: {py['baseline']} -> {py['current']} ({py['delta']:+d}, {py['delta_pct']:+.1f}%)")
    lines.append("")
    lines.append("### Subsystems")
    lines.append("| Subsystem | Baseline | Current | Delta | Delta % |")
    lines.append("|---|---:|---:|---:|---:|")
    for name, row in cmp_data["loc_subsystems"].items():
        lines.append(f"| `{name}` | {row['baseline']} | {row['current']} | {row['delta']:+d} | {row['delta_pct']:+.1f}% |")

    lines.append("")
    lines.append("### Target Files")
    lines.append("| File | Baseline | Current | Delta | Delta % |")
    lines.append("|---|---:|---:|---:|---:|")
    for name, row in cmp_data["loc_targets"].items():
        lines.append(f"| `{name}` | {row['baseline']} | {row['current']} | {row['delta']:+d} | {row['delta_pct']:+.1f}% |")

    lines.append("")
    lines.append("## 3. Public API Contract Check")
    missing = cmp_data["missing_api"]
    if not missing:
        lines.append("- **PASS**: 0 missing public functions, classes, methods, properties, or CLI subcommands.")
    else:
        lines.append(f"- **FAIL**: {len(missing)} missing public API items:")
        for item in missing:
            lines.append(f"  - [{item['kind']}] `{item['target']}` — {item['detail']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="FoM v0.6 baseline & API contract sentinel")
    parser.add_argument("--save-baseline", action="store_true", help="Write baseline JSON")
    parser.add_argument("--compare", action="store_true", help="Compare current state to baseline JSON")
    parser.add_argument("--json", action="store_true", help="Output JSON format")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE, help="Baseline JSON path")
    args = parser.parse_args(argv)

    if not args.save_baseline and not args.compare:
        parser.error("Specify --save-baseline and/or --compare")

    baseline_path: Path = args.baseline
    current = collect_all()

    if args.save_baseline:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not args.compare:
            print(f"Saved baseline to {baseline_path}")
            return 0

    if args.compare:
        if not baseline_path.is_file():
            print(f"Baseline file not found: {baseline_path}", file=sys.stderr)
            return 2
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        cmp_data = build_comparison(baseline, current)
        if args.json:
            print(json.dumps(cmp_data, ensure_ascii=False, indent=2))
        else:
            print(render_markdown(cmp_data))
        return 0 if cmp_data["contract_ok"] else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
