"""Adaptation ledger and dual-baseline evaluation for FoM v0.5 (Track C)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fom.protocol.memory import LayeredMemory, global_home
from fom.protocol.trust import origin_to_level

CATEGORIES: tuple[str, ...] = ("model_workaround", "env_fact", "rare_high_stakes")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_probe_result(raw: Any) -> tuple[bool, float]:
    """Normalize a probe output into ``(passed, score)``."""
    if isinstance(raw, bool):
        return raw, 1.0 if raw else 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val > 0.0, val
    if isinstance(raw, dict):
        passed = bool(raw.get("passed", raw.get("ok", False)))
        if "score" in raw and isinstance(raw["score"], (int, float)):
            score = float(raw["score"])
        else:
            score = 1.0 if passed else 0.0
        return passed, score
    passed = bool(raw)
    return passed, 1.0 if passed else 0.0


class RegretLedger:
    """Append-only JSONL ledger of model regrets, corrections, and baselines."""

    def __init__(self, root: str | Path, global_dir: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.global_dir = (
            Path(global_dir).expanduser().resolve() if global_dir is not None else global_home()
        )
        self.ledger_path = self.root / ".fom" / "regret_ledger.jsonl"

    def _append(self, obj: dict[str, Any]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def _load_raw(self) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows

    def record(
        self,
        prompt: str,
        observed_issue: str,
        expected: str,
        category: str = "model_workaround",
        origin: str = "user",
        patch_id: str | None = None,
        source_refs: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Record a new regret/failure case in ``regret_ledger.jsonl``."""
        cat = str(category or "").strip()
        if cat not in CATEGORIES:
            raise ValueError(f"category must be one of: {', '.join(CATEGORIES)}")
        entry = {
            "event": "entry",
            "id": f"regret-{uuid.uuid4().hex[:10]}",
            "prompt": str(prompt),
            "observed_issue": str(observed_issue),
            "expected": str(expected),
            "category": cat,
            "origin": str(origin or "user"),
            "trust_level": int(origin_to_level(origin)),
            "patch_id": patch_id,
            "source_refs": list(source_refs or []),
            "active": True,
            "created_at": _now(),
        }
        self._append(entry)
        return dict(entry)

    def set_patch_active(self, patch_ids: Iterable[str], active: bool, reason: str = "") -> None:
        """Append a state transition event for entries linked to ``patch_ids``."""
        ids = [str(p) for p in patch_ids if str(p).strip()]
        if not ids:
            return
        self._append(
            {
                "event": "patch_status",
                "patch_ids": ids,
                "active": bool(active),
                "reason": str(reason or ""),
                "at": _now(),
            }
        )

    def list_entries(
        self, category: str | None = None, active_only: bool = True
    ) -> list[dict[str, Any]]:
        """List ledger entries with patch status transitions applied."""
        if category is not None and category not in CATEGORIES:
            raise ValueError(f"category must be one of: {', '.join(CATEGORIES)}")
        entries: dict[str, dict[str, Any]] = {}
        patch_active: dict[str, bool] = {}

        for row in self._load_raw():
            ev = row.get("event", "entry")
            if ev == "patch_status":
                is_active = bool(row.get("active", True))
                for pid in row.get("patch_ids") or []:
                    patch_active[str(pid)] = is_active
                continue
            eid = row.get("id")
            if eid:
                entries[str(eid)] = dict(row)

        out: list[dict[str, Any]] = []
        for entry in entries.values():
            pid = entry.get("patch_id")
            if pid is not None and str(pid) in patch_active:
                entry["active"] = patch_active[str(pid)]
            if active_only and not entry.get("active", True):
                continue
            if category is not None and entry.get("category") != category:
                continue
            out.append(entry)
        return out

    def record_explicit_correction(
        self,
        tool_or_target: str,
        correction: str,
        scope: str = "project",
        keywords: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Apply an N=1 explicit user correction in a narrow scope with provenance."""
        target = str(tool_or_target or "").strip()
        corr = str(correction or "").strip()
        if not target or not corr:
            raise ValueError("tool_or_target and correction must be non-empty")
        kw_list = [str(k).strip() for k in (keywords or []) if str(k).strip()]
        kw_note = f" [keywords: {', '.join(kw_list)}]" if kw_list else ""

        mem = LayeredMemory(self.root, global_dir=self.global_dir)
        stored = mem.remember(
            content=f"{target}: {corr}{kw_note}",
            scope=scope,
            kind="preference",
            key=f"correction:{target}",
            origin="user",
            source_refs=[f"correction:{target}"],
        )
        ledger_entry = self.record(
            prompt=f"correction for {target}",
            observed_issue=f"explicit user override on {target}",
            expected=corr,
            category="env_fact",
            origin="user",
            patch_id=stored["id"],
            source_refs=[f"correction:{target}"],
        )
        return {
            "id": ledger_entry["id"],
            "memory_id": stored["id"],
            "target": target,
            "correction": corr,
            "scope": scope,
            "keywords": kw_list,
            "origin": "user",
            "trust_level": int(origin_to_level("user")),
            "sample_count": 1,
            "why_this": (
                f"N=1 explicit user correction scoped strictly to {scope} "
                f"for target {target!r}"
            ),
        }

    def compare_baselines(
        self,
        candidate_fn: Callable[[Any], Any],
        baseline_noop_fn: Callable[[Any], Any],
        baseline_prompt_fn: Callable[[Any], Any],
        probes: Iterable[Any],
    ) -> dict[str, Any]:
        """Compare candidate adaptation against noop and single-prompt baselines."""
        probe_list = list(probes)
        if not probe_list:
            raise ValueError("probes must be non-empty")

        def run(fn: Callable[[Any], Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            per_probe: list[dict[str, Any]] = []
            passed_cnt = 0
            total_score = 0.0
            for idx, probe in enumerate(probe_list):
                passed, score = _normalize_probe_result(fn(probe))
                passed_cnt += int(passed)
                total_score += score
                per_probe.append({"index": idx, "passed": passed, "score": score})
            n = len(probe_list)
            summary = {
                "passed": passed_cnt,
                "total": n,
                "pass_rate": round(passed_cnt / n, 4),
                "avg_score": round(total_score / n, 4),
            }
            return summary, per_probe

        noop_sum, noop_det = run(baseline_noop_fn)
        prompt_sum, prompt_det = run(baseline_prompt_fn)
        cand_sum, cand_det = run(candidate_fn)

        delta_noop = round(cand_sum["avg_score"] - noop_sum["avg_score"], 4)
        delta_prompt = round(cand_sum["avg_score"] - prompt_sum["avg_score"], 4)
        beats_both = delta_noop > 0 and delta_prompt > 0

        if beats_both:
            recommendation = "adopt_candidate"
        elif prompt_sum["avg_score"] >= noop_sum["avg_score"] and prompt_sum["avg_score"] >= cand_sum["avg_score"]:
            recommendation = "keep_baseline_prompt"
        else:
            recommendation = "keep_noop"

        return {
            "probe_count": len(probe_list),
            "noop": noop_sum,
            "prompt": prompt_sum,
            "candidate": cand_sum,
            "delta_vs_noop": delta_noop,
            "delta_vs_prompt": delta_prompt,
            "beats_both": beats_both,
            "recommendation": recommendation,
            "details": {
                "noop": noop_det,
                "prompt": prompt_det,
                "candidate": cand_det,
            },
        }
