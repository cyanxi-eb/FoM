"""FoM artifact store: immutable model-created tool/file versions.

Files are copied under ``<root>/.fom/artifacts`` with a SHA-256 digest and
provenance metadata.  Publishing creates a candidate; adoption and rollback
are explicit separate actions.  Versions whose ``source_refs`` are invalidated
become stale and are refused by adopt/handoff/reuse.  Nothing in this module
executes or installs stored files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_NAME_RE = re.compile(r"^[\w-]+(?:\.[\w-]+)*$", re.UNICODE)
_TOOL_EXTS = {".py", ".ps1", ".bat", ".cmd", ".sh", ".js", ".ts", ".rb", ".pl"}
_VALID_KINDS = ("tool", "file")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_name(name: Any) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError(
            "artifact name must contain only letters/digits/underscore/hyphen "
            "and single dots between segments"
        )
    return name


def _norm_version(version: Any) -> str | None:
    if version is None:
        return None
    text = str(version).strip()
    if not text:
        raise ValueError("version must be non-empty")
    if text.isdigit():
        text = "v" + text
    return text


def _store_root(root: Any) -> Path:
    return Path(root) / ".fom" / "artifacts"


def _artifacts_dir(root: Any) -> Path:
    return _store_root(root) / "artifacts"


def _artifact_dir(root: Any, name: str) -> Path:
    _validate_name(name)
    return _artifacts_dir(root) / name


def _version_file(adir: Path, version: str, rec: dict) -> Path:
    return adir / "versions" / version / "files" / rec["filename"]


def _write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_json(path: Path) -> dict | list:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"corrupt JSON in {path}: {exc}") from exc


def _load_meta(root: Any, name: str) -> tuple[Path, dict]:
    adir = _artifact_dir(root, name)
    meta_path = adir / "meta.json"
    if not meta_path.is_file():
        raise ValueError(f"unknown artifact: {name!r}")
    meta = _read_json(meta_path)
    if not isinstance(meta, dict) or meta.get("name") != name:
        got = meta.get("name") if isinstance(meta, dict) else None
        raise ValueError(f"artifact {name!r} does not exist (stored name {got!r})")
    return adir, meta


def _validate_source_refs(refs: Any) -> list[str]:
    if refs is None:
        return []
    if isinstance(refs, str):
        refs = [refs]
    out: list[str] = []
    for ref in refs:
        if not isinstance(ref, str):
            raise ValueError("source_ref must be a string")
        ref = ref.strip()
        if not ref:
            raise ValueError("source_ref must be non-empty")
        if ref not in out:
            out.append(ref)
    return out


def _version_sort_key(version: str) -> tuple[int, str]:
    match = re.fullmatch(r"v(\d+)", version)
    return (int(match.group(1)), version) if match else (-1, version)


def _sorted_versions(versions: dict) -> list[str]:
    return sorted(versions, key=_version_sort_key)


def _status_of(meta: dict, version: str, rec: dict) -> str:
    if rec.get("stale"):
        return "stale"
    if meta.get("adopted") == version:
        return "adopted"
    if rec.get("ever_adopted"):
        return "previous"
    return "candidate"


def _integrity(adir: Path, version: str, rec: dict) -> tuple[str, str | None, Path]:
    path = _version_file(adir, version, rec)
    if not path.is_file():
        return "missing", None, path
    actual = "sha256:" + _sha256_file(path)
    return ("ok" if actual == rec.get("digest") else "mismatch"), actual, path


def _cleanup_dir(path: Path) -> None:
    if not path.exists():
        return
    for item in path.rglob("*"):
        if item.is_file():
            try:
                os.chmod(item, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def publish(
    root: Any,
    name: str,
    source: Any,
    *,
    summary: str = "",
    origin: str = "unspecified",
    source_refs: Any = None,
    comparison: Any = None,
    kind: str | None = None,
) -> dict:
    """Copy ``source`` into the store as a new immutable candidate version."""
    _validate_name(name)
    src = Path(source)
    if not src.exists():
        raise FileNotFoundError(f"source file not found: {src}")
    if not src.is_file():
        raise ValueError("source must be a single file (not a directory)")
    filename = src.name
    if not filename or filename in (".", ".."):
        raise ValueError("source must have a regular filename")
    refs = _validate_source_refs(source_refs)
    if kind is None:
        kind = "tool" if src.suffix.lower() in _TOOL_EXTS else "file"
    if kind not in _VALID_KINDS:
        raise ValueError("kind must be 'tool' or 'file'")
    summary_text = "" if summary is None else str(summary)
    origin_text = "unspecified" if origin is None else str(origin)
    try:
        json.dumps(comparison, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("comparison must be JSON serializable") from exc

    adir = _artifact_dir(root, name)
    meta_path = adir / "meta.json"
    if meta_path.is_file():
        adir, meta = _load_meta(root, name)
    else:
        if adir.exists() and not (adir.is_dir() and not any(adir.iterdir())):
            raise ValueError(f"artifact directory exists without valid meta.json: {adir}")
        meta = {
            "name": name,
            "kind": kind,
            "created_at": _now(),
            "updated_at": None,
            "adopted": None,
            "adopted_at": None,
            "versions": {},
            "history": [],
            "last_handoff": None,
        }
    versions = meta.setdefault("versions", {})
    numbers = [int(v[1:]) for v in versions if re.fullmatch(r"v\d+", v)]
    version = f"v{max(numbers, default=0) + 1}"
    vparent = adir / "versions"
    vparent.mkdir(parents=True, exist_ok=True)
    final_dir = vparent / version
    if final_dir.exists():
        raise ValueError(f"version {version} already exists for artifact {name!r}")

    src_digest = "sha256:" + _sha256_file(src)
    tmp_dir = vparent / f".{version}-tmp-{uuid.uuid4().hex}"
    (tmp_dir / "files").mkdir(parents=True)
    try:
        dst = tmp_dir / "files" / filename
        shutil.copyfile(src, dst)
        dst_digest = "sha256:" + _sha256_file(dst)
        if dst_digest != src_digest:
            raise RuntimeError("source changed while copying; publish aborted")
        size = dst.stat().st_size
        try:
            os.chmod(dst, stat.S_IREAD)
        except OSError:
            pass
        os.replace(tmp_dir, final_dir)
    except Exception:
        _cleanup_dir(tmp_dir)
        raise

    now = _now()
    rec = {
        "version": version,
        "filename": filename,
        "digest": src_digest,
        "size": size,
        "kind": kind,
        "summary": summary_text,
        "origin": origin_text,
        "source_refs": refs,
        "comparison": comparison,
        "created_at": now,
        "stale": False,
        "stale_reason": None,
        "stale_refs": [],
        "stale_at": None,
        "ever_adopted": False,
    }
    try:
        versions[version] = rec
        meta["kind"] = kind
        meta["updated_at"] = now
        meta.setdefault("history", []).append(
            {
                "action": "publish",
                "version": version,
                "at": now,
                "summary": summary_text,
                "origin": origin_text,
                "source_refs": list(refs),
            }
        )
        _write_json(meta_path, meta)
    except Exception:
        versions.pop(version, None)
        _cleanup_dir(final_dir)
        raise

    stored_path = final_dir / "files" / filename
    return {
        "name": name,
        "version": version,
        "kind": kind,
        "filename": filename,
        "path": str(stored_path),
        "digest": src_digest,
        "size": size,
        "summary": summary_text,
        "origin": origin_text,
        "source_refs": list(refs),
        "comparison": comparison,
        "created_at": now,
        "stale": False,
        "adopted": False,
        "ever_adopted": False,
        "status": "candidate",
    }


def list_artifacts(root: Any) -> list[dict]:
    """Return compact summaries of all artifacts in the store."""
    artbase = _artifacts_dir(root)
    if not artbase.is_dir():
        return []
    out: list[dict] = []
    for adir in sorted((p for p in artbase.iterdir() if p.is_dir()), key=lambda p: p.name):
        meta_path = adir / "meta.json"
        if not meta_path.is_file():
            continue
        meta = _read_json(meta_path)
        if not isinstance(meta, dict):
            continue
        versions = meta.get("versions", {})
        adopted = meta.get("adopted")
        adopted_rec = versions.get(adopted) if adopted else None
        vers_out = []
        candidates = []
        for v in _sorted_versions(versions):
            rec = versions[v]
            status = _status_of(meta, v, rec)
            if status == "candidate":
                candidates.append(v)
            vers_out.append(
                {
                    "version": v,
                    "status": status,
                    "stale": bool(rec.get("stale")),
                    "adopted": adopted == v,
                    "ever_adopted": bool(rec.get("ever_adopted")),
                    "digest": rec.get("digest"),
                    "size": rec.get("size"),
                    "summary": rec.get("summary", ""),
                    "origin": rec.get("origin", ""),
                    "source_refs": list(rec.get("source_refs", [])),
                    "created_at": rec.get("created_at"),
                }
            )
        out.append(
            {
                "name": meta.get("name", adir.name),
                "kind": meta.get("kind", "file"),
                "adopted": adopted,
                "adopted_stale": bool(adopted_rec and adopted_rec.get("stale")),
                "adopted_usable": bool(adopted_rec and not adopted_rec.get("stale")),
                "candidates": candidates,
                "versions": vers_out,
                "updated_at": meta.get("updated_at"),
                "last_handoff": meta.get("last_handoff"),
            }
        )
    return out


def inspect(root: Any, name: str, version: Any = None) -> dict:
    """Show metadata and verify stored bytes for one artifact (or one version)."""
    adir, meta = _load_meta(root, name)
    versions = meta.get("versions", {})
    if version is not None:
        v = _norm_version(version)
        if v not in versions:
            raise ValueError(f"unknown version {v!r} for artifact {name!r}")
        selected = [v]
    else:
        selected = _sorted_versions(versions)
    adopted = meta.get("adopted")
    vers_out = []
    candidates = []
    previous = []
    for v in selected:
        rec = versions[v]
        status, actual, path = _integrity(adir, v, rec)
        derived = _status_of(meta, v, rec)
        if derived == "candidate":
            candidates.append(v)
        elif derived == "previous":
            previous.append(v)
        vers_out.append(
            {
                "version": v,
                "kind": rec.get("kind", meta.get("kind", "file")),
                "filename": rec.get("filename"),
                "path": str(path),
                "digest": rec.get("digest"),
                "actual_digest": actual,
                "size": rec.get("size"),
                "summary": rec.get("summary", ""),
                "origin": rec.get("origin", ""),
                "source_refs": list(rec.get("source_refs", [])),
                "comparison": rec.get("comparison"),
                "created_at": rec.get("created_at"),
                "stale": bool(rec.get("stale")),
                "stale_reason": rec.get("stale_reason"),
                "stale_refs": list(rec.get("stale_refs", [])),
                "stale_at": rec.get("stale_at"),
                "adopted": adopted == v,
                "ever_adopted": bool(rec.get("ever_adopted")),
                "status": derived,
                "integrity": status,
                "verified": status == "ok",
            }
        )
    adopted_usable = False
    adopted_integrity = None
    adopted_stale = False
    if adopted and adopted in versions:
        arec = versions[adopted]
        adopted_stale = bool(arec.get("stale"))
        adopted_integrity, _, _ = _integrity(adir, adopted, arec)
        adopted_usable = not adopted_stale and adopted_integrity == "ok"
    pointer_path = _store_root(root) / "handoffs" / f"{name}.json"
    return {
        "name": name,
        "kind": meta.get("kind", "file"),
        "created_at": meta.get("created_at"),
        "updated_at": meta.get("updated_at"),
        "adopted": adopted,
        "adopted_at": meta.get("adopted_at"),
        "adopted_stale": adopted_stale,
        "adopted_integrity": adopted_integrity,
        "adopted_usable": adopted_usable,
        "candidates": candidates,
        "previous": previous,
        "versions": vers_out,
        "history": list(meta.get("history", [])),
        "last_handoff": meta.get("last_handoff"),
        "handoff_pointer": str(pointer_path) if pointer_path.is_file() else None,
    }


def _select_version(meta: dict, name: str, version: Any, *, default: str) -> str:
    versions = meta.get("versions", {})
    if not versions:
        raise ValueError(f"artifact {name!r} has no versions")
    if version is None:
        if default == "adopted":
            v = meta.get("adopted")
            if v is None:
                raise ValueError(
                    f"artifact {name!r} has no adopted version; "
                    "adopt a candidate first or specify --version"
                )
        else:
            v = _sorted_versions(versions)[-1]
    else:
        v = _norm_version(version)
    if v not in versions:
        raise ValueError(f"unknown version {v!r} for artifact {name!r}")
    return v


def adopt(root: Any, name: str, version: Any = None, note: str = "") -> dict:
    """Promote one non-stale version to the artifact's adopted version."""
    adir, meta = _load_meta(root, name)
    v = _select_version(meta, name, version, default="latest")
    rec = meta["versions"][v]
    if rec.get("stale"):
        raise ValueError(
            f"cannot adopt stale version {v} of artifact {name!r}: {rec.get('stale_reason') or 'stale'}"
        )
    previous = meta.get("adopted")
    now = _now()
    if previous == v:
        return {
            "name": name,
            "action": "adopt",
            "version": v,
            "previous": previous,
            "adopted": v,
            "changed": False,
            "at": now,
            "note": str(note or ""),
        }
    rec["ever_adopted"] = True
    meta["adopted"] = v
    meta["adopted_at"] = now
    meta["updated_at"] = now
    meta.setdefault("history", []).append(
        {"action": "adopt", "version": v, "from": previous, "at": now, "note": str(note or "")}
    )
    _write_json(adir / "meta.json", meta)
    return {
        "name": name,
        "action": "adopt",
        "version": v,
        "previous": previous,
        "adopted": v,
        "changed": True,
        "at": now,
        "note": str(note or ""),
    }


