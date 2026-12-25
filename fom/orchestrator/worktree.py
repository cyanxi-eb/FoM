"""Write-isolation manager using Git worktrees or isolated output directories."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

_SAFE_WORKER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _validate_worker_id(worker_id: str) -> str:
    wid = str(worker_id or "").strip()
    if not wid or ".." in wid or not _SAFE_WORKER_ID.match(wid):
        raise ValueError(f"invalid worker_id: {worker_id!r}")
    return wid


class WorktreeManager:
    """Allocate and release isolated working paths for parallel workers."""

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self._allocations: dict[str, dict[str, Any]] = {}

    def _run_git(self, args: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def _is_git_repo(self) -> bool:
        try:
            proc = self._run_git(["rev-parse", "--is-inside-work-tree"], timeout=10.0)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return False
        return proc.returncode == 0 and proc.stdout.strip().lower() == "true"

    def allocate(self, worker_id: str, mode: str = "auto") -> dict[str, Any]:
        """Allocate an isolated worktree (for Git repos) or output directory."""
        wid = _validate_worker_id(worker_id)
        norm_mode = (mode or "auto").strip().lower()
        if norm_mode not in ("auto", "worktree", "dir"):
            raise ValueError(f"unknown mode {mode!r}; expected 'auto', 'worktree', or 'dir'")

        is_git = self._is_git_repo()
        use_worktree = norm_mode == "worktree" or (norm_mode == "auto" and is_git)
        if norm_mode == "worktree" and not is_git:
            raise RuntimeError(f"root is not a git repository: {self.root}")

        if use_worktree:
            wt_dir = self.root / ".fom" / "worktrees" / wid
            wt_dir.parent.mkdir(parents=True, exist_ok=True)
            branch = f"fom/worker/{wid}"
            if wt_dir.exists():
                info = {
                    "worker_id": wid,
                    "path": str(wt_dir),
                    "mode": "worktree",
                    "is_git": True,
                    "branch": branch,
                }
                self._allocations[wid] = info
                return dict(info)
            proc = self._run_git(["worktree", "add", "-b", branch, str(wt_dir), "HEAD"])
            if proc.returncode != 0:
                if norm_mode == "auto":
                    # e.g. freshly initialized repo with no commits yet
                    use_worktree = False
                else:
                    raise RuntimeError(
                        f"git worktree add failed: {(proc.stderr or proc.stdout).strip()}"
                    )
            else:
                info = {
                    "worker_id": wid,
                    "path": str(wt_dir),
                    "mode": "worktree",
                    "is_git": True,
                    "branch": branch,
                }
                self._allocations[wid] = info
                return dict(info)

        out_dir = self.root / ".fom" / "runs" / wid / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        info = {
            "worker_id": wid,
            "path": str(out_dir),
            "mode": "dir",
            "is_git": is_git,
        }
        self._allocations[wid] = info
        return dict(info)

    def release(self, worker_id: str, keep: bool = False) -> dict[str, Any]:
        """Release a previously allocated worktree or isolated directory."""
        wid = _validate_worker_id(worker_id)
        info = self._allocations.pop(wid, None)
        wt_dir = self.root / ".fom" / "worktrees" / wid
        run_root = self.root / ".fom" / "runs" / wid
        out_dir = run_root / "out"
        branch = info.get("branch") if info else f"fom/worker/{wid}"

        removed = False
        mode = info["mode"] if info else None
        path_str = info["path"] if info else None

        if mode == "worktree" or (mode is None and wt_dir.exists()):
            mode = "worktree"
            path_str = str(wt_dir)
            if not keep:
                if wt_dir.exists():
                    proc = self._run_git(["worktree", "remove", "--force", str(wt_dir)])
                    if proc.returncode != 0 and wt_dir.exists():
                        shutil.rmtree(wt_dir, ignore_errors=True)
                    removed = not wt_dir.exists()
                self._run_git(["worktree", "prune"])
                if branch:
                    self._run_git(["branch", "-D", branch])
        elif mode == "dir" or (mode is None and run_root.exists()):
            mode = "dir"
            path_str = str(out_dir)
            if not keep and run_root.exists():
                shutil.rmtree(run_root)
                removed = not run_root.exists()
        else:
            mode = mode or "none"
            path_str = path_str or ""

        return {
            "worker_id": wid,
            "path": path_str,
            "mode": mode,
            "kept": bool(keep),
            "removed": bool(removed),
        }
