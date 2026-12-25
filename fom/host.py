"""FoM host runner: drive the real freehand or dsh CLI, stream a JSONL run ledger and account usage.

The module never stores prompts, model output, tool arguments/results or private reasoning text in
the raw ledger; only small metadata fields are kept.  See docs/host.md.
"""

import sys
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from .activity import details
from .runtime.job_object import attach_subprocess

HOSTS = ("freehand", "dsh")
PRIVATE_TYPES = {
    "reasoning",
    "thinking",
    "reasoning_delta",
    "thinking_delta",
    "reasoning_summary",
    "thinking_summary",
}
USAGE_FIELDS = (
    "model_calls",
    "tool_calls",
    "input_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "output_tokens",
    "cost_usd",
)
MAX_ERROR = 500
DEFAULT_MAGPIE_MODEL = "gs-ds/deepseek-flash"
MAGPIE_API_BASE = "http://127.0.0.1:3425/v1"
MAGPIE_KEY_ENV = "FOM_LOCAL_KEY"


def _now():
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _clean_arg(name, value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value:
        return None
    if any(ch in value for ch in "\x00\r\n") or value.startswith("-"):
        raise ValueError(f"Invalid {name}: {value!r}")
    return value


def _resolve(host):
    """Resolve the host executable on PATH, preferring a Windows executable or batch wrapper."""
    exe = shutil.which(host)
    if not exe:
        raise RuntimeError(
            f"Host executable not found on PATH: {host}. Install it or add it to PATH."
        )
    if os.name == "nt":
        path = Path(exe)
        if not path.suffix:
            for ext in (".exe", ".cmd", ".bat", ".com"):
                candidate = path.with_name(path.name + ext)
                if candidate.is_file():
                    exe, path = str(candidate), candidate
                    break
        if path.suffix.lower() == ".ps1":
            raise RuntimeError(
                f"Unsupported host launcher for {host}: {exe} (PowerShell scripts are not run directly)."
            )
    return exe


def _command(host, model, resume, magpie, provider=None):
    """Build the argv list (or a safely quoted cmd.exe string for .cmd/.bat on Windows).

    The prompt is never part of this command line: it is always delivered through stdin.
    """
    exe = _resolve(host)
    if host == "freehand":
        args = ["-p", "-", "--json"]
        chosen = model or (DEFAULT_MAGPIE_MODEL if magpie else None)
        if magpie:
            from .magpie import base

            args += [
                "--provider",
                provider or "openai-chat",
                "--api-base",
                base(),
                "--api-key-env",
                MAGPIE_KEY_ENV,
            ]
        if chosen:
            args += ["--model", chosen]
        if resume:
            args += ["--resume", resume]
    else:
        if magpie:
            raise ValueError(
                "Magpie (--magpie) is only supported with the freehand host; use --host freehand."
            )
        if model:
            raise ValueError(
                "The dsh host uses the model configured in its profile; "
                "--model is only supported with --host freehand."
            )
        args = [
            "--profile",
            "headless",
            "--json",
            "--permission-mode",
            "workspace-write",
            "--approval-policy",
            "never",
        ]
        if resume:
            args += ["--session-id", resume]
        args.append("-")
    parts = [exe, *args]
    if os.name == "nt" and Path(exe).suffix.lower() in (".cmd", ".bat"):
        for token in parts:
            if any(ch in token for ch in '%\r\n\x00"!'):
                raise ValueError(
                    f"Unsupported character in argument for a Windows batch host launcher: {token!r}"
                )
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        inner = " ".join(f'"{token}"' for token in parts)
        return f'"{comspec}" /d /v:off /s /c "{inner}"'
    return parts


def _popen(cmd, root, env):
    kwargs = dict(
        cwd=str(root),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    job = attach_subprocess(proc)
    if job is not None:
        try:
            proc._fom_job = job
        except Exception:
            job.close()
    return proc


def _kill_tree(proc):
    job = getattr(proc, "_fom_job", None)
    if job is not None:
        try:
            job.terminate(1)
        except Exception:
            pass
    pid = getattr(proc, "pid", None)
    if os.name == "nt":
        if pid is not None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    check=False,
                )
            except Exception:
                pass
    else:
        if pid is not None:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                pass
    try:
        proc.kill()
    except Exception:
        pass


def _write_jsonl(fp, entry):
    fp.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
    fp.flush()


def _freehand_usage(usage):
    if not isinstance(usage, dict):
        return None
    out = {}
    for field in USAGE_FIELDS:
        value = _number(usage.get(field))
        out[field] = value
    if all(value is None for value in out.values()):
        return None
    return out


class _RunState:
    """Fold host events into result fields plus minimal, text-free ledger metadata."""

    def __init__(self, host, model, resume):
        self.host = host
        self.model = model
        self.resume = resume
        self.session_id = None
        self.text_parts = []
        self.summary = None
        self.final_text = None
        self.status = None
        self.error = None
        self.usage = None
        self.saw_result = False
        self.recorded = 0
        self.step_ends = 0
        self.step_usage = 0
        self.tool_calls = 0
        self.totals = {
            "input_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
        }
        self.missing_bucket = {
            "input_tokens": False,
            "output_tokens": False,
            "cached_tokens": False,
            "cache_write_tokens": False,
        }

    def handle(self, event):
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        if not isinstance(kind, str) or not kind:
            kind = "unknown"
        if kind.lower() in PRIVATE_TYPES:
            return None
        if self.host == "freehand":
            return self._freehand(kind, event)
        return self._dsh(kind, event)

    def _freehand(self, kind, event):
        if kind == "session":
            sid = event.get("id")
            if isinstance(sid, str) and sid:
                self.session_id = sid
            return {"type": "session", "session_id": self.session_id}
        if kind == "result":
            self.saw_result = True
            status = event.get("status")
            if isinstance(status, str) and status:
                self.status = status
            session = event.get("session")
            if not self.session_id and isinstance(session, str) and session:
                self.session_id = (
                    session.replace("\\", "/").rstrip("/").split("/")[-1] or None
                )
            model = event.get("model")
            if isinstance(model, str) and model:
                self.model = model
            summary = event.get("summary")
            if isinstance(summary, str):
                self.summary = summary
            usage = _freehand_usage(event.get("usage"))
            if usage is not None:
                self.usage = usage
            return {
                "type": "result",
                "status": self.status,
                "model": self.model,
                "usage": usage,
                "summary_chars": len(summary) if isinstance(summary, str) else 0,
            }
        if kind == "text":
            delta = event.get("delta")
            if isinstance(delta, str):
                self.text_parts.append(delta)
                return {"type": "text", "chars": len(delta)}
            return {"type": "text", "chars": 0}
        if kind == "error":
            message = event.get("message") or event.get("error")
            if isinstance(message, str) and message:
                self.error = message[:MAX_ERROR]
            return {"type": "error", "message": self.error}
        if kind in ("tool_start", "tool_end"):
            name = str(event.get("name") or "")[:100]
            return {"type": kind, "name": name}
        if kind == "model_call":
            turn = event.get("turn")
            return {
                "type": "model_call",
                "turn": turn if isinstance(turn, (int, str)) else None,
            }
        return {"type": kind[:60]}

    def _dsh(self, kind, event):
        if kind == "session":
            sid = event.get("sessionId") or event.get("session") or event.get("id")
            if isinstance(sid, str) and sid:
                self.session_id = sid
            return {"type": "session", "session_id": self.session_id}
        if kind == "status":
            phase = event.get("phase")
            entry = {
                "type": "status",
                "phase": phase if isinstance(phase, str) else None,
            }
            if phase == "step_end":
                self.step_ends += 1
                usage = event.get("usage")
                if isinstance(usage, dict):
                    self.step_usage += 1
                    self._add_dsh_usage(usage)
                    entry["usage"] = _dsh_usage_dict(usage)
            return entry
        if kind == "text":
            text = event.get("text")
            if isinstance(text, str):
                self.text_parts.append(text)
                return {"type": "text", "chars": len(text)}
            return {"type": "text", "chars": 0}
        if kind == "final":
            self.saw_result = True
            sid = event.get("sessionId")
            if isinstance(sid, str) and sid:
                self.session_id = sid
            text = event.get("text")
            self.final_text = text if isinstance(text, str) else ""
            reason = event.get("reason")
            reason_kind = None
            if isinstance(reason, dict):
                value = reason.get("kind") or reason.get("type")
                if isinstance(value, str) and value:
                    reason_kind = value
                    self.status = "done" if value == "completed" else value
            elif isinstance(reason, str) and reason:
                reason_kind = reason
                self.status = "done" if reason == "completed" else reason
            if not self.status:
                self.status = "done"
            return {
                "type": "final",
                "session_id": self.session_id,
                "status": self.status,
                "reason_kind": reason_kind,
                "text_chars": len(self.final_text),
            }
        if kind == "tool_call":
            self.tool_calls += 1
            tool = str(event.get("tool") or event.get("name") or "")[:100]
            return {"type": "tool_call", "tool": tool}
        if kind == "tool_result":
            status = str(event.get("status") or "")[:40]
            return {"type": "tool_result", "status": status}
        if kind == "error":
            message = event.get("message") or event.get("error")
            if isinstance(message, str) and message:
                self.error = message[:MAX_ERROR]
            return {"type": "error", "message": self.error}
        return {"type": kind[:60]}

    def _add_dsh_usage(self, usage):
        mapping = [
            ("input_tokens", ("inputTokens", "input_tokens")),
            ("output_tokens", ("outputTokens", "output_tokens")),
            ("cached_tokens", ("cacheReadTokens", "cached_tokens")),
            ("cache_write_tokens", ("cacheWriteTokens", "cache_write_tokens")),
        ]
        for field, keys in mapping:
            raw = None
            for key in keys:
                if key in usage:
                    raw = usage.get(key)
                    break
            value = _number(raw)
            if value is None:
                self.missing_bucket[field] = True
            else:
                self.totals[field] += value

    def _dsh_usage(self):
        # Missing samples stay unknown (None); a partial sum is never presented as exact.
        if self.step_usage == 0 or self.step_usage != self.step_ends:
            return None
        if self.missing_bucket["input_tokens"] or self.missing_bucket["output_tokens"]:
            return None
        return {
            "model_calls": self.step_usage,
            "tool_calls": self.tool_calls,
            "input_tokens": self.totals["input_tokens"],
            "cached_tokens": None
            if self.missing_bucket["cached_tokens"]
            else self.totals["cached_tokens"],
            "cache_write_tokens": None
            if self.missing_bucket["cache_write_tokens"]
            else self.totals["cache_write_tokens"],
            "output_tokens": self.totals["output_tokens"],
            "cost_usd": None,
        }

    def finalize(self, returncode, timed_out):
        if self.host == "dsh":
            self.usage = self._dsh_usage()
            text = (
                self.final_text
                if self.final_text is not None
                else "".join(self.text_parts)
            )
        else:
            text = self.summary if self.summary else "".join(self.text_parts)
        if timed_out:
            status = "timeout"
        elif self.status:
            status = self.status
        elif returncode == 0 and self.saw_result:
            status = "done"
        elif returncode != 0:
            status = "error"
        else:
            status = "incomplete"
        return text, status


def _dsh_usage_dict(usage):
    out = {}
    for field, keys in (
        ("input_tokens", ("inputTokens", "input_tokens")),
        ("output_tokens", ("outputTokens", "output_tokens")),
        ("cached_tokens", ("cacheReadTokens", "cached_tokens")),
        ("cache_write_tokens", ("cacheWriteTokens", "cache_write_tokens")),
    ):
        value = None
        for key in keys:
            if key in usage:
                value = _number(usage.get(key))
                break
        out[field] = value
    return out


def _write_record(path, record):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def execute(
    root,
    prompt,
    host="freehand",
    model=None,
    timeout=300,
    resume=None,
    magpie=False,
    *,
    on_event=None,
    cancel=None,
    images=None,
    idle_timeout=None,
    provider=None,
):
    """Run *prompt* on *host* inside *root* and return a result dict (see docs/host.md)."""
    if host not in HOSTS:
        raise ValueError(f"Unknown host: {host!r}; expected one of {', '.join(HOSTS)}")
    if not isinstance(prompt, str):
        raise ValueError("prompt must be a string")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or timeout <= 0
    ):
        raise ValueError("timeout must be a positive number")
    if magpie and host == "dsh":
        raise ValueError(
            "Magpie (--magpie) is only supported with the freehand host; use --host freehand."
        )
    model = _clean_arg("model", model)
    resume = _clean_arg("resume", resume)
    if host == "dsh" and model:
        raise ValueError(
            "The dsh host uses the model configured in its profile; "
            "--model is only supported with --host freehand."
        )
    root = Path(root).resolve()
    runs_dir = root / ".fom" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    ledger_path = runs_dir / f"{run_id}.jsonl"
    record_path = runs_dir / f"{run_id}.json"
    effective_model = model or (
        DEFAULT_MAGPIE_MODEL if (host == "freehand" and magpie) else None
    )
    if images and host != "freehand":
        raise ValueError("图片需使用 Freehand 宿主")
    payload = prompt
    if images:
        from .magpie import base

        cmd = (
            [str(Path(sys.executable).with_name("fom.exe")), "--vision-worker"]
            if getattr(sys, "frozen", False)
            else [sys.executable, "-I", str(Path(__file__).with_name("vision.py"))]
        )
        overrides = {"model": effective_model} if effective_model else {}
        if magpie:
            overrides.update(
                provider=provider or "openai-chat",
                api_base=base(),
                api_key_env=MAGPIE_KEY_ENV,
            )
        payload = json.dumps(
            dict(prompt=prompt, images=images, resume=resume, overrides=overrides),
            ensure_ascii=False,
        )
    else:
        cmd = (
            _command(host, effective_model, resume, magpie, provider)
            if provider
            else _command(host, effective_model, resume, magpie)
        )
    last_activity = [time.monotonic()]
    idle_expired = False

    env = os.environ.copy()
    if magpie:
        env[MAGPIE_KEY_ENV] = "local"
    if host == "freehand":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")

    state = _RunState(host, effective_model, resume)
    started = _now()
    t0 = time.monotonic()
    with open(ledger_path, "w", encoding="utf-8", newline="\n") as ledger:
        _write_jsonl(
            ledger,
            {
                "seq": 0,
                "ts": started,
                "type": "run_start",
                "run_id": run_id,
                "host": host,
                "magpie": bool(magpie),
                "model": effective_model,
                "resume": resume,
                "prompt_chars": len(prompt),
            },
        )
        try:
            proc = _popen(cmd, root, env)
        except OSError as exc:
            message = f"Failed to start {host} host: {exc}"
            state.error = message[:MAX_ERROR]
            state.recorded = 1
            _write_jsonl(
                ledger,
                {"seq": 1, "ts": _now(), "type": "spawn_error", "message": state.error},
            )
            finished = _now()
            record = {
                "run_id": run_id,
                "host": host,
                "magpie": bool(magpie),
                "model": effective_model,
                "resume": resume,
                "prompt_chars": len(prompt),
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "session_id": None,
                "status": "error",
                "returncode": -1,
                "timed_out": False,
                "duration_s": round(time.monotonic() - t0, 3),
                "started_at": started,
                "finished_at": finished,
                "usage": None,
                "text_chars": 0,
                "events": state.recorded,
                "stderr_chars": 0,
                "error": state.error,
                "ledger": f".fom/runs/{run_id}.jsonl",
                "run_file": f".fom/runs/{run_id}.json",
            }
            _write_record(record_path, record)
            raise RuntimeError(message) from exc

        stderr_chunks = []
        stderr_size = [0]
        read_errors = []
        timed_out = False
        returncode = None

        def read_stdout():
            try:
                while True:
                    raw = proc.stdout.readline()
                    if not raw:
                        break
                    line = (
                        raw.decode("utf-8", errors="replace")
                        if isinstance(raw, bytes)
                        else str(raw)
                    )
                    line = line.strip("\r\n")
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except Exception:
                        entry = {"type": "unparsed", "chars": len(line)}
                    else:
                        last_activity[0] = time.monotonic()
                        entry = state.handle(event)
                    if entry is not None:
                        if on_event and entry.get("type") in (
                            "text",
                            "tool_start",
                            "tool_call",
                            "model_call",
                            "session",
                            "tool_end",
                            "tool_result",
                            "retry",
                            "transport_fallback",
                            "tool_output",
                        ):
                            on_event(
                                {
                                    **entry,
                                    **details(event),
                                    "delta": (
                                        event.get("delta") or event.get("text") or ""
                                    )
                                    if entry["type"] == "text"
                                    else "",
                                }
                            )
                        state.recorded += 1
                        _write_jsonl(
                            ledger, {"seq": state.recorded, "ts": _now(), **entry}
                        )
            except (
                Exception
            ) as exc:  # keep the run diagnosable even if a pipe misbehaves
                read_errors.append("stdout: " + str(exc))
            finally:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

        def read_stderr():
            try:
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    text = (
                        chunk.decode("utf-8", errors="replace")
                        if isinstance(chunk, bytes)
                        else str(chunk)
                    )
                    stderr_size[0] += len(chunk)
                    stderr_chunks.append(text)
                    if len(stderr_chunks) > 64:
                        del stderr_chunks[:32]
            except Exception as exc:
                read_errors.append("stderr: " + str(exc))
            finally:
                try:
                    proc.stderr.close()
                except Exception:
                    pass

        def write_stdin():
            try:
                proc.stdin.write(payload.encode("utf-8"))
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        threads = [
            threading.Thread(target=target, daemon=True)
            for target in (read_stdout, read_stderr, write_stdin)
        ]
        try:
            for thread in threads:
                thread.start()
            try:
                if cancel is None and not idle_timeout:
                    returncode = proc.wait(timeout=timeout)
                else:
                    deadline = time.monotonic() + timeout
                    while True:
                        if cancel is not None and cancel.is_set():
                            _kill_tree(proc)
                            proc.wait(timeout=10)
                            returncode = 130
                            state.status = "cancelled"
                            state.error = "已停止运行"
                            break
                        left = deadline - time.monotonic()
                        if (
                            idle_timeout
                            and time.monotonic() - last_activity[0] > idle_timeout
                        ):
                            idle_expired = True
                            raise subprocess.TimeoutExpired(cmd, idle_timeout)
                        if left <= 0:
                            raise subprocess.TimeoutExpired(cmd, timeout)
                        try:
                            returncode = proc.wait(timeout=min(0.15, left))
                            break
                        except subprocess.TimeoutExpired:
                            continue
            except KeyboardInterrupt:
                _kill_tree(proc)
                returncode = 130
                state.error = "Interrupted by user"
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_tree(proc)
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                returncode = 124
            for thread in threads:
                thread.join(timeout=10)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except Exception:
                    pass
        finally:
            job = getattr(proc, "_fom_job", None)
            if job is not None:
                try:
                    job.close()
                except Exception:
                    pass

    if returncode is None:
        returncode = getattr(proc, "returncode", None)
        if returncode is None:
            returncode = 1
    returncode = int(returncode)
    text, status = state.finalize(returncode, timed_out)
    if returncode == 0 and status not in ("done", "replied", "completed", "success"):
        returncode = 1
    if magpie and state.usage and state.usage.get("cost_usd") == 0:
        state.usage["cost_usd"] = None  # no reliable local gateway pricing
    if timed_out:
        state.error = (
            "连续 " + str(idle_timeout) + " 秒无宿主事件"
            if idle_expired
            else "达到本轮总时限 " + str(round(timeout)) + " 秒"
        )
    finished = _now()
    duration = round(time.monotonic() - t0, 3)
    error = state.error
    if not error and returncode and stderr_size[0]:
        error = f"{host} returned {returncode}; {stderr_size[0]} stderr bytes omitted; check host credentials and CLI."
    if not error and read_errors and not state.saw_result:
        error = "; ".join(read_errors)[:MAX_ERROR]
    record = {
        "run_id": run_id,
        "host": host,
        "magpie": bool(magpie),
        "model": state.model,
        "resume": resume,
        "prompt_chars": len(prompt),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "session_id": state.session_id,
        "status": status,
        "returncode": returncode,
        "timed_out": timed_out,
        "idle_expired": idle_expired,
        "duration_s": duration,
        "started_at": started,
        "finished_at": finished,
        "usage": state.usage,
        "text_chars": len(text),
        "events": state.recorded,
        "stderr_chars": stderr_size[0],
        "error": error,
        "ledger": f".fom/runs/{run_id}.jsonl",
        "run_file": f".fom/runs/{run_id}.json",
    }
    _write_record(record_path, record)
    return {
        "run_id": run_id,
        "session_id": state.session_id,
        "text": text,
        "returncode": returncode,
        "host": host,
        "model": state.model,
        "usage": state.usage,
        "status": status,
        "timed_out": timed_out,
        "idle_expired": idle_expired,
        "duration_s": duration,
        "ledger": record["ledger"],
        "run_file": record["run_file"],
        "resume": resume,
        "magpie": bool(magpie),
        "error": error,
    }