def rollback(root: Any, name: str, to: Any = None, note: str = "") -> dict:
    """Roll back to a previously adopted, non-stale version."""
    adir, meta = _load_meta(root, name)
    versions = meta.get("versions", {})
    current = meta.get("adopted")
    if not current:
        raise ValueError(f"artifact {name!r} has no adopted version to roll back from")
    if to is not None:
        target = _norm_version(to)
        if target not in versions:
            raise ValueError(f"unknown version {target!r} for artifact {name!r}")
        if target == current:
            raise ValueError(f"version {target} is already the adopted version of {name!r}")
        rec = versions[target]
        if rec.get("stale"):
            raise ValueError(
                f"cannot roll back to stale version {target} of artifact {name!r}: "
                f"{rec.get('stale_reason') or 'stale'}"
            )
        if not rec.get("ever_adopted"):
            raise ValueError(
                f"version {target} of artifact {name!r} was never adopted; use adopt instead"
            )
    else:
        seq = [
            h.get("version")
            for h in meta.get("history", [])
            if h.get("action") in ("adopt", "rollback") and h.get("version")
        ]
        target = None
        skipped_current = False
        for v in reversed(seq):
            if v == current and not skipped_current:
                skipped_current = True
                continue
            if v == current:
                continue
            rec = versions.get(v)
            if rec is not None and not rec.get("stale"):
                target = v
                break
        if target is None:
            raise ValueError(
                f"no previous non-stale adopted version to roll back to for artifact {name!r}"
            )
        rec = versions[target]
    now = _now()
    rec["ever_adopted"] = True
    meta["adopted"] = target
    meta["adopted_at"] = now
    meta["updated_at"] = now
    meta.setdefault("history", []).append(
        {"action": "rollback", "version": target, "from": current, "at": now, "note": str(note or "")}
    )
    _write_json(adir / "meta.json", meta)
    return {
        "name": name,
        "action": "rollback",
        "version": target,
        "from": current,
        "previous": current,
        "adopted": target,
        "changed": True,
        "at": now,
        "note": str(note or ""),
    }


