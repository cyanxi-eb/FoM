"""FoM's own source forge.

Work in verified copies.  Same-account model code runs with normal permissions:
verification and explicit user activation reduce risk, but are not an OS sandbox.
Candidate code is never imported in the desktop process until the user activates
a validated generation (and closes this window).  The launcher imports the opaque
Python worker by module name inside its own runtime; a child command cannot opt
into executable modules through an environment variable.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


DESCRIPTION = "FoM 自修改工坊：复制源码、提案、隔离验收、采用到新代并回滚。界面资源与白名单核心模块可改，信任边界不在修改范围。"
CORE = ("fom/activity.py", "fom/artifacts.py", "fom/catalog.py", "fom/experiment.py", "fom/improve.py", "fom/reconcile.py", "fom/trial.py", "fom/vision.py", "fom/work.py")
UI = ("desktop/ui/app.js", "desktop/ui/style.css", "desktop/ui/index.html")
TRUST = ("fom/__init__.py", "fom/__main__.py", "fom/policy.py", "fom/host.py", "fom/state.py", "fom/magpie.py", "fom/selfmod.py", "desktop/forge_runtime.py", "desktop/forge_host.py", "desktop/forge_cli.py", "desktop/app.py", "fom_cli.py", "desktop/bridge.py")
FILES = UI + CORE


def root():
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", str(Path(sys.executable).parent))).resolve() / "forge_base"
    return Path(__file__).resolve().parents[1]


def runtime():
    from desktop import forge_runtime
    return forge_runtime


def base():
    return runtime().base_root()


def state():
    d = runtime().state_dir()
    (d / "candidates").mkdir(parents=True, exist_ok=True)
    return d


def digest(b):
    return hashlib.sha256(b).hexdigest()


def logs(d, event, **values):
    with (d / "events.jsonl").open("a", encoding="utf8") as f:
        f.write(json.dumps(dict(at=time.time(), event=event, **values), ensure_ascii=False) + "\n")


def atomic(path, value):
    runtime().write_json_atomic(path, value)


def read(path, default=None):
    return runtime().read_json(path, default)


def identity(prefix):
    return prefix + "-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]


def safe_diff(old, new, rel):
    import difflib
    text = "".join(difflib.unified_diff(old.decode("utf8", "replace").splitlines(True), new.decode("utf8", "replace").splitlines(True), fromfile="a/" + rel, tofile="b/" + rel))
    if old.replace(b"\r\n", b"\n") == new.replace(b"\r\n", b"\n") and old != new:
        text = f"（{rel} 只有换行符 CRLF/LF 发生变化，内容没有变化。可以用 selfmod write --crlf 保留 CRLF。）\n" + text
    return text


def candidate(cid):
    if not isinstance(cid, str) or not re.fullmatch(r"c-[0-9a-zA-Z-]{1,60}", cid):
        raise ValueError("候选 ID 无效")
    d = state() / "candidates" / cid
    return d


def seal(cid):
    """Hash a candidate's editable files and freeze them against further edits."""
    d = candidate(cid)
    w = d / "workspace"
    meta = read(d / "meta.json", {})
    if meta.get("sealed"):
        raise ValueError("已封存，创建后续候选再改")
    hashes = {}
    for rel in FILES:
        p = w / rel
        if p.is_symlink() or not p.is_file():
            raise ValueError("只能包含允许的普通文件：" + rel)
        hashes[rel] = digest(p.read_bytes())
    for p in (w / "fom").glob("*.py"):
        rel = "fom/" + p.name
        if rel not in CORE:
            raise ValueError("只能修改白名单内核模块，拒绝：" + rel)
    rt = runtime()
    rt.write_json_atomic(d / "manifest.json", {"schema": 1, "edition": rt.EDITION, "base_signature": rt.base_signature(), "file_hashes": hashes})
    # `files` is the baseline snapshot captured at start; keep it unchanged so
    # project() can still show what differs. Sealed hashes live in manifest.json.
    meta.update(sealed=True, sealed_at=time.time())
    atomic(d / "meta.json", meta)


