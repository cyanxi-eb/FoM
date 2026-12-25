"""Windows Job Object lifecycle helpers using pure ctypes (graceful no-op on POSIX)."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
from ctypes import wintypes
from typing import Any

log = logging.getLogger(__name__)

JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


# Sanity check against known 64-bit / 32-bit Windows ABI sizes.
if ctypes.sizeof(ctypes.c_void_p) == 8:
    assert ctypes.sizeof(_JOBOBJECT_BASIC_LIMIT_INFORMATION) == 64
    assert ctypes.sizeof(_IO_COUNTERS) == 48
    assert ctypes.sizeof(_JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 144
elif ctypes.sizeof(ctypes.c_void_p) == 4:
    assert ctypes.sizeof(_JOBOBJECT_BASIC_LIMIT_INFORMATION) == 48
    assert ctypes.sizeof(_IO_COUNTERS) == 48
    assert ctypes.sizeof(_JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 112


_KERNEL32: Any = None


def _get_kernel32() -> Any:
    global _KERNEL32
    if os.name != "nt":
        return None
    if _KERNEL32 is not None:
        return _KERNEL32
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE

    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL

    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL

    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL

    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    _KERNEL32 = k32
    return k32


class JobObjectHandle:
    """Thin RAII wrapper around a Windows Job Object handle."""

    def __init__(
        self,
        handle: int,
        *,
        memory_mb: int | None = None,
        kill_on_close: bool = True,
    ) -> None:
        self._handle: int | None = int(handle)
        self._kernel32 = _get_kernel32()
        self.memory_mb = memory_mb
        self.kill_on_close = kill_on_close
        self.last_error: int | None = None

    @property
    def handle(self) -> int | None:
        return self._handle

    @property
    def closed(self) -> bool:
        return self._handle is None

    def assign(self, pid_or_proc: Any) -> bool:
        """Assign a process (Popen or integer PID) to this job object.

        Returns False safely on permission errors, nested-job restrictions, or
        invalid handles without raising.
        """
        if self._handle is None or self._kernel32 is None:
            return False
        k32 = self._kernel32
        owned_handle: int | None = None
        proc_handle: int | None = None
        try:
            if isinstance(pid_or_proc, int) and not isinstance(pid_or_proc, bool):
                if pid_or_proc <= 0:
                    return False
                opened = k32.OpenProcess(
                    PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid_or_proc
                )
                if not opened:
                    self.last_error = ctypes.get_last_error()
                    log.debug(
                        "OpenProcess(%s) failed with winerror=%s",
                        pid_or_proc,
                        self.last_error,
                    )
                    return False
                owned_handle = int(opened)
                proc_handle = owned_handle
            else:
                raw = getattr(pid_or_proc, "_handle", None)
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    proc_handle = int(raw)
                elif isinstance(pid_or_proc, subprocess.Popen):
                    pid = getattr(pid_or_proc, "pid", None)
                    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                        opened = k32.OpenProcess(
                            PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid
                        )
                        if not opened:
                            self.last_error = ctypes.get_last_error()
                            log.debug(
                                "OpenProcess(%s) failed with winerror=%s",
                                pid,
                                self.last_error,
                            )
                            return False
                        owned_handle = int(opened)
                        proc_handle = owned_handle
                    else:
                        return False
                else:
                    return False

            ok = bool(
                k32.AssignProcessToJobObject(
                    wintypes.HANDLE(self._handle),
                    wintypes.HANDLE(proc_handle),
                )
            )
            if not ok:
                self.last_error = ctypes.get_last_error()
                log.debug(
                    "AssignProcessToJobObject failed with winerror=%s",
                    self.last_error,
                )
                return False
            self.last_error = None
            return True
        except Exception as exc:
            log.debug("Unexpected error assigning process to job object: %s", exc)
            return False
        finally:
            if owned_handle is not None:
                try:
                    k32.CloseHandle(wintypes.HANDLE(owned_handle))
                except Exception:
                    pass

    def terminate(self, exit_code: int = 1) -> None:
        """Terminate all processes currently assigned to this job object."""
        if self._handle is None or self._kernel32 is None:
            return
        try:
            ok = bool(
                self._kernel32.TerminateJobObject(
                    wintypes.HANDLE(self._handle),
                    wintypes.UINT(int(exit_code) & 0xFFFFFFFF),
                )
            )
            if not ok:
                self.last_error = ctypes.get_last_error()
                log.debug(
                    "TerminateJobObject failed with winerror=%s", self.last_error
                )
        except Exception as exc:
            log.debug("Unexpected error terminating job object: %s", exc)

    def close(self) -> None:
        """Close the job object handle (idempotent)."""
        handle = getattr(self, "_handle", None)
        if handle is None:
            return
        self._handle = None
        k32 = getattr(self, "_kernel32", None)
        if k32 is None:
            return
        try:
            k32.CloseHandle(wintypes.HANDLE(handle))
        except Exception as exc:
            try:
                log.debug("Unexpected error closing job object: %s", exc)
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def __enter__(self) -> "JobObjectHandle":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def create_job(
    memory_mb: int | None = None,
    kill_on_close: bool = True,
) -> JobObjectHandle | None:
    """Create a Windows Job Object configured with KILL_ON_JOB_CLOSE and optional memory cap.

    Returns None on non-Windows platforms or if Job Object creation/configuration fails.
    """
    if os.name != "nt":
        return None
    if memory_mb is not None:
        if isinstance(memory_mb, bool) or not isinstance(memory_mb, int) or memory_mb <= 0:
            raise ValueError("memory_mb must be a positive integer or None")
    k32 = _get_kernel32()
    if k32 is None:
        return None
    handle = k32.CreateJobObjectW(None, None)
    if not handle:
        err = ctypes.get_last_error()
        log.debug("CreateJobObjectW failed with winerror=%s", err)
        return None
    h_int = int(handle)
    try:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = 0
        if kill_on_close:
            flags |= JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if memory_mb is not None:
            flags |= JOB_OBJECT_LIMIT_JOB_MEMORY
            info.JobMemoryLimit = memory_mb * 1024 * 1024
        info.BasicLimitInformation.LimitFlags = flags
        ok = bool(
            k32.SetInformationJobObject(
                wintypes.HANDLE(h_int),
                JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
        )
        if not ok:
            err = ctypes.get_last_error()
            log.debug("SetInformationJobObject failed with winerror=%s", err)
            k32.CloseHandle(wintypes.HANDLE(h_int))
            return None
        return JobObjectHandle(
            h_int,
            memory_mb=memory_mb,
            kill_on_close=kill_on_close,
        )
    except Exception as exc:
        log.debug("Unexpected error configuring job object: %s", exc)
        try:
            k32.CloseHandle(wintypes.HANDLE(h_int))
        except Exception:
            pass
        return None


def attach_subprocess(
    proc: Any,
    memory_mb: int | None = None,
) -> JobObjectHandle | None:
    """Create a Job Object and attach *proc* to it safely.

    Never blocks process startup: returns None if unavailable or assignment fails.
    """
    if os.name != "nt":
        return None
    try:
        job = create_job(memory_mb=memory_mb, kill_on_close=True)
    except Exception as exc:
        log.debug("create_job failed during attach_subprocess: %s", exc)
        return None
    if job is None:
        return None
    if not job.assign(proc):
        log.debug(
            "attach_subprocess could not assign process (winerror=%s)",
            job.last_error,
        )
        job.close()
        return None
    return job