def mark_stale(
    root: Any,
    name: str,
    source_ref: str,
    reason: str = "",
    version: Any = None,
) -> dict:
    """Mark versions declaring ``source_ref`` as stale so they are not reused."""
    adir, meta = _load_meta(root, name)
    if not isinstance(source_ref, str) or not source_ref.strip():
        raise ValueError("source_ref must be a non-empty string")
    ref = source_ref.strip()
    versions = meta.get("versions", {})
    vfilter = _norm_version(version) if version is not None else None
    if vfilter is not None and vfilter not in versions:
        raise ValueError(f"unknown version {vfilter!r} for artifact {name!r}")
    targets = [
        v
        for v in _sorted_versions(versions)
        if (vfilter is None or v == vfilter) and ref in versions[v].get("source_refs", [])
    ]
    if not targets:
        raise ValueError(f"no version of artifact {name!r} references source_ref {ref!r}")
    now = _now()
    reason_text = str(reason or "").strip() or f"source reference invalidated: {ref}"
    affected = []
    for v in targets:
        rec = versions[v]
        newly = not rec.get("stale")
        rec["stale"] = True
        if newly or not rec.get("stale_reason"):
            rec["stale_reason"] = reason_text
        if not rec.get("stale_at"):
            rec["stale_at"] = now
        stale_refs = rec.setdefault("stale_refs", [])
        if ref not in stale_refs:
            stale_refs.append(ref)
        affected.append(
            {
                "version": v,
                "newly_stale": newly,
                "was_adopted": meta.get("adopted") == v,
            }
        )
    meta.setdefault("history", []).append(
        {
            "action": "stale",
            "source_ref": ref,
            "reason": reason_text,
            "versions": list(targets),
            "at": now,
        }
    )
    meta["updated_at"] = now
    _write_json(adir / "meta.json", meta)

    pointer_path = _store_root(root) / "handoffs" / f"{name}.json"
    if pointer_path.is_file():
        try:
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pointer = None
        if isinstance(pointer, dict) and pointer.get("version") in targets:
            prec = versions[pointer["version"]]
            pointer["stale"] = True
            pointer["usable"] = False
            pointer["stale_reason"] = prec.get("stale_reason")
            pointer["stale_refs"] = list(prec.get("stale_refs", []))
            pointer["marked_stale_at"] = now
            _write_json(pointer_path, pointer)

    adopted = meta.get("adopted")
    return {
        "name": name,
        "action": "stale",
        "source_ref": ref,
        "reason": reason_text,
        "affected": affected,
        "adopted": adopted,
        "adopted_stale": bool(adopted and versions[adopted].get("stale")),
        "at": now,
    }


