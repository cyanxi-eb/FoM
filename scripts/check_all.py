"""One-shot quality gate for FoM v1.0.

Checks:
1. ``python -m unittest discover -s tests -t .`` (test count, failures, elapsed);
2. ``python -X utf8 scripts/demo.py`` (offline acceptance walkthrough);
3. Offline behavioral evals (all 4 suites; reports saved to temp dir unless
   ``--save-report`` is specified);
4. ``fom/`` top-level ``.py`` count is strictly 16 (protects ``selfmod`` whitelist);
5. ``docs_consistency`` (single version source ``fom.__version__`` == ``fom --version``,
   every path in ``fom.selfmod.TRUST`` listed in ``AGENTS.md``, ``len(STATIC_TOOLS) == 5``,
   and top-level ``fom/*.py`` count == 16);
6. ``releases/`` is untouched in git status and ``releases/Desktop-0.4`` key
   artifacts are intact.

Usage::

    python scripts/check_all.py [--json] [--save-report]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXPECTED_FOM_TOP_PY = 16
REQUIRED_DESKTOP_04_ITEMS = (
    "FoM Desktop",
    "FoM-Desktop-Source.zip",
    "FoM-Desktop-Windows-x64.zip",
    "README-本轮更新.md",
    "real-window.png",
)

_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+([0-9.]+)s")
_FAIL_RE = re.compile(r"failures=(\d+)")
_ERR_RE = re.compile(r"errors=(\d+)")
_SKIP_RE = re.compile(r"skipped=(\d+)")


def _run_unittest() -> dict[str, Any]:
    t0 = time.monotonic()
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    elapsed_s = round(time.monotonic() - t0, 3)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    m_ran = _RAN_RE.search(combined)
    tests_run = int(m_ran.group(1)) if m_ran else 0
    m_fail = _FAIL_RE.search(combined)
    m_err = _ERR_RE.search(combined)
    m_skip = _SKIP_RE.search(combined)
    failures = int(m_fail.group(1)) if m_fail else 0
    errors = int(m_err.group(1)) if m_err else 0
    skipped = int(m_skip.group(1)) if m_skip else 0
    passed = proc.returncode == 0 and tests_run > 0 and failures == 0 and errors == 0
    tail = "\n".join(line for line in combined.splitlines()[-10:] if line.strip())
    return {
        "name": "unittest",
        "passed": passed,
        "exit_code": proc.returncode,
        "tests": tests_run,
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
        "elapsed_s": elapsed_s,
        "tail": tail,
    }


def _run_demo() -> dict[str, Any]:
    t0 = time.monotonic()
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "scripts/demo.py"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    elapsed_s = round(time.monotonic() - t0, 3)
    combined = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    pass_lines = sum(1 for line in combined.splitlines() if "PASS" in line)
    tail = "\n".join(line for line in combined.splitlines()[-6:] if line.strip())
    return {
        "name": "demo",
        "passed": proc.returncode == 0 and pass_lines >= 6,
        "exit_code": proc.returncode,
        "pass_lines": pass_lines,
        "elapsed_s": elapsed_s,
        "tail": tail,
    }


def _run_evals(*, save_report: bool) -> dict[str, Any]:
    from evals.runner import DEFAULT_REPORT_DIR, run_all

    t0 = time.monotonic()
    if save_report:
        res = run_all(mode="offline", report_dir=DEFAULT_REPORT_DIR, save_report=True)
        saved_to = str(DEFAULT_REPORT_DIR)
    else:
        with tempfile.TemporaryDirectory(prefix="fom-check-evals-") as td:
            res = run_all(mode="offline", report_dir=td, save_report=True)
        saved_to = None
    elapsed_s = round(time.monotonic() - t0, 3)
    suites_summary = [
        {
            "suite": s["suite"],
            "passed": s["passed"],
            "score": s["score"],
            "elapsed_s": s["metrics"]["elapsed_s"],
            "cases": len(s["cases"]),
            "report_path": s.get("report_path") if save_report else None,
        }
        for s in res["suites"]
    ]
    return {
        "name": "evals",
        "passed": bool(res["passed"]),
        "suite_count": res["suite_count"],
        "passed_suites": res["passed_suites"],
        "avg_score": res["avg_score"],
        "elapsed_s": elapsed_s,
        "saved_report_dir": saved_to,
        "suites": suites_summary,
    }


def _check_fom_top_level() -> dict[str, Any]:
    fom_dir = REPO_ROOT / "fom"
    py_files = sorted(p.name for p in fom_dir.glob("*.py") if p.is_file())
    count = len(py_files)
    return {
        "name": "fom_top_py_count",
        "passed": count == EXPECTED_FOM_TOP_PY,
        "expected": EXPECTED_FOM_TOP_PY,
        "actual": count,
        "files": py_files,
    }


def _check_releases_intact() -> dict[str, Any]:
    d04 = REPO_ROOT / "releases" / "Desktop-0.4"
    if os.environ.get("FOM_FORGE_VERIFY_COPY") == "1" and not d04.exists():
        # Candidate verification runs in a disposable source copy that deliberately
        # carries no historical release archives; repository packaging integrity is
        # checked by the real workspace gate, not by every candidate copy.
        return {
            "name": "releases_integrity",
            "passed": True,
            "skipped": True,
            "reason": "disposable candidate verification copy has no release archives",
            "git_clean": True,
            "git_changes": [],
            "desktop_04_exists": False,
            "missing_items": [],
            "empty_items": [],
        }
    git_proc = subprocess.run(
        ["git", "status", "--porcelain", "--", "releases"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    git_clean = git_proc.returncode == 0 and not git_proc.stdout.strip()
    git_changes = [line for line in git_proc.stdout.splitlines() if line.strip()]

    missing: list[str] = []
    empty: list[str] = []
    for item in REQUIRED_DESKTOP_04_ITEMS:
        p = d04 / item
        if not p.exists():
            missing.append(item)
        elif p.is_file() and p.stat().st_size == 0:
            empty.append(item)
        elif p.is_dir() and not any(p.iterdir()):
            empty.append(item)

    return {
        "name": "releases_integrity",
        "passed": git_clean and not missing and not empty,
        "git_clean": git_clean,
        "git_changes": git_changes,
        "desktop_04_exists": d04.is_dir(),
        "missing_items": missing,
        "empty_items": empty,
    }


def _check_docs_consistency() -> dict[str, Any]:
    import fom
    from fom import selfmod
    from fom.engine.tools import STATIC_TOOLS

    version = str(getattr(fom, "__version__", "") or "").strip()
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "fom", "--version"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    cli_version_out = (proc.stdout or "").strip()
    version_ok = bool(version) and proc.returncode == 0 and (version in cli_version_out)

    agents_path = REPO_ROOT / "AGENTS.md"
    agents_text = agents_path.read_text(encoding="utf-8") if agents_path.is_file() else ""
    missing_trust = [rel for rel in selfmod.TRUST if rel not in agents_text]
    trust_ok = len(missing_trust) == 0

    static_tools_count = len(STATIC_TOOLS)
    static_tools_ok = static_tools_count == 5

    fom_dir = REPO_ROOT / "fom"
    top_py_count = len([p for p in fom_dir.glob("*.py") if p.is_file()])
    top_py_ok = top_py_count == EXPECTED_FOM_TOP_PY

    return {
        "name": "docs_consistency",
        "passed": version_ok and trust_ok and static_tools_ok and top_py_ok,
        "version": version,
        "cli_version_output": cli_version_out,
        "version_ok": version_ok,
        "trust_total": len(selfmod.TRUST),
        "missing_trust_in_agents_md": missing_trust,
        "trust_ok": trust_ok,
        "static_tools_count": static_tools_count,
        "static_tools_ok": static_tools_ok,
        "fom_top_py_count": top_py_count,
        "top_py_ok": top_py_ok,
    }


def run_checks(*, save_report: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    checks = [
        _run_unittest(),
        _run_demo(),
        _run_evals(save_report=save_report),
        _check_fom_top_level(),
        _check_docs_consistency(),
        _check_releases_intact(),
    ]
    total_elapsed_s = round(time.monotonic() - t0, 3)
    passed = all(c["passed"] for c in checks)
    return {
        "passed": passed,
        "elapsed_s": total_elapsed_s,
        "checks": {c["name"]: c for c in checks},
    }


def _format_human(result: dict[str, Any]) -> str:
    lines = [
        f"FoM Quality Gate: {'PASS' if result['passed'] else 'FAIL'} ({result['elapsed_s']}s)"
    ]
    for name, info in result["checks"].items():
        mark = "PASS" if info["passed"] else "FAIL"
        extra = ""
        if name == "unittest":
            extra = f" ({info['tests']} tests, {info['failures']} fail, {info['errors']} err, {info['elapsed_s']}s)"
        elif name == "demo":
            extra = f" ({info['pass_lines']} PASS lines, {info['elapsed_s']}s)"
        elif name == "evals":
            extra = f" ({info['passed_suites']}/{info['suite_count']} suites, avg_score={info['avg_score']}, {info['elapsed_s']}s)"
        elif name == "fom_top_py_count":
            extra = f" ({info['actual']}/{info['expected']} .py files)"
        elif name == "docs_consistency":
            extra = (
                f" (v={info['version']}, trust_missing={len(info['missing_trust_in_agents_md'])}, "
                f"static_tools={info['static_tools_count']}, top_py={info['fom_top_py_count']})"
            )
        elif name == "releases_integrity":
            extra = f" (git_clean={info['git_clean']}, missing={info['missing_items']})"
        lines.append(f"  [{mark}] {name}{extra}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FoM v1.0 one-shot quality gate.")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print structured JSON summary to stdout.",
    )
    parser.add_argument(
        "--save-report",
        action="store_true",
        help="Persist offline eval JSON reports into evals/reports/.",
    )
    args = parser.parse_args(argv)
    result = run_checks(save_report=args.save_report)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_format_human(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
