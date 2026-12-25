"""Trusted runtime for self-modification generations.

Only declarative UI files and the editable Python selection below may be overlaid.
Trust anchors are never loaded from a model-authored generation.  This is an
explicitly approved modification mechanism, not an OS sandbox against malicious
same-account code: activated Python modules run with FoM's normal permissions.
"""

from __future__ import annotations

import hashlib
import importlib.abc
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

EDITION = "0.4-forge"
BOOT_TIMEOUT = 25.0
UI_FILES = ("desktop/ui/app.js", "desktop/ui/style.css", "desktop/ui/index.html")
# Only real editable source modules are included in a candidate.  New fom/<name>.py
# modules may be added later, but protected names are always refused.
EDITABLE_CORE = (
    "fom/activity.py",
    "fom/artifacts.py",
    "fom/catalog.py",
    "fom/experiment.py",
    "fom/improve.py",
    "fom/reconcile.py",
    "fom/trial.py",
    "fom/vision.py",
    "fom/work.py",
)
PROTECTED_CORE = {
    "fom/__init__.py",
    "fom/__main__.py",
    "fom/policy.py",
    "fom/host.py",
    "fom/state.py",
    "fom/magpie.py",
    "fom/selfmod.py",
}
_current = None


def app_root():
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", str(Path(sys.executable).parent))).resolve()
    return Path(__file__).resolve().parents[1]


def base_root():
    root = app_root()
    return root / "forge_base" if getattr(sys, "frozen", False) else root


def base_file(rel):
    return base_root() / rel


def default_state_base():
    p = os.environ.get("FOM_DESKTOP_HOME")
    if p:
        return Path(p)
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "FoM" / "Desktop"


def state_dir(base=None):
    override = os.environ.get("FOM_FORGE_STATE_DIR")
    if override:
        return Path(override).resolve()
    return (Path(base) if base is not None else default_state_base()).resolve() / "self"


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + str(os.getpid()) + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf8")
    os.replace(tmp, path)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def base_signature():
    h = hashlib.sha256(EDITION.encode())
    for rel in (*UI_FILES, *EDITABLE_CORE):
        h.update(rel.encode() + b"\0" + base_file(rel).read_bytes() + b"\0")
    return h.hexdigest()


def safe_rel(rel):
    """Return a normalized relative path confined to the overlay namespace."""
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts or not p.parts or any(c in rel for c in "\x00\\"):
        raise ValueError("unsafe overlay path")
    if rel not in UI_FILES and rel not in EDITABLE_CORE and rel not in PROTECTED_CORE:
        if not (len(p.parts) == 2 and p.parts[0] == "fom" and p.name.endswith(".py")):
            raise ValueError("not an editable overlay path: " + rel)
            # protected and paths outside the editable namespaces are refused
    if rel in PROTECTED_CORE:
        raise ValueError("protected trust file cannot be overlaid: " + rel)
    return rel


def file_manifest(root):
    """Hash only allowed files in an overlay root, refusing symlinks and escapes."""
    root = Path(root).resolve()
    out = {}
    for rel in UI_FILES:
        p = root / rel
        if p.is_symlink() or not p.is_file():
            raise ValueError("missing or linked UI file: " + rel)
        out[rel] = sha(p.read_bytes())
    fom = root / "fom"
    if fom.is_symlink() or not fom.is_dir():
        raise ValueError("missing overlay fom directory")
    for p in sorted(fom.glob("*.py")):
        rel = "fom/" + p.name
        if rel in PROTECTED_CORE:
            raise ValueError("protected trust file cannot be overlaid: " + rel)
        if p.is_symlink() or not p.is_file() or rel not in EDITABLE_CORE:
            raise ValueError("unexpected Python file in overlay: " + p.name)
        if p.stat().st_size > 1500000:
            raise ValueError("Python overlay file too large: " + rel)
        out[rel] = sha(p.read_bytes())
    if not out:
        raise ValueError("empty overlay")
    return out