def handoff(root: Any, name: str, version: Any = None, note: str = "") -> dict:
    """Return (and persist) a verified pointer to an adopted or explicit version.

    Stale versions and versions failing digest verification are refused.
    """
    adir, meta = _load_meta(root, name)
    v = _select_version(meta, name, version, default="adopted")
    rec = meta["versions"][v]
    if rec.get("stale"):
        raise ValueError(
            f"version {v} of artifact {name!r} is stale and cannot be reused: "
            f"{rec.get('stale_reason') or 'stale'}"
        )
    status, actual, path = _integrity(adir, v, rec)
    if status == "missing":
        raise FileNotFoundError(f"stored file missing for {name!r} version {v}: {path}")
    if status != "ok":
        raise ValueError(
            f"integrity check failed for {name!r} version {v}: "
            f"expected {rec.get('digest')}, got {actual}"
        )
    now = _now()
    pointer = {
        "artifact": name,
        "name": name,
        "version": v,
        "kind": rec.get("kind", meta.get("kind", "file")),
        "adopted": meta.get("adopted") == v,
        "usable": True,
        "stale": False,
        "path": str(path),
        "filename": rec.get("filename"),
        "digest": rec.get("digest"),
        "size": rec.get("size"),
        "summary": rec.get("summary", ""),
        "origin": rec.get("origin", ""),
        "source_refs": list(rec.get("source_refs", [])),
        "comparison": rec.get("comparison"),
        "verified": True,
        "handed_at": now,
        "note": str(note or ""),
    }
    pointer_path = _store_root(root) / "handoffs" / f"{name}.json"
    _write_json(pointer_path, pointer)
    meta["last_handoff"] = {
        "version": v,
        "at": now,
        "note": str(note or ""),
        "pointer_path": str(pointer_path),
    }
    meta["updated_at"] = now
    _write_json(adir / "meta.json", meta)
    result = dict(pointer)
    result["pointer_path"] = str(pointer_path)
    return result