def start(x=None):
    cid = identity("c")
    dest = candidate(cid)
    w = dest / "workspace"
    dest.mkdir(parents=True, exist_ok=False)
    for rel in FILES:
        p = w / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(effective_file(rel), p)
    meta = {"id": cid, "title": (x or {}).get("title", "改进 FoM")[:100] or "改进 FoM", "goal": (x or {}).get("goal", "")[:3000], "created_at": time.time(), "sealed": False, "status": "draft", "files": {rel: digest((w / rel).read_bytes()) for rel in FILES}, "runtime_edition": runtime().EDITION, "cwd_base": str(base()), "changed": [], "diff": "", "built_at": None, "verified_at": None}
    atomic(dest / "meta.json", meta)
    logs(state(), "draft", id=cid)
    return project(cid)


def project(cid):
    d = candidate(cid)
    m = read(d / "meta.json")
    if m is None:
        raise ValueError("候选不存在")
    cwd = str(d / "workspace")
    # Always compare against the effective base source, not the sealed snapshot:
    # a sealed candidate keeps its original edits visible, and a candidate made
    # against an older base shows differences honestly.
    actual = runtime().file_manifest(d / "workspace")
    changed = [r for r, h in actual.items() if h != digest(effective_file(r).read_bytes())]
    m["changed"] = changed
    frames = []
    for r in changed:
        new = (d / "workspace" / r).read_bytes()
        frames.append(safe_diff(effective_file(r).read_bytes(), new, r))
    m["diff"] = "".join(frames)
    report = read(d / "report.json")
    meta = dict(m)
    meta.update(workdir=cwd, base=str(base()), state=str(state()), files_allowed=list(FILES), protected=list(TRUST), report=report, active=read_active(state()), available=bool(read(d / "manifest.json")))
    return meta


def base_file(rel):
    return base() / rel


def effective_file(rel):
    """Current effective source (frozen base plus the active adopted generation)."""
    if rel not in FILES:
        return base_file(rel)
    rt = runtime()
    try:
        active = rt._read_active(state())["history"][-1]
        if active != "base":
            ok, reason, gdir, manifest = rt._verify_generation(state(), active)
            if ok:
                p = gdir / "files" / rel
                if p.is_file():
                    return p
    except Exception:
        pass
    return base_file(rel)


def read_active(d):
    rt = runtime()
    data = read(d / "active.json", {}) or {}
    hist = data.get("history") or ["base"]
    out = []
    for g in reversed(hist):
        if g == "base":
            out.append({"generation": "base", "created_at": None, "files": {}, "source": "frozen"})
        else:
            meta = read(d / "generations" / g / "manifest.json", {})
            out.append({"generation": g, "created_at": meta.get("created_at"), "title": meta.get("title"), "files": meta.get("file_hashes", {}), "source": meta.get("source")})
    return out


def validate_adopt(d):
    meta = read(d / "meta.json", {})
    rep = read(d / "report.json", {})
    rt = runtime()
    if not isinstance(meta, dict) or meta.get("sealed") is not True or not isinstance(rep, dict) or rep.get("ok") is not True:
        raise ValueError("候选尚未封存且通过验证")
    if read(d / "adopted.json"):
        raise ValueError("该候选已经采用过，请新建候选")
    manifest = read(d / "manifest.json")
    ok, why = rt._verify_manifest(d / "workspace", manifest)
    if not ok:
        raise ValueError(why)
    if rep.get("manifest_hash") != manifest.get("manifest_hash"):
        raise ValueError("验证记录对应的是另一版文件")
    if rep.get("candidate_id") != meta["id"] or rep.get("base_signature") != manifest["base_signature"]:
        raise ValueError("验证记录归属不符")
    if manifest.get("manifest_hash") and meta.get("manifest_hash") != manifest["manifest_hash"]:
        raise ValueError("候选用修改过的清单重新封存")
    actual = rt.file_manifest(d / "workspace")
    if rep.get("files") != actual or manifest.get("file_hashes") != actual:
        raise ValueError("候选文件在验证后变化，请重新验收入口")
    if not meta.get("changed") or meta.get("changed") != rep.get("changed"):
        raise ValueError("改动列表与验收记录不符")
    for key in ("tests", "smoke", "page_handshake"):
        if not isinstance(rep.get(key), dict) or rep[key].get("ok") is not True:
            raise ValueError("缺少通过证据：" + key)


