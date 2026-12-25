"""Deterministic verifiers for FoM tasks (command, file_check, independent_review)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, Callable

from fom import state

try:
    from fom.runtime.job_object import attach_subprocess
except ImportError:
    attach_subprocess = None

VERIFIER_TYPES = ("command", "file_check", "independent_review")


def _validate_spec(spec: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise ValueError("verifier_spec must be a dict")
    if not spec:
        return {}
    vtype = spec.get("type")
    if vtype not in VERIFIER_TYPES:
        raise ValueError(f"unsupported verifier type {vtype!r}; expected one of {VERIFIER_TYPES}")
    if vtype == "command":
        cmd = spec.get("command")
        if not cmd or (isinstance(cmd, str) and not cmd.strip()):
            raise ValueError("command verifier requires non-empty 'command'")
    elif vtype == "file_check":
        path = spec.get("path")
        if not path or not str(path).strip():
            raise ValueError("file_check verifier requires non-empty 'path'")
    # Ensure JSON serializable.
    json.dumps(spec, ensure_ascii=False)
    return dict(spec)


def set_verifier_spec(
    root: Any,
    task_id: str,
    spec: dict[str, Any],
    actor: str = "user",
) -> dict[str, Any]:
    """Attach or update a task's ``verifier_spec``.

    Once a non-empty spec is set, ``actor="model"`` is forbidden from modifying it
    to prevent a model from tampering with its own grading criteria.
    """
    task_id = state._clean_str(task_id, "task_id", allow_empty=False)
    actor_clean = state._clean_str(actor, "actor") or "user"
    clean_spec = _validate_spec(spec)

    conn = state._connect_control(root)
    try:
        state._begin(conn)
        row = state._fetch_task(conn, task_id)
        existing_spec = state._load_json_dict(row["verifier_spec"] if "verifier_spec" in row.keys() else "{}")
        if existing_spec and actor_clean.lower() == "model":
            raise PermissionError(
                f"verifier_spec is locked for task {task_id}; actor 'model' cannot modify it"
            )
        now = state._now_iso()
        conn.execute(
            "UPDATE tasks SET verifier_spec = ?, updated_at = ? WHERE id = ?",
            (json.dumps(clean_spec, ensure_ascii=False), now, task_id),
        )
        state._add_event(
            conn,
            task_id,
            "verifier_spec_set",
            actor_clean,
            {"verifier_spec": clean_spec},
        )
        conn.commit()
        return state._task_dict(state._fetch_task(conn, task_id))
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val]
    return [str(val)]


def _run_command_verifier(
    root: Path,
    spec: dict[str, Any],
    timeout: float,
) -> tuple[bool, str, dict[str, Any]]:
    cmd = spec["command"]
    shell = isinstance(cmd, str)
    raw_cwd = spec.get("cwd")
    if raw_cwd:
        cwd_path = Path(raw_cwd)
        if not cwd_path.is_absolute():
            cwd_path = root / cwd_path
    else:
        cwd_path = root
    expect_exit = int(spec.get("expect_exit", 0))
    contains = _as_str_list(spec.get("contains"))
    not_contains = _as_str_list(spec.get("not_contains"))

    proc = subprocess.Popen(
        cmd,
        shell=shell,
        cwd=str(cwd_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    job = None
    job_attached = False
    if attach_subprocess is not None:
        try:
            job = attach_subprocess(proc)
            job_attached = job is not None
        except Exception:
            job = None
            job_attached = False

    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if job is not None:
                try:
                    job.terminate(1)
                except Exception:
                    pass
            try:
                proc.kill()
            except Exception:
                pass
            stdout, stderr = proc.communicate()
            evidence = f"command timed out after {timeout}s"
            return (
                False,
                evidence,
                {
                    "exit_code": None,
                    "expect_exit": expect_exit,
                    "timed_out": True,
                    "job_attached": job_attached,
                    "stdout_tail": (stdout or "")[-500:],
                    "stderr_tail": (stderr or "")[-500:],
                    "failures": [evidence],
                },
            )
        except Exception:
            if job is not None:
                try:
                    job.terminate(1)
                except Exception:
                    pass
            try:
                proc.kill()
            except Exception:
                pass
            raise
    finally:
        if job is not None:
            try:
                job.close()
            except Exception:
                pass

    combined = (stdout or "") + ("\n" + stderr if stderr else "")
    failures: list[str] = []
    if proc.returncode != expect_exit:
        failures.append(f"exit_code={proc.returncode}, expected={expect_exit}")
    for needle in contains:
        if needle not in combined:
            failures.append(f"missing expected substring: {needle!r}")
    for forbidden in not_contains:
        if forbidden in combined:
            failures.append(f"found forbidden substring: {forbidden!r}")

    passed = len(failures) == 0
    if passed:
        evidence = f"command passed (exit={proc.returncode})"
    else:
        evidence = "command failed: " + "; ".join(failures)
    return (
        passed,
        evidence,
        {
            "exit_code": proc.returncode,
            "expect_exit": expect_exit,
            "timed_out": False,
            "job_attached": job_attached,
            "stdout_tail": (stdout or "")[-500:],
            "stderr_tail": (stderr or "")[-500:],
            "failures": failures,
        },
    )


def _run_file_check_verifier(
    root: Path,
    spec: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    raw_path = str(spec["path"])
    target = Path(raw_path)
    if not target.is_absolute():
        target = root / target

    min_bytes = int(spec.get("min_bytes", 0))
    expect_sha256 = spec.get("sha256")
    required_keys = _as_str_list(spec.get("required_json_keys"))

    failures: list[str] = []
    detail: dict[str, Any] = {
        "path": str(target),
        "exists": target.is_file(),
        "size_bytes": None,
        "sha256": None,
        "missing_keys": [],
        "failures": failures,
    }

    if not target.is_file():
        failures.append(f"file not found: {target}")
        return False, "; ".join(failures), detail

    data = target.read_bytes()
    size = len(data)
    detail["size_bytes"] = size
    if size < min_bytes:
        failures.append(f"size_bytes={size} < min_bytes={min_bytes}")

    digest = hashlib.sha256(data).hexdigest()
    detail["sha256"] = digest
    if expect_sha256 is not None:
        exp = str(expect_sha256).strip().lower()
        if digest.lower() != exp:
            failures.append(f"sha256 mismatch: got {digest}, expected {exp}")

    if required_keys:
        try:
            payload = json.loads(data.decode("utf-8"))
        except Exception as exc:
            failures.append(f"invalid JSON: {exc}")
        else:
            if not isinstance(payload, dict):
                failures.append("JSON root must be an object")
            else:
                missing = [k for k in required_keys if k not in payload]
                detail["missing_keys"] = missing
                if missing:
                    failures.append(f"missing required JSON keys: {missing}")

    passed = len(failures) == 0
    if passed:
        evidence = f"file_check passed ({target.name}, {size} bytes, sha256={digest[:12]})"
    else:
        evidence = "file_check failed: " + "; ".join(failures)
    return passed, evidence, detail


def _run_independent_review(
    task: dict[str, Any],
    spec: dict[str, Any],
    reviewer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None,
) -> tuple[bool, str, dict[str, Any]]:
    if reviewer_fn is None:
        raise ValueError("reviewer_fn is required for independent_review verifier")
    review = reviewer_fn(dict(task))
    if not isinstance(review, dict):
        raise ValueError("reviewer_fn must return a dict with 'passed' and 'evidence'")
    passed = bool(review.get("passed"))
    evidence = str(review.get("evidence") or "").strip()
    if not evidence:
        evidence = "approved by independent_review" if passed else "rejected by independent_review"
    return passed, evidence, {"review": review, "criteria": spec.get("criteria")}


def run_verifier(
    root: Any,
    task_id: str,
    verifier_spec: dict[str, Any] | None = None,
    reviewer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    timeout: float = 60.0,
    *,
    actor: str = "user",
    allow_override: bool = False,
) -> dict[str, Any]:
    """Execute a task's verifier and record the outcome via ``state.task_verify``."""
    base = Path(root).resolve()
    task = state.task_show(base, task_id)
    locked_spec = _validate_spec(task.get("verifier_spec") or {})
    actor_clean = str(actor or "user").strip().lower()
    if verifier_spec is not None:
        provided_spec = _validate_spec(verifier_spec)
        if locked_spec and provided_spec != locked_spec and not allow_override:
            raise PermissionError(f"cannot override locked verifier_spec for task {task_id}")
        if actor_clean == "model" and (not locked_spec or provided_spec != locked_spec):
            raise PermissionError(f"actor 'model' cannot override or inject verifier_spec for task {task_id}")
        spec = provided_spec
    else:
        spec = locked_spec
    if not spec:
        raise ValueError(f"no verifier_spec configured for task {task_id}")
    if task["status"] != "submitted":
        raise RuntimeError(
            f"task {task_id} is not awaiting verification (status={task['status']})"
        )
    vtype = spec["type"]

    if vtype == "command":
        passed, evidence, detail = _run_command_verifier(base, spec, timeout=timeout)
    elif vtype == "file_check":
        passed, evidence, detail = _run_file_check_verifier(base, spec)
    elif vtype == "independent_review":
        passed, evidence, detail = _run_independent_review(task, spec, reviewer_fn=reviewer_fn)
    else:
        raise ValueError(f"unsupported verifier type: {vtype!r}")

    verifier_name = str(spec.get("reviewer") or f"verifier:{vtype}")
    state.task_verify(
        base,
        task_id,
        evidence=evidence,
        verifier=verifier_name,
        reject=not passed,
    )
    return {
        "passed": bool(passed),
        "task_id": task_id,
        "verifier_type": vtype,
        "evidence": evidence,
        "detail": detail,
    }