MAX_RECORDS = 3


def _safe_generation_path(sd, gen):
    if not isinstance(gen, str) or not gen.startswith("g-") or not all(c.isalnum() or c == "-" for c in gen):
        raise ValueError("invalid generation id")
    return sd / "current"


def _candidate_dir(sd, cid):
    if not isinstance(cid, str) or not cid.startswith("c-") or not all(c.isalnum() or c == "-" for c in cid):
        raise ValueError("invalid candidate id")
    return sd / "candidates" / cid


def _records_dir(sd):
    return Path(sd) / "records"


def _record_id():
    return "p-" + time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()


def _diff_text(old, new, rel):
    import difflib
    old_lf = old.replace(b"\r\n", b"\n")
    new_lf = new.replace(b"\r\n", b"\n")
    if old_lf == new_lf and old != new:
        text = f"（{rel} 只有换行符 CRLF/LF 发生变化，内容没有变化。）\n"
        text += "".join(difflib.unified_diff(old.decode("utf8", "replace").splitlines(True), new.decode("utf8", "replace").splitlines(True), fromfile="a/" + rel, tofile="b/" + rel))
        return text
    note = ""
    if old != old_lf or new != new_lf:
        note = f"（{rel} 换行符差异已归一化后展示。）\n"
    return note + "".join(difflib.unified_diff(old_lf.decode("utf8", "replace").splitlines(True), new_lf.decode("utf8", "replace").splitlines(True), fromfile="a/" + rel, tofile="b/" + rel))


def _line_view(data):
    """Return (lines, eol, raw) for compact change-point diffing.

    Uniform CRLF/LF files are normalised to LF for comparison so a line-ending
    rewrite by the model does not turn the whole file into a "change point".
    Mixed line endings fall back to raw exact lines.
    """
    text = data.decode("utf8")
    has_crlf = "\r\n" in text
    lone_lf = "\n" in text.replace("\r\n", "")
    lone_cr = "\r" in text.replace("\r\n", "")
    if (has_crlf and lone_lf) or lone_cr:
        return text.splitlines(keepends=True), None, True
    eol = "\r\n" if has_crlf else ("\n" if "\n" in text else None)
    norm = text.replace("\r\n", "\n")
    return norm.splitlines(keepends=True), eol, False


def record_file_entry(base_bytes, after_bytes):
    """Change-point record for one file, relative to the frozen base source.

    Only changed chunks (opcodes and replacement lines) are stored; the full
    previous version is never copied.  Applying the ops forward rebuilds the
    exact after-bytes, which is how rollback materialises a previous point.
    """
    import difflib
    before_lines, _, braw = _line_view(base_bytes)
    after_lines, aeol, araw = _line_view(after_bytes)
    raw = bool(braw or araw)
    ops = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        ops.append({"tag": tag, "i1": i1, "i2": i2, "j1": j1, "j2": j2, "new": after_lines[j1:j2]})
    return {"before_sha": sha(base_bytes), "after_sha": sha(after_bytes), "ops": ops, "eol": aeol, "raw": raw}


def apply_file_entry(base_bytes, entry):
    if not isinstance(entry, dict):
        raise ValueError("回退记录损坏")
    if sha(base_bytes) != entry.get("before_sha"):
        raise ValueError("冻结基础文件与回退记录不一致")
    raw = bool(entry.get("raw"))
    if raw:
        lines = base_bytes.decode("utf8").splitlines(keepends=True)
    else:
        lines = base_bytes.decode("utf8").replace("\r\n", "\n").splitlines(keepends=True)
    for op in reversed(entry.get("ops") or []):
        tag = op.get("tag") if isinstance(op, dict) else None
        i1, i2 = int(op.get("i1", -1)), int(op.get("i2", -1))
        if tag not in ("replace", "delete", "insert") or not (0 <= i1 <= i2 <= len(lines)):
            raise ValueError("回退记录操作无效")
        lines[i1:i2] = list(op.get("new") or [])
    text = "".join(lines)
    if not raw:
        eol = entry.get("eol")
        if eol == "\r\n":
            text = text.replace("\n", "\r\n")
    data = text.encode("utf8")
    if sha(data) != entry.get("after_sha"):
        raise ValueError("回退记录校验失败")
    return data