def adopt(d):
    validate_adopt(d)
    meta = read(d / "meta.json", {})
    rep = read(d / "report.json", {})
    manifest = read(d / "manifest.json")
    rt = runtime()
    actual = rt.file_manifest(d / "workspace")
    if not any(k in meta["changed"] for k in FILES):
        raise ValueError("无改动")
    gid = identity("g")
    gdir = d.parent.parent / "generations" / gid
    target = gdir / "files"
    target.mkdir(parents=True, exist_ok=False)
    try:
        for r, h in actual.items():
            dest = target / r
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(d / "workspace" / r, dest)
            if digest(dest.read_bytes()) != h:
                raise ValueError("生成换代时文件发生变化")
        gen = dict(manifest)
        gen.update(created_at=time.time(), source="forge", source_candidate=meta["id"], report=rep, title=meta.get("title"))
        rt.write_json_atomic(gdir / "manifest.json", gen)
        sd = state()
        current = rt._read_active(sd)
        hist = current["history"]
        previous = hist[-1]
        hist.append(gid)
        rt.write_json_atomic(sd / "active.json", {"history": hist})
        atomic(d / "adopted.json", {"generation": gid, "at": time.time(), "previous": previous})
        meta.update(status="adopted", adopted_generation=gid)
        atomic(d / "meta.json", meta)
        logs(sd, "adopt", candidate=meta["id"], generation=gid, previous=previous)
    except Exception:
        shutil.rmtree(gdir, ignore_errors=True)
        raise
    return dict(generation=gid, previous=previous, restart_required=True, active=read_active(state()))


def resolve_candidate(cid):
    if isinstance(cid, Path):
        return cid
    if not isinstance(cid, str):
        raise ValueError("候选或代际 ID 无效")
    if re.fullmatch(r"c-[0-9a-zA-Z-]{1,60}", cid):
        d = candidate(cid)
        if (d / "meta.json").is_file():
            return d
    if re.fullmatch(r"g-[0-9a-zA-Z-]{1,70}", cid):
        for m in state().glob("candidates/*/adopted.json"):
            if read(m, {}).get("generation") == cid:
                return m.parent
    raise ValueError("候选或代际 ID 不存在")


def rollback_target(cid):
    d = resolve_candidate(cid)
    adopted = read(d / "adopted.json", {}) or {}
    gid = adopted.get("generation")
    active = runtime()._read_active(state())["history"]
    if not gid or len(active) < 2 or active[-1] != gid:
        raise ValueError("这条候选尚未生效，无法回滚该代")
    return gid


def rollback(cid):
    d = resolve_candidate(cid)
    gid = rollback_target(d)
    rt = runtime()
    hist = rt._read_active(state())["history"]
    hist.pop()
    rt.write_json_atomic(state() / "active.json", {"history": hist})
    logs(state(), "rollback", from_generation=gid, to_generation=hist[-1], reason="user rollback")
    return dict(generation=hist[-1], previous=gid, restart_required=True, active=read_active(state()))


def status():
    rt = runtime()
    active = rt._read_active(state())["history"]
    return dict(edition=rt.EDITION, base=str(base()), state=str(state()), active=active, current=rt.active_generation(), preview=rt.is_preview(), running_generation=rt._current.get("generation") if rt._current else None, boot=read(state() / "boot.json", {}), history=read_active(state()), closed=closed(), self_source=str(base()))


def closed():
    return read(state() / "closed.json", {})


def command_env(token=None):
    env = os.environ.copy()
    for k in ("FOM_SELF_PREVIEW", "FOM_SELF_PROBE_TOKEN", "FOM_FORGE_HOSTED", "FOM_DESKTOP_ROOT", "FOM_DESKTOP_HOME"):
        env.pop(k, None)
    if token:
        env["FOM_FORGE_TOKEN"] = token
    return env


