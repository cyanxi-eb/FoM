"""Epoch Garbage Collection for retiring obsolete model workarounds (Track C / v0.8).

- Only ``category == "model_workaround"`` patches are eligible for retirement.
- ``category == "rare_high_stakes"`` patches are hard-protected.
- Retirement archives snapshots instead of hard-deleting; ``restore`` rolls back.
- In v0.8, ``discover_live_patches``, ``audit_workspace``, and
  ``retire(..., apply_live=True)`` / ``restore(...)`` operate across live workspace
  assets: ``lab``, ``memory``, ``skill``, ``reflex``, and ``reranker``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fom import catalog as _catalog
from fom.protocol.adaptation import CATEGORIES, RegretLedger, _normalize_probe_result
from fom.protocol.memory import LayeredMemory, global_home
from fom.protocol.skills import _parse_frontmatter
from fom.runtime.db import atomic_write_json, read_json, reset_init_cache

_ARCHIVE_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
_VALID_CATEGORIES = frozenset(CATEGORIES)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text (preserving exact line endings) via temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(text.encode("utf-8"))
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _is_strictly_inside(target: Path, base: Path) -> bool:
    """Return True iff resolved *target* is strictly within resolved *base*."""
    base_res = base.resolve()
    target_res = target.resolve()
    try:
        return target_res.is_relative_to(base_res) and target_res != base_res
    except ValueError:
        return False


def _load_reflexes_doc(path: Path) -> tuple[Any, list[dict[str, Any]]]:
    """Load ``reflexes.json`` supporting both ``{"reflexes": [...]}`` and bare lists."""
    data = read_json(path, None)
    if isinstance(data, list):
        return data, [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        items = data.get("reflexes")
        if isinstance(items, list):
            return data, [r for r in items if isinstance(r, dict)]
    return None, []


def _set_reflex_enabled(path: Path, raw_id: str, enabled: bool) -> bool:
    """Set ``enabled`` for reflex *raw_id* in *path* atomically. Returns True if found."""
    if not path.is_file():
        return False
    doc, items = _load_reflexes_doc(path)
    if doc is None:
        return False
    found = False
    for rec in items:
        if str(rec.get("id") or "").strip() == raw_id:
            rec["enabled"] = bool(enabled)
            found = True
    if found:
        atomic_write_json(path, doc, indent=2)
    return found


def _set_reranker_enabled(path: Path, enabled: bool) -> bool:
    """Set ``enabled`` in ``reranker.json`` atomically. Returns True if updated."""
    if not path.is_file():
        return False
    data = read_json(path, None)
    if not isinstance(data, dict):
        return False
    data["enabled"] = bool(enabled)
    atomic_write_json(path, data, indent=2)
    return True


def _backup_sqlite(src_path: Path, dst_path: Path) -> None:
    """Create a WAL-consistent snapshot of *src_path* at *dst_path*."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_path), timeout=10.0)
    try:
        dst_conn = sqlite3.connect(str(dst_path), timeout=10.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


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

    def _catalog_db_path(self) -> Path:
        return self.root / ".fom" / "catalog.db"

    def _skills_dir(self) -> Path:
        return self.root / ".fom" / "skills"

    def _reflexes_path(self) -> Path:
        return self.root / ".fom" / "adaptation" / "reflexes.json"

    def _reranker_path(self) -> Path:
        return self.root / ".fom" / "adaptation" / "reranker.json"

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
        atomic_write_json(path, data, indent=2)

    def _locate_skill_file(self, skill_name: str) -> Path | None:
        """Find a ``SKILL.md`` strictly under ``<root>/.fom/skills`` matching *skill_name*."""
        skills_dir = self._skills_dir()
        if not skills_dir.is_dir():
            return None
        skills_res = skills_dir.resolve()
        for md_path in sorted(skills_dir.rglob("SKILL.md")):
            if not _is_strictly_inside(md_path, skills_res):
                continue
            try:
                raw = md_path.read_text(encoding="utf-8-sig")
            except OSError:
                continue
            meta, _body = _parse_frontmatter(raw)
            default_name = md_path.parent.name if md_path.parent != skills_dir else md_path.stem
            name = str(meta.get("name") or default_name).strip()
            if name == skill_name:
                return md_path.resolve()
        return None

    def _validate_skill_rel_path(self, rel_path: Any) -> Path:
        """Validate that a backup's ``rel_path`` resolves strictly inside ``.fom/skills``."""
        raw = str(rel_path or "").strip()
        if not raw or "\x00" in raw:
            raise ValueError(f"invalid skill rel_path: {rel_path!r}")
        rel = Path(raw)
        if rel.is_absolute():
            raise ValueError(f"invalid skill rel_path (absolute path forbidden): {rel_path!r}")
        skills_res = self._skills_dir().resolve()
        target = (self.root / rel).resolve()
        try:
            inside = target.is_relative_to(skills_res) and target != skills_res
        except ValueError:
            inside = False
        if not inside:
            raise ValueError(f"skill path escapes .fom/skills: {rel_path!r}")
        return target

    def discover_live_patches(self) -> list[dict[str, Any]]:
        """Scan live workspace patches across lab, memory, skill, reflex, and reranker."""
        patches: list[dict[str, Any]] = []
        catalog_db = self._catalog_db_path()

        # 1. Applied catalog lab items
        if catalog_db.is_file():
            with _catalog._connect(self.root) as conn:
                rows = conn.execute(
                    "SELECT id, kind, target, title, status, origin, evidence, spec, created_at, updated_at "
                    "FROM lab_items WHERE status='applied' ORDER BY id"
                ).fetchall()
            for row in rows:
                try:
                    spec = json.loads(row["spec"] or "{}")
                    if not isinstance(spec, dict):
                        spec = {}
                except json.JSONDecodeError:
                    spec = {}
                try:
                    evidence = json.loads(row["evidence"] or "[]")
                    if not isinstance(evidence, list):
                        evidence = []
                except json.JSONDecodeError:
                    evidence = []
                kind = str(row["kind"] or "")
                origin = str(row["origin"] or "")
                raw_cat = str(spec.get("category") or "").strip()
                if raw_cat in _VALID_CATEGORIES:
                    category = raw_cat
                elif origin == "model" and kind == "tool_note":
                    category = "model_workaround"
                elif origin == "user":
                    category = "env_fact"
                else:
                    category = "env_fact"
                pid = f"lab:{row['id']}"
                patches.append(
                    {
                        "id": pid,
                        "asset_type": "lab",
                        "category": category,
                        "title": str(row["title"] or row["target"] or pid),
                        "origin": origin,
                        "source_ref": f"catalog:lab_items:{row['id']}",
                        "meta": {
                            "kind": kind,
                            "target": str(row["target"] or ""),
                            "spec": spec,
                            "evidence": evidence,
                        },
                    }
                )

        # 2. Active LayeredMemory project/global items
        ledger = RegretLedger(self.root, global_dir=self.global_dir)
        active_ledger_cats: dict[str, str] = {}
        for entry in ledger.list_entries(active_only=True):
            lpid = str(entry.get("patch_id") or "").strip()
            if not lpid:
                continue
            cat = str(entry.get("category") or "").strip()
            if active_ledger_cats.get(lpid) == "rare_high_stakes":
                continue
            if cat in _VALID_CATEGORIES:
                active_ledger_cats[lpid] = cat
        all_ledger_rhs = {
            str(e.get("patch_id")).strip()
            for e in ledger.list_entries(active_only=False)
            if e.get("category") == "rare_high_stakes" and e.get("patch_id")
        }

        has_global_db = (self.global_dir / "global.sqlite3").is_file()
        has_catalog_db = catalog_db.is_file()
        if has_global_db or has_catalog_db:
            mem = LayeredMemory(self.root, global_dir=self.global_dir)
            try:
                candidates: list[dict[str, Any]] = []
                if has_global_db:
                    for sc in ("user", "device"):
                        for item in mem.search_all("", scope=sc, limit=1000):
                            if item.get("kind") != "device_fact":
                                candidates.append(item)
                if has_catalog_db:
                    for sc in ("project", "session", "task"):
                        candidates.extend(mem.search_all("", scope=sc, limit=1000))
            finally:
                mem.close()

            seen_mem_ids: set[str] = set()
            for item in candidates:
                mid = str(item.get("id") or "").strip()
                if not mid or mid in seen_mem_ids or not item.get("enabled", True):
                    continue
                seen_mem_ids.add(mid)
                key = str(item.get("key") or "")
                is_rhs_prefix = key.startswith("rhs:")
                is_wa_prefix = key.startswith("workaround:")
                linked = mid in active_ledger_cats or mid in all_ledger_rhs
                if not (is_rhs_prefix or is_wa_prefix or linked):
                    continue
                if is_rhs_prefix or mid in all_ledger_rhs or active_ledger_cats.get(mid) == "rare_high_stakes":
                    category = "rare_high_stakes"
                elif is_wa_prefix:
                    category = "model_workaround"
                else:
                    category = active_ledger_cats.get(mid, "env_fact")
                title = key or str(item.get("content") or "")[:80]
                patches.append(
                    {
                        "id": mid,
                        "asset_type": "memory",
                        "category": category,
                        "title": title,
                        "origin": str(item.get("origin") or ""),
                        "source_ref": f"memory:{item.get('layer', '')}:{item.get('scope', '')}:{mid}",
                        "meta": {
                            "layer": item.get("layer", ""),
                            "scope": item.get("scope", ""),
                            "kind": item.get("kind", ""),
                            "key": key,
                            "content": item.get("content", ""),
                            "trust_level": item.get("trust_level"),
                            "tainted": bool(item.get("tainted", False)),
                        },
                    }
                )

        # 3. Project SKILL.md files
        skills_dir = self._skills_dir()
        if skills_dir.is_dir():
            skills_res = skills_dir.resolve()
            for md_path in sorted(skills_dir.rglob("SKILL.md")):
                if not _is_strictly_inside(md_path, skills_res):
                    continue
                try:
                    raw = md_path.read_text(encoding="utf-8-sig")
                except OSError:
                    continue
                meta, _body = _parse_frontmatter(raw)
                default_name = md_path.parent.name if md_path.parent != skills_dir else md_path.stem
                name = str(meta.get("name") or default_name).strip()
                desc = str(meta.get("description") or "").strip()
                raw_cat = str(meta.get("category") or "").strip()
                category = raw_cat if raw_cat in ("model_workaround", "rare_high_stakes") else "env_fact"
                resolved_md = md_path.resolve()
                rel_path = resolved_md.relative_to(self.root).as_posix()
                patches.append(
                    {
                        "id": f"skill:{name}",
                        "asset_type": "skill",
                        "category": category,
                        "title": desc or name,
                        "origin": str(meta.get("origin") or "user"),
                        "source_ref": rel_path,
                        "path": str(resolved_md),
                        "meta": {
                            "name": name,
                            "description": desc,
                            "path": str(resolved_md),
                            "rel_path": rel_path,
                            "frontmatter": meta,
                        },
                    }
                )

        # 4. Active declarative reflexes
        reflexes_path = self._reflexes_path()
        if reflexes_path.is_file():
            _doc, items = _load_reflexes_doc(reflexes_path)
            for rec in items:
                if rec.get("enabled") is not True:
                    continue
                rid = str(rec.get("id") or "").strip()
                if not rid:
                    continue
                raw_cat = str(rec.get("category") or "env_fact").strip()
                category = raw_cat if raw_cat in _VALID_CATEGORIES else "env_fact"
                origin = str(rec.get("origin") or "user").strip()
                title = str(
                    rec.get("title")
                    or rec.get("description")
                    or rec.get("message")
                    or rec.get("hint")
                    or rid
                )
                patches.append(
                    {
                        "id": f"reflex:{rid}",
                        "asset_type": "reflex",
                        "category": category,
                        "title": title,
                        "origin": origin,
                        "source_ref": f".fom/adaptation/reflexes.json#{rid}",
                        "meta": dict(rec),
                    }
                )

        # 5. Catalog 7-feature reranker overlay
        reranker_path = self._reranker_path()
        if reranker_path.is_file():
            data = read_json(reranker_path, None)
            if isinstance(data, dict) and data.get("enabled") is True:
                raw_cat = str(data.get("category") or "model_workaround").strip()
                category = raw_cat if raw_cat in _VALID_CATEGORIES else "model_workaround"
                patches.append(
                    {
                        "id": "reranker:catalog",
                        "asset_type": "reranker",
                        "category": category,
                        "title": "Catalog 7-feature reranker overlay",
                        "origin": str(data.get("origin") or "model"),
                        "source_ref": ".fom/adaptation/reranker.json",
                        "meta": {
                            "schema": data.get("schema"),
                            "trained_at": data.get("trained_at"),
                            "metrics": data.get("metrics") or {},
                        },
                    }
                )

        return patches

    def _default_workspace_replay(
        self,
        patch: dict[str, Any],
        entry: dict[str, Any],
        mode: str = "minimal",
    ) -> dict[str, Any]:
        """Conservative built-in replay using retrieval probes in a temp copy when available."""
        patch_meta = patch.get("meta") if isinstance(patch.get("meta"), dict) else {}
        spec = patch_meta.get("spec") if isinstance(patch_meta.get("spec"), dict) else {}
        probe_query = (
            entry.get("query")
            or patch.get("query")
            or patch_meta.get("query")
            or spec.get("query")
        )
        expected_tool = (
            entry.get("expected_tool")
            or patch.get("expected_tool")
            or patch_meta.get("expected_tool")
            or spec.get("expected_tool")
        )
        catalog_db = self._catalog_db_path()

        if probe_query and expected_tool and catalog_db.is_file():
            with tempfile.TemporaryDirectory(prefix="fom-epochgc-replay-") as td:
                tmp_root = Path(td)
                tmp_fom = tmp_root / ".fom"
                tmp_db = tmp_fom / "catalog.db"
                _backup_sqlite(catalog_db, tmp_db)

                src_cfg = self.root / ".fom" / "config.toml"
                if src_cfg.is_file():
                    shutil.copy2(src_cfg, tmp_fom / "config.toml")

                src_reranker = self._reranker_path()
                tmp_reranker = tmp_fom / "adaptation" / "reranker.json"
                if src_reranker.is_file():
                    tmp_reranker.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_reranker, tmp_reranker)

                try:
                    if mode == "minimal":
                        asset_type = patch.get("asset_type")
                        if asset_type == "lab":
                            try:
                                _catalog.rollback(
                                    tmp_root,
                                    patch["id"],
                                    force=True,
                                    origin="system",
                                    note="epoch_gc_replay",
                                )
                            except ValueError:
                                pass
                        elif asset_type == "reranker" and tmp_reranker.is_file():
                            _set_reranker_enabled(tmp_reranker, False)
                    _catalog._invalidate(tmp_root)
                    hits = _catalog.search_tools(tmp_root, str(probe_query), limit=5)
                finally:
                    _catalog._invalidate(tmp_root)
                    reset_init_cache(tmp_db)

            names = [str(h.get("name") or "") for h in hits]
            target_name = str(expected_tool)
            if target_name in names:
                rank = names.index(target_name) + 1
                return {"passed": True, "score": round(1.0 / rank, 4)}
            return {"passed": False, "score": 0.0}

        if mode == "minimal":
            if entry.get("minimal_ok") is True:
                return {"passed": True, "score": 0.5}
            return {"passed": True, "score": 0.4}
        return {"passed": True, "score": 0.5}

    def audit_workspace(
        self,
        new_model: str,
        replay_fn: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Discover live workspace patches and evaluate retirement candidates."""
        live_patches = self.discover_live_patches()
        fn = replay_fn if replay_fn is not None else self._default_workspace_replay
        result = self.plan(new_model, live_patches, replay_fn=fn)
        result["live_patch_count"] = len(live_patches)
        result["live_patches"] = live_patches
        return result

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
        *,
        apply_live: bool = False,
        allow_env_fact: bool = False,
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
        # Hard guard: refuse to retire rare_high_stakes entries across ledger, caller patches, and raw reflexes/live workspace.
        protected_hit = [
            e.get("patch_id") for e in related_entries if e.get("category") == "rare_high_stakes"
        ]
        if patches:
            for p in patches:
                pid = str(p.get("id") or p.get("patch_id") or "")
                if pid in ids and p.get("category") == "rare_high_stakes":
                    protected_hit.append(pid)

        live_patches = self.discover_live_patches()
        live_by_id = {p["id"]: p for p in live_patches}
        for pid in ids:
            lp = live_by_id.get(pid)
            if lp is not None and lp.get("category") == "rare_high_stakes":
                protected_hit.append(pid)

        # Also inspect raw reflexes.json (including disabled entries) so disabled redlines cannot be retired.
        reflex_path = self._reflexes_path()
        if reflex_path.is_file():
            try:
                raw_ref = json.loads(reflex_path.read_text(encoding="utf-8"))
                ref_items = raw_ref.get("reflexes", []) if isinstance(raw_ref, dict) else (raw_ref if isinstance(raw_ref, list) else [])
                for rec in ref_items:
                    if not isinstance(rec, dict):
                        continue
                    rid = str(rec.get("id") or "").strip()
                    full_id = f"reflex:{rid}" if rid else ""
                    if (full_id in ids or rid in ids) and rec.get("category") == "rare_high_stakes":
                        protected_hit.append(full_id or rid)
            except (OSError, json.JSONDecodeError):
                pass

        if protected_hit:
            raise PermissionError(
                f"Cannot retire protected rare_high_stakes patch(es): {sorted(set(protected_hit))}"
            )

        if apply_live and not allow_env_fact:
            env_hits = [
                pid for pid in ids
                if (live_by_id.get(pid) or {}).get("category") == "env_fact"
            ]
            if env_hits:
                raise ValueError(
                    f"Only model_workaround patches are eligible for live epoch GC; refusing env_fact: {sorted(set(env_hits))}"
                )

        snapshot: dict[str, Any] = {
            "archive_id": archive_id,
            "patch_ids": ids,
            "reason": str(reason or ""),
            "retired_at": now,
            "patches": list(patches or []),
            "ledger_entries": related_entries,
        }
        archive_path = self._archive_dir / f"{archive_id}.json"

        live_backups: list[dict[str, Any]] = []
        if apply_live:
            self._write_json(archive_path, snapshot)
            try:
                catalog_db = self._catalog_db_path()
                skills_dir = self._skills_dir()
                skills_res = skills_dir.resolve() if skills_dir.is_dir() else None
                for pid in ids:
                    if pid.startswith("lab:"):
                        if catalog_db.is_file() and pid in live_by_id:
                            _catalog.rollback(
                                self.root,
                                pid,
                                force=True,
                                origin="system",
                                note=f"epoch_gc:{archive_id}",
                            )
                            live_backups.append({"asset_type": "lab", "id": pid})
                    elif pid.startswith("mem:"):
                        if catalog_db.is_file():
                            should_disable = pid in live_by_id
                            if not should_disable:
                                mid_num = _catalog._parse_mem_ref(pid)
                                if mid_num is not None:
                                    with _catalog._connect(self.root) as conn:
                                        mrow = conn.execute(
                                            "SELECT enabled FROM memories WHERE id=?",
                                            (mid_num,),
                                        ).fetchone()
                                        should_disable = bool(mrow and mrow["enabled"])
                            if should_disable:
                                _catalog.set_memory_enabled(self.root, pid, False)
                                live_backups.append({"asset_type": "memory", "id": pid})
                    elif pid.startswith("skill:"):
                        skill_name = pid[len("skill:") :]
                        skill_path: Path | None = None
                        lp = live_by_id.get(pid)
                        if lp and lp.get("path"):
                            cand = Path(str(lp["path"])).resolve()
                            if skills_res is not None and _is_strictly_inside(cand, skills_res) and cand.is_file():
                                skill_path = cand
                        if skill_path is None:
                            skill_path = self._locate_skill_file(skill_name)
                        if skill_path is not None and skills_res is not None:
                            content = skill_path.read_text(encoding="utf-8")
                            rel_path = skill_path.relative_to(self.root).as_posix()
                            backup = {
                                "asset_type": "skill",
                                "id": pid,
                                "rel_path": rel_path,
                                "content": content,
                            }
                            live_backups.append(backup)
                            snapshot["live_backups"] = live_backups
                            self._write_json(archive_path, snapshot)
                            skill_path.unlink()
                            parent = skill_path.parent
                            if parent != skills_res and parent.parent == skills_res:
                                try:
                                    if not any(parent.iterdir()):
                                        parent.rmdir()
                                except OSError:
                                    pass
                    elif pid.startswith("reflex:"):
                        raw_id = pid[len("reflex:") :]
                        if _set_reflex_enabled(self._reflexes_path(), raw_id, False):
                            live_backups.append(
                                {"asset_type": "reflex", "id": pid, "raw_id": raw_id}
                            )
                    elif pid == "reranker:catalog":
                        reranker_path = self._reranker_path()
                        if reranker_path.is_file():
                            data = read_json(reranker_path, None)
                            if isinstance(data, dict) and data.get("enabled") is True:
                                _set_reranker_enabled(reranker_path, False)
                                _catalog._invalidate(self.root)
                                live_backups.append({"asset_type": "reranker", "id": pid})
            finally:
                snapshot["live_backups"] = live_backups
                self._write_json(archive_path, snapshot)
        else:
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

        result: dict[str, Any] = {
            "archive_id": archive_id,
            "archive_path": str(archive_path),
            "retired_ids": ids,
            "reason": str(reason or ""),
            "retired_at": now,
        }
        if apply_live:
            result["live_deactivated"] = [b["id"] for b in live_backups]
        return result

    def restore(self, archive_id: str) -> dict[str, Any]:
        """Restore archived patches (and any ``live_backups``) from ``archive_id``."""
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
        backups = [b for b in (snapshot.get("live_backups") or []) if isinstance(b, dict)]

        # Pre-validate all skill restore paths before modifying any state or files.
        validated_skill_paths: dict[int, Path] = {}
        for idx, b in enumerate(backups):
            if b.get("asset_type") == "skill":
                validated_skill_paths[idx] = self._validate_skill_rel_path(b.get("rel_path"))

        now = _now()

        ledger = RegretLedger(self.root, global_dir=self.global_dir)
        ledger.set_patch_active(ids, active=True, reason=f"epoch_gc restore {aid}")

        live_restored: list[str] = []
        catalog_db = self._catalog_db_path()
        for idx, b in enumerate(backups):
            atype = b.get("asset_type")
            bid = str(b.get("id") or "")
            if atype == "lab":
                if catalog_db.is_file():
                    _catalog.apply(self.root, bid)
                    live_restored.append(bid)
            elif atype == "memory":
                if catalog_db.is_file():
                    _catalog.set_memory_enabled(self.root, bid, True)
                    live_restored.append(bid)
            elif atype == "skill":
                target_path = validated_skill_paths[idx]
                _atomic_write_text(target_path, str(b.get("content") or ""))
                live_restored.append(bid)
            elif atype == "reflex":
                raw_id = str(b.get("raw_id") or (bid[len("reflex:") :] if bid.startswith("reflex:") else bid))
                if _set_reflex_enabled(self._reflexes_path(), raw_id, True):
                    live_restored.append(bid)
            elif atype == "reranker":
                if _set_reranker_enabled(self._reranker_path(), True):
                    _catalog._invalidate(self.root)
                    live_restored.append(bid)

        state = self._read_state()
        state["retired_patch_ids"] = sorted(
            pid for pid in state["retired_patch_ids"] if pid not in set(ids)
        )
        for rec in state["archives"]:
            if rec.get("archive_id") == aid:
                rec["restored_at"] = now
        self._write_json(self._state_path, state)

        result: dict[str, Any] = {
            "archive_id": aid,
            "archive_path": str(archive_path),
            "restored_ids": ids,
            "restored_at": now,
        }
        if "live_backups" in snapshot:
            result["live_restored"] = live_restored
        return result