# ---------------------------------------------------------------------------
# CLI


def _parse_comparison(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    text = value.strip()
    if text[:1] in ("{", "["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return value
        if isinstance(parsed, (dict, list)):
            return parsed
    return value


def _cmd_publish(args: argparse.Namespace) -> dict:
    return publish(
        args.root,
        args.name,
        args.source,
        summary=args.summary,
        origin=args.origin,
        source_refs=args.source_ref,
        comparison=_parse_comparison(getattr(args, "compare", None)),
        kind=args.kind,
    )


def _cmd_list(args: argparse.Namespace) -> list[dict]:
    return list_artifacts(args.root)


def _cmd_inspect(args: argparse.Namespace) -> dict:
    return inspect(args.root, args.name, version=args.version)


def _cmd_adopt(args: argparse.Namespace) -> dict:
    return adopt(args.root, args.name, version=args.version, note=args.note)


def _cmd_rollback(args: argparse.Namespace) -> dict:
    return rollback(args.root, args.name, to=args.to, note=args.note)


def _cmd_stale(args: argparse.Namespace) -> dict:
    return mark_stale(
        args.root,
        args.name,
        args.source_ref,
        reason=args.reason,
        version=args.version,
    )


def _cmd_handoff(args: argparse.Namespace) -> dict:
    return handoff(args.root, args.name, version=args.version, note=args.note)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``artifact`` command group on an argparse subparsers action."""
    parser = subparsers.add_parser(
        "artifact",
        help="不可变制品库：发布工具/文件、候选采用/回退、过期标记与交接指针（不执行代码）",
    )
    sub = parser.add_subparsers(dest="artifact_command", required=True)

    p_pub = sub.add_parser("publish", help="把文件复制为新的不可变候选版本")
    p_pub.add_argument("name", help="制品名，如 workbook-analyzer")
    p_pub.add_argument("source", help="要发布的源文件（仅单文件）")
    p_pub.add_argument("--summary", default="", help="用途/改动摘要")
    p_pub.add_argument("--origin", default="unspecified", help="来源，如 模型/会话/脚本版本")
    p_pub.add_argument(
        "--source-ref",
        dest="source_ref",
        action="append",
        default=None,
        metavar="REF",
        help="来源引用（可重复），如 task:T1、file:data/a.xlsx",
    )
    p_pub.add_argument(
        "--compare",
        dest="compare",
        default=None,
        metavar="EVIDENCE",
        help="对照/比较证据：普通文本或 JSON 对象/数组",
    )
    p_pub.add_argument(
        "--kind",
        choices=_VALID_KINDS,
        default=None,
        help="tool 或 file；省略时按扩展名推断",
    )
    p_pub.set_defaults(func=_cmd_publish)

    p_list = sub.add_parser("list", help="列出制品及版本、采用与过期状态")
    p_list.set_defaults(func=_cmd_list)

    p_ins = sub.add_parser("inspect", help="查看制品元数据并校验文件摘要")
    p_ins.add_argument("name")
    p_ins.add_argument("--version", default=None)
    p_ins.set_defaults(func=_cmd_inspect)

    p_adopt = sub.add_parser("adopt", help="把某个非过期版本设为当前采用版本")
    p_adopt.add_argument("name")
    p_adopt.add_argument("--version", default=None, help="省略时取最新版本")
    p_adopt.add_argument("--note", default="", help="采用说明")
    p_adopt.set_defaults(func=_cmd_adopt)

    p_rb = sub.add_parser("rollback", help="回退到此前采用过且未过期的版本")
    p_rb.add_argument("name")
    p_rb.add_argument("--to", default=None, help="指定目标版本；省略时取最近一个未过期的前采用版本")
    p_rb.add_argument("--note", default="", help="回退说明")
    p_rb.set_defaults(func=_cmd_rollback)

    p_stale = sub.add_parser("stale", help="按来源引用把受影响版本标为过期")
    p_stale.add_argument("name")
    p_stale.add_argument("--source-ref", dest="source_ref", required=True, help="失效的来源引用")
    p_stale.add_argument("--reason", default="", help="过期原因")
    p_stale.add_argument("--version", default=None, help="只检查指定版本")
    p_stale.set_defaults(func=_cmd_stale)

    p_hand = sub.add_parser("handoff", help="输出供其他会话使用的校验交接指针")
    p_hand.add_argument("name")
    p_hand.add_argument("--version", default=None, help="省略时取当前采用版本")
    p_hand.add_argument("--note", default="", help="交接备注")
    p_hand.set_defaults(func=_cmd_handoff)


__all__ = [
    "publish",
    "list_artifacts",
    "inspect",
    "adopt",
    "rollback",
    "mark_stale",
    "handoff",
    "register",
]