def executable():
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).parent / "fom.exe")
    return None


def list_candidates():
    result = []
    for p in sorted(state().glob("candidates/*/meta.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        m = read(p, {})
        result.append({k: m.get(k) for k in ("id", "title", "goal", "status", "changed", "created_at", "adopted_generation")})
    return result


def write_file(cid, rel, content):
    if rel not in FILES:
        raise ValueError("仅可编辑白名单文件，受保护文件或未知路径拒绝：" + rel)
    d = candidate(cid)
    m = read(d / "meta.json")
    if m is None or m.get("sealed"):
        raise ValueError("候选不存在或已封存")
    p = d / "workspace" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        # Text passed via CLI keeps its exact line endings; callers wanting a text
        # file on Windows should pass CRLF explicitly or use --crlf.
        content = content.encode("utf8")
    if len(content) > 2_000_000:
        raise ValueError("文件过大")
    # Preserve a history of candidate changes locally for audit.
    cdir = d / "history"; cdir.mkdir(exist_ok=True)
    if p.exists():
        (cdir / (rel.replace("/", "_") + "." + uuid.uuid4().hex[:6])).write_bytes(p.read_bytes())
    p.write_bytes(content)
    logs(state(), "edit", id=cid, file=rel, bytes=len(content))
    return project(cid)


def _pid_alive(pid):
    if isinstance(pid, bool):
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def cancelled(cid):
    return read(state() / "cancelled.json", {}).get(cid, False)


def cancel_worker(cid):
    c = read(state() / "cancelled.json", {}) or {}; c[cid] = True; atomic(state() / "cancelled.json", c)
    return True


def run_checked(cmd, cwd, env, timeout, cid=None):
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0), start_new_session=os.name != "nt")
        end = time.monotonic() + timeout
        while proc.poll() is None:
            if time.monotonic() >= end:
                _kill(proc); return dict(ok=False, code=-1, output="验证命令超时", at=time.time())
            if cid and (cancelled(cid) or closed().get(cid)):
                _kill(proc); return dict(ok=False, code=-1, output="用户取消验证", at=time.time())
            time.sleep(0.2)
        data = proc.stdout.read() if proc.stdout else b""
        out = data.decode("utf8", "replace")
        return dict(ok=proc.returncode == 0, code=proc.returncode, output=out[-2500:], at=time.time())
    except OSError as exc:
        return dict(ok=False, code=-1, output=str(exc)[-600:], at=time.time())


def _kill(proc):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def prepare_run(d):
    """Disposable complete source checkout with only verified overlay files replaced."""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="fom-forge-run-"))
    run = tmp / "run"
    try:
        shutil.copytree(base(), run, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".ruff_cache", ".fom", "dist", "build", "*.spec", ".venv", "node_modules", "forge_runtime_new"))
        # The preview copy equals current source with candidate files overlaid.
        for rel in FILES:
            source = effective_file(rel)
            target = run / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        for rel in FILES:
            target = run / rel
            shutil.copyfile(d / "workspace" / rel, target)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return tmp, run


def desktop_python():
    """For source development, use the built desktop venv if it is available."""
    if executable():
        return None
    venv = Path(__file__).resolve().parents[1].parent / ".desktop-build" / ".venv" / "Scripts" / "python.exe"
    return str(venv) if venv.is_file() else None


