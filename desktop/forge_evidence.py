"""Trusted real-app evidence collector for self-modification candidates.

Launches the candidate desktop page in an isolated profile with WebView2 remote
debugging, operates the actual UI through the Chrome DevTools Protocol, and
saves screenshots, an animated operation recording (GIF via Pillow when
available), browser console/runtime logs and candidate process logs.  Stdlib
only except an optional Pillow import for the recording; never imports or
executes candidate Python modules in this process.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import struct
import subprocess
import threading
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit


class _WS:
    """Minimal RFC6455 client (text frames, masking, ping/pong) using stdlib sockets."""

    def __init__(self, url, timeout=10):
        u = urlsplit(url)
        if u.scheme != "ws" or not u.hostname:
            raise ValueError("invalid websocket url")
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port or 80}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake closed")
            buf += chunk
        head, self._buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("websocket handshake rejected: " + head[:120].decode("latin1", "replace"))
        self._send_lock = threading.Lock()
        self.closed = False

    def _recv_exact(self, n, timeout=2.0):
        parts = []
        while n > 0:
            if self._buf:
                part, self._buf = self._buf[:n], self._buf[n:]
                parts.append(part)
                n -= len(part)
                continue
            self.sock.settimeout(timeout)
            chunk = self.sock.recv(n)
            if not chunk:
                raise EOFError("websocket closed")
            parts.append(chunk)
            n -= len(chunk)
        return b"".join(parts)

    def send_frame(self, opcode, payload=b""):
        data = payload if isinstance(payload, bytes) else payload.encode("utf8")
        mask = os.urandom(4)
        n = len(data)
        head = bytearray([0x80 | opcode])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self._send_lock:
            self.sock.sendall(bytes(head) + mask + masked)

    def send_text(self, text):
        self.send_frame(0x1, text)

    def recv_text(self, timeout=1.0):
        fragments = []
        while True:
            b1, b2 = self._recv_exact(2, timeout)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2, timeout))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8, timeout))[0]
            mask = self._recv_exact(4, timeout) if masked else None
            payload = self._recv_exact(length, timeout) if length else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self.send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise EOFError("websocket close frame")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf8", "replace")
                continue

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class CDP:
    """Synchronous CDP client with a reader thread for events and screencast frames."""

    def __init__(self, ws_url):
        self.ws = _WS(ws_url)
        self._id = 0
        self._lock = threading.Lock()
        self._cv = threading.Condition()
        self._pending = {}
        self._events = []
        self._frames = []
        self._closed = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _next_id(self):
        with self._lock:
            self._id += 1
            return self._id

    def send_nowait(self, method, params=None):
        i = self._next_id()
        self.ws.send_text(json.dumps({"id": i, "method": method, "params": params or {}}))
        return i

    def send(self, method, params=None, timeout=15.0):
        i = self._next_id()
        with self._cv:
            self._pending[i] = None
        self.ws.send_text(json.dumps({"id": i, "method": method, "params": params or {}}))
        end = time.monotonic() + timeout
        with self._cv:
            while self._pending.get(i) is None:
                left = end - time.monotonic()
                if left <= 0:
                    self._pending.pop(i, None)
                    raise TimeoutError("CDP timeout: " + method)
                self._cv.wait(min(left, 0.25))
            msg = self._pending.pop(i)
        if "error" in msg:
            raise RuntimeError(str(msg["error"].get("message") or msg["error"]))
        return msg.get("result") or {}

    def _read_loop(self):
        while not self._closed:
            try:
                raw = self.ws.recv_text(timeout=0.5)
            except socket.timeout:
                continue
            except Exception:
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if "id" in msg:
                with self._cv:
                    if msg["id"] in self._pending:
                        self._pending[msg["id"]] = msg
                        self._cv.notify_all()
                continue
            method = msg.get("method")
            params = msg.get("params") or {}
            if method == "Page.screencastFrame":
                if len(self._frames) < 120:
                    try:
                        self._frames.append((time.time(), base64.b64decode(params.get("data", ""))))
                    except Exception:
                        pass
                sid = params.get("sessionId")
                if sid is not None:
                    try:
                        self.send_nowait("Page.screencastFrameAck", {"sessionId": sid})
                    except Exception:
                        pass
            else:
                with self._cv:
                    if len(self._events) < 400:
                        self._events.append({"at": time.time(), "method": method, "params": params})
                    self._cv.notify_all()

    def evaluate(self, expr, await_promise=True, timeout=15.0):
        r = self.send("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": await_promise, "userGesture": True,
        }, timeout=timeout)
        if r.get("exceptionDetails"):
            detail = r["exceptionDetails"]
            desc = (detail.get("exception") or {}).get("description") or detail.get("text") or "JS evaluation failed"
            raise RuntimeError(str(desc)[:400])
        return (r.get("result") or {}).get("value")

    def screenshot(self, path):
        r = self.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}, timeout=15.0)
        data = base64.b64decode(r.get("data", ""))
        if not data:
            raise RuntimeError("empty screenshot")
        # Keep evidence files readable but bounded in size; Pillow is optional.
        try:
            from PIL import Image
            from io import BytesIO as _B
            im = Image.open(_B(data))
            if im.width > 1000:
                im = im.resize((1000, round(im.height * 1000 / im.width)), Image.Resampling.LANCZOS)
            buf = _B()
            im.save(buf, format="PNG", optimize=True)
            data = buf.getvalue()
        except Exception:
            pass
        Path(path).write_bytes(data)

    @property
    def events(self):
        with self._cv:
            return list(self._events)

    @property
    def frames(self):
        with self._cv:
            return list(self._frames)

    def close(self):
        self._closed = True
        try:
            self.ws.close()
        except Exception:
            pass


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _target_url(port, timeout=20.0):
    end = time.monotonic() + timeout
    last = ""
    while time.monotonic() < end:
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
            c.request("GET", "/json")
            resp = c.getresponse()
            data = resp.read()
            c.close()
            targets = json.loads(data.decode("utf8"))
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return t["webSocketDebuggerUrl"]
        except Exception as exc:
            last = str(exc)
        time.sleep(0.15)
    raise TimeoutError("candidate debug port did not expose a page" + (": " + last if last else ""))


def _wait_js(cdp, expr, timeout=15.0, interval=0.2):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if cdp.evaluate(expr):
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def _write_gif(frames, path, max_frames=24, duration=260):
    if not frames:
        return None
    try:
        from PIL import Image
    except Exception:
        return None
    # Pick evenly spread frames across the recording window.
    if len(frames) > max_frames:
        idx = [round(i * (len(frames) - 1) / (max_frames - 1)) for i in range(max_frames)]
        frames = [frames[i] for i in idx]
    images = []
    for _, raw in frames:
        try:
            img = Image.open(BytesIO(raw)).convert("RGB")
            w = min(img.width, 760)
            if img.width != w:
                img = img.resize((w, round(img.height * w / img.width)), Image.Resampling.LANCZOS)
            # Adaptive palette keeps the GIF small while staying readable.
            images.append(img.convert("P", palette=Image.Palette.ADAPTIVE))
        except Exception:
            continue
    if not images:
        return None
    try:
        images[0].save(path, save_all=True, append_images=images[1:], duration=duration, loop=0, optimize=True)
        return Path(path).name
    except Exception:
        return None


def _tour(cdp, evidence_dir):
    """Actually operate the running candidate page and collect evidence."""
    steps = []
    screenshots = []

    def step(name, ok, detail=""):
        steps.append({"name": name, "ok": bool(ok), "detail": str(detail)[:800], "at": time.time()})
        return bool(ok)

    def snap(name):
        p = Path(evidence_dir) / name
        cdp.screenshot(p)
        screenshots.append(name)
        return name

    def click(selector):
        return cdp.evaluate(
            "(sel=>{const e=document.querySelector(sel); if(!e) return false; e.click(); return true})(" + json.dumps(selector) + ")"
        )

    def click_nth(selector, idx):
        return cdp.evaluate(
            "((sel,i)=>{const list=[...document.querySelectorAll(sel)]; const e=list[i]; if(!e) return false; e.click(); return true})("
            + json.dumps(selector) + "," + str(int(idx)) + ")"
        )

    cdp.evaluate("""(()=>{window.__fomEvidenceErrors=window.__fomEvidenceErrors||[];if(!window.__fomEvHook){window.__fomEvHook=1;window.addEventListener('error',e=>window.__fomEvidenceErrors.push(String((e&&(e.message||e.error))||'error')));window.addEventListener('unhandledrejection',e=>window.__fomEvidenceErrors.push('rejection: '+String((e&&e.reason&&(e.reason.message||e.reason))||'')));}return true})()""")
    ready = _wait_js(cdp, "!!(document.querySelector('#shell') && document.querySelector('#rail .brand') && (document.querySelector('#draft') || document.querySelector('#content')))", timeout=18.0)
    title = cdp.evaluate("document.querySelector('#rail .brand b')?.textContent || document.title || ''") if ready else ""
    step("页面加载并完成桥接", ready, "brand=" + str(title))
    if not ready:
        return {"steps": steps, "screenshots": screenshots, "errors": ["通知页面未就绪"]}
    time.sleep(0.4)
    snap("01-home.png")
    step("首页截图", True, "已截取首页")

    # Operate the model picker popup.
    try:
        picked = click("[data-act=models]")
        time.sleep(1.6)
        info = cdp.evaluate("""JSON.stringify((()=>{const p=document.querySelector('#pop');const b=p&&p.querySelector('.row b');const r=e=>e?e.getBoundingClientRect():null;const pr=r(p), br=r(b);return {hidden:!p||p.hidden,title:b?.textContent||'',popW:pr?Math.round(pr.width):0,titleH:br?Math.round(br.height):0,opts:p?p.querySelectorAll('.model-opt').length:0}})())""")
        snap("02-model-picker.png")
        if picked:
            cdp.evaluate("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true})); true")
        step("打开模型选择器", bool(picked), info or "")
    except Exception as exc:
        step("打开模型选择器", False, str(exc))

    # Walk every enabled left navigation panel.
    try:
        panel_count = int(cdp.evaluate("document.querySelectorAll('#rail [data-act=panel]').length") or 0)
        for i in range(min(panel_count, 8)):
            label = cdp.evaluate("(i=>document.querySelectorAll('#rail [data-act=panel]')[i]?.textContent?.trim()||'')(" + str(i) + ")")
            ok = click_nth("#rail [data-act=panel]", i)
            time.sleep(0.9)
            snap(f"03-panel-{i + 1}.png")
            stats = cdp.evaluate("""JSON.stringify((()=>{const h=document.querySelector('#content h2')?.textContent||'';const b=document.querySelector('#content .body');return {heading:h,bodyLen:b?b.innerText.length:0,htmlLen:b?b.innerHTML.length:0}})())""")
            step("打开面板：" + str(label or i + 1), bool(ok), stats or "")
    except Exception as exc:
        step("遍历侧栏面板", False, str(exc))

    # Open and close extension workshop and settings dialogs.
    for action, name, shot in [("extensions", "扩展工坊", "04-extensions.png"), ("settings", "工作区设置", "05-settings.png")]:
        try:
            ok = click(f"[data-act={action}]")
            time.sleep(0.8)
            if cdp.evaluate("!!document.querySelector('#modal')?.open"):
                snap(shot)
                step("打开弹窗：" + name, bool(ok), "dialog open")
                click("#modal header [data-act=close]")
                time.sleep(0.25)
            else:
                step("打开弹窗：" + name, False, "dialog did not open")
        except Exception as exc:
            step("打开弹窗：" + name, False, str(exc))

    # Return to a fresh conversation and capture final state.
    try:
        click("[data-act=new]")
        time.sleep(0.6)
        snap("06-new-chat.png")
        step("返回新对话", True, "new chat rendered")
    except Exception as exc:
        step("返回新对话", False, str(exc))

    errors = []
    try:
        raw = cdp.evaluate("JSON.stringify(window.__fomEvidenceErrors||[])")
        errors = json.loads(raw or "[]")
    except Exception:
        pass
    return {"steps": steps, "screenshots": screenshots, "errors": errors}


def _collect_console(cdp):
    out = []
    for ev in cdp.events:
        method = ev.get("method")
        params = ev.get("params") or {}
        if method == "Runtime.exceptionThrown":
            d = params.get("exceptionDetails") or {}
            desc = (d.get("exception") or {}).get("description") or d.get("text") or "JS exception"
            out.append({"level": "error", "kind": "exception", "text": str(desc)[:800]})
        elif method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "warning", "assert"):
            args = []
            for a in params.get("args") or []:
                args.append(str(a.get("value", a.get("description", "")))[:400])
            out.append({"level": params.get("type"), "kind": "console", "text": " ".join(args)[:800]})
        elif method == "Log.entryAdded":
            e = params.get("entry") or {}
            if e.get("level") in ("error", "warning"):
                out.append({"level": e.get("level"), "kind": "log", "text": str(e.get("text", ""))[:800]})
    return out[-80:]


def collect_evidence(cid, run_dir, launch_cmd, env, evidence_dir, timeout=45.0):
    """Launch the candidate app, operate it through CDP, and save all evidence.

    Returns a JSON-serialisable dict.  ``launch_cmd`` is the command list that
    starts the candidate desktop page (normally fom.exe --forge-smoke or the
    source desktop/app.py in the disposable checkout).
    """
    evidence_dir = Path(evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    for stale in evidence_dir.iterdir():
        if stale.is_file() and (stale.name.startswith(("0", "recording", "candidate.log")) or stale.name == ".evidence_done"):
            try:
                stale.unlink()
            except OSError:
                pass
    log_path = evidence_dir / "candidate.log"
    done = evidence_dir / ".evidence_done"
    port = _free_port()
    run_env = dict(os.environ)
    run_env.update(env or {})
    run_env["FOM_DEBUG_PORT"] = str(port)
    run_env["FOM_FORGE_EVIDENCE_HOLD"] = str(done)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    started = time.time()
    proc = None
    result = {
        "ok": False, "candidate_id": cid, "started_at": started,
        "steps": [], "screenshots": [], "recording": None,
        "console": [], "candidate_log": "", "error": "",
    }
    try:
        with log_path.open("wb") as log:
            proc = subprocess.Popen(
                list(launch_cmd), cwd=str(run_dir), env=run_env,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=flags,
            )
            cdp = None
            try:
                ws_url = _target_url(port, timeout=min(22.0, timeout))
                cdp = CDP(ws_url)
                cdp.send("Runtime.enable")
                cdp.send("Page.enable")
                cdp.send("Log.enable")
                try:
                    cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 55, "maxWidth": 900, "maxHeight": 650, "everyNthFrame": 1})
                except Exception:
                    pass
                tour = _tour(cdp, evidence_dir)
                try:
                    cdp.send("Page.stopScreencast")
                except Exception:
                    pass
                time.sleep(0.25)
                frames = cdp.frames
                console = _collect_console(cdp)
                cdp.close()
                rec_name = _write_gif(frames, evidence_dir / "recording.gif")
                result.update(
                    steps=tour.get("steps") or [],
                    screenshots=tour.get("screenshots") or [],
                    recording=rec_name,
                    console=console,
                    page_errors=tour.get("errors") or [],
                )
                errors = [e for e in console if e.get("level") == "error"] + result["page_errors"]
                fatal = [str(e) for e in errors if "ResizeObserver" not in str(e)]
                result["errors"] = fatal[-20:]
                result["ok"] = bool(
                    result["steps"]
                    and result["steps"][0].get("ok")
                    and len(result["screenshots"]) >= 2
                    and not fatal
                )
                if not result["ok"] and not result["error"]:
                    if not result["steps"] or not result["steps"][0].get("ok"):
                        result["error"] = "候选页面未就绪"
                    elif fatal:
                        result["error"] = "候选页面运行时报错：" + str(fatal[0])[:300]
                    else:
                        result["error"] = "候选页面操作证据不足"
            finally:
                try:
                    done.write_text("1", encoding="utf8")
                except OSError:
                    pass
                if cdp is not None:
                    cdp.close()
                if proc is not None:
                    try:
                        rc = proc.wait(timeout=12)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        rc = -1
                    result["returncode"] = rc
                    if rc != 0 and not result["error"]:
                        result["error"] = "候选桌面进程退出码 " + str(rc)
    except Exception as exc:
        result["error"] = str(exc)[:600]
        try:
            done.write_text("1", encoding="utf8")
        except OSError:
            pass
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        result["candidate_log"] = log_path.read_text(encoding="utf8", errors="replace")[-4000:]
    except OSError:
        pass
    result["finished_at"] = time.time()
    result["elapsed_s"] = round(result["finished_at"] - started, 2)
    result["evidence_dir"] = str(evidence_dir)
    return result


def evidence_dir_for(state, cid):
    return Path(state) / "evidence" / cid


def read_asset(state, cid, name):
    """Read one evidence image by name for display in the trusted UI."""
    import re
    if not re.fullmatch(r"c-[0-9a-zA-Z-]{1,60}", str(cid)):
        raise ValueError("候选 ID 无效")
    if (
        not isinstance(name, str) or not name or len(name) > 160
        or any(c in name for c in "/\\\x00") or name in (".", "..")
        or Path(name).name != name
    ):
        raise ValueError("证据文件无效")
    base_dir = evidence_dir_for(state, cid).resolve()
    p = (base_dir / name).resolve()
    if (not p.is_relative_to(base_dir)) or p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".gif") or not p.is_file() or p.stat().st_size > 12 * 1024 * 1024:
        raise ValueError("证据不存在")
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}[p.suffix.lower()]
    return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode("ascii")
