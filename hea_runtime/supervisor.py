"""External deadline and crash-safe supervisor process for Windows Job Objects."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import math
import os
import sys
import time

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF


class _BasicLimit(ctypes.Structure):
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


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _bind_kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD,
    ]
    kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def main() -> int:
    try:
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
    except OSError:
        pass
    kernel32 = _bind_kernel32()
    handles_to_close = []
    job_handle = None
    try:
        raw = sys.stdin.readline()
        if not raw:
            _emit({"event": "error", "reason": "missing_config"})
            return 2
        cfg = json.loads(raw)
        job_handle = wintypes.HANDLE(int(cfg["job"]))
        ctrl_handle = wintypes.HANDLE(int(cfg["controller"]))
        cancel_handle = wintypes.HANDLE(int(cfg["cancel_event"]))
        stop_handle = wintypes.HANDLE(int(cfg["stop_event"]))
        handles_to_close = [job_handle, ctrl_handle, cancel_handle, stop_handle]
        timeout_seconds = float(cfg["timeout_seconds"])
        if timeout_seconds <= 0 or not math.isfinite(timeout_seconds):
            _emit({"event": "error", "reason": "invalid_timeout"})
            return 2

        info = _ExtendedLimit()
        if not kernel32.QueryInformationJobObject(job_handle, 9, ctypes.byref(info), ctypes.sizeof(info), None):
            _emit({"event": "error", "reason": "invalid_job_handle", "winerr": ctypes.get_last_error()})
            return 2
        flags = info.BasicLimitInformation.LimitFlags
        if not (flags & _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE) or (
            flags & (_JOB_OBJECT_LIMIT_BREAKAWAY_OK | _JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK)
        ):
            _emit({"event": "error", "reason": "unsafe_job_flags"})
            return 2

        for name, handle in (("controller", ctrl_handle), ("cancel_event", cancel_handle), ("stop_event", stop_handle)):
            status = kernel32.WaitForSingleObject(handle, 0)
            if status == _WAIT_FAILED:
                _emit({"event": "error", "reason": f"invalid_{name}_handle", "winerr": ctypes.get_last_error()})
                return 2
            if status == _WAIT_OBJECT_0 and name == "controller":
                _emit({"event": "error", "reason": "controller_already_dead"})
                return 2

        wait_handles = (wintypes.HANDLE * 3)(cancel_handle, stop_handle, ctrl_handle)
        armed_at = time.monotonic()
        deadline = armed_at + timeout_seconds
        _emit({"event": "ready", "armed_at": armed_at})

        while True:
            remaining_ms = int((deadline - time.monotonic()) * 1000.0)
            if remaining_ms <= 0:
                if time.monotonic() >= deadline:
                    ok = bool(kernel32.TerminateJobObject(job_handle, 1))
                    _emit({"event": "timeout", "terminated": ok, "elapsed_s": time.monotonic() - armed_at})
                    return 0 if ok else 3
                remaining_ms = 1
            slice_ms = min(remaining_ms, 60_000)
            rc = kernel32.WaitForMultipleObjects(3, wait_handles, False, slice_ms)
            if rc == _WAIT_OBJECT_0 + 0:
                ok = bool(kernel32.TerminateJobObject(job_handle, 1))
                _emit({"event": "cancelled", "terminated": ok, "elapsed_s": time.monotonic() - armed_at})
                return 0 if ok else 3
            if rc == _WAIT_OBJECT_0 + 1:
                _emit({"event": "stopped", "elapsed_s": time.monotonic() - armed_at})
                return 0
            if rc == _WAIT_OBJECT_0 + 2:
                ok = bool(kernel32.TerminateJobObject(job_handle, 1))
                _emit({"event": "controller_died", "terminated": ok, "elapsed_s": time.monotonic() - armed_at})
                return 2
            if rc == _WAIT_TIMEOUT:
                continue
            ok = bool(kernel32.TerminateJobObject(job_handle, 1))
            _emit({"event": "wait_failed", "winerr": ctypes.get_last_error(), "terminated": ok})
            return 3
    except Exception as exc:
        if job_handle is not None:
            try:
                kernel32.TerminateJobObject(job_handle, 1)
            except Exception:
                pass
        try:
            _emit({"event": "error", "reason": type(exc).__name__})
        except Exception:
            pass
        return 3
    finally:
        for handle in handles_to_close:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
