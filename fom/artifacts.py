"""FoM artifact store: immutable model-created tool/file versions.

Copies files under ``<root>/.fom/artifacts`` with SHA-256 digest and provenance
metadata. Publishing creates a candidate (and inspects optional tool specs
without importing or executing source files). Adoption and rollback are
explicit, sync executable tool artifacts into ``catalog.db``, and invalidated
``source_refs`` mark versions stale.
"""

from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fom.runtime import db
from fom.runtime.job_object import attach_subprocess
from fom.runtime.redact import redact_text

_NAME_RE = re.compile(r"^[\w-]+(?:\.[\w-]+)*$", re.UNICODE)
_VER_RE = re.compile(r"v(\d+)")
_TOOL_EXTS = {".py", ".ps1", ".bat", ".cmd", ".sh", ".js", ".ts", ".rb", ".pl"}
_EXEC_EXTS = {".py", ".ps1", ".cmd", ".bat", ".sh"}
_PATH_ARG_SUFFIXES = ("path", "file", "dir", "filename")
_VALID_KINDS = ("tool", "file")
_CORRUPT = object()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_name(name: Any) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError("artifact name must contain only letters/digits/underscore/hyphen and single dots between segments")
    return name


def _norm_version(version: Any) -> str | None:
    if version is None:
        return None
    text = str(version).strip()
    if not text:
        raise ValueError("version must be non-empty")
    return "v" + text if text.isdigit() else text


def _store_root(root: Any) -> Path:
    return Path(root) / ".fom" / "artifacts"


def _artifacts_dir(root: Any) -> Path:
    return _store_root(root) / "artifacts"


def _artifact_dir(root: Any, name: str) -> Path:
    _validate_name(name)
    return _artifacts_dir(root) / name


def _pointer_path(root: Any, name: str) -> Path:
    return _store_root(root) / "handoffs" / f"{name}.json"


def _load_meta(root: Any, name: str) -> tuple[Path, dict]:
    adir = _artifact_dir(root, name)
    meta_path = adir / "meta.json"
    if not meta_path.is_file():
        raise ValueError(f"unknown artifact: {name!r}")
    meta = db.read_json(meta_path, default=_CORRUPT)
    if meta is _CORRUPT:
        raise ValueError(f"corrupt JSON in {meta_path}")
    if not isinstance(meta, dict) or meta.get("name") != name:
        got = meta.get("name") if isinstance(meta, dict) else None
        raise ValueError(f"artifact {name!r} does not exist (stored name {got!r})")
    return adir, meta


def _validate_source_refs(refs: Any) -> list[str]:
    if refs is None:
        return []
    out: list[str] = []
    for ref in ([refs] if isinstance(refs, str) else refs):
        if not isinstance(ref, str):
            raise ValueError("source_ref must be a string")
        ref = ref.strip()
        if not ref:
            raise ValueError("source_ref must be non-empty")
        if ref not in out:
            out.append(ref)
    return out


def _sorted_versions(versions: dict) -> list[str]:
    return sorted(versions, key=lambda v: (int(m.group(1)), v) if (m := _VER_RE.fullmatch(v)) else (-1, v))


def _status_of(meta: dict, version: str, rec: dict) -> str:
    if rec.get("stale"):
        return "stale"
    return "adopted" if meta.get("adopted") == version else ("previous" if rec.get("ever_adopted") else "candidate")


def _integrity(adir: Path, version: str, rec: dict) -> tuple[str, str | None, Path]:
    path = adir / "versions" / version / "files" / rec["filename"]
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


def _require_version(versions: dict, name: str, version: str) -> dict:
    if version not in versions:
        raise ValueError(f"unknown version {version!r} for artifact {name!r}")
    return versions[version]


def _select_version(meta: dict, name: str, version: Any, *, default: str) -> str:
    versions = meta.get("versions", {})
    if not versions:
        raise ValueError(f"artifact {name!r} has no versions")
    if version is not None:
        v = _norm_version(version)
    elif default == "adopted":
        v = meta.get("adopted")
        if v is None:
            raise ValueError(f"artifact {name!r} has no adopted version; adopt a candidate first or specify --version")
    else:
        v = _sorted_versions(versions)[-1]
    _require_version(versions, name, v)
    return v


def _set_adopted(adir: Path, meta: dict, action: str, target: str, previous: str | None, note: str, now: str) -> dict:
    meta["versions"][target]["ever_adopted"] = True
    meta["adopted"], meta["adopted_at"], meta["updated_at"] = target, now, now
    meta.setdefault("history", []).append(
        {"action": action, "version": target, "from": previous, "at": now, "note": str(note or "")}
    )
    db.atomic_write_json(adir / "meta.json", meta)
    out = {"name": meta["name"], "action": action, "version": target, "previous": previous,
           "adopted": target, "changed": True, "at": now, "note": str(note or "")}
    if action == "rollback":
        out["from"] = previous
    return out


def _extract_tool_spec_from_source(src: Path) -> dict[str, Any] | None:
    """Safely extract a tool_spec from a Python file without importing or executing it."""
    try:
        text = src.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines()[:60]:
        stripped = line.strip()
        if stripped.startswith("# fom-tool:"):
            payload = stripped[len("# fom-tool:"):].strip()
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON in '# fom-tool:' comment: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("'# fom-tool:' comment must be a JSON object")
            return parsed
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    for stmt in tree.body:
        target_name: str | None = None
        value_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "TOOL_SPEC" for t in stmt.targets):
                target_name = "TOOL_SPEC"
                value_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "TOOL_SPEC" and stmt.value is not None:
                target_name = "TOOL_SPEC"
                value_node = stmt.value
        if target_name == "TOOL_SPEC" and value_node is not None:
            try:
                parsed = ast.literal_eval(value_node)
            except (ValueError, TypeError, SyntaxError):
                return None
            if isinstance(parsed, dict):
                return parsed
            return None
    return None


