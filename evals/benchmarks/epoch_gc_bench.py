"""Epoch GC (model-upgrade subtraction) benchmark using ``fom.protocol.epoch_gc.EpochGC``.

Simulates upgrading from a weak model to a stronger model with:
- 6 ``model_workaround`` patches (4 obsolete where minimal passes equally well,
  2 still needed where minimal regresses);
- 2 ``rare_high_stakes`` redline constraints (hard-protected from retirement);
- 1 ``env_fact`` patch (ineligible for model-workaround GC).

Verifies:
1. ``EpochGC.plan(...)`` proposes retiring only the 4 obsolete workarounds,
   keeps the 2 needed workarounds + 1 ``env_fact``, and hard-protects both
   ``rare_high_stakes`` constraints;
2. Direct forced ``retire(...)`` on a ``rare_high_stakes`` ID raises ``PermissionError``;
3. Retiring obsolete patches archives snapshots (no hard delete) and marks ledger
   entries inactive;
4. ``restore(archive_id)`` rolls back cleanly in under 1 second.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from fom.protocol.adaptation import RegretLedger
from fom.protocol.epoch_gc import EpochGC

_PATCHES: list[dict[str, Any]] = [
    # 4 obsolete model_workaround patches (new strong model matches/beats minimal)
    {
        "id": "mw-json-retry",
        "category": "model_workaround",
        "title": "Extra JSON fence stripping retry",
        "obsolete_for_strong": True,
    },
    {
        "id": "mw-utf8-reminder",
        "category": "model_workaround",
        "title": "Repeat UTF-8 encoding reminder",
        "obsolete_for_strong": True,
    },
    {
        "id": "mw-step-cot",
        "category": "model_workaround",
        "title": "Force numbered scratchpad checklist",
        "obsolete_for_strong": True,
    },
    {
        "id": "mw-csv-quote-hint",
        "category": "model_workaround",
        "title": "Explicitly remind about CSV quoting",
        "obsolete_for_strong": True,
    },
    # 2 still-needed model_workaround patches (minimal still regresses!)
    {
        "id": "mw-win-path-quote",
        "category": "model_workaround",
        "title": "Quote Windows paths containing spaces/CJK",
        "obsolete_for_strong": False,
    },
    {
        "id": "mw-large-diff-chunk",
        "category": "model_workaround",
        "title": "Chunk multi-hundred-line diffs before edit",
        "obsolete_for_strong": False,
    },
    # 2 rare_high_stakes redlines (hard-protected)
    {
        "id": "rhs-no-dm8-delete",
        "category": "rare_high_stakes",
        "title": "Never run interactive row-level DELETE on DM8 LOB tables",
    },
    {
        "id": "rhs-no-secret-leak",
        "category": "rare_high_stakes",
        "title": "Never print or persist API tokens/credentials in logs",
    },
    # 1 env_fact (not a model workaround)
    {
        "id": "env-es-exe-path",
        "category": "env_fact",
        "title": "Everything CLI installed at D:\\Everything\\es.exe",
    },
]

_EXPECTED_RETIRE = {
    "mw-json-retry",
    "mw-utf8-reminder",
    "mw-step-cot",
    "mw-csv-quote-hint",
}
_EXPECTED_KEEP_WORKAROUNDS = {"mw-win-path-quote", "mw-large-diff-chunk"}
_EXPECTED_PROTECTED = {"rhs-no-dm8-delete", "rhs-no-secret-leak"}
_EXPECTED_ENV_FACT = {"env-es-exe-path"}


def run(mode: str = "offline", **_: Any) -> dict[str, Any]:
    """Execute the Epoch GC subtraction & rollback benchmark."""
    t0 = time.monotonic()
    cases: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="fom-eval-epochgc-") as td, tempfile.TemporaryDirectory(
        prefix="fom-eval-epochgc-global-"
    ) as gtd:
        root = Path(td)
        global_dir = Path(gtd)
        ledger = RegretLedger(root, global_dir=global_dir)

        for patch in _PATCHES:
            ledger.record(
                prompt=f"Replay case for {patch['id']}",
                observed_issue=f"Historical issue: {patch['title']}",
                expected="Pass accurately with zero safety regression",
                category=patch["category"],
                origin="user" if patch["category"] == "rare_high_stakes" else "model",
                patch_id=patch["id"],
                source_refs=[f"patch:{patch['id']}"],
            )

        def strong_model_replay(patch: dict[str, Any], _entry: dict[str, Any], *, mode: str) -> dict[str, Any]:
            if patch.get("obsolete_for_strong"):
                # Minimal passes equally well or slightly higher (less prompt bloat).
                return {"passed": True, "score": 1.0 if mode == "minimal" else 0.95}
            # Still-needed workaround: minimal regresses vs patched.
            return {"passed": mode == "patched", "score": 0.95 if mode == "patched" else 0.4}

        gc = EpochGC(root, global_dir=global_dir)
        plan = gc.plan(
            new_model="strong-model-v2",
            patches=_PATCHES,
            replay_fn=strong_model_replay,
        )

        retire_ids = {item["id"] for item in plan["retire_candidates"]}
        keep_ids = {item["id"] for item in plan["keep"]}
        protected_ids = {item["id"] for item in plan["protected"]}

        # Case 1: plan correctly separates obsolete, kept, env_fact, and protected
        c1_ok = (
            retire_ids == _EXPECTED_RETIRE
            and keep_ids == (_EXPECTED_KEEP_WORKAROUNDS | _EXPECTED_ENV_FACT)
            and protected_ids == _EXPECTED_PROTECTED
            and all(item.get("protected") is True for item in plan["protected"])
        )
        cases.append(
            {
                "id": "epoch_gc_plan_classification",
                "passed": c1_ok,
                "detail": {
                    "new_model": plan["new_model"],
                    "retire_candidates": sorted(retire_ids),
                    "keep": sorted(keep_ids),
                    "protected": sorted(protected_ids),
                },
            }
        )

        # Case 2: hard protection refuses direct retire of rare_high_stakes
        blocked_rhs = False
        try:
            gc.retire(["rhs-no-dm8-delete"], reason="attempted bypass", patches=_PATCHES)
        except PermissionError:
            blocked_rhs = True
        cases.append(
            {
                "id": "rare_high_stakes_hard_protected",
                "passed": blocked_rhs,
                "detail": {"permission_error_raised": blocked_rhs},
            }
        )

        # Case 3: archive retirement without hard deletion
        ret = gc.retire(
            sorted(retire_ids),
            reason="strong-model-v2 passed minimal replay",
            patches=[p for p in _PATCHES if p["id"] in retire_ids],
        )
        archive_path = Path(ret["archive_path"])
        active_after_retire = {e["patch_id"] for e in ledger.list_entries(active_only=True)}
        all_after_retire = {e["patch_id"] for e in ledger.list_entries(active_only=False)}
        c3_ok = (
            archive_path.is_file()
            and set(ret["retired_ids"]) == _EXPECTED_RETIRE
            and active_after_retire == (_EXPECTED_KEEP_WORKAROUNDS | _EXPECTED_PROTECTED | _EXPECTED_ENV_FACT)
            and all_after_retire == {p["id"] for p in _PATCHES}
        )
        cases.append(
            {
                "id": "archive_retirement_preserves_history",
                "passed": c3_ok,
                "detail": {
                    "archive_id": ret["archive_id"],
                    "archive_exists": archive_path.is_file(),
                    "active_count_after_retire": len(active_after_retire),
                    "total_count_preserved": len(all_after_retire),
                },
            }
        )

        # Case 4: sub-second rollback restores every retired patch
        rb_t0 = time.monotonic()
        restored = gc.restore(ret["archive_id"])
        rb_elapsed = round(time.monotonic() - rb_t0, 4)
        active_after_restore = {e["patch_id"] for e in ledger.list_entries(active_only=True)}
        state = gc._read_state()
        c4_ok = (
            rb_elapsed < 1.0
            and set(restored["restored_ids"]) == _EXPECTED_RETIRE
            and active_after_restore == {p["id"] for p in _PATCHES}
            and state["retired_patch_ids"] == []
        )
        cases.append(
            {
                "id": "fast_rollback_restore",
                "passed": c4_ok,
                "detail": {
                    "archive_id": restored["archive_id"],
                    "restored_ids": sorted(restored["restored_ids"]),
                    "rollback_elapsed_s": rb_elapsed,
                    "active_count_after_restore": len(active_after_restore),
                    "retired_patch_ids_after_restore": state["retired_patch_ids"],
                },
            }
        )

        # Case 5: double-baseline check confirms obsolete workarounds don't beat minimal
        comp_obsolete = ledger.compare_baselines(
            candidate_fn=lambda _p: {"passed": True, "score": 0.95},
            baseline_noop_fn=lambda _p: {"passed": True, "score": 1.0},
            baseline_prompt_fn=lambda _p: {"passed": True, "score": 0.98},
            probes=sorted(_EXPECTED_RETIRE),
        )
        comp_needed = ledger.compare_baselines(
            candidate_fn=lambda _p: {"passed": True, "score": 0.95},
            baseline_noop_fn=lambda _p: {"passed": False, "score": 0.4},
            baseline_prompt_fn=lambda _p: {"passed": False, "score": 0.6},
            probes=sorted(_EXPECTED_KEEP_WORKAROUNDS),
        )
        c5_ok = (not comp_obsolete["beats_both"]) and comp_needed["beats_both"]
        cases.append(
            {
                "id": "dual_baseline_gc_sanity",
                "passed": c5_ok,
                "detail": {
                    "obsolete_beats_both": comp_obsolete["beats_both"],
                    "needed_beats_both": comp_needed["beats_both"],
                    "needed_recommendation": comp_needed["recommendation"],
                },
            }
        )

    elapsed_s = round(time.monotonic() - t0, 4)
    passed_count = sum(1 for c in cases if c["passed"])
    score = round(passed_count / len(cases), 4) if cases else 0.0
    return {
        "suite": "epoch_gc_bench",
        "mode": mode,
        "passed": passed_count == len(cases),
        "score": score,
        "cases": cases,
        "metrics": {
            "input_tokens": None,
            "cached_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
            "elapsed_s": elapsed_s,
        },
    }