def record_from_workspace(sd, workspace, cid, gid, title, *, changed_now=None, report_summary=None, created_at=None):
    """Create and persist one rollback modification-point record."""
    workspace = Path(workspace)
    files = {}
    diffs = []
    file_hashes = {}
    for rel in (*UI_FILES, *EDITABLE_CORE):
        base_bytes = base_file(rel).read_bytes()
        target = workspace / rel
        if target.is_symlink() or not target.is_file():
            raise ValueError("候选缺少文件：" + rel)
        after_bytes = target.read_bytes()
        file_hashes[rel] = sha(after_bytes)
        if after_bytes != base_bytes:
            files[rel] = record_file_entry(base_bytes, after_bytes)
            try:
                diffs.append(_diff_text(base_bytes, after_bytes, rel))
            except Exception:
                diffs.append(f"（{rel} 无法生成文本差异）\n")
    rec = {
        "schema": 1,
        "id": _record_id(),
        "generation": gid,
        "title": title or "改进 FoM",
        "created_at": created_at or time.time(),
        "source_candidate": cid,
        "changed": list(files),
        "changed_now": list(changed_now or files),
        "files": files,
        "file_hashes": file_hashes,
        "diff": "".join(diffs),
        "report_summary": report_summary or {},
    }
    write_json_atomic(_records_dir(sd) / (rec["id"] + ".json"), rec)
    return rec


def reconstruct_files(record):
    """Rebuild one recorded version's editable files from frozen base + point ops."""
    hashes = record.get("file_hashes") if isinstance(record, dict) else None
    if not isinstance(hashes, dict) or not hashes:
        raise ValueError("回退记录缺少文件哈希")
    files = {}
    for rel in (*UI_FILES, *EDITABLE_CORE):
        expected = hashes.get(rel)
        if not expected:
            raise ValueError("回退记录缺少文件：" + rel)
        base_bytes = base_file(rel).read_bytes()
        entry = (record.get("files") or {}).get(rel)
        data = apply_file_entry(base_bytes, entry) if entry else base_bytes
        if sha(data) != expected:
            raise ValueError("重建版本校验失败：" + rel)
        files[rel] = data
    return files


def _materialize_current(sd, record):
    """Keep exactly one materialised version on disk: state/current/."""
    sd = Path(sd)
    current = sd / "current"
    if record is None:
        if current.exists():
            import shutil
            shutil.rmtree(current, ignore_errors=True)
        return
    files = reconstruct_files(record)
    tmp = sd / ("current.new-" + str(os.getpid()) + "-" + os.urandom(2).hex())
    files_dir = tmp / "files"
    for rel, data in files.items():
        dest = files_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    manifest = {
        "schema": 1,
        "edition": EDITION,
        "base_signature": base_signature(),
        "file_hashes": record["file_hashes"],
        "generation": record["generation"],
        "created_at": record.get("created_at"),
        "title": record.get("title"),
        "source": "forge",
        "source_candidate": record.get("source_candidate"),
        "report": record.get("report_summary") or {},
    }
    write_json_atomic(tmp / "manifest.json", manifest)
    backup = sd / ("current.old-" + str(os.getpid()) + "-" + os.urandom(2).hex())
    if current.exists():
        os.replace(current, backup)
    try:
        os.replace(tmp, current)
    except Exception:
        if backup.exists() and not current.exists():
            os.replace(backup, current)
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if backup.exists():
        import shutil
        shutil.rmtree(backup, ignore_errors=True)


def _write_active(sd, records):
    records = list(records)
    write_json_atomic(Path(sd) / "active.json", {
        "schema": 2,
        "history": ["base", *[r["generation"] for r in records]],
        "current": records[-1]["generation"] if records else None,
        "records": [r["id"] for r in records],
    })


