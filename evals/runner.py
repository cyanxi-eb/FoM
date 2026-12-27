"""Unified behavioral evaluation runner for FoM v0.5 (Track E).

Writes JSON reports conforming to ``docs/specs/orchestrator-evals.md`` §6 to
``evals/reports/<suite>-<timestamp>.json``. Missing token/cost metrics are
honestly preserved as ``None`` (JSON ``null``).

CLI usage::

    python -m evals.runner [--suite all|<name>] [--mode offline|live]
                           [--report-dir PATH] [--no-save]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from evals.benchmarks import (
    epoch_gc_bench,
    limb_evolution,
    model_spine,
    reconcile_hard,
    tool_scale,
    troubleshoot,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_DIR = REPO_ROOT / "evals" / "reports"

_SUITE_MODULES: dict[str, Callable[..., dict[str, Any]]] = {
    "reconcile_hard": reconcile_hard.run,
    "tool_scale": tool_scale.run,
    "troubleshoot": troubleshoot.run,
    "epoch_gc_bench": epoch_gc_bench.run,
}
_EXTENDED_MODULES: dict[str, Callable[..., dict[str, Any]]] = {
    "limb_evolution": limb_evolution.run,
    "model_spine": model_spine.run,
}
_ALL_SUITE_MODULES: dict[str, Callable[..., dict[str, Any]]] = {
    **_SUITE_MODULES,
    **_EXTENDED_MODULES,
}
SUITES: tuple[str, ...] = tuple(_SUITE_MODULES.keys())
EXTENDED_SUITES: tuple[str, ...] = tuple(_EXTENDED_MODULES.keys())
_METRIC_KEYS: tuple[str, ...] = (
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "cost_usd",
    "elapsed_s",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_timestamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_timestamp(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _normalize_metrics(raw: Any, fallback_elapsed_s: float) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    out: dict[str, Any] = {}
    for key in _METRIC_KEYS:
        val = src.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out[key] = val
        elif key == "elapsed_s":
            out[key] = round(float(fallback_elapsed_s), 4)
        else:
            # Missing usage/cost data must remain honest null, never fabricated 0.
            out[key] = None
    return out


def _normalize_report(
    suite: str,
    mode: str,
    raw: dict[str, Any],
    dt: datetime,
    elapsed_s: float,
) -> dict[str, Any]:
    cases_raw = raw.get("cases") or []
    cases: list[dict[str, Any]] = []
    for item in cases_raw:
        if not isinstance(item, dict):
            continue
        cases.append(
            {
                "id": str(item.get("id") or "unnamed"),
                "passed": bool(item.get("passed", False)),
                "detail": item.get("detail") if isinstance(item.get("detail"), dict) else {},
            }
        )
    if "score" in raw and isinstance(raw["score"], (int, float)) and not isinstance(raw["score"], bool):
        score = round(float(raw["score"]), 4)
    elif cases:
        score = round(sum(1 for c in cases if c["passed"]) / len(cases), 4)
    else:
        score = 0.0
    passed = bool(raw.get("passed", all(c["passed"] for c in cases) if cases else False))
    return {
        "suite": suite,
        "timestamp": _iso_timestamp(dt),
        "mode": str(raw.get("mode") or mode),
        "passed": passed,
        "score": score,
        "cases": cases,
        "metrics": _normalize_metrics(raw.get("metrics"), elapsed_s),
    }


def _write_report(report: dict[str, Any], report_dir: Path, dt: datetime) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{report['suite']}-{_file_timestamp(dt)}"
    target = report_dir / f"{stem}.json"
    idx = 1
    while target.exists():
        target = report_dir / f"{stem}-{idx}.json"
        idx += 1
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    target.write_text(payload, encoding="utf-8")
    return target


def run_suite(
    name: str,
    mode: str = "offline",
    *,
    report_dir: str | Path | None = None,
    save_report: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run a single named benchmark suite and optionally write its JSON report."""
    suite_name = str(name or "").strip()
    if suite_name not in _ALL_SUITE_MODULES:
        raise ValueError(
            f"Unknown eval suite {suite_name!r}; expected one of: {', '.join(_ALL_SUITE_MODULES)}"
        )
    if mode not in ("offline", "live"):
        raise ValueError(f"Unsupported eval mode {mode!r}; expected 'offline' or 'live'")

    fn = _ALL_SUITE_MODULES[suite_name]
    dt = _utc_now()
    t0 = time.monotonic()
    raw = fn(mode=mode, **kwargs)
    elapsed_s = time.monotonic() - t0
    report = _normalize_report(suite_name, mode, raw, dt, elapsed_s)

    if save_report:
        out_dir = Path(report_dir) if report_dir is not None else DEFAULT_REPORT_DIR
        saved_path = _write_report(report, out_dir, dt)
        return {**report, "report_path": str(saved_path)}
    return report


def run_all(
    mode: str = "offline",
    *,
    report_dir: str | Path | None = None,
    save_report: bool = True,
    include_extended: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run all registered benchmark suites and return an aggregated summary."""
    t0 = time.monotonic()
    reports: list[dict[str, Any]] = []
    selected = (*SUITES, *EXTENDED_SUITES) if include_extended else SUITES
    for suite_name in selected:
        reports.append(
            run_suite(
                suite_name,
                mode=mode,
                report_dir=report_dir,
                save_report=save_report,
                **kwargs,
            )
        )
    elapsed_s = round(time.monotonic() - t0, 4)
    all_passed = all(r["passed"] for r in reports)
    avg_score = round(sum(r["score"] for r in reports) / len(reports), 4) if reports else 0.0
    return {
        "mode": mode,
        "timestamp": _iso_timestamp(_utc_now()),
        "passed": all_passed,
        "suite_count": len(reports),
        "passed_suites": sum(1 for r in reports if r["passed"]),
        "avg_score": avg_score,
        "elapsed_s": elapsed_s,
        "suites": reports,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evals.runner",
        description="Run FoM behavioral eval suites and write §6 JSON reports.",
    )
    parser.add_argument(
        "--suite",
        default="all",
        choices=["all", "extended", *SUITES, *EXTENDED_SUITES],
        help="Suite name to execute (default: all; 'extended' includes v0.8 suites).",
    )
    parser.add_argument(
        "--mode",
        default="offline",
        choices=["offline", "live"],
        help="Execution mode (default: offline).",
    )
    parser.add_argument(
        "--report-dir",
        default=None,
        help="Directory for JSON reports (default: evals/reports/).",
    )
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="Run without writing JSON report files.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    save = not args.no_save
    if args.suite == "all":
        result = run_all(mode=args.mode, report_dir=args.report_dir, save_report=save)
    elif args.suite == "extended":
        result = run_all(
            mode=args.mode,
            report_dir=args.report_dir,
            save_report=save,
            include_extended=True,
        )
    else:
        result = run_suite(
            args.suite, mode=args.mode, report_dir=args.report_dir, save_report=save
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