def verify(cid, x=None):
    """Validate in a disposable copy using the trusted test suite, then real page bridge."""
    d = candidate(cid)
    m = read(d / "meta.json", {})
    if not m:
        raise ValueError("候选不存在")
    if read(d / "manifest.json") is None:
        seal(cid)
    manifest = read(d / "manifest.json")
    rt = runtime()
    if manifest.get("base_signature") != rt.base_signature() or manifest.get("edition") != rt.EDITION:
        raise ValueError("候选不是基于当前基础版本，请重新开始")
    actual = rt.file_manifest(d / "workspace")
    if actual != manifest.get("file_hashes"):
        raise ValueError("封存后文件发生变化，请新建候选")
    changed = [r for r, h in actual.items() if h != digest(effective_file(r).read_bytes())]
    if not changed:
        raise ValueError("没有改动，不需要采用")
    manifest["manifest_hash"] = digest(json.dumps({"files": manifest["file_hashes"], "base": manifest["base_signature"], "edition": manifest["edition"]}, ensure_ascii=True, sort_keys=True).encode())
    rt.write_json_atomic(d / "manifest.json", manifest)
    m.update(changed=changed, manifest_hash=manifest["manifest_hash"], status="verifying")
    atomic(d / "meta.json", m)
    # Clear prior cancellation before the run.
    cc = read(state() / "cancelled.json", {}) or {}; cc.pop(cid, None); atomic(state() / "cancelled.json", cc)
    token = secrets.token_hex(16)
    probe = state() / "probes" / (token + ".json")
    probe.parent.mkdir(parents=True, exist_ok=True)
    if probe.exists():
        probe.unlink()
    report = {"candidate_id": cid, "base_signature": manifest["base_signature"], "manifest_hash": manifest["manifest_hash"], "files": manifest["file_hashes"], "changed": changed, "started_at": time.time(), "ok": False}
    atomic(d / "report.json", report)
    tmp, run = prepare_run(d)
    try:
        env = command_env()
        env["FOM_SELF_PREVIEW"] = cid
        env["FOM_SELF_PROBE_TOKEN"] = token
        env["FOM_FORGE_STATE_DIR"] = str(state())
        env["PYTHONPATH"] = str(run) + os.pathsep + env.get("PYTHONPATH", "")
        with tempfile.TemporaryDirectory(prefix="fom-forge-profile-") as td:
            env["FOM_DESKTOP_HOME"] = str(Path(td) / "profile")
            env["FOM_DESKTOP_ROOT"] = str(Path(td) / "workspace")
            Path(env["FOM_DESKTOP_HOME"]).mkdir()
            Path(env["FOM_DESKTOP_ROOT"]).mkdir()
            rt.write_json_atomic(Path(env["FOM_DESKTOP_HOME"]) / "preferences.json", {"last": env["FOM_DESKTOP_ROOT"], "model": "freehand"})
            py = None
            if executable():
                # Frozen test harness runs under the normal Python host if available;
                # suite tests invoke sys.executable as a Python CLI. Self-test in the
                # frozen interpreter would launch fom.exe incorrectly in those tests.
                candidates = []
                if os.environ.get("FOM_FORGE_TEST_PYTHON"):
                    candidates.append(Path(os.environ["FOM_FORGE_TEST_PYTHON"]))
                candidates += [
                    Path.home()/".freehand/toolkit/venv/Scripts/python.exe",
                    Path.home()/"AppData/Local/Programs/Python/Python313/python.exe",
                    Path.home()/"AppData/Local/Programs/Python/Python315/python.exe",
                    Path("C:/Python315/python.exe"),
                    Path("C:/Python313/python.exe"),
                ]
                for cand in candidates:
                    if cand.is_file() and "python" in cand.name.lower():
                        py=str(cand);break
                if py:
                    cmd = [py, "-m", "unittest", "discover", "-s", str(run / "tests"), "-t", str(run)]
                else:
                    cmd = [executable(), "--selftest-run", str(run)]
            else:
                cmd = [sys.executable, str(run / "fom_cli.py"), "--selftest-run", str(run)]
            # Use the disposable copy as both import root and test cwd.
            rt.write_json_atomic(Path(td) / "trusted_tests_sha.json", {"sha": digest((base() / "fom" / "selfmod.py").read_bytes())})
            selftest_env = env.copy(); selftest_env.pop("FOM_SELF_PREVIEW", None); selftest_env.pop("FOM_SELF_PROBE_TOKEN", None)
            selftest_env.pop("FOM_FORGE_STATE_DIR", None)
            if py: selftest_env["FOM_FORGE_TEST_PYTHON"] = py
            raw = run_checked(cmd, run, selftest_env, 180, cid)
            selftest = read(tmp / "selftest.json", {}) or {}
            trusted_tests_sha = read(Path(td) / "trusted_tests_sha.json", {}) or {}
            actual_sha = selftest.get("tests_sha") or selftest.get("trusted_tests_sha")
            direct_tests = (executable() is not None and bool(py))
            if direct_tests:
                # Real Python CLI runner is trusted and no result file is needed; test files
                # are frozen and the candidate cannot edit them, so return code is the evidence.
                tests_ok = bool(raw.get("ok"))
                tests_output = str(raw.get("output") or "")
            else:
                tests_ok = bool(raw.get("ok") and selftest.get("ok") is True and isinstance(selftest.get("output"), str) and actual_sha and actual_sha == trusted_tests_sha.get("sha"))
                tests_output = str(selftest.get("output") or raw.get("output"))
            report["tests"] = {"ok": tests_ok, "code": raw.get("code"), "output": tests_output[-1800:], "at": time.time()}
            atomic(d / "report.json", report)
            if report["tests"].get("ok") and not (cancelled(cid) or closed().get(cid)):
                if executable():
                    app = [executable(), "--forge-smoke"]
                else:
                    app = [desktop_python() or sys.executable, str(run / "desktop" / "app.py"), "--forge-smoke"]
                smoke_env = env.copy(); smoke_env["FOM_SELF_PREVIEW"] = cid; smoke_env["FOM_SELF_PROBE_TOKEN"] = token
                report["smoke"] = run_checked(app, run, smoke_env, 30, cid)
                atomic(d / "report.json", report)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        wfile = state() / "workers" / (cid + ".json")
        if wfile.exists():
            try:
                info = read(wfile, None)
                pid = info.get("pid") if isinstance(info, dict) else None
                if pid in (None, os.getpid()) or not _pid_alive(pid):
                    wfile.unlink(missing_ok=True)
            except OSError:
                pass
    handshake = read(probe)
    good = isinstance(handshake, dict) and handshake.get("ok") is True and handshake.get("generation") == cid and handshake.get("edition") == rt.EDITION
    report["page_handshake"] = {"ok": good, "detail": "候选页面的真实 WebView 桥接已加载" if good else "候选页面未完成真实桥接握手"}
    is_cancelled = bool(cancelled(cid) or closed().get(cid))
    report["ok"] = (not is_cancelled) and bool(report.get("tests", {}).get("ok") and report.get("smoke", {}).get("ok") and good)
    if is_cancelled:
        report["cancelled"] = True
    report["finished_at"] = time.time()
    atomic(d / "report.json", report)
    m = read(d / "meta.json")
    if is_cancelled:
        m["status"] = "cancelled"
    else:
        m["status"] = "verified" if report["ok"] else "rejected"
    atomic(d / "meta.json", m)
    logs(state(), "verify", id=cid, ok=report["ok"], status=m["status"])
    return report