def _load_records(sd, ids):
    recs = []
    for pid in ids or []:
        if not isinstance(pid, str) or not all(c.isalnum() or c == "-" for c in pid):
            continue
        rec = read_json(_records_dir(sd) / (pid + ".json"), None)
        if isinstance(rec, dict) and isinstance(rec.get("generation"), str) and isinstance(rec.get("file_hashes"), dict):
            recs.append(rec)
    return recs


def _verify_legacy_generation(sd, gen):
    if not isinstance(gen, str) or not gen.startswith("g-") or not all(c.isalnum() or c == "-" for c in gen):
        raise ValueError("invalid generation id")
    gdir = Path(sd) / "generations" / gen
    manifest = read_json(gdir / "manifest.json", None)
    ok, why = _verify_manifest(gdir / "files", manifest)
    return ok, why, gdir, manifest


def ensure_schema(sd):
    """Read active pointer, migrating the old multi-generation layout once."""
    sd = Path(sd)
    data = read_json(sd / "active.json", None)
    if isinstance(data, dict) and data.get("schema") == 2:
        recs = _load_records(sd, data.get("records") if isinstance(data.get("records"), list) else [])
        # If the pointer listed records that vanished, repair from what is loadable.
        if [r["id"] for r in recs] != data.get("records"):
            _write_active(sd, recs)
        return recs
    hist = data.get("history") if isinstance(data, dict) else None
    if not isinstance(hist, list) or not hist or hist[0] != "base":
        hist = ["base"]
    recs = []
    for gen in hist[1:]:
        try:
            ok, _, gdir, manifest = _verify_legacy_generation(sd, gen)
            if not ok:
                continue
            rec = record_from_workspace(
                sd, gdir / "files", manifest.get("source_candidate") or (gdir.name), gen,
                manifest.get("title") or gen,
                changed_now=(manifest.get("report") or {}).get("changed"),
                report_summary={k: (manifest.get("report") or {}).get(k) for k in ("ok", "changed", "finished_at")},
                created_at=manifest.get("created_at"),
            )
            recs.append(rec)
        except Exception:
            continue
    recs = recs[-MAX_RECORDS:]
    if recs:
        _materialize_current(sd, recs[-1])
    _write_active(sd, recs)
    if recs:
        _log(sd, "migrate", history=hist, retained=[r["generation"] for r in recs])
    old_gens = sd / "generations"
    if old_gens.exists():
        import shutil
        shutil.rmtree(old_gens, ignore_errors=True)
    return recs


def _verify_manifest(root, manifest, *, check_base=True):
    if not isinstance(manifest, dict) or manifest.get("schema") != 1:
        return False, "unsupported overlay manifest"
    if check_base and (manifest.get("base_signature") != base_signature() or manifest.get("edition") != EDITION):
        return False, "generation was made for another base edition"
    files = manifest.get("files")
    if not isinstance(manifest.get("file_hashes"), dict) or not manifest.get("file_hashes"):
        return False, "invalid file map"
    for rel, digest in manifest["file_hashes"].items():
        try:
            safe_rel(rel)
            p = Path(root) / rel
            if p.is_symlink() or not p.is_file() or sha(p.read_bytes()) != digest:
                return False, "overlay file is missing or modified: " + rel
        except (OSError, ValueError) as exc:
            return False, str(exc)
    return True, "ok"


def _read_active(sd):
    recs = ensure_schema(sd)
    return {"history": ["base", *[r["generation"] for r in recs]], "records": recs, "current": recs[-1]["generation"] if recs else None}


def _verify_generation(sd, gen):
    try:
        recs = ensure_schema(sd)
        if not recs or recs[-1]["generation"] != gen:
            return False, "generation is not the retained current version", None, None
        cdir = Path(sd) / "current"
        manifest = read_json(cdir / "manifest.json", None)
        if not isinstance(manifest, dict) or manifest.get("generation") != gen:
            return False, "current manifest mismatch", None, None
        ok, why = _verify_manifest(cdir / "files", manifest)
        return ok, why, (cdir if ok else None), manifest
    except (OSError, ValueError) as exc:
        return False, str(exc), None, None


