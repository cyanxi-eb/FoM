"""Content-addressed workspace file checkpointing and side-effect journal."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import atomic_write_json as _db_atomic_write_json, now_iso as _now_iso, read_json

EXCLUDED_DIRS = frozenset(
    {".fom", ".git", "releases", "__pycache__", "node_modules", "dist", "build"}
)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CHUNK_SIZE = 65536


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _is_binary_bytes(data: bytes) -> bool:
    if b"\x00" in data[:8192]:
        return True
    try:
        data.decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    if not text or max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _atomic_write_json(dest: Path, obj: Any) -> None:
    _db_atomic_write_json(dest, obj, indent=2)


class CheckpointManager:
    """Content-addressed snapshot manager stored under `<root>/.fom/checkpoints/`."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.base_dir = self.root / ".fom" / "checkpoints"
        self.objects_dir = self.base_dir / "objects"
        self.snapshots_dir = self.base_dir / "snapshots"
        self.side_effects_path = self.base_dir / "side_effects.jsonl"
        self.stat_cache_path = self.base_dir / "stat_cache.json"

    def _ensure_dirs(self) -> None:
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)

    def _validate_cp_id(self, cp_id: str) -> str:
        if (
            not isinstance(cp_id, str)
            or not cp_id
            or not _SAFE_ID_RE.fullmatch(cp_id)
            or ".." in cp_id
        ):
            raise ValueError(f"Invalid checkpoint id: {cp_id!r}")
        return cp_id

    def _safe_rel_path(self, raw: str) -> Path:
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            raise ValueError(f"Invalid path: {raw!r}")
        p = Path(raw)
        if p.is_absolute():
            resolved = p.resolve(strict=False)
        else:
            resolved = (self.root / p).resolve(strict=False)
        if not resolved.is_relative_to(self.root):
            raise ValueError(f"Path escapes workspace root: {raw!r}")
        return resolved

    def _is_excluded(self, rel_path: Path) -> bool:
        return any(part in EXCLUDED_DIRS for part in rel_path.parts)

    def _iter_scope_files(self, scope_paths: list[str] | None = None) -> dict[str, Path]:
        """Return mapping of relative POSIX path -> resolved absolute Path."""
        files: dict[str, Path] = {}
        if scope_paths is None:
            targets = [self.root]
        else:
            targets = [self._safe_rel_path(p) for p in scope_paths]

        for target in targets:
            if target.is_symlink():
                continue
            if target.is_file():
                rel = target.relative_to(self.root)
                if not self._is_excluded(rel):
                    files[rel.as_posix()] = target
            elif target.is_dir():
                rel_dir = target.relative_to(self.root)
                if rel_dir.parts and self._is_excluded(rel_dir):
                    continue
                for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                    dirnames[:] = sorted(
                        d
                        for d in dirnames
                        if d not in EXCLUDED_DIRS and not (Path(dirpath) / d).is_symlink()
                    )
                    dp = Path(dirpath)
                    for name in sorted(filenames):
                        fp = dp / name
                        if fp.is_symlink():
                            continue
                        try:
                            rel = fp.resolve(strict=False).relative_to(self.root)
                        except ValueError:
                            continue
                        if self._is_excluded(rel):
                            continue
                        if fp.is_file():
                            files[rel.as_posix()] = fp
        return files

    def _load_stat_cache(self) -> dict[str, list[Any]]:
        raw = read_json(self.stat_cache_path, default={})
        if not isinstance(raw, dict):
            return {}
        out: dict[str, list[Any]] = {}
        for k, v in raw.items():
            if (
                isinstance(k, str)
                and isinstance(v, list)
                and len(v) == 3
                and isinstance(v[0], int)
                and isinstance(v[1], int)
                and isinstance(v[2], str)
                and v[2]
            ):
                out[k] = v
        return out

    def _store_object(self, src: Path) -> tuple[str, int]:
        data = src.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        obj_path = self.objects_dir / digest
        if not obj_path.is_file():
            _atomic_write_bytes(obj_path, data)
        return digest, len(data)

    def _store_object_cached(
        self,
        rel_posix: str,
        src: Path,
        old_cache: dict[str, list[Any]],
        new_cache: dict[str, list[Any]],
    ) -> tuple[str, int, bool]:
        """Store *src* reusing ``stat_cache`` when ``(mtime_ns, size)`` and object match.

        Returns ``(sha256, size, cache_hit)``.
        """
        st = src.stat()
        mtime_ns = st.st_mtime_ns
        size = st.st_size
        cached = old_cache.get(rel_posix)
        if (
            cached is not None
            and cached[0] == mtime_ns
            and cached[1] == size
            and (self.objects_dir / cached[2]).is_file()
        ):
            new_cache[rel_posix] = cached
            return cached[2], size, True
        digest, real_size = self._store_object(src)
        new_cache[rel_posix] = [mtime_ns, real_size, digest]
        return digest, real_size, False

    def _load_manifest(self, cp_id: str) -> dict[str, Any]:
        cid = self._validate_cp_id(cp_id)
        path = self.snapshots_dir / f"{cid}.json"
        if not path.is_file():
            raise FileNotFoundError(f"Checkpoint not found: {cid}")
        return json.loads(path.read_text(encoding="utf-8"))

    def snapshot(self, label: str, paths: list[str] | None = None) -> dict[str, Any]:
        """Create a content-addressed snapshot and return its summary."""
        self._ensure_dirs()
        norm_scope: list[str] | None = None
        if paths is not None:
            norm_scope = []
            for p in paths:
                resolved = self._safe_rel_path(p)
                rel = resolved.relative_to(self.root)
                if self._is_excluded(rel):
                    continue
                norm_scope.append(rel.as_posix() or ".")

        files = self._iter_scope_files(norm_scope)
        old_cache = self._load_stat_cache()
        new_cache: dict[str, list[Any]] = dict(old_cache) if norm_scope is not None else {}
        cache_dirty = False
        entries: dict[str, dict[str, Any]] = {}
        total_bytes = 0
        for rel_posix in sorted(files):
            digest, size, hit = self._store_object_cached(
                rel_posix, files[rel_posix], old_cache, new_cache
            )
            if not hit:
                cache_dirty = True
            entries[rel_posix] = {"sha256": digest, "size": size}
            total_bytes += size

        if cache_dirty or new_cache != old_cache:
            _db_atomic_write_json(self.stat_cache_path, new_cache, indent=None)

        cp_id = (
            datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        created_at = _now_iso()
        manifest = {
            "id": cp_id,
            "label": str(label),
            "created_at": created_at,
            "file_count": len(entries),
            "total_bytes": total_bytes,
            "paths": norm_scope,
            "files": entries,
        }
        _atomic_write_json(self.snapshots_dir / f"{cp_id}.json", manifest)
        return {
            "id": cp_id,
            "label": str(label),
            "created_at": created_at,
            "file_count": len(entries),
            "total_bytes": total_bytes,
        }

    def list_checkpoints(self) -> list[dict[str, Any]]:
        """List stored checkpoint summaries, newest first."""
        if not self.snapshots_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for path in self.snapshots_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or "id" not in data:
                continue
            items.append(
                {
                    "id": data["id"],
                    "label": data.get("label", ""),
                    "created_at": data.get("created_at", ""),
                    "file_count": data.get("file_count", len(data.get("files", {}))),
                    "total_bytes": data.get("total_bytes", 0),
                }
            )
        items.sort(key=lambda x: (str(x["created_at"]), str(x["id"])), reverse=True)
        return items

    def diff(self, cp_id: str) -> dict[str, Any]:
        """Compare current workspace files (within snapshot scope) against *cp_id*."""
        manifest = self._load_manifest(cp_id)
        snap_files: dict[str, dict[str, Any]] = manifest.get("files", {})
        current = self._iter_scope_files(manifest.get("paths"))

        added = sorted(rel for rel in current if rel not in snap_files)
        deleted = sorted(rel for rel in snap_files if rel not in current)
        modified: list[str] = []
        for rel in sorted(snap_files):
            if rel not in current:
                continue
            expected = snap_files[rel]
            cur_path = current[rel]
            try:
                cur_size = cur_path.stat().st_size
                if cur_size != expected.get("size"):
                    modified.append(rel)
                    continue
                if _sha256_file(cur_path) != expected.get("sha256"):
                    modified.append(rel)
            except OSError:
                modified.append(rel)
        return {
            "id": manifest["id"],
            "added": added,
            "modified": modified,
            "deleted": deleted,
        }

    def _read_object_bytes(self, expected_hash: str) -> bytes:
        obj_path = self.objects_dir / str(expected_hash)
        if not obj_path.is_file():
            raise FileNotFoundError(f"Checkpoint object missing: {expected_hash}")
        data = obj_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected_hash:
            raise ValueError(f"Checkpoint object corrupted: {expected_hash}")
        return data

    def diff_details(
        self,
        base_checkpoint_id: str,
        target_checkpoint_id: str | None = None,
        *,
        max_diff_bytes: int = 262_144,
    ) -> dict[str, Any]:
        """Compute per-file unified diffs between *base_checkpoint_id* and *target_checkpoint_id* (or current workspace)."""
        base_manifest = self._load_manifest(base_checkpoint_id)
        base_files: dict[str, dict[str, Any]] = base_manifest.get("files", {})

        target_manifest: dict[str, Any] | None = None
        target_files: dict[str, dict[str, Any]] = {}
        current_files: dict[str, Path] = {}
        if target_checkpoint_id is not None:
            target_manifest = self._load_manifest(target_checkpoint_id)
            target_files = target_manifest.get("files", {})
            all_paths = sorted(set(base_files) | set(target_files))
        else:
            current_files = self._iter_scope_files(base_manifest.get("paths"))
            all_paths = sorted(set(base_files) | set(current_files))

        budget = max(0, int(max_diff_bytes))
        used_bytes = 0
        truncated = False
        total_added = 0
        total_removed = 0
        file_entries: list[dict[str, Any]] = []

        for rel in all_paths:
            in_base = rel in base_files
            in_target = (rel in target_files) if target_manifest is not None else (rel in current_files)

            if in_base and in_target:
                base_meta = base_files[rel]
                if target_manifest is not None:
                    tgt_meta = target_files[rel]
                    if (
                        tgt_meta.get("sha256") == base_meta.get("sha256")
                        and tgt_meta.get("size") == base_meta.get("size")
                    ):
                        continue
                    base_bytes = self._read_object_bytes(base_meta["sha256"])
                    target_bytes = self._read_object_bytes(tgt_meta["sha256"])
                else:
                    cur_path = current_files[rel]
                    try:
                        cur_size = cur_path.stat().st_size
                        if cur_size == base_meta.get("size") and _sha256_file(cur_path) == base_meta.get("sha256"):
                            continue
                        target_bytes = cur_path.read_bytes()
                    except OSError:
                        continue
                    base_bytes = self._read_object_bytes(base_meta["sha256"])
                status = "modified"
            elif in_target:
                base_bytes = None
                if target_manifest is not None:
                    target_bytes = self._read_object_bytes(target_files[rel]["sha256"])
                else:
                    try:
                        target_bytes = current_files[rel].read_bytes()
                    except OSError:
                        continue
                status = "added"
            else:
                base_bytes = self._read_object_bytes(base_files[rel]["sha256"])
                target_bytes = None
                status = "deleted"

            is_binary = (base_bytes is not None and _is_binary_bytes(base_bytes)) or (
                target_bytes is not None and _is_binary_bytes(target_bytes)
            )
            file_added = 0
            file_removed = 0
            diff_text = ""

            if not is_binary:
                base_lines = base_bytes.decode("utf-8").splitlines(keepends=True) if base_bytes is not None else []
                target_lines = target_bytes.decode("utf-8").splitlines(keepends=True) if target_bytes is not None else []
                diff_lines = list(
                    difflib.unified_diff(
                        base_lines,
                        target_lines,
                        fromfile=f"a/{rel}" if base_bytes is not None else "/dev/null",
                        tofile=f"b/{rel}" if target_bytes is not None else "/dev/null",
                    )
                )
                for dl in diff_lines:
                    if dl.startswith("+") and not dl.startswith("+++ "):
                        file_added += 1
                    elif dl.startswith("-") and not dl.startswith("--- "):
                        file_removed += 1
                raw_diff = "".join(diff_lines)
                raw_len = len(raw_diff.encode("utf-8"))
                remaining = max(0, budget - used_bytes)
                if raw_len <= remaining:
                    diff_text = raw_diff
                    used_bytes += raw_len
                else:
                    truncated = True
                    marker = "\n... [diff truncated] ...\n"
                    marker_bytes = len(marker.encode("utf-8"))
                    if remaining > marker_bytes:
                        diff_text = _truncate_utf8_bytes(raw_diff, remaining - marker_bytes) + marker
                        used_bytes = budget
                    else:
                        diff_text = _truncate_utf8_bytes(raw_diff, remaining)
                        used_bytes = budget

            total_added += file_added
            total_removed += file_removed
            file_entries.append(
                {
                    "path": rel,
                    "status": status,
                    "added": file_added,
                    "removed": file_removed,
                    "binary": is_binary,
                    "diff": diff_text,
                }
            )

        return {
            "base_checkpoint_id": base_manifest["id"],
            "target_checkpoint_id": target_manifest["id"] if target_manifest is not None else None,
            "file_count": len(file_entries),
            "added": total_added,
            "removed": total_removed,
            "truncated": truncated,
            "files": file_entries,
        }

    def restore_file(self, checkpoint_id: str, rel_path: str) -> dict[str, Any]:
        """Restore a single file from *checkpoint_id*, rejecting path traversal, symlinks, and junctions."""
        manifest = self._load_manifest(checkpoint_id)
        if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
            raise ValueError(f"Invalid relative path: {rel_path!r}")
        p = Path(rel_path)
        if p.is_absolute() or ".." in p.parts:
            raise ValueError(f"Path traversal or absolute path rejected: {rel_path!r}")
        cur = self.root
        for part in p.parts:
            cur = cur / part
            if cur.is_symlink() or getattr(cur, "is_junction", lambda: False)():
                raise ValueError(f"Refusing to restore through symlink or junction: {rel_path!r}")
        dest = self._safe_rel_path(rel_path)
        rel_obj = dest.relative_to(self.root)
        if self._is_excluded(rel_obj):
            raise ValueError(f"Refusing to restore excluded path: {rel_path!r}")
        if dest.is_symlink() or getattr(dest, "is_junction", lambda: False)():
            raise ValueError(f"Refusing to restore over symlink or junction: {rel_path!r}")

        norm_rel = rel_obj.as_posix()
        snap_files: dict[str, dict[str, Any]] = manifest.get("files", {})
        if norm_rel not in snap_files:
            raise FileNotFoundError(f"File {norm_rel!r} not found in checkpoint {manifest['id']}")

        expected_hash = str(snap_files[norm_rel].get("sha256") or "")
        data = self._read_object_bytes(expected_hash)
        _atomic_write_bytes(dest, data)
        return {
            "checkpoint_id": manifest["id"],
            "path": norm_rel,
            "sha256": expected_hash,
            "size": len(data),
            "restored": True,
        }

    def rollback(self, cp_id: str) -> dict[str, list[str]]:
        """Restore workspace files to *cp_id* within its scope without touching `.fom/`."""
        manifest = self._load_manifest(cp_id)
        snap_files: dict[str, dict[str, Any]] = manifest.get("files", {})
        current = self._iter_scope_files(manifest.get("paths"))

        restored: list[str] = []
        removed: list[str] = []
        skipped: list[str] = []

        for rel in sorted(snap_files):
            rel_obj = Path(rel)
            if self._is_excluded(rel_obj):
                skipped.append(rel)
                continue
            try:
                dest = self._safe_rel_path(rel)
            except ValueError:
                skipped.append(rel)
                continue
            if self._is_excluded(dest.relative_to(self.root)):
                skipped.append(rel)
                continue
            expected_hash = snap_files[rel].get("sha256", "")
            needs_restore = True
            if dest.is_file() and not dest.is_symlink():
                try:
                    if _sha256_file(dest) == expected_hash:
                        needs_restore = False
                except OSError:
                    needs_restore = True
            if not needs_restore:
                continue
            obj_path = self.objects_dir / str(expected_hash)
            if not obj_path.is_file():
                skipped.append(rel)
                continue
            data = obj_path.read_bytes()
            if hashlib.sha256(data).hexdigest() != expected_hash:
                skipped.append(rel)
                continue
            if dest.is_symlink():
                skipped.append(rel)
                continue
            _atomic_write_bytes(dest, data)
            restored.append(rel)

        for rel in sorted(current):
            if rel in snap_files:
                continue
            rel_obj = Path(rel)
            if self._is_excluded(rel_obj):
                skipped.append(rel)
                continue
            try:
                target = self._safe_rel_path(rel)
            except ValueError:
                skipped.append(rel)
                continue
            if self._is_excluded(target.relative_to(self.root)) or target.is_symlink():
                skipped.append(rel)
                continue
            try:
                target.unlink()
                removed.append(rel)
            except OSError:
                skipped.append(rel)

        return {
            "restored": sorted(restored),
            "removed": sorted(removed),
            "skipped": sorted(skipped),
        }

    def record_side_effect(
        self,
        kind: str,
        target: str,
        reversible: bool,
        detail: str = "",
    ) -> dict[str, Any]:
        """Append a side-effect record to `side_effects.jsonl`."""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": _now_iso(),
            "kind": str(kind),
            "target": str(target),
            "reversible": bool(reversible),
            "detail": str(detail),
        }
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self.side_effects_path.open("a", encoding="utf-8", newline="\n") as fp:
            fp.write(line)
            fp.flush()
        return entry

    def list_side_effects(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return up to the most recent *limit* side-effect entries."""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            return []
        if not self.side_effects_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for line in self.side_effects_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                entries.append(item)
        return entries[-limit:]
