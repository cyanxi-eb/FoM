"""FoM Desktop GUI. Trusted launcher; UI and editable core modules may be overlaid by forge."""
import os, sys, base64, json, secrets, threading, ctypes, subprocess
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop import forge_runtime as rt

HERE = rt.base_root() / "desktop"


def _page_from(ui_root, forge_nonce=None):
    # Defense-in-depth: forge_nonce is injected strictly into the forge_ui.js IIFE closure
    # (never onto window, document, or DOM dataset) to stop untrusted/tampered UI code from
    # casually calling privileged forge_* actions. Because pywebview still shares one
    # WebView2 document context, this is NOT an OS or browser process sandbox; the real
    # strong boundaries remain the native before_close confirmation dialog and OS permissions.
    nonce = forge_nonce if forge_nonce is not None else secrets.token_hex(24)
    html = (ui_root / "index.html").read_text(encoding="utf8")
    css = rt.asset_bytes("desktop/ui/style.css").decode("utf8").replace(
        "ridge.jpg",
        "data:image/jpeg;base64," + base64.b64encode((ui_root / "ridge.jpg").read_bytes()).decode("ascii"),
    )
    vendor = ui_root / "vendor"
    vendor_js = "\n".join("<script>\n" + (vendor / f).read_text(encoding="utf8") + "\n</script>" for f in ["marked.js", "purify.js", "icons.js"])
    editable = "<script>\n" + rt.asset_bytes("desktop/ui/app.js").decode("utf8").replace("</script", "<\\/script") + "\n</script>"
    forge_src = rt.asset_bytes("desktop/forge_ui.js").decode("utf8").replace("/*FORGE_NONCE*/", json.dumps(nonce)).replace("</script", "<\\/script")
    forge = "<script>\n" + forge_src + "\n</script>"
    return html.replace("/*STYLES*/", css).replace("<!--SCRIPTS-->", vendor_js + "\n" + editable + "\n" + forge)


def page(forge_nonce=None):
    return _page_from(rt.base_root() / "desktop" / "ui", forge_nonce=forge_nonce)


class _JsApiFacade:
    """Minimal pywebview JS API facade exposing only request()."""

    def __init__(self, api):
        self._api = api

    def request(self, action, arg=None):
        return self._api.request(action, arg)


def _api(base, forge_nonce=None):
    from desktop import bridge as br
    from desktop.forge_bridge import ForgeBridgeMixin
    class Api(ForgeBridgeMixin, br.Bridge):
        pass
    api = Api(Path(base), os.environ.get("FOM_DESKTOP_ROOT"))
    nonce = forge_nonce if forge_nonce is not None else secrets.token_hex(24)
    api.set_forge_nonce(nonce)
    return api


def _probe_done():
    token = os.environ.get("FOM_SELF_PROBE_TOKEN")
    if not token:
        return False
    p = rt.state_dir() / "probes" / (token + ".json")
    d = rt.read_json(p, {})
    return isinstance(d, dict) and d.get("ok") is True


def _evidence_hold_done():
    hold = os.environ.get("FOM_FORGE_EVIDENCE_HOLD")
    return not hold or Path(hold).is_file()


def main():
    import webview
    base = Path(os.environ.get("FOM_DESKTOP_HOME", Path(os.environ["LOCALAPPDATA"]) / "FoM" / "Desktop"))
    smoke = "--forge-smoke" in sys.argv
    if os.environ.get("_FOM_RUNTIME_READY") != "1":
        rt.install(mode="gui", base=base)
    forge_nonce = secrets.token_hex(24)
    api = _api(base, forge_nonce=forge_nonce)
    if os.environ.get("FOM_DEBUG_PORT"):
        webview.settings["REMOTE_DEBUGGING_PORT"] = int(os.environ["FOM_DEBUG_PORT"])
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("FoM.Desktop.Workspace")
    from ctypes import wintypes
    user = ctypes.windll.user32
    try: user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception: pass
    rc = wintypes.RECT(); user.SystemParametersInfoW(48, 0, ctypes.byref(rc), 0)
    factor = user.GetDpiForSystem() / 96
    sw, sh = int((rc.right - rc.left) / factor), int((rc.bottom - rc.top) / factor)
    width, height = min(1230, sw - 46), min(820, sh - 48)
    ui_root = rt.base_root() / "desktop" / "ui"
    window = webview.create_window("FoM  ·  Freedom of Movement", html=page(forge_nonce=forge_nonce), js_api=_JsApiFacade(api), width=width, height=height, x=int(rc.left / factor) + (sw - width) // 2, y=int(rc.top / factor) + (sh - height) // 2, min_size=(min(800, width), min(550, height)), background_color="#101416", text_select=True)
    api._window = window
    failed_boot = {"failed": False}

    def on_show():
        try:
            hwnd = ctypes.c_void_p(window.native.Handle.ToInt64())
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)
        except Exception: pass

    def closing():
        hook = getattr(api, "before_close", None)
        if smoke: return True
        if hook: return hook(window, base)
        result = True
        if api._running:
            if not window.create_confirmation_dialog("FoM", "仍有会话在运行，停止全部任务并退出？"): return False
            api._cancel_all()
            for _ in range(100):
                if not api._running: break
                threading.Event().wait(.05)
        return result

    window.events.shown += on_show
    window.events.closing += closing
    if smoke:
        def close_smoke():
            # Evidence verification holds the candidate window open while the trusted
            # driver operates the real page over the WebView2 debug port.
            held = bool(os.environ.get("FOM_FORGE_EVIDENCE_HOLD"))
            for _ in range(600 if held else 180):
                if _probe_done() and _evidence_hold_done(): break
                threading.Event().wait(.1)
            try: window.destroy()
            except Exception: pass
        threading.Thread(target=close_smoke, daemon=True).start()
        webview.start(gui="edgechromium", storage_path=str(base / "WebView"), icon=str(HERE / "FoM.ico"))
        return 0 if _probe_done() else 1
    if rt.needs_boot_watch(base):
        gen = rt.active_generation(base)
        def watchdog():
            if api.wait_for_page(rt.BOOT_TIMEOUT):
                return
            try: rt.fail_boot(base, gen)
            finally:
                failed_boot["failed"] = True
                try: window.destroy()
                except Exception: pass
        threading.Thread(target=watchdog, daemon=True).start()
    webview.start(gui="edgechromium", storage_path=str(base / "WebView"), icon=str(HERE / "FoM.ico"))
    if failed_boot["failed"]:
        argv = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, str(Path(__file__).resolve())]
        subprocess.Popen(argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