def _verify_preview(sd, cid):
    cdir = _candidate_dir(sd, cid)
    meta = read_json(cdir / "meta.json", None)
    report = read_json(cdir / "report.json", None)
    manifest = read_json(cdir / "manifest.json", None)
    if not isinstance(meta, dict) or meta.get("sealed") is not True:
        raise ValueError("candidate is not validated")
    ok, why = _verify_manifest(cdir / "workspace", manifest)
    if not ok:
        raise ValueError(why)
    if manifest.get("manifest_hash") != sha(json.dumps({"files": manifest.get("file_hashes"), "base": manifest.get("base_signature"), "edition": manifest.get("edition")}, ensure_ascii=True, sort_keys=True).encode()):
        raise ValueError("candidate manifest hash mismatch")
    return cdir / "workspace", manifest


def _log(sd, event, **data):
    try:
        sd.mkdir(parents=True, exist_ok=True)
        with (sd / "events.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **data}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _rollback_internal(sd, reason, bad=None):
    sd = Path(sd)
    recs = ensure_schema(sd)
    removed = []
    top = recs[-1]["generation"] if recs else "base"
    restored = None
    while recs:
        removed.append(recs.pop()["generation"])
        try:
            _materialize_current(sd, recs[-1] if recs else None)
            restored = recs[-1]["generation"] if recs else "base"
            break
        except Exception:
            restored = None
            continue
    if restored is None:
        _materialize_current(sd, None)
        recs = []
        restored = "base"
    _write_active(sd, recs)
    _log(sd, "rollback", from_generation=top, to_generation=restored, removed=removed, reason=reason, bad_generation=bad)
    return restored


def _recover_boot(sd, mode):
    if mode != "gui":
        return
    boot = read_json(sd / "boot.json", None)
    if not isinstance(boot, dict) or boot.get("ok") is not False:
        return
    gen = boot.get("generation")
    act = _read_active(sd)["history"]
    if gen and act[-1] == gen:
        # The previous GUI process installed the candidate but never confirmed its page.
        recovered = _rollback_internal(sd, "previous boot did not confirm: " + str(boot.get("reason", "no browser-ready handshake")), bad=gen)
        write_json_atomic(sd / "boot.json", {"generation": recovered, "ok": True, "recovered_at": time.time()})


def install(base=None, mode="cli", generation=None):
    """Select the effective generation and install the Python overlay finder.

    generation='base' forces an explicit frozen GUI. Other generation IDs require
    the verified active pointer. Preview operations never change active state.
    """
    global _current
    sd = state_dir(base)
    preview = os.environ.get("FOM_SELF_PREVIEW") or None
    root = None
    gen = None
    error = None
    manifest = None
    if preview:
        try:
            root, manifest = _verify_preview(sd, preview)
            gen = preview
        except (OSError, ValueError) as exc:
            error = str(exc)
            root = None
            _log(sd, "preview_rejected", candidate=preview, reason=error)
    else:
        try:
            _recover_boot(sd, mode)
            act = _read_active(sd)
            if generation == "base":
                act = {"history": ["base"]}
            elif generation is not None and act["history"][-1] != generation:
                raise ValueError("a newer generation took effect; refuse stale launch")
            while act["history"][-1] != "base":
                gen = act["history"][-1]
                ok, why, cdir, manifest = _verify_generation(sd, gen)
                if ok:
                    root = cdir / "files"
                    break
                _rollback_internal(sd, "generation validation failed: " + why, gen)
                act = _read_active(sd)
                gen = None
            if root is None:
                gen = None
            else:
                boot = read_json(sd / "boot.json", None)
                if mode == "gui":
                    attempts = int(boot.get("attempts", 0)) + 1 if isinstance(boot, dict) and boot.get("generation") == gen and boot.get("ok") is False else 1
                    write_json_atomic(sd / "boot.json", {"generation": gen, "ok": False, "started_at": time.time(), "attempts": attempts})
        except Exception as exc:  # corrupted state must fall back to base, never stop FoM starting
            error = str(exc)
            root = None
            gen = None
            manifest = None
    # Replace our previous finder (matters in tests), then put it before all other finders.
    sys.meta_path[:] = [f for f in sys.meta_path if getattr(f, "_fom_forge_finder", False) is not True]
    names = set()
    if root is not None and preview is None:
        for rel in manifest.get("file_hashes", {}):
            if rel.startswith("fom/") and rel.endswith(".py"):
                names.add("fom." + Path(rel).stem)
    elif root is not None and preview:
        for rel in manifest.get("file_hashes", {}):
            if rel.startswith("fom/") and rel.endswith(".py"):
                names.add("fom." + Path(rel).stem)
    if root is not None and names:
        sys.meta_path.insert(0, _OverlayFinder(root, names))
    _current = {"base": Path(base).resolve() if base is not None else None, "state": sd, "root": root, "generation": gen, "preview": preview, "manifest": manifest, "modules": sorted(names), "error": error}
    return dict(generation=gen, preview=preview, root=str(root) if root else None, modules=sorted(names), error=error, edition=EDITION, state=str(sd))


class _OverlayFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    _fom_forge_finder = True

    def __init__(self, root, names):
        self.root = Path(root)
        self.names = set(names)

    def find_spec(self, fullname, path=None, target=None):
        if fullname not in self.names:
            return None
        p = self.root / "fom" / (fullname.split(".", 1)[1] + ".py")
        return importlib.util.spec_from_loader(fullname, self, origin=str(p))

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        p = self.root / "fom" / (module.__name__.split(".", 1)[1] + ".py")
        module.__file__ = str(p)
        code = compile(p.read_text(encoding="utf8"), str(p), "exec")
        exec(code, module.__dict__)


def current_root():
    return Path(_current["root"]) if _current and _current.get("root") else None


def is_preview():
    return bool(os.environ.get("FOM_SELF_PREVIEW"))


def active_generation(base=None):
    sd = state_dir(base)
    return _read_active(sd)["history"][-1]


def needs_boot_watch(base=None):
    return not is_preview() and active_generation(base) != "base"


def asset_bytes(rel, default=b""):
    root = current_root()
    if root is not None and rel in (_current.get("manifest") or {}).get("file_hashes", {}):
        return (root / rel).read_bytes()
    p = base_file(rel)
    return p.read_bytes() if p.exists() else default


def mark_boot_ok(base=None):
    sd = state_dir(base)
    preview = os.environ.get("FOM_SELF_PREVIEW") or None
    if preview:
        token = os.environ.get("FOM_SELF_PROBE_TOKEN")
        if token and len(token) == 32 and all(c in "0123456789abcdef" for c in token):
            write_json_atomic(sd / "probes" / (token + ".json"), {"ok": True, "generation": preview, "at": time.time(), "edition": EDITION})
        return {"ok": True, "preview": preview}
    gen = active_generation(base)
    if gen != "base" and _current and _current.get("generation") == gen and current_root() is not None:
        write_json_atomic(sd / "boot.json", {"generation": gen, "ok": True, "confirmed_at": time.time()})
    return {"ok": True, "generation": None if gen == "base" else gen, "edition": EDITION}


def fail_boot(base=None, gen=None, reason="startup handshake timed out"):
    sd = state_dir(base)
    if os.environ.get("FOM_SELF_PREVIEW"):
        return False
    act = _read_active(sd)["history"]
    if gen and act[-1] == gen and gen != "base":
        boot = read_json(sd / "boot.json", None)
        if isinstance(boot, dict):
            boot["reason"] = reason
            write_json_atomic(sd / "boot.json", boot)
        _rollback_internal(sd, reason, gen)
        return True
    return False
