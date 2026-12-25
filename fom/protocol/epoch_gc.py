"""Epoch Garbage Collection for retiring obsolete model workarounds (Track C).

- Only ``category == "model_workaround"`` patches are eligible for retirement.
- ``category == "rare_high_stakes"`` patches are hard-protected.
- Retirement archives snapshots instead of hard-deleting; ``restore`` rolls back.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fom.protocol.adaptation import RegretLedger, _normalize_probe_result
from fom.protocol.memory import global_home


_ARCHIVE_ID_RE = re.compile(r"[A-Za-z0-9._-]+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class EpochGC:
    """Plans, archives, and restores model-workaround patch retirements."""

    def __init__(self, root: str | Path, global_dir: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.global_dir = (
            Path(global_dir).expanduser().resolve() if global_dir is not None else global_home()
        )
        self._base_dir = self.root / ".fom" / "epoch_gc"
        self._archive_dir = self._base_dir / "archives"
        self._state_path = self._base_dir / "state.json"

    def _read_state(self) -> dict[str, Any]:
        if not self._state_path.is_file():
            return {"retired_patch_ids": [], "archives": []}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("retired_patch_ids", [])
                data.setdefault("archives", [])
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {"retired_patch_ids": [], "archives": []}

    def _write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def plan(
        self,
        new_model: str,
        patches: list[dict[str, Any]],
        replay_fn: Callable[..., Any],
    ) -> dict[str, Any]:
        """Evaluate patches against Regret Ledger cases for ``new_model``."""
        ledger = RegretLedger(self.root, global_dir=self.global_dir)
        all_entries = ledger.list_entries(active_only=True)

        retire_candidates: list[dict[str, Any]] = []
        keep: list[dict[str, Any]] = []
        protected: list[dict[str, Any]] = []

        for patch in patches:
            cat = str(patch.get("category") or "")
            pid = str(patch.get("id") or patch.get("patch_id") or "")
            if cat == "rare_high_stakes":
                protected.append(
                    {
                        "id": pid,
                        "category": cat,
                        "protected": True,
                        "reason": "rare_high_stakes patches are hard-protected from epoch GC",
                        "patch": patch,
                    }
                )
                continue
            if cat != "model_workaround":
                keep.append(
                    {
                        "id": pid,
                        "category": cat,
                        "reason": f"category {cat!r} is not eligible for epoch GC",
                        "patch": patch,
                    }
                )
                continue

            linked = [e for e in all_entries if pid and e.get("patch_id") == pid]
            cases = linked or [e for e in all_entries if e.get("category") == "model_workaround"]
            if not cases:
                keep.append(
                    {
                        "id": pid,
                        "category": cat,
                        "reason": "no replay cases found in regret ledger",
                        "patch": patch,
                    }
                )
                continue

            regressed = False
            case_results: list[dict[str, Any]] = []
            for entry in cases:
                min_pass, min_score = _normalize_probe_result(
                    replay_fn(patch, entry, mode="minimal")
                )
                pat_pass, pat_score = _normalize_probe_result(
                    replay_fn(patch, entry, mode="patched")
                )
                ok = min_score >= pat_score and not (pat_pass and not min_pass)
                if not ok:
                    regressed = True
                case_results.append(
                    {
                        "entry_id": entry.get("id"),
                        "minimal": {"passed": min_pass, "score": min_score},
                        "patched": {"passed": pat_pass, "score": pat_score},
                        "safe_to_retire": ok,
                    }
                )

            summary = {
                "id": pid,
                "category": cat,
                "cases": case_results,
                "patch": patch,
            }
            if regressed:
                summary["reason"] = "minimal regressed relative to patched on at least one case"
                keep.append(summary)
            else:
                summary["reason"] = "minimal matched or outperformed patched across all cases"
                retire_candidates.append(summary)

        return {
            "new_model": str(new_model),
            "retire_candidates": retire_candidates,
            "keep": keep,
            "protected": protected,
        }

    def retire(
        self,
        patch_ids: list[str],
        reason: str = "",
        patches: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Archive and deactivate ``patch_ids`` without hard deletion."""
        ids = [str(p).strip() for p in patch_ids if str(p).strip()]
        if not ids:
            raise ValueError("patch_ids must be non-empty")

        now = _now()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        archive_id = f"gc-{stamp}-{uuid.uuid4().hex[:6]}"

        ledger = RegretLedger(self.root, global_dir=self.global_dir)
        related_entries = [
            e for e in ledger.list_entries(active_only=False) if e.get("patch_id") in ids
        ]
        # Hard guard: refuse to retire rare_high_stakes entries even if passed directly.
        protected_hit = [
            e.get("patch_id") for e in related_entries if e.get("category") == "rare_high_stakes"
        ]
        if patches:
            for p in patches:
                pid = str(p.get("id") or p.get("patch_id") or "")
                if pid in ids and p.get("category") == "rare_high_stakes":
                    protected_hit.append(pid)
        if protected_hit:
            raise PermissionError(
                f"Cannot retire protected rare_high_stakes patch(es): {sorted(set(protected_hit))}"
            )

        snapshot = {
            "archive_id": archive_id,
            "patch_ids": ids,
            "reason": str(reason or ""),
            "retired_at": now,
            "patches": list(patches or []),
            "ledger_entries": related_entries,
        }
        archive_path = self._archive_dir / f"{archive_id}.json"
        self._write_json(archive_path, snapshot)

        ledger.set_patch_active(ids, active=False, reason=f"epoch_gc retire {archive_id}: {reason}")

        state = self._read_state()
        retired_set = set(state["retired_patch_ids"])
        retired_set.update(ids)
        state["retired_patch_ids"] = sorted(retired_set)
        state["archives"].append(
            {
                "archive_id": archive_id,
                "patch_ids": ids,
                "reason": str(reason or ""),
                "retired_at": now,
                "restored_at": None,
                "archive_path": str(archive_path),
            }
        )
        self._write_json(self._state_path, state)

        return {
            "archive_id": archive_id,
            "archive_path": str(archive_path),
            "retired_ids": ids,
            "reason": str(reason or ""),
            "retired_at": now,
        }

    def restore(self, archive_id: str) -> dict[str, Any]:
        """Restore archived patches from ``archive_id``."""
        aid = str(archive_id or "").strip()
        if not aid or ".." in aid or not _ARCHIVE_ID_RE.fullmatch(aid):
            raise ValueError("invalid archive_id")
        archive_dir_resolved = self._archive_dir.resolve()
        archive_path = (self._archive_dir / f"{aid}.json").resolve()
        try:
            is_inside = archive_path.is_relative_to(archive_dir_resolved)
        except ValueError:
            is_inside = False
        if not is_inside or archive_path == archive_dir_resolved:
            raise ValueError("invalid archive_id")
        if not archive_path.is_file():
            raise FileNotFoundError(f"Unknown epoch GC archive: {aid!r}")
        snapshot = json.loads(archive_path.read_text(encoding="utf-8"))
        ids = [str(p) for p in snapshot.get("patch_ids", [])]
        now = _now()

        ledger = RegretLedger(self.root, global_dir=self.global_dir)
        ledger.set_patch_active(ids, active=True, reason=f"epoch_gc restore {aid}")

        state = self._read_state()
        state["retired_patch_ids"] = sorted(
            pid for pid in state["retired_patch_ids"] if pid not in set(ids)
        )
        for rec in state["archives"]:
            if rec.get("archive_id") == aid:
                rec["restored_at"] = now
        self._write_json(self._state_path, state)

        return {
            "archive_id": aid,
            "archive_path": str(archive_path),
            "restored_ids": ids,
            "restored_at": now,
        }