def verify_in_background(cid):
    candidate(cid)
    log = state() / "logs"; log.mkdir(exist_ok=True)
    out = log / (cid + ".log")
    if executable():
        cmd = [executable(), "--forge-worker", "verify", cid]
    else:
        cmd = [sys.executable, str(root() / "fom_cli.py"), "--forge-worker", "verify", cid]
    env = command_env()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with out.open("ab") as stream:
        p = subprocess.Popen(cmd, cwd=str(state()), env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, creationflags=flags)
    atomic(state() / "workers" / (cid + ".json"), {"pid": p.pid, "started_at": time.time(), "log": str(out)})
    return {"candidate": cid, "verifying": True, "pid": p.pid}


def worker_main(argv):
    if argv[:1] == ["verify"] and len(argv) == 2:
        try:
            verify(argv[1])
            return 0
        except Exception as exc:
            d = state() / "candidates" / argv[1]
            m = read(d / "meta.json", {}) or {}
            if m:
                m["status"] = "error"; atomic(d / "meta.json", m)
            logs(state(), "worker_error", id=argv[1], error=str(exc))
            return 1
    return 2


def adopt_safe(cid):
    try:
        return adopt(candidate(cid))
    except (OSError, ValueError) as exc:
        raise ValueError(str(exc)) from exc