def _normalize_tool_spec(spec: Any, *, fallback_name: str = "", fallback_summary: str = "") -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise ValueError("tool_spec must be a dict")
    kw_raw = spec.get("keywords", "")
    if isinstance(kw_raw, (list, tuple)):
        keywords = " ".join(str(x).strip() for x in kw_raw if str(x).strip())
    else:
        keywords = str(kw_raw or "").strip()
    params_raw = spec.get("parameters")
    if params_raw is None:
        parameters: dict[str, Any] = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    else:
        if not isinstance(params_raw, dict) or params_raw.get("type") != "object":
            raise ValueError("tool_spec.parameters must be a JSON schema object with type='object'")
        parameters = params_raw
    if "readonly" in spec and not isinstance(spec["readonly"], bool):
        raise ValueError("tool_spec.readonly must be a boolean")
    readonly = bool(spec.get("readonly", False))
    timeout_raw = spec.get("timeout_s", 30.0)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
        raise ValueError("tool_spec.timeout_s must be a number")
    timeout_s = max(1.0, min(300.0, float(timeout_raw)))
    probes_raw = spec.get("probes")
    if probes_raw is None:
        probes: list[dict[str, Any]] = []
    else:
        if not isinstance(probes_raw, list) or not all(isinstance(p, dict) for p in probes_raw):
            raise ValueError("tool_spec.probes must be a list of objects")
        probes = list(probes_raw)
    norm = {
        "title": str(spec.get("title") or fallback_name).strip(),
        "summary": str(spec.get("summary") or fallback_summary).strip(),
        "when_to_use": str(spec.get("when_to_use") or "").strip(),
        "keywords": keywords,
        "parameters": parameters,
        "readonly": readonly,
        "timeout_s": timeout_s,
        "category": str(spec.get("category") or "env_fact").strip(),
        "probes": probes,
    }
    try:
        json.dumps(norm, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("tool_spec must be JSON serializable") from exc
    return norm


def _resolve_python_executable() -> str:
    """Resolve a real Python interpreter for executing ``.py`` tool artifacts.

    Inside a PyInstaller-frozen bundle ``sys.executable`` points at ``fom.exe``,
    so we search ``FOM_TOOL_PYTHON``, ``PATH``, and common Windows install roots.
    """
    if not getattr(sys, "frozen", False):
        return sys.executable
    self_resolved = Path(sys.executable).resolve(strict=False)
    candidates: list[str | Path] = []
    if env_py := os.environ.get("FOM_TOOL_PYTHON"):
        candidates.append(env_py)
    if which_py := shutil.which("python"):
        candidates.append(which_py)
    home = Path.home()
    candidates.extend(
        (
            home / ".freehand/toolkit/venv/Scripts/python.exe",
            home / "AppData/Local/Programs/Python/Python315/python.exe",
            home / "AppData/Local/Programs/Python/Python313/python.exe",
            Path("C:/Python315/python.exe"),
            Path("C:/Python313/python.exe"),
        )
    )
    for cand in candidates:
        try:
            cp = Path(cand)
            if not cp.is_file() or cp.stat().st_size <= 0:
                continue
            if cp.resolve(strict=False) == self_resolved:
                continue
            if "python" not in cp.name.lower():
                continue
            return str(cp)
        except OSError:
            continue
    raise RuntimeError(
        "No external Python interpreter found to execute .py tool artifact; "
        "install Python 3.11+ or set FOM_TOOL_PYTHON"
    )


def _build_tool_cmd(path: Path, args_json: str) -> list[str]:
    ext = path.suffix.lower()
    if ext not in _EXEC_EXTS:
        raise ValueError(f"unsupported executable tool extension: {ext!r} (allowed: {', '.join(sorted(_EXEC_EXTS))})")
    if ext == ".py":
        return [_resolve_python_executable(), str(path), "--fom-args", args_json]
    if ext == ".ps1":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path), "--fom-args", args_json]
    if ext in (".cmd", ".bat"):
        return ["cmd", "/c", str(path), "--fom-args", args_json]
    return ["sh", str(path), "--fom-args", args_json]


def _kill_process_tree(proc: subprocess.Popen, job: Any) -> None:
    if job is not None:
        try:
            job.terminate(exit_code=1)
        except Exception:
            pass
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    if os.name == "nt" and job is None and proc.poll() is None:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        except Exception:
            pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass
    if job is not None:
        try:
            job.close()
        except Exception:
            pass


def _run_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_data: str,
    timeout: float,
    cancel: Any = None,
) -> tuple[int | None, str, str, bool, bool, float]:
    t0 = time.perf_counter()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(cmd, **popen_kwargs)
    job = attach_subprocess(proc)
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain(stream: Any, sink: list[str]) -> None:
        if stream is None:
            return
        try:
            sink.append(stream.read())
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _feed_stdin() -> None:
        if proc.stdin is None:
            return
        try:
            if stdin_data:
                proc.stdin.write(stdin_data)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_in = threading.Thread(target=_feed_stdin, daemon=True)
    t_out.start()
    t_err.start()
    t_in.start()

    deadline = time.monotonic() + max(0.05, float(timeout))
    timed_out = False
    cancelled = False
    try:
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                cancelled = True
                _kill_process_tree(proc, job)
                job = None
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_tree(proc, job)
                job = None
                break
            time.sleep(0.02)
    finally:
        if job is not None:
            try:
                job.close()
            except Exception:
                pass
    t_out.join(timeout=1.5)
    t_err.join(timeout=1.5)
    t_in.join(timeout=0.5)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc.returncode, "".join(out_chunks), "".join(err_chunks), timed_out, cancelled, elapsed_ms