def run(args):
    timeout = getattr(args, "timeout", None)
    return execute(
        args.root,
        args.prompt,
        host=args.host,
        model=args.model,
        timeout=300 if timeout is None else timeout,
        resume=args.resume,
        magpie=bool(getattr(args, "magpie", False)),
    )


def _load_records(root, host=None):
    runs_dir = Path(root) / ".fom" / "runs"
    records = []
    if not runs_dir.is_dir():
        return records
    for path in runs_dir.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        if host and record.get("host") != host:
            continue
        records.append(record)
    records.sort(
        key=lambda r: (str(r.get("started_at") or ""), str(r.get("run_id") or "")),
        reverse=True,
    )
    return records


def cmd_runs(args):
    limit = getattr(args, "limit", 20)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer")
    host = getattr(args, "host", None)
    records = _load_records(args.root, host)
    return {
        "root": str(Path(args.root)),
        "count": len(records),
        "returned": len(records[:limit]),
        "runs": records[:limit],
    }


def cmd_usage(args):
    root = Path(args.root)
    run_id = getattr(args, "run_id", None)
    if run_id:
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
            raise ValueError(f"Invalid run id: {run_id!r}")
        path = root / ".fom" / "runs" / f"{run_id}.json"
        if not path.is_file():
            raise ValueError(f"Run not found: {run_id}")
        return json.loads(path.read_text(encoding="utf-8"))
    host = getattr(args, "host", None)
    records = _load_records(root, host)
    with_usage = [r for r in records if isinstance(r.get("usage"), dict)]
    missing = [r for r in records if not isinstance(r.get("usage"), dict)]
    totals = None
    missing_fields = {}
    if with_usage:
        totals = {}
        missing_fields = {}
        for field in USAGE_FIELDS:
            values = [r["usage"].get(field) for r in with_usage]
            numbers = [v for v in values if _number(v) is not None]
            totals[field] = sum(numbers) if numbers else None
            missing_fields[field] = len(values) - len(numbers)
    all_reported = (
        bool(with_usage)
        and not missing
        and all(v == 0 for v in missing_fields.values())
    )
    return {
        "runs": len(records),
        "with_usage": len(with_usage),
        "missing_usage": len(missing),
        "all_reported": all_reported,
        "totals": totals,
        "missing_fields": missing_fields,
    }


def register(sub):
    p = sub.add_parser(
        "run",
        help="Run a prompt on a real model host; streams events and usage to the run ledger",
    )
    p.add_argument("prompt", help="task prompt (sent to the host on stdin)")
    p.add_argument("--host", choices=HOSTS, default="freehand")
    p.add_argument("--model", default=None)
    p.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="seconds before the host process tree is killed",
    )
    p.add_argument("--resume", default=None, help="session id to resume")
    p.set_defaults(func=run)

    u = sub.add_parser(
        "usage", help="Show recorded usage for one run or totals across runs"
    )
    u.add_argument("--run", dest="run_id", default=None, metavar="RUN_ID")
    u.add_argument("--host", choices=HOSTS, default=None)
    u.set_defaults(func=cmd_usage)

    r = sub.add_parser("runs", help="List recorded host runs, newest first")
    r.add_argument("--limit", type=int, default=20)
    r.add_argument("--host", choices=HOSTS, default=None)
    r.set_defaults(func=cmd_runs)
