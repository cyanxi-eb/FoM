"""Trusted CLI entry point. Dispatches single-process runtimes and generation execution."""
import os
import sys
import runpy
from pathlib import Path

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _clean(env=None):
    e = (env or os.environ).copy()
    for k in ("FOM_FORGE_TOKEN", "FOM_FORGE_PID"):
        e.pop(k, None)
    return e


def _exec_generation(generation, app_args=None):
    import subprocess
    args = ["--generation-exec", generation]
    app = ROOT / ("forge_base/desktop/app.py" if hasattr(sys, "_MEIPASS") else "desktop/app.py")
    if app_args is not None:
        args += [str(app), *app_args]
    return subprocess.run([sys.executable, *args], env=_clean()).returncode


def main():
    from desktop import forge_runtime as rt
    argv = sys.argv[1:]
    if argv[:1] == ["--run-unittest"]:
        from desktop import test_entry
        return test_entry.main()
    if argv[:1] in (["--forge-worker"], ["--selftest-run"], ["--forge-smoke"]):
        from desktop import forge_host
        return forge_host.main(argv)
    if argv[:1] == ["--vision-worker"]:
        from fom.vision import main as vision
        return vision()
    if argv[:1] == ["--boot-gui"]:
        # Let the child be the only process that records boot health; choose current active.
        gen = rt.active_generation()
        return _exec_generation(gen, [])
    if argv[:1] == ["--generation-exec"] and len(argv) >= 2:
        generation = argv[1]
        rest = argv[2:]
        is_app = bool(rest and Path(rest[0]).name == "app.py")
        is_probe = "--probe-token" in rest and "--preview-id" in rest
        if is_probe:
            token = rest[rest.index("--probe-token") + 1]; preview = rest[rest.index("--preview-id") + 1]
            if preview != generation: return 4
            os.environ["FOM_SELF_PREVIEW"] = preview; os.environ["FOM_SELF_PROBE_TOKEN"] = token
        rt.install(mode="gui" if is_app else "cli", generation=None if is_probe else generation)
        if not is_app:
            from fom.__main__ import main as cli
            sys.argv = ["fom", *rest]
            return cli()
        if "--probe-token" in rest and "--preview-id" in rest:
            token = rest[rest.index("--probe-token") + 1]
            preview = rest[rest.index("--preview-id") + 1]
            if generation == preview:
                os.environ["FOM_SELF_PREVIEW"] = preview
                os.environ["FOM_SELF_PROBE_TOKEN"] = token
        if "--forge-smoke" in rest:
            os.environ.pop("FOM_SELF_PREVIEW", None) if generation == "base" else None
        os.environ["_FOM_RUNTIME_READY"] = "1"
        sys.argv = ["app.py", "--forge-smoke"] if "--forge-smoke" in rest else ["app.py"]
        # In frozen builds import package modules from the full frozen source tree;
        # the PyInstaller app package is deliberately only an entry stub.
        package_root = ROOT / "forge_base" if hasattr(sys, "_MEIPASS") else ROOT
        if str(package_root) not in sys.path: sys.path.insert(0, str(package_root))
        # The frozen bootstrap's own `desktop` package has only the entry stub. Replace
        # its package search path before importing editable desktop modules.
        import types
        desktop_pkg = types.ModuleType("desktop")
        desktop_pkg.__path__ = [str(package_root / "desktop")]
        desktop_pkg.__package__ = "desktop"
        sys.modules["desktop"] = desktop_pkg
        app_path = package_root / "desktop" / "app.py"
        runpy.run_path(str(app_path), run_name="__main__")
        return 0
    rt.install(mode="cli")
    from fom.__main__ import main as cli
    return cli()


if __name__ == "__main__":
    sys.exit(main())