def register(sub):
    p = sub.add_parser("selfmod", help="FoM 自修改工坊：复制源码、提案、隔离验收、采用到新代并回滚。界面资源与白名单核心模块可改，信任边界不在修改范围。")
    q = p.add_subparsers(dest="forge_command", required=True)
    q.add_parser("status", help="当前版本、生效代际、验证与启动状态").set_defaults(func=lambda a: status())
    q.add_parser("list", help="列出候选及其状态").set_defaults(func=lambda a: list_candidates())
    q.add_parser("new", help="复制基础源码到新候选，返回工作目录").set_defaults(func=lambda a: start({"title": a.title, "goal": a.goal}))
    for name in ("new", "begin"):
        if name == "begin":
            x = q.add_parser("begin", help="new 的别名")
            x.add_argument("--goal", default=""); x.add_argument("--title", default="改进 FoM"); x.set_defaults(func=lambda a: start({"title": a.title, "goal": a.goal}))
        else:
            q.choices["new"].add_argument("--goal", default=""); q.choices["new"].add_argument("--title", default="改进 FoM")
    x = q.add_parser("show", help="读取候选详情、diff 与报告"); x.add_argument("id"); x.set_defaults(func=lambda a: project(a.id))
    x = q.add_parser("read", help="读取候选工作副本中的文件"); x.add_argument("id"); x.add_argument("path")
    def rd(a):
        if a.path not in FILES: raise ValueError("路径不在允许编辑范围")
        p = candidate(a.id) / "workspace" / a.path
        if not p.is_file(): p = base_file(a.path)
        return {"path": a.path, "text": p.read_text(encoding="utf8")}
    x.set_defaults(func=rd)
    x = q.add_parser("write", help="写候选副本的白名单文件；内容从 stdin 或 --from 提供。--crlf 可把 LF 规范为 CRLF"); x.add_argument("id"); x.add_argument("path"); x.add_argument("--from-file", dest="source"); x.add_argument("--crlf", action="store_true", help="保留 Windows CRLF：把文本中的 LF 规范为 CRLF")
    def wr(a):
        if a.path not in FILES: raise ValueError("路径不在允许编辑范围")
        data = Path(a.source).read_bytes() if a.source else sys.stdin.buffer.read()
        if a.crlf:
            data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        res = write_file(a.id, a.path, data)
        return {"id": res["id"], "changed": res["changed"], "sealed": res["sealed"]}
    x.set_defaults(func=wr)
    x = q.add_parser("seal", help="冻结候选文件与基础版本指纹"); x.add_argument("id")
    def sl(a):
        seal(a.id); m = project(a.id); return {"id": a.id, "sealed": True, "changed": m["changed"], "manifest": read(candidate(a.id) / "manifest.json")}
    x.set_defaults(func=sl)
    x = q.add_parser("verify", help="在隔离副本中运行测试与真实界面冒烟，随后可审阅采用"); x.add_argument("id"); x.add_argument("--wait", action="store_true")
    def vr(a):
        if a.wait:
            m = read(candidate(a.id) / "meta.json", {}) or {}
            if m.get("sealed") is not True: seal(a.id)
            return verify(a.id)
        m = read(candidate(a.id) / "meta.json", {}) or {}
        if not m: raise ValueError("候选不存在")
        if m.get("sealed") is not True: seal(a.id)
        return verify_in_background(a.id)
    x.set_defaults(func=vr)
    x = q.add_parser("cancel", help="取消正在验证的候选"); x.add_argument("id")
    def cn(a):
        if read(candidate(a.id) / "meta.json", {}).get("sealed") is not True: raise ValueError("候选未封存")
        return {"cancelled": cancel_worker(a.id)}
    x.set_defaults(func=cn)
    # Adoption and rollback are deliberately NOT exposed as shell commands:
    # the model works in a copy with the same user permissions and must not be
    # handed a one-line self-approval path. Only the desktop user-confirmation
    # path calls adopt()/rollback().
    x = q.add_parser("events", help="最近自改记录"); x.set_defaults(func=lambda a: {"events": (state() / "events.jsonl").read_text(encoding="utf8").splitlines()[-80:] if (state() / "events.jsonl").exists() else []})
