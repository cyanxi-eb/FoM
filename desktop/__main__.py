"""Frozen bootstrap entry for FoM Desktop. This module is trusted and never overlaid."""
from __future__ import annotations
import os, sys, subprocess
from pathlib import Path


def frozen():
    return bool(getattr(sys, 'frozen', False))


def command_root():
    if frozen():
        return Path(sys.executable).parent
    return Path(__file__).resolve().parents[1]


def cli_command(*args):
    if frozen():
        return [str(command_root() / 'fom.exe'), *args]
    return [sys.executable, str(command_root() / 'fom_cli.py'), *args]


def clean_env():
    env = os.environ.copy()
    for k in ('FOM_SELF_PREVIEW', 'FOM_SELF_PROBE_TOKEN', 'FOM_FORGE_TOKEN', 'FOM_FORGE_PID'):
        env.pop(k, None)
    return env


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if frozen() and ('--forge-smoke' in argv or os.environ.get('FOM_SELF_PREVIEW')):
        # The frozen GUI launcher is not a preview endpoint. It runs the trusted CLI
        # with a fresh process; only the launcher-approved broker may generate a probe env.
        return 4
    if frozen():
        args = ['--boot-gui']
    else:
        args = ['--boot-gui', *argv]
    return subprocess.run(cli_command(*args), env=clean_env()).returncode


if __name__ == '__main__':
    sys.exit(main())
