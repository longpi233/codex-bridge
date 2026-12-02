"""Subprocess cleanup, Windows command validation, and stderr filtering."""

from __future__ import annotations

import ctypes
import os
import re
import signal
import subprocess
import threading
import time
from typing import Any

from .encoding import _log_event


MAX_STDERR_BYTES = 65536


_WIN_CMD_META_CHARS = frozenset("&|<>^%!\r\n\x00")
_CODEX_BATCH_CONFIG = re.compile(
    r'(?:model_reasoning_effort="(?:low|medium|high|xhigh|max|ultra)"'
    r'|sandbox_mode="(?:read-only|workspace-write|danger-full-access)")'
)


def _is_benign_codex_warning(line: str) -> bool:
    low = line.lower()
    return (
        "failed to clean up stale arg0 temp dirs" in low
        or "could not create path aliases" in low
    )


def _filter_stderr_noise(text: str) -> str:
    if not text:
        return ""
    kept = [ln for ln in text.splitlines() if not _is_benign_codex_warning(ln)]
    return "\n".join(kept).strip()


def _is_win_batch(cmd: list[str]) -> bool:
    return os.name == "nt" and cmd[0].lower().endswith((".cmd", ".bat"))


def _guard_win_batch_argv(cmd: list[str], *, codex_config: bool = False) -> None:
    """Validate launcher and arguments before any Windows shell dispatch."""
    if cmd[0].lower().endswith(".ps1"):
        raise ValueError("A PowerShell .ps1 shim requires a native, Node, or .cmd launcher.")
    if os.name != "nt":
        return
    batch = _is_win_batch(cmd)
    if batch:
        for index, arg in enumerate(cmd):
            # Codex generates these fixed TOML strings from validated enums.
            config = codex_config and index >= 2 and cmd[index - 1] == "-c" and _CODEX_BATCH_CONFIG.fullmatch(arg)
            if (any(ch in _WIN_CMD_META_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in arg)
                    or ('"' in arg and not config)):
                raise ValueError("Windows .cmd/.bat launchers require arguments without shell metacharacters, "
                                 "quotes, or control characters. Use a native CLI or Node entrypoint.")
    limit = 8191 if batch else 32766
    length = len(subprocess.list2cmdline(cmd).encode("utf-16-le", errors="surrogatepass")) // 2
    if length > limit:
        raise ValueError(f"CLI arguments exceed the Windows limit of {limit} characters. Shorten the prompt.")


def _leader_exited(proc: subprocess.Popen[bytes]) -> bool:
    """Observe POSIX leader exit without releasing its process-group ID."""
    if os.name != "nt" and hasattr(os, "waitid"):
        try:
            return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except (ChildProcessError, NotImplementedError):
            pass
    return proc.poll() is not None


class _WinJobObject:
    """Windows Job Object ensuring the whole child process tree is killed on close/terminate."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.handle: Any = None
        if os.name != "nt":
            return
        try:
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel32.TerminateJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            self._kernel32 = kernel32
            h = kernel32.CreateJobObjectW(None, None)
            if not h:
                return

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000) without BREAKAWAY_OK so children cannot escape
            info.BasicLimitInformation.LimitFlags = 0x2000
            JobObjectExtendedLimitInformation = 9
            ok = kernel32.SetInformationJobObject(
                h,
                JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if ok:
                self.handle = h
            else:
                kernel32.CloseHandle(h)
        except Exception:
            self.handle = None

    def assign(self, proc: subprocess.Popen[bytes]) -> bool:
        if os.name != "nt":
            return True
        handle_to_close = None
        ok = False
        with self._lock:
            if not self.handle:
                return False
            try:
                proc_handle = getattr(proc, "_handle", None)
                if proc_handle:
                    ok = bool(self._kernel32.AssignProcessToJobObject(self.handle, int(proc_handle)))
                if not ok:
                    _log_event("job_object_assign_failed", pid=getattr(proc, "pid", None))
                    handle_to_close, self.handle = self.handle, None
            except Exception:
                _log_event("job_object_assign_failed", pid=getattr(proc, "pid", None))
                handle_to_close, self.handle = self.handle, None
                ok = False
        if handle_to_close:
            try:
                self._kernel32.CloseHandle(handle_to_close)
            except Exception:
                pass
        return ok

    def terminate_tree(self) -> None:
        if os.name != "nt":
            return
        with self._lock:
            if not self.handle:
                return
            try:
                self._kernel32.TerminateJobObject(self.handle, 1)
            except Exception:
                pass

    def close(self) -> None:
        if os.name != "nt":
            return
        with self._lock:
            handle, self.handle = self.handle, None
        if not handle:
            return
        try:
            self._kernel32.CloseHandle(handle)
        except Exception:
            pass


def _terminate_process_tree(proc: subprocess.Popen[bytes], job_obj: _WinJobObject | None) -> None:
    if job_obj is not None:
        job_obj.terminate_tree()
    try:
        already_reaped = getattr(proc, "returncode", None) is not None
        if os.name != "nt":
            if already_reaped:
                return
            pgid = proc.pid
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            else:
                # Retain the unreaped leader until the last group signal, so the PGID
                # cannot be recycled between SIGTERM and SIGKILL.
                deadline = time.monotonic() + 2.0
                try:
                    while time.monotonic() < deadline:
                        os.killpg(pgid, 0)
                        time.sleep(0.05)
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    proc.kill()
                proc.wait(timeout=2.0)
        elif proc.poll() is None:
            if job_obj is None or not job_obj.handle:
                pid = getattr(proc, "pid", None)
                if isinstance(pid, int) and pid > 0:
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(pid)],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=3,
                        )
                    except Exception:
                        pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        else:
            proc.wait(timeout=0.5)
    except Exception:
        pass
    finally:
        if job_obj is not None:
            job_obj.close()