def _tool_spec_digest(spec: dict[str, Any] | None) -> str:
    canonical = json.dumps(spec or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _minimal_tool_env(extra: dict[str, str]) -> dict[str, str]:
    """Return a minimal allowlisted subprocess environment (avoids leaking secrets)."""
    allow = (
        "PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "WINDIR",
        "TEMP", "TMP", "HOME", "USERPROFILE", "LANG", "LC_ALL",
        "SYSTEMDRIVE", "PROGRAMDATA",
    )
    env: dict[str, str] = {}
    for key in allow:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env.update(extra)
    return env


def _snapshot_dir(root_dir: Path) -> dict[str, tuple[int, str]]:
    snap: dict[str, tuple[int, str]] = {}
    for p in root_dir.rglob("*"):
        rel = p.relative_to(root_dir)
        if "__pycache__" in rel.parts or p.suffix.lower() == ".pyc":
            continue
        if p.is_dir():
            snap[f"dir:{rel.as_posix()}"] = (-1, "")
        elif p.is_file():
            snap[rel.as_posix()] = (p.stat().st_size, _sha256_file(p))
    return snap


def _materialize_probe_files(probe_dir: Path, files: Any) -> None:
    if not files:
        return
    if not isinstance(files, dict):
        raise ValueError("probe files must be a mapping of relative path -> content")
    base = probe_dir.resolve()
    for rel_raw, content in files.items():
        if not isinstance(rel_raw, str) or not rel_raw or "\x00" in rel_raw:
            raise ValueError(f"invalid probe file path: {rel_raw!r}")
        rel_path = Path(rel_raw)
        if rel_path.is_absolute() or rel_path.drive or rel_path.root or ".." in rel_path.parts:
            raise ValueError(f"probe file path escapes sandbox directory: {rel_raw!r}")
        target = (base / rel_path).resolve(strict=False)
        try:
            inside = target.is_relative_to(base) and target != base
        except ValueError:
            inside = False
        if not inside:
            raise ValueError(f"probe file path escapes sandbox directory: {rel_raw!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, (bytes, bytearray)):
            target.write_bytes(bytes(content))
        elif isinstance(content, str):
            target.write_text(content, encoding="utf-8")
        elif isinstance(content, dict) and isinstance(content.get("base64"), str):
            try:
                raw_bytes = base64.b64decode(content["base64"], validate=True)
            except Exception as exc:
                raise ValueError(f"invalid base64 content for probe file {rel_raw!r}") from exc
            target.write_bytes(raw_bytes)
        else:
            raise ValueError(f"unsupported probe file content for {rel_raw!r}")


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _validate_tool_args(arguments: dict[str, Any] | None, schema: dict[str, Any] | None) -> dict[str, Any]:
    if arguments is None:
        args: dict[str, Any] = {}
    elif not isinstance(arguments, dict):
        raise ValueError("tool arguments must be a JSON object")
    else:
        args = dict(arguments)
    if not schema:
        return args
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        raise ValueError("tool parameter schema must have type='object'")
    for req_key in (schema.get("required") or []):
        if req_key not in args:
            raise ValueError(f"missing required argument: {req_key!r}")
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    if schema.get("additionalProperties") is False:
        for key in args:
            if key not in props:
                raise ValueError(f"unexpected argument: {key!r}")
    for key, val in args.items():
        pspec = props.get(key)
        if not isinstance(pspec, dict):
            continue
        expected = pspec.get("type")
        if isinstance(expected, str):
            if not _matches_json_type(val, expected):
                raise ValueError(f"argument {key!r} expected type {expected!r}")
        elif isinstance(expected, list):
            if not any(_matches_json_type(val, str(t)) for t in expected):
                raise ValueError(f"argument {key!r} expected one of types {expected!r}")
    return args


_ABS_OR_TRAV_RE = re.compile(r"(?:^[A-Za-z]:[/\\]|^[/\\]{1,2}|(?:^|[/\\])\.\.(?:[/\\]|$))")


def _check_path_guard_value(path_guard: Any, val: Any, pspec: dict[str, Any], key_hint: str, *, readonly: bool) -> None:
    if isinstance(val, dict):
        props = pspec.get("properties") if isinstance(pspec.get("properties"), dict) else {}
        for k, v in val.items():
            sub_spec = props.get(k) if isinstance(props.get(k), dict) else {}
            _check_path_guard_value(path_guard, v, sub_spec, str(k), readonly=readonly)
        return
    if isinstance(val, (list, tuple)):
        item_spec = pspec.get("items") if isinstance(pspec.get("items"), dict) else {}
        for item in val:
            _check_path_guard_value(path_guard, item, item_spec, key_hint, readonly=readonly)
        return
    if not isinstance(val, str) or not val:
        return
    key_low = key_hint.lower()
    is_path_key = (
        pspec.get("format") == "path"
        or any(key_low == suf or key_low.endswith(suf) for suf in _PATH_ARG_SUFFIXES)
        or key_low in ("target", "src", "dst", "source", "dest", "destination", "input", "output")
    )
    looks_like_path = bool(_ABS_OR_TRAV_RE.search(val))
    if not (is_path_key or looks_like_path):
        return
    if readonly:
        path_guard.assert_read(val)
    else:
        path_guard.assert_write(val)


def _check_path_guard(path_guard: Any, args: dict[str, Any], schema: dict[str, Any] | None, *, readonly: bool) -> None:
    if path_guard is None:
        return
    root_schema = schema if isinstance(schema, dict) else {}
    _check_path_guard_value(path_guard, args, root_schema, "", readonly=readonly)


def _maybe_sync_catalog_tool(root: Any, name: str, version: str, meta: dict, *, enabled: bool) -> None:
    if not (Path(root) / ".fom").is_dir():
        return
    rec = meta.get("versions", {}).get(version)
    if not isinstance(rec, dict):
        return
    if rec.get("kind", meta.get("kind")) != "tool":
        return
    from fom import catalog
    catalog.sync_artifact_tool(root, name, version=version, rec=rec, enabled=enabled)


def publish(
    root: Any, name: str, source: Any, *, summary: str = "", origin: str = "unspecified",
    source_refs: Any = None, comparison: Any = None, kind: str | None = None,
    tool_spec: dict[str, Any] | None = None,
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
    kind = ("tool" if src.suffix.lower() in _TOOL_EXTS else "file") if kind is None else kind
    if kind not in _VALID_KINDS:
        raise ValueError("kind must be 'tool' or 'file'")
    summary_text = "" if summary is None else str(summary)
    origin_text = "unspecified" if origin is None else str(origin)
    try:
        json.dumps(comparison, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("comparison must be JSON serializable") from exc

    raw_spec = tool_spec
    if raw_spec is None and kind == "tool" and src.suffix.lower() == ".py":
        raw_spec = _extract_tool_spec_from_source(src)
    norm_spec = (
        _normalize_tool_spec(raw_spec, fallback_name=name, fallback_summary=summary_text)
        if raw_spec is not None else None
    )

    adir = _artifact_dir(root, name)
    meta_path = adir / "meta.json"
    if meta_path.is_file():
        adir, meta = _load_meta(root, name)
    else:
        if adir.exists() and not (adir.is_dir() and not any(adir.iterdir())):
            raise ValueError(f"artifact directory exists without valid meta.json: {adir}")
        meta = {"name": name, "kind": kind, "created_at": db.now_iso(), "updated_at": None,
                "adopted": None, "adopted_at": None, "versions": {}, "history": [], "last_handoff": None}

    versions = meta.setdefault("versions", {})
    version = f"v{max((int(v[1:]) for v in versions if _VER_RE.fullmatch(v)), default=0) + 1}"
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
        if "sha256:" + _sha256_file(dst) != src_digest:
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

    now = db.now_iso()
    rec = {"version": version, "filename": filename, "digest": src_digest, "size": size, "kind": kind,
           "summary": summary_text, "origin": origin_text, "source_refs": refs, "comparison": comparison,
           "created_at": now, "stale": False, "stale_reason": None, "stale_refs": [], "stale_at": None,
           "ever_adopted": False, "tool_spec": norm_spec, "verification": None}
    try:
        versions[version] = rec
        meta["kind"], meta["updated_at"] = kind, now
        meta.setdefault("history", []).append(
            {"action": "publish", "version": version, "at": now, "summary": summary_text,
             "origin": origin_text, "source_refs": list(refs)}
        )
        db.atomic_write_json(meta_path, meta)
    except Exception:
        versions.pop(version, None)
        _cleanup_dir(final_dir)
        raise
    return {"name": name, "version": version, "kind": kind, "filename": filename,
            "path": str(final_dir / "files" / filename), "digest": src_digest, "size": size,
            "summary": summary_text, "origin": origin_text, "source_refs": list(refs),
            "comparison": comparison, "created_at": now, "stale": False, "adopted": False,
            "ever_adopted": False, "status": "candidate", "tool_spec": norm_spec, "verification": None}


def list_artifacts(root: Any) -> list[dict]:
    """Return compact summaries of all artifacts in the store."""
    artbase = _artifacts_dir(root)
    if not artbase.is_dir():
        return []
    out: list[dict] = []
    for adir in sorted((p for p in artbase.iterdir() if p.is_dir()), key=lambda p: p.name):
        meta = db.read_json(adir / "meta.json")
        if not isinstance(meta, dict):
            continue
        versions, adopted = meta.get("versions", {}), meta.get("adopted")
        adopted_rec = versions.get(adopted) if adopted else None
        vers_out, candidates = [], []
        for v in _sorted_versions(versions):
            rec, status = versions[v], _status_of(meta, v, versions[v])
            if status == "candidate":
                candidates.append(v)
            vers_out.append({"version": v, "status": status, "stale": bool(rec.get("stale")),
                             "adopted": adopted == v, "ever_adopted": bool(rec.get("ever_adopted")),
                             "digest": rec.get("digest"), "size": rec.get("size"),
                             "summary": rec.get("summary", ""), "origin": rec.get("origin", ""),
                             "source_refs": list(rec.get("source_refs", [])), "created_at": rec.get("created_at"),
                             "tool_spec": rec.get("tool_spec"), "verification": rec.get("verification")})
        out.append({"name": meta.get("name", adir.name), "kind": meta.get("kind", "file"),
                    "adopted": adopted, "adopted_stale": bool(adopted_rec and adopted_rec.get("stale")),
                    "adopted_usable": bool(adopted_rec and not adopted_rec.get("stale")),
                    "candidates": candidates, "versions": vers_out,
                    "updated_at": meta.get("updated_at"), "last_handoff": meta.get("last_handoff")})
    return out


def inspect(root: Any, name: str, version: Any = None) -> dict:
    """Show metadata and verify stored bytes for one artifact (or one version)."""
    adir, meta = _load_meta(root, name)
    versions = meta.get("versions", {})
    if version is not None:
        v = _norm_version(version)
        _require_version(versions, name, v)
        selected = [v]
    else:
        selected = _sorted_versions(versions)
    adopted = meta.get("adopted")
    vers_out, candidates, previous = [], [], []
    for v in selected:
        rec = versions[v]
        status, actual, path = _integrity(adir, v, rec)
        derived = _status_of(meta, v, rec)
        if derived == "candidate":
            candidates.append(v)
        elif derived == "previous":
            previous.append(v)
        vers_out.append({"version": v, "kind": rec.get("kind", meta.get("kind", "file")),
                         "filename": rec.get("filename"), "path": str(path), "digest": rec.get("digest"),
                         "actual_digest": actual, "size": rec.get("size"), "summary": rec.get("summary", ""),
                         "origin": rec.get("origin", ""), "source_refs": list(rec.get("source_refs", [])),
                         "comparison": rec.get("comparison"), "created_at": rec.get("created_at"),
                         "stale": bool(rec.get("stale")), "stale_reason": rec.get("stale_reason"),
                         "stale_refs": list(rec.get("stale_refs", [])), "stale_at": rec.get("stale_at"),
                         "adopted": adopted == v, "ever_adopted": bool(rec.get("ever_adopted")),
                         "status": derived, "integrity": status, "verified": status == "ok",
                         "tool_spec": rec.get("tool_spec"), "verification": rec.get("verification")})
    adopted_usable, adopted_integrity, adopted_stale = False, None, False
    if adopted and adopted in versions:
        arec = versions[adopted]
        adopted_stale = bool(arec.get("stale"))
        adopted_integrity, _, _ = _integrity(adir, adopted, arec)
        adopted_usable = not adopted_stale and adopted_integrity == "ok"
    ptr = _pointer_path(root, name)
    return {"name": name, "kind": meta.get("kind", "file"), "created_at": meta.get("created_at"),
            "updated_at": meta.get("updated_at"), "adopted": adopted, "adopted_at": meta.get("adopted_at"),
            "adopted_stale": adopted_stale, "adopted_integrity": adopted_integrity,
            "adopted_usable": adopted_usable, "candidates": candidates, "previous": previous,
            "versions": vers_out, "history": list(meta.get("history", [])),
            "last_handoff": meta.get("last_handoff"), "handoff_pointer": str(ptr) if ptr.is_file() else None}


def adopt(root: Any, name: str, version: Any = None, note: str = "") -> dict:
    """Promote one non-stale version to the artifact's adopted version."""
    adir, meta = _load_meta(root, name)
    v = _select_version(meta, name, version, default="latest")
    rec = meta["versions"][v]
    if rec.get("stale"):
        raise ValueError(f"cannot adopt stale version {v} of artifact {name!r}: {rec.get('stale_reason') or 'stale'}")
    previous, now = meta.get("adopted"), db.now_iso()
    if previous == v:
        return {"name": name, "action": "adopt", "version": v, "previous": previous,
                "adopted": v, "changed": False, "at": now, "note": str(note or "")}
    res = _set_adopted(adir, meta, "adopt", v, previous, note, now)
    _maybe_sync_catalog_tool(root, name, v, meta, enabled=True)
    return res


def rollback(root: Any, name: str, to: Any = None, note: str = "") -> dict:
    """Roll back to a previously adopted, non-stale version."""
    adir, meta = _load_meta(root, name)
    versions, current = meta.get("versions", {}), meta.get("adopted")
    if not current:
        raise ValueError(f"artifact {name!r} has no adopted version to roll back from")
    if to is not None:
        target = _norm_version(to)
        rec = _require_version(versions, name, target)
        if target == current:
            raise ValueError(f"version {target} is already the adopted version of {name!r}")
        if rec.get("stale"):
            raise ValueError(f"cannot roll back to stale version {target} of artifact {name!r}: {rec.get('stale_reason') or 'stale'}")
        if not rec.get("ever_adopted"):
            raise ValueError(f"version {target} of artifact {name!r} was never adopted; use adopt instead")
    else:
        seq = [h.get("version") for h in meta.get("history", []) if h.get("action") in ("adopt", "rollback") and h.get("version")]
        target = next((v for v in reversed(seq) if v != current and (r := versions.get(v)) and not r.get("stale")), None)
        if target is None:
            raise ValueError(f"no previous non-stale adopted version to roll back to for artifact {name!r}")
    res = _set_adopted(adir, meta, "rollback", target, current, note, db.now_iso())
    _maybe_sync_catalog_tool(root, name, target, meta, enabled=True)
    return res


def mark_stale(root: Any, name: str, source_ref: str, reason: str = "", version: Any = None) -> dict:
    """Mark versions declaring ``source_ref`` as stale so they are not reused."""
    adir, meta = _load_meta(root, name)
    if not isinstance(source_ref, str) or not source_ref.strip():
        raise ValueError("source_ref must be a non-empty string")
    ref, versions = source_ref.strip(), meta.get("versions", {})
    vfilter = _norm_version(version) if version is not None else None
    if vfilter is not None:
        _require_version(versions, name, vfilter)
    targets = [v for v in _sorted_versions(versions) if (vfilter is None or v == vfilter) and ref in versions[v].get("source_refs", [])]
    if not targets:
        raise ValueError(f"no version of artifact {name!r} references source_ref {ref!r}")
    now = db.now_iso()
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
        if ref not in rec.setdefault("stale_refs", []):
            rec["stale_refs"].append(ref)
        affected.append({"version": v, "newly_stale": newly, "was_adopted": meta.get("adopted") == v})
    meta.setdefault("history", []).append({"action": "stale", "source_ref": ref, "reason": reason_text, "versions": list(targets), "at": now})
    meta["updated_at"] = now
    db.atomic_write_json(adir / "meta.json", meta)
    ptr_path = _pointer_path(root, name)
    pointer = db.read_json(ptr_path)
    if isinstance(pointer, dict) and pointer.get("version") in targets:
        prec = versions[pointer["version"]]
        pointer.update({"stale": True, "usable": False, "stale_reason": prec.get("stale_reason"),
                        "stale_refs": list(prec.get("stale_refs", [])), "marked_stale_at": now})
        db.atomic_write_json(ptr_path, pointer)
    adopted = meta.get("adopted")
    if adopted and adopted in targets:
        _maybe_sync_catalog_tool(root, name, adopted, meta, enabled=False)
    return {"name": name, "action": "stale", "source_ref": ref, "reason": reason_text,
            "affected": affected, "adopted": adopted,
            "adopted_stale": bool(adopted and versions[adopted].get("stale")), "at": now}


def verify_tool(root: Any, name: str, version: Any = None, *, timeout: float = 30.0) -> dict:
    """Run declared probes for a tool artifact inside isolated temporary directories."""
    adir, meta = _load_meta(root, name)
    v = _select_version(meta, name, version, default="latest")
    rec = meta["versions"][v]
    status, actual, path = _integrity(adir, v, rec)
    if status == "missing":
        raise FileNotFoundError(f"stored file missing for {name!r} version {v}: {path}")
    if status != "ok":
        raise ValueError(f"integrity check failed for {name!r} version {v}: expected {rec.get('digest')}, got {actual}")
    if rec.get("kind", meta.get("kind")) != "tool":
        raise ValueError(f"artifact {name!r} version {v} is not a tool artifact")
    if path.suffix.lower() not in _EXEC_EXTS:
        raise ValueError(f"unsupported executable tool extension: {path.suffix.lower()!r}")

    spec = rec.get("tool_spec") if isinstance(rec.get("tool_spec"), dict) else {}
    spec_digest = _tool_spec_digest(spec)
    params = spec.get("parameters") if isinstance(spec.get("parameters"), dict) else {}
    readonly = bool(spec.get("readonly") is True)
    probes = spec.get("probes") if isinstance(spec.get("probes"), list) else []
    if not probes:
        if params.get("required"):
            ver = {
                "ok": False,
                "digest": rec["digest"],
                "tool_spec_digest": spec_digest,
                "readonly": readonly,
                "isolation": "advisory_probe_dir_only",
                "at": db.now_iso(),
                "probe_count": 0,
                "results": [{
                    "name": "missing_probes",
                    "ok": False,
                    "error": "tool with required parameters must declare at least one probe",
                }],
            }
            rec["verification"] = ver
            meta["updated_at"] = ver["at"]
            db.atomic_write_json(adir / "meta.json", meta)
            return {**ver, "name": name, "version": v}
        probes = [{"name": "smoke", "args": {}, "expect_ok": True}]

    results: list[dict[str, Any]] = []
    for idx, probe in enumerate(probes):
        if not isinstance(probe, dict):
            results.append({"name": f"probe_{idx}", "ok": False, "error": "probe entry must be an object"})
            continue
        pname = str(probe.get("name") or f"probe_{idx}")
        pargs = probe.get("args") if isinstance(probe.get("args"), dict) else {}
        expect_ok = bool(probe.get("expect_ok", True))
        expect_contains = probe.get("expect_contains") or []
        expect_json = probe.get("expect_json")
        args_json = json.dumps(pargs, ensure_ascii=False)
        probe_timeout = max(0.1, min(300.0, float(min(timeout, spec.get("timeout_s", timeout)))))

        with tempfile.TemporaryDirectory(prefix="fom-tool-probe-") as td:
            probe_dir = Path(td).resolve()
            _materialize_probe_files(probe_dir, probe.get("files"))
            before = _snapshot_dir(probe_dir)
            cmd = _build_tool_cmd(path, args_json)
            env = _minimal_tool_env({
                "FOM_TOOL_ARGS": args_json,
                "FOM_WORKSPACE_ROOT": str(probe_dir),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            })
            rc, out, err, timed_out, _cancelled, elapsed_ms = _run_subprocess(
                cmd, cwd=probe_dir, env=env, stdin_data=args_json, timeout=probe_timeout
            )
            after = _snapshot_dir(probe_dir) if readonly else before

        combined = out + (("\n" + err) if err else "")
        ok = True
        error_msg = ""
        readonly_violation = False

        actual_ok = (rc == 0) and not timed_out
        if actual_ok != expect_ok:
            ok = False
            if timed_out:
                error_msg = f"probe timed out after {probe_timeout}s"
            else:
                error_msg = f"expected ok={expect_ok}, got returncode={rc}"

        if ok and expect_contains:
            for needle in expect_contains:
                if str(needle) not in combined:
                    ok = False
                    error_msg = f"output missing expected substring: {needle!r}"
                    break

        if ok and expect_json:
            try:
                parsed = json.loads(out)
            except json.JSONDecodeError as exc:
                ok = False
                error_msg = f"stdout is not valid JSON: {exc}"
            else:
                if not isinstance(parsed, dict):
                    ok = False
                    error_msg = "expected JSON object on stdout"
                elif isinstance(expect_json, dict):
                    for ek, ev in expect_json.items():
                        if ek not in parsed or parsed[ek] != ev:
                            ok = False
                            error_msg = f"expect_json mismatch for key {ek!r}: expected {ev!r}, got {parsed.get(ek)!r}"
                            break
                elif isinstance(expect_json, list):
                    for ek in expect_json:
                        if ek not in parsed:
                            ok = False
                            error_msg = f"expect_json missing key {ek!r}"
                            break

        if readonly and after != before:
            ok = False
            readonly_violation = True
            error_msg = "readonly tool mutated files during probe"

        entry: dict[str, Any] = {
            "name": pname,
            "ok": ok,
            "returncode": rc,
            "timed_out": timed_out,
            "duration_ms": round(elapsed_ms, 2),
        }
        if error_msg:
            entry["error"] = error_msg
        if readonly_violation:
            entry["readonly_violation"] = True
        results.append(entry)

    all_ok = all(r["ok"] for r in results)
    ver = {
        "ok": all_ok,
        "digest": rec["digest"],
        "tool_spec_digest": spec_digest,
        "readonly": readonly,
        "isolation": "advisory_probe_dir_only",
        "at": db.now_iso(),
        "probe_count": len(results),
        "results": results,
    }
    rec["verification"] = ver
    meta["updated_at"] = ver["at"]
    db.atomic_write_json(adir / "meta.json", meta)
    return {**ver, "name": name, "version": v}


def execute_tool(
    root: Any,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    version: Any = None,
    path_guard: Any = None,
    cancel: Any = None,
    timeout: float | None = None,
    allow_candidate: bool = False,
) -> dict:
    """Verify integrity, validate schema & path boundaries, and execute a tool artifact."""
    adir, meta = _load_meta(root, name)
    v = _select_version(meta, name, version, default="adopted")
    if meta.get("adopted") != v and not allow_candidate:
        raise ValueError(f"version {v} of artifact {name!r} is not adopted; pass allow_candidate=True to execute")
    rec = meta["versions"][v]
    if rec.get("stale"):
        raise ValueError(f"version {v} of artifact {name!r} is stale and cannot be executed: {rec.get('stale_reason') or 'stale'}")
    if rec.get("kind", meta.get("kind")) != "tool":
        raise ValueError(f"artifact {name!r} version {v} is not a tool artifact")
    status, actual, path = _integrity(adir, v, rec)
    if status == "missing":
        raise FileNotFoundError(f"stored file missing for {name!r} version {v}: {path}")
    if status != "ok":
        raise ValueError(f"integrity check failed for {name!r} version {v}: expected {rec.get('digest')}, got {actual}")
    if path.suffix.lower() not in _EXEC_EXTS:
        raise ValueError(f"unsupported executable tool extension: {path.suffix.lower()!r}")

    spec = rec.get("tool_spec") if isinstance(rec.get("tool_spec"), dict) else {}
    schema = spec.get("parameters") if isinstance(spec.get("parameters"), dict) else None
    validated_args = _validate_tool_args(arguments, schema)

    ver_info = rec.get("verification")
    verified_readonly = bool(
        spec.get("readonly") is True
        and isinstance(ver_info, dict)
        and ver_info.get("ok") is True
        and ver_info.get("digest") == rec.get("digest")
        and ver_info.get("readonly") is True
        and ver_info.get("tool_spec_digest") == _tool_spec_digest(spec)
    )
    _check_path_guard(path_guard, validated_args, schema, readonly=verified_readonly)

    eff_timeout = float(timeout) if timeout is not None else float(spec.get("timeout_s", 30.0))
    eff_timeout = max(0.1, min(300.0, eff_timeout))
    cwd = Path(root).resolve()
    args_json = json.dumps(validated_args, ensure_ascii=False)
    cmd = _build_tool_cmd(path, args_json)
    env = _minimal_tool_env({
        "FOM_TOOL_ARGS": args_json,
        "FOM_WORKSPACE_ROOT": str(cwd),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    })
    rc, raw_out, raw_err, timed_out, cancelled, elapsed_ms = _run_subprocess(
        cmd, cwd=cwd, env=env, stdin_data=args_json, timeout=eff_timeout, cancel=cancel
    )
    out = redact_text(raw_out)
    err = redact_text(raw_err)
    combined = out if not err else (f"{out}\n{err}" if out else err)
    ok = (rc == 0) and not timed_out and not cancelled
    return {
        "ok": ok,
        "name": name,
        "version": v,
        "digest": rec["digest"],
        "readonly": verified_readonly,
        "returncode": rc,
        "stdout": out,
        "stderr": err,
        "output": combined,
        "duration_ms": round(elapsed_ms, 2),
        "timed_out": timed_out,
    }


def handoff(root: Any, name: str, version: Any = None, note: str = "") -> dict:
    """Return (and persist) a verified pointer to an adopted or explicit version."""
    adir, meta = _load_meta(root, name)
    v = _select_version(meta, name, version, default="adopted")
    rec = meta["versions"][v]
    if rec.get("stale"):
        raise ValueError(f"version {v} of artifact {name!r} is stale and cannot be reused: {rec.get('stale_reason') or 'stale'}")
    status, actual, path = _integrity(adir, v, rec)
    if status == "missing":
        raise FileNotFoundError(f"stored file missing for {name!r} version {v}: {path}")
    if status != "ok":
        raise ValueError(f"integrity check failed for {name!r} version {v}: expected {rec.get('digest')}, got {actual}")
    now, ptr_path = db.now_iso(), _pointer_path(root, name)
    pointer = {"artifact": name, "name": name, "version": v, "kind": rec.get("kind", meta.get("kind", "file")),
               "adopted": meta.get("adopted") == v, "usable": True, "stale": False, "path": str(path),
               "filename": rec.get("filename"), "digest": rec.get("digest"), "size": rec.get("size"),
               "summary": rec.get("summary", ""), "origin": rec.get("origin", ""),
               "source_refs": list(rec.get("source_refs", [])), "comparison": rec.get("comparison"),
               "verified": True, "handed_at": now, "note": str(note or "")}
    db.atomic_write_json(ptr_path, pointer)
    meta["last_handoff"] = {"version": v, "at": now, "note": str(note or ""), "pointer_path": str(ptr_path)}
    meta["updated_at"] = now
    db.atomic_write_json(adir / "meta.json", meta)
    return {**pointer, "pointer_path": str(ptr_path)}


def _parse_comparison(value: Any) -> Any:
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            parsed = json.loads(value.strip())
            if isinstance(parsed, (dict, list)):
                return parsed
        except json.JSONDecodeError:
            pass
    return value


def _add_cmd(sub, name: str, help_text: str, func, args: Iterable[tuple] = ()) -> None:
    p = sub.add_parser(name, help=help_text)
    for flag, kwargs in args:
        p.add_argument(flag, **kwargs)
    p.set_defaults(func=func)


def _parse_json_arg(value: Any, *, allow_file: bool = False, label: str = "JSON") -> Any:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if allow_file and text.startswith("@"):
        text = Path(text[1:]).read_text(encoding="utf-8-sig")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid {label}: {exc}") from exc


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``artifact`` command group on an argparse subparsers action."""
    sub = subparsers.add_parser(
        "artifact", help="不可变制品库：发布工具/文件、校验探针、采用/回退、执行与交接指针"
    ).add_subparsers(dest="artifact_command", required=True)
    _add_cmd(sub, "publish", "把文件复制为新的不可变候选版本",
             lambda a: publish(a.root, a.name, a.source, summary=a.summary, origin=a.origin,
                               source_refs=a.source_ref, comparison=_parse_comparison(getattr(a, "compare", None)),
                               kind=a.kind, tool_spec=_parse_json_arg(getattr(a, "tool_spec", None), allow_file=True, label="tool_spec")),
             [("name", {"help": "制品名，如 workbook-analyzer"}), ("source", {"help": "要发布的源文件（仅单文件）"}),
              ("--summary", {"default": "", "help": "用途/改动摘要"}),
              ("--origin", {"default": "unspecified", "help": "来源，如 模型/会话/脚本版本"}),
              ("--source-ref", {"dest": "source_ref", "action": "append", "default": None, "metavar": "REF", "help": "来源引用（可重复），如 task:T1、file:data/a.xlsx"}),
              ("--compare", {"dest": "compare", "default": None, "metavar": "EVIDENCE", "help": "对照/比较证据：普通文本或 JSON 对象/数组"}),
              ("--kind", {"choices": _VALID_KINDS, "default": None, "help": "tool 或 file；省略时按扩展名推断"}),
              ("--tool-spec", {"dest": "tool_spec", "default": None, "metavar": "SPEC", "help": "工具规格 JSON 字符串或 @path.json"})])
    _add_cmd(sub, "list", "列出制品及版本、采用与过期状态", lambda a: list_artifacts(a.root))
    _add_cmd(sub, "inspect", "查看制品元数据并校验文件摘要", lambda a: inspect(a.root, a.name, version=a.version),
             [("name", {}), ("--version", {"default": None})])
    _add_cmd(sub, "adopt", "把某个非过期版本设为当前采用版本", lambda a: adopt(a.root, a.name, version=a.version, note=a.note),
             [("name", {}), ("--version", {"default": None, "help": "省略时取最新版本"}), ("--note", {"default": "", "help": "采用说明"})])
    _add_cmd(sub, "rollback", "回退到此前采用过且未过期的版本", lambda a: rollback(a.root, a.name, to=a.to, note=a.note),
             [("name", {}), ("--to", {"default": None, "help": "指定目标版本；省略时取最近一个未过期的前采用版本"}), ("--note", {"default": "", "help": "回退说明"})])
    _add_cmd(sub, "stale", "按来源引用把受影响版本标为过期", lambda a: mark_stale(a.root, a.name, a.source_ref, reason=a.reason, version=a.version),
             [("name", {}), ("--source-ref", {"dest": "source_ref", "required": True, "help": "失效的来源引用"}),
              ("--reason", {"default": "", "help": "过期原因"}), ("--version", {"default": None, "help": "只检查指定版本"})])
    _add_cmd(sub, "handoff", "输出供其他会话使用的校验交接指针", lambda a: handoff(a.root, a.name, version=a.version, note=a.note),
             [("name", {}), ("--version", {"default": None, "help": "省略时取当前采用版本"}), ("--note", {"default": "", "help": "交接备注"})])
    _add_cmd(sub, "verify", "在隔离临时目录运行工具制品探针并校验只读承诺",
             lambda a: verify_tool(a.root, a.name, version=a.version, timeout=a.timeout),
             [("name", {}), ("--version", {"default": None}), ("--timeout", {"type": float, "default": 30.0})])
    _add_cmd(sub, "run", "校验摘要与参数并执行已采用的工具制品",
             lambda a: execute_tool(a.root, a.name, _parse_json_arg(a.args, allow_file=True, label="args") or {},
                                    version=a.version, timeout=a.timeout),
             [("name", {}), ("--args", {"default": "{}"}), ("--version", {"default": None}),
              ("--timeout", {"type": float, "default": 30.0})])


__all__ = ["publish", "list_artifacts", "inspect", "adopt", "rollback", "mark_stale", "handoff", "verify_tool", "execute_tool", "register"]
