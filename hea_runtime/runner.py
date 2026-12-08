"""Safe, bounded subprocess execution for the AGY CLI.

AGY's ``--sandbox`` flag is requested, but is not evidence of OS-level
containment. Callers must not treat this runner as a security sandbox.
"""

from __future__ import annotations

import json
import math
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Callable
import uuid


@dataclass
class RunnerConfig:
    command: str = "agy"
    workspace: str = "."
    mode: str = "plan"
    timeout_seconds: float = 600
    idle_timeout_seconds: float = 0
    max_output_bytes: int = 1_000_000
    model: str = ""
    effort: str = "low"
    add_dirs: tuple[str, ...] = ()
    project: str = ""
    json_schema: Optional[dict] = None
    event_callback: Optional[Callable[[dict], None]] = None


@dataclass
class RunResult:
    response: str
    status: str
    returncode: int


class AGYError(RuntimeError):
    """Only locally authored, bounded error messages may cross this boundary."""

    def __init__(self, message, code="execution_failed"):
        super().__init__(message)
        self.code = code


class _ExitObserver:
    """Observe exit without reaping, keeping the process-group id owned."""

    def __init__(self, process):
        self.process = process
        self.exited = False
        self.libc = None
        if not hasattr(os, "waitid"):
            # CPython on Darwin exposes wait flags but not os.waitid. Use the
            # system call without decoding platform-dependent siginfo fields.
            import ctypes
            import sys
            if sys.platform != "darwin":
                raise AGYError("This POSIX platform cannot safely supervise AGY process groups")
            self.libc = ctypes.CDLL(None, use_errno=True)
            self.libc.waitid.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
            self.libc.waitid.restype = ctypes.c_int

    def has_exited(self):
        if not self.exited:
            flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
            if self.libc is None:
                self.exited = os.waitid(os.P_PID, self.process.pid, flags) is not None
            else:
                import ctypes
                info = ctypes.create_string_buffer(256)
                if self.libc.waitid(os.P_PID, self.process.pid, ctypes.byref(info), flags) != 0:
                    raise AGYError("Could not observe AGY process exit")
                self.exited = any(info.raw)
        return self.exited

    def close(self):
        pass


_CREATE_SUSPENDED = 0x00000004
_CREATE_NO_WINDOW = 0x08000000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_JOB_OBJECT_QUERY = 0x0004
_JOB_OBJECT_TERMINATE = 0x0008
_JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ_WRITE = 0x1 | 0x2
_OPEN_EXISTING = 3
_SUPERVISOR_SCRIPT = Path(__file__).resolve().with_name("supervisor.py")
_WINDOWS_ENV = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "LANG", "LC_ALL", "LC_CTYPE",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
}


def _resolve_windows_executable(command):
    """Resolve AGY to a native .exe without cwd or relative PATH lookup.

    CreateProcess would run .cmd/.bat through cmd.exe, whose argument parsing
    cannot safely carry an arbitrary prompt, so only .exe images are accepted.
    """
    command = os.path.expanduser(command)
    if os.path.dirname(command) or os.path.splitdrive(command)[0]:
        bases = [command]
    else:
        bases = []
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            entry = entry.strip().strip('"')
            if entry and os.path.isabs(entry):
                bases.append(os.path.join(entry, command))
    for base in bases:
        candidate = base if os.path.splitext(base)[1].lower() == ".exe" else base + ".exe"
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return None


class _WindowsJob:
    """A real Win32 Job Object owning the whole AGY process tree.

    Limits: kill-on-close (a crashed supervisor still kills every process that
    is already a job member), no breakaway, and no Windows Error Reporting
    hang on unhandled exceptions. See ``AGYRunner._run_windows`` for the
    window before assignment that kill-on-close does not cover.
    """

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._ctypes = ctypes
        self._lock = threading.Lock()
        self._handle = None
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k = k
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        k.QueryInformationJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.TerminateJobObject.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenThread.restype = wintypes.HANDLE
        k.ResumeThread.argtypes = [wintypes.HANDLE]
        k.ResumeThread.restype = wintypes.DWORD

        class BasicLimit(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimit), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        class Accounting(ctypes.Structure):
            _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                        ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                        ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                        ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

        class ThreadEntry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                        ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD)]

        k.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
        k.Thread32First.restype = wintypes.BOOL
        k.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
        k.Thread32Next.restype = wintypes.BOOL
        self._ExtendedLimit = ExtendedLimit
        self._Accounting = Accounting
        self._ThreadEntry = ThreadEntry

        handle = k.CreateJobObjectW(None, None)  # NULL attributes: not inheritable
        if not handle:
            raise AGYError("Could not create Windows job object")
        self._handle = handle
        info = ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = (_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                                                 | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION)
        if not k.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.close()
            raise AGYError("Could not configure Windows job object")
        try:
            flags = self.limit_flags()
        except BaseException:
            # Never leak the job handle; the query error itself propagates.
            self.close()
            raise
        if (not flags & _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                or flags & (_JOB_OBJECT_LIMIT_BREAKAWAY_OK | _JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK)):
            self.close()
            raise AGYError("Could not configure Windows job object")

    def _query(self, info_class, structure):
        ctypes = self._ctypes
        with self._lock:
            if not self._handle:
                raise AGYError("Windows job object is closed")
            if not self._k.QueryInformationJobObject(self._handle, info_class, ctypes.byref(structure),
                                                     ctypes.sizeof(structure), None):
                raise AGYError("Could not query Windows job object")
        return structure

    def limit_flags(self):
        return self._query(9, self._ExtendedLimit()).BasicLimitInformation.LimitFlags

    def active_processes(self):
        return self._query(1, self._Accounting()).ActiveProcesses

    def assign(self, process_handle):
        from ctypes import wintypes
        with self._lock:
            if not self._handle or not process_handle or not self._k.AssignProcessToJobObject(
                    self._handle, wintypes.HANDLE(int(process_handle))):
                raise AGYError("Could not assign AGY to a Windows job object")

    def resume(self, pid):
        """Resume the primary thread of a process created with CREATE_SUSPENDED.

        subprocess closes the primary thread handle, so the thread is reopened
        by id. The caller holds the process handle, so the pid cannot be reused.
        """
        ctypes = self._ctypes
        k = self._k
        snapshot = k.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            raise AGYError("Could not resume AGY")
        resumed = 0
        try:
            entry = self._ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            more = k.Thread32First(snapshot, ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == pid:
                    thread = k.OpenThread(0x0002, False, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
                    if not thread:
                        raise AGYError("Could not resume AGY")
                    try:
                        previous = k.ResumeThread(thread)
                    finally:
                        k.CloseHandle(thread)
                    if previous == 0xFFFFFFFF:
                        raise AGYError("Could not resume AGY")
                    if previous > 0:
                        resumed += 1
                more = k.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            k.CloseHandle(snapshot)
        if resumed == 0:
            raise AGYError("Could not resume AGY")

    def terminate(self):
        with self._lock:
            if self._handle and not self._k.TerminateJobObject(self._handle, 1):
                raise AGYError("Could not stop AGY process tree")

    def wait_empty(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            if self.active_processes() == 0:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def close(self):
        # KILL_ON_JOB_CLOSE: closing the last handle kills anything still inside.
        with self._lock:
            handle, self._handle = self._handle, None
            if handle:
                self._k.CloseHandle(handle)


class _ProcessHandle(int):
    """Integer Win32 handle wrapper compatible with ``int(h)`` and ``h.Close()``."""

    def __new__(cls, value: int):
        obj = super().__new__(cls, int(value))
        obj._closed = False
        return obj

    def Close(self) -> None:
        if not self._closed and int(self):
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            k.CloseHandle.restype = wintypes.BOOL
            k.CloseHandle(wintypes.HANDLE(int(self)))
            self._closed = True


def _supervisor_python() -> Optional[str]:
    for candidate in (getattr(sys, "_base_executable", None), sys.executable):
        if not candidate:
            continue
        path = os.path.abspath(candidate)
        name = os.path.basename(path).lower()
        if os.path.isfile(path) and name.startswith("python"):
            return path
    return None


def _win32_build_env_block(env: dict[str, str]):
    import ctypes
    items = sorted(
        (key, val) for key, val in env.items()
        if "=" not in key and "\x00" not in key and "\x00" not in val
    )
    block = "\x00".join(f"{key}={val}" for key, val in items) + "\x00\x00"
    return ctypes.create_unicode_buffer(block)


class _WindowsProcess:
    """CreateProcessW launcher binding the suspended leader atomically into a Job Object."""

    def __init__(self, executable: str, argv: list[str], cwd: str, env: dict[str, str], job: _WindowsJob):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class StartupInfoW(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
            ]

        class StartupInfoExW(ctypes.Structure):
            _fields_ = [("StartupInfo", StartupInfoW), ("lpAttributeList", ctypes.c_void_p)]

        class ProcessInformation(ctypes.Structure):
            _fields_ = [
                ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
            ]

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreatePipe.argtypes = [
            ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p, wintypes.DWORD,
        ]
        k.CreatePipe.restype = wintypes.BOOL
        k.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k.CreateFileW.restype = wintypes.HANDLE
        k.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        k.SetHandleInformation.restype = wintypes.BOOL
        k.InitializeProcThreadAttributeList.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t),
        ]
        k.InitializeProcThreadAttributeList.restype = wintypes.BOOL
        k.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
            ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
        ]
        k.UpdateProcThreadAttribute.restype = wintypes.BOOL
        k.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        k.DeleteProcThreadAttributeList.restype = None
        k.CreateProcessW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
            wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
            ctypes.c_void_p, ctypes.POINTER(ProcessInformation),
        ]
        k.CreateProcessW.restype = wintypes.BOOL
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.GetExitCodeProcess.restype = wintypes.BOOL
        k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.TerminateProcess.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL

        self._ctypes = ctypes
        self._wintypes = wintypes
        self._k = k
        self.returncode: Optional[int] = None
        self.stdout = None
        self.stderr = None
        self._handle: Optional[_ProcessHandle] = None
        self._thread_handle = None
        self.pid = 0

        r_out, w_out = wintypes.HANDLE(), wintypes.HANDLE()
        r_err, w_err = wintypes.HANDLE(), wintypes.HANDLE()
        h_nul = None
        attr_buf = None
        attr_initialized = False
        pi = ProcessInformation()
        created = False
        fd_out = None
        fd_err = None
        succeeded = False
        try:
            if not k.CreatePipe(ctypes.byref(r_out), ctypes.byref(w_out), None, 0):
                raise OSError("CreatePipe stdout failed")
            if not k.CreatePipe(ctypes.byref(r_err), ctypes.byref(w_err), None, 0):
                raise OSError("CreatePipe stderr failed")
            h_nul = k.CreateFileW(
                "NUL", _GENERIC_READ, _FILE_SHARE_READ_WRITE, None, _OPEN_EXISTING, 0, None,
            )
            if not h_nul or h_nul == ctypes.c_void_p(-1).value:
                h_nul = None
                raise OSError("CreateFileW NUL failed")
            for handle in (h_nul, w_out, w_err):
                if not k.SetHandleInformation(handle, _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT):
                    raise OSError("SetHandleInformation failed")

            size = ctypes.c_size_t(0)
            k.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
            attr_buf = ctypes.create_string_buffer(size.value)
            if not k.InitializeProcThreadAttributeList(attr_buf, 2, 0, ctypes.byref(size)):
                raise OSError("InitializeProcThreadAttributeList failed")
            attr_initialized = True

            job_handle = getattr(job, "_handle", None)
            if not job_handle:
                raise AGYError("Windows job object is closed")
            job_arr = (wintypes.HANDLE * 1)(wintypes.HANDLE(int(job_handle)))
            handle_arr = (wintypes.HANDLE * 3)(h_nul, w_out, w_err)
            if not k.UpdateProcThreadAttribute(
                attr_buf, 0, _PROC_THREAD_ATTRIBUTE_JOB_LIST, job_arr, ctypes.sizeof(job_arr), None, None,
            ):
                raise OSError("UpdateProcThreadAttribute JOB_LIST failed")
            if not k.UpdateProcThreadAttribute(
                attr_buf, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handle_arr, ctypes.sizeof(handle_arr), None, None,
            ):
                raise OSError("UpdateProcThreadAttribute HANDLE_LIST failed")

            si = StartupInfoExW()
            si.StartupInfo.cb = ctypes.sizeof(StartupInfoExW)
            si.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
            si.StartupInfo.hStdInput = h_nul
            si.StartupInfo.hStdOutput = w_out
            si.StartupInfo.hStdError = w_err
            si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

            cmdline = subprocess.list2cmdline(argv)
            cmdline_buf = ctypes.create_unicode_buffer(cmdline)
            env_buf = _win32_build_env_block(env)
            flags = _CREATE_SUSPENDED | _CREATE_NO_WINDOW | _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT
            if not k.CreateProcessW(
                executable, cmdline_buf, None, None, True, flags, env_buf, cwd, ctypes.byref(si), ctypes.byref(pi),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            created = True
            self._handle = _ProcessHandle(pi.hProcess)
            self._thread_handle = pi.hThread
            self.pid = int(pi.dwProcessId)
            fd_out = msvcrt.open_osfhandle(r_out.value, os.O_RDONLY | os.O_BINARY)
            r_out = None
            self.stdout = os.fdopen(fd_out, "rb", buffering=0)
            fd_out = None
            fd_err = msvcrt.open_osfhandle(r_err.value, os.O_RDONLY | os.O_BINARY)
            r_err = None
            self.stderr = os.fdopen(fd_err, "rb", buffering=0)
            fd_err = None
            succeeded = True
        finally:
            if attr_initialized:
                k.DeleteProcThreadAttributeList(attr_buf)
            for handle in (w_out, w_err, h_nul, r_out, r_err):
                if handle:
                    k.CloseHandle(handle)
            if not succeeded:
                for fd in (fd_out, fd_err):
                    if fd is not None:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                for stream in (self.stdout, self.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                self.stdout = None
                self.stderr = None
                if self._thread_handle:
                    self.close_thread_handle()
                elif created and pi.hThread:
                    k.CloseHandle(pi.hThread)
                if self._handle is not None:
                    k.TerminateProcess(wintypes.HANDLE(int(self._handle)), 1)
                    self._handle.Close()
                    self._handle = None
                elif created and pi.hProcess:
                    k.TerminateProcess(pi.hProcess, 1)
                    k.CloseHandle(pi.hProcess)

    def close_thread_handle(self) -> None:
        if self._thread_handle:
            self._k.CloseHandle(self._thread_handle)
            self._thread_handle = None

    def poll(self) -> Optional[int]:
        if self.returncode is not None:
            return self.returncode
        if self._handle is None or getattr(self._handle, "_closed", False):
            return None
        rc = self._k.WaitForSingleObject(self._wintypes.HANDLE(int(self._handle)), 0)
        if rc == _WAIT_TIMEOUT:
            return None
        if rc == _WAIT_OBJECT_0:
            code = self._wintypes.DWORD(0)
            if self._k.GetExitCodeProcess(self._wintypes.HANDLE(int(self._handle)), self._ctypes.byref(code)):
                self.returncode = int(code.value)
            else:
                self.returncode = -1
            return self.returncode
        return None

    def wait(self, timeout: Optional[float] = None) -> int:
        if self.returncode is not None:
            return self.returncode
        if self._handle is None or getattr(self._handle, "_closed", False):
            raise AGYError("Target process handle is closed")
        ms = 0xFFFFFFFF if timeout is None else max(0, int(timeout * 1000))
        rc = self._k.WaitForSingleObject(self._wintypes.HANDLE(int(self._handle)), ms)
        if rc == _WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(cmd="agy", timeout=timeout)
        return self.poll()

    def kill(self) -> None:
        if self._handle is not None and not getattr(self._handle, "_closed", False) and self.poll() is None:
            self._k.TerminateProcess(self._wintypes.HANDLE(int(self._handle)), 1)


def _pipe_unread_bytes(stream) -> Optional[int]:
    """Bytes buffered in a Windows pipe and not yet read (None if unknown)."""
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    peek = kernel32.PeekNamedPipe
    peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    peek.restype = wintypes.BOOL
    try:
        handle = msvcrt.get_osfhandle(stream.fileno())
    except (OSError, ValueError):
        return None
    available = wintypes.DWORD(0)
    if peek(wintypes.HANDLE(handle), None, 0, None, ctypes.byref(available), None):
        return available.value
    # ERROR_BROKEN_PIPE: every write end is closed and the buffer is empty.
    return 0 if ctypes.get_last_error() == 109 else None


class AGYRunner:
    def __init__(self, config: RunnerConfig):
        self.config = config
        self.launch_count = 0
        self.conversation_id = None
        self.last_progress = {}
        self.duration_seconds = 0.0
        self._lock = threading.RLock()
        self._cancelled = False
        self._used = False
        self._process: Optional[subprocess.Popen] = None
        self._job: Optional[_WindowsJob] = None
        self._supervisor: Optional[subprocess.Popen] = None
        self._cancel_event = None
        self._stop_event = None
        # Monotonic deadline of the current Windows run (armed by external supervisor before resume).
        self._deadline: Optional[float] = None
        if config.mode not in ("plan", "accept-edits"):
            raise AGYError("Unsupported AGY mode")
        if config.timeout_seconds <= 0 or config.max_output_bytes <= 0:
            raise AGYError("Timeout and output limit must be positive")
        idle_timeout = getattr(config, "idle_timeout_seconds", 0)
        if isinstance(idle_timeout, bool) or not isinstance(idle_timeout, (int, float)) or idle_timeout < 0:
            raise AGYError("Idle timeout must be non-negative")
        self._idle_timeout_seconds = float(idle_timeout)
        workspace = Path(config.workspace).expanduser()
        if not workspace.is_dir():
            raise AGYError("Workspace must be an existing directory")
        self._workspace = str(workspace.resolve())
        raw_add_dirs = getattr(config, "add_dirs", ()) or ()
        if isinstance(raw_add_dirs, str) or not isinstance(raw_add_dirs, (list, tuple)):
            raise AGYError("Additional directories must be a sequence of existing directories")
        resolved_add_dirs = []
        for entry in raw_add_dirs:
            if not isinstance(entry, str) or not entry.strip():
                raise AGYError("Additional directory must be an existing directory")
            extra_path = Path(entry).expanduser()
            if not extra_path.is_dir():
                raise AGYError("Additional directory must be an existing directory")
            resolved_add_dirs.append(str(extra_path.resolve()))
        self._add_dirs = tuple(resolved_add_dirs)
        raw_project = getattr(config, "project", "") or ""
        if not isinstance(raw_project, str) or any(ch in raw_project for ch in ("\r", "\n", "\x00")):
            raise AGYError("Invalid AGY project")
        self._project = raw_project.strip()
        if os.name == "nt":
            resolved = _resolve_windows_executable(config.command)
            if resolved is None:
                raise AGYError("AGY executable was not found or is not a native .exe")
            self._executable = resolved
            return
        resolved = shutil.which(config.command)
        if resolved is None or not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
            raise AGYError("AGY executable was not found or is not executable")
        self._executable = os.path.abspath(resolved)

    @staticmethod
    def _validate_conversation_id(item: dict, current: Optional[str]) -> Optional[str]:
        event = item.get("event")
        payload = item.get(event, {})
        candidate = item.get("conversation_id") or (payload.get("conversation_id") if isinstance(payload, dict) else None)
        if candidate is not None:
            try:
                valid = str(uuid.UUID(candidate)) == candidate
            except (ValueError, TypeError, AttributeError):
                valid = False
            if not valid or (current and candidate != current):
                raise AGYError("AGY returned inconsistent conversation identity", "protocol_error")
            return candidate
        return current

    def _event(self, item):
        event = item.get("event")
        payload = item.get(event, {})
        self.conversation_id = self._validate_conversation_id(item, self.conversation_id)
        progress = {"event": event, "conversation_id": self.conversation_id}
        if event == "step_update" and isinstance(payload, dict):
            # Metadata only: never persist prompts, reasoning, file content or tool arguments.
            index = payload.get("step_index")
            if isinstance(index, int) and not isinstance(index, bool) and 0 <= index <= 1_000_000:
                progress["step_index"] = index
            allowed = {
                "step_type": {"user_input", "agent_response", "tool", "tool_call", "tool_result"},
                "state": {"DONE", "RUNNING", "PENDING", "ERROR", "CANCELLED", "FAILED",
                          "completed", "running", "pending", "failed", "cancelled"},
            }
            for key, values in allowed.items():
                value = payload.get(key)
                if isinstance(value, str) and value in values:
                    progress[key] = value
        self.last_progress = progress
        if self.config.event_callback:
            self.config.event_callback(dict(progress))

    def run(self, prompt: str) -> RunResult:
        started = time.monotonic()
        with self._lock:
            if self._used:
                raise AGYError("An AGY runner can only be used once")
            self._used = True
            if self._cancelled:
                raise AGYError("AGY run cancelled", "cancelled")
        argv = [self._executable, "--print", prompt, "--output-format", "stream-json",
                "--mode", self.config.mode, "--sandbox", "--print-timeout",
                f"{self.config.timeout_seconds:g}s"]
        for extra_dir in self._add_dirs:
            argv.extend(["--add-dir", extra_dir])
        if self._project:
            argv.extend(["--project", self._project])
        if self.config.model:
            argv.extend(["--model", self.config.model])
        if self.config.effort not in ("low", "medium", "high", "xhigh", "max"):
            raise AGYError("Invalid AGY effort level.")
        argv.extend(["--effort", self.config.effort])
        # AGY 1.5.x rejects {} / non-object roots before opening a conversation.
        # Those contracts remain in the prompt and are validated by Hermes.
        if self.config.json_schema is not None and self.config.json_schema.get("type") == "object":
            argv.extend(["--json-schema", json.dumps(self.config.json_schema, ensure_ascii=False)])
        env = {k: v for k, v in os.environ.items() if k in {
            "HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
            "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
        }}
        if os.name == "nt":
            env = {k: v for k, v in os.environ.items() if k.upper() in _WINDOWS_ENV}
            return self._run_windows(argv, env, started)
        process = None
        selector = None
        observer = None
        try:
            with self._lock:
                if self._cancelled:
                    raise AGYError("AGY run cancelled", "cancelled")
                process = subprocess.Popen(argv, cwd=self._workspace, env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True, bufsize=0)
                self._process = process
                self.launch_count += 1
            observer = _ExitObserver(process)
            import selectors
            selector = selectors.DefaultSelector()
            streams = {process.stdout: bytearray(), process.stderr: bytearray()}
            for stream in streams:
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ)
            deadline = time.monotonic() + self.config.timeout_seconds
            last_activity = time.monotonic()
            total = 0
            eof_deadline = None
            pending = bytearray()
            while selector.get_map():
                with self._lock:
                    cancelled = self._cancelled
                if cancelled:
                    raise AGYError("AGY run cancelled", "cancelled")
                now = time.monotonic()
                if now >= deadline:
                    raise AGYError("AGY run timed out", "timeout")
                if self._idle_timeout_seconds > 0 and (now - last_activity) >= self._idle_timeout_seconds:
                    raise AGYError("AGY run timed out due to stream inactivity", "timeout")
                if observer.has_exited() and eof_deadline is None:
                    # Descendants may inherit pipes; don't wait for them indefinitely.
                    eof_deadline = min(deadline, now + 0.25)
                if eof_deadline is not None and now >= eof_deadline:
                    break
                idle_wait = max(0.001, (last_activity + self._idle_timeout_seconds) - now) if self._idle_timeout_seconds > 0 else 0.05
                events = selector.select(min(0.05, deadline-now, idle_wait,
                                             max(0.001, eof_deadline-now) if eof_deadline else 0.05))
                for key, _ in events:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    last_activity = time.monotonic()
                    total += len(chunk)
                    if total > self.config.max_output_bytes:
                        raise AGYError("AGY output exceeded configured limit", "output_limit")
                    streams[key.fileobj].extend(chunk)
                    if key.fileobj is process.stdout:
                        pending.extend(chunk)
                        pending = self._stream_lines(pending)
            while not observer.has_exited():
                if self._cancelled:
                    raise AGYError("AGY run cancelled", "cancelled")
                if time.monotonic() >= deadline:
                    raise AGYError("AGY run timed out", "timeout")
                time.sleep(0.005)
            # The leader stays unreaped until all group signals have been sent.
            # This prevents a recycled PID from receiving cleanup signals.
            self._stop(process)
            with self._lock:
                if self._cancelled:
                    raise AGYError("AGY run cancelled", "cancelled")
            return self._result(bytes(streams[process.stdout]), process.returncode)
        except AGYError:
            raise
        except (OSError, ValueError) as exc:
            raise AGYError("Could not run AGY") from None
        finally:
            self.duration_seconds = time.monotonic() - started
            if selector is not None:
                selector.close()
            if observer is not None:
                observer.close()
            if process is not None:
                self._stop(process)
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
                with self._lock:
                    if self._process is process:
                        self._process = None

    @staticmethod
    def _result(out: bytes, returncode: int) -> RunResult:
        try:
            text = out.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise AGYError("AGY returned malformed stream output", "protocol_error") from None
        if text and not text.endswith("\n"):
            raise AGYError("AGY returned truncated stream output", "protocol_error")
        terminal = []
        conversation_id = None
        for line in text.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                raise AGYError("AGY returned malformed stream output", "protocol_error") from None
            if not isinstance(item, dict) or not isinstance(item.get("event"), str):
                raise AGYError("AGY returned malformed stream output", "protocol_error")
            if item["event"] in ("init", "step_update", "result"):
                conversation_id = AGYRunner._validate_conversation_id(item, conversation_id)
            if item["event"] == "result":
                terminal.append(item)
                if len(terminal) > 1:
                    raise AGYError("AGY returned duplicate terminal results", "protocol_error")
        if len(terminal) != 1:
            if returncode != 0:
                raise AGYError("AGY process failed")
            raise AGYError("AGY did not return exactly one terminal result", "protocol_error")
        result = terminal[0].get("result")
        if isinstance(result, dict) and result.get("status") != "SUCCESS" and result.get("finished_reason") == "print_timeout":
            raise AGYError("AGY run timed out", "timeout")
        if returncode != 0:
            raise AGYError("AGY process failed")
        if not isinstance(result, dict) or result.get("status") != "SUCCESS" or not isinstance(result.get("response"), str) or not result["response"]:
            raise AGYError("AGY reported an unsuccessful result")
        return RunResult(result["response"], "SUCCESS", returncode)
    def _stream_lines(self, pending: bytearray, ensure_live: Optional[Callable[[], None]] = None) -> bytearray:
        while b"\n" in pending:
            # Queued events are not dispatched once the run was cancelled or
            # its deadline passed: ``ensure_live`` raises before each one.
            if ensure_live is not None:
                ensure_live()
            line, _, remaining = pending.partition(b"\n")
            pending = bytearray(remaining)
            try:
                item = json.loads(line.decode("utf-8", errors="strict"))
            except (ValueError, UnicodeDecodeError):
                raise AGYError("AGY returned malformed stream output", "protocol_error") from None
            if not isinstance(item, dict) or not isinstance(item.get("event"), str):
                raise AGYError("AGY returned malformed stream output", "protocol_error")
            if item["event"] in ("init", "step_update", "result"):
                self._event(item)
        return pending

    def _run_windows(self, argv, env, started) -> RunResult:
        """Windows supervisor: atomic Job Object + external monotonic deadline process.

        The leader is created suspended inside a kill-on-close Job Object via
        ``PROC_THREAD_ATTRIBUTE_JOB_LIST`` and ``PROC_THREAD_ATTRIBUTE_HANDLE_LIST``,
        so no AGY code (and no descendant) can run outside containment and no
        extra handles leak into the child.

        An independent external supervisor process (``supervisor.py``) receives
        duplicated handles to the Job Object, controller process, and cancel/stop
        events, validates the job limits, arms its monotonic clock, and emits
        ``ready`` *before* the suspended leader is resumed. Because the supervisor
        runs in a separate OS process, a Python callback holding the GIL in this
        controller cannot delay deadline termination. Failure of either process
        fails closed: the supervisor terminates the job if the controller dies,
        and the controller terminates the job if the supervisor fails to start
        or exits unexpectedly. Remaining limits: OS power loss, kernel/system
        sleep, and process-creation overhead outside userspace control.
        """
        process = None
        job = None
        sup = None
        cancel_ev = None
        stop_ev = None
        sup_stopped = False
        sup_verdict = None
        readers = []
        released = False
        stop = threading.Event()
        deadline = None
        events: "queue.Queue[tuple[str, Optional[bytes]]]" = queue.Queue()
        # Shared with the reader threads; checked directly (not only through
        # the queue) so a queued failure cannot be skipped by an early exit.
        state = {"total": 0, "exceeded": False, "failed": False}
        state_lock = threading.Lock()
        limit = self.config.max_output_bytes
        streams = {"stdout": bytearray(), "stderr": bytearray()}
        pending = bytearray()

        def pump(name, stream):
            try:
                fd = stream.fileno()
                while not stop.is_set():
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    with state_lock:
                        if state["exceeded"]:
                            break
                        state["total"] += len(chunk)
                        if state["total"] > limit:
                            # Stop draining: the writer blocks on a full pipe until killed.
                            state["exceeded"] = True
                            events.put(("limit", None))
                            break
                    events.put((name, chunk))
            except Exception:
                # A failed read is not EOF: the stream was not read to completion.
                # Once ``stop`` is set the supervisor cancels pending reads on
                # purpose (CancelIoEx); an aborted read consumes nothing and
                # whatever remains in the pipe is handled during release/drain.
                if not stop.is_set():
                    with state_lock:
                        state["failed"] = True
                    events.put(("error", None))
            finally:
                events.put((name, None))

        def start_thread(thread):
            try:
                thread.start()
            except RuntimeError:  # e.g. "can't start new thread"
                raise AGYError("Could not run AGY") from None
            return thread

        def read_sup_verdict():
            nonlocal sup_verdict
            if sup_verdict is None and sup is not None:
                sup_verdict = self._read_supervisor_verdict(sup)
            return sup_verdict

        def expired():
            return deadline is not None and time.monotonic() >= deadline

        def ensure_live():
            with self._lock:
                cancelled = self._cancelled
            if cancelled:
                raise AGYError("AGY run cancelled", "cancelled")
            if sup is not None and not sup_stopped and sup.poll() is not None:
                verdict = read_sup_verdict()
                if verdict and verdict.get("event") == "timeout":
                    raise AGYError("AGY run timed out", "timeout")
                if verdict and verdict.get("event") == "cancelled":
                    raise AGYError("AGY run cancelled", "cancelled")
                raise AGYError("External Windows supervisor exited unexpectedly")
            if expired():
                raise AGYError("AGY run timed out", "timeout")

        def check_streams():
            with state_lock:
                exceeded, failed = state["exceeded"], state["failed"]
            if exceeded:
                raise AGYError("AGY output exceeded configured limit", "output_limit")
            if failed:
                raise AGYError("Could not read AGY output")

        def consume_stdout(chunk: bytes) -> None:
            nonlocal pending
            streams["stdout"].extend(chunk)
            pending.extend(chunk)
            pending = self._stream_lines(pending, ensure_live)

        def consume(batch):
            for name, chunk in batch:
                if name == "limit":
                    raise AGYError("AGY output exceeded configured limit", "output_limit")
                if name == "error":
                    raise AGYError("Could not read AGY output")
                if chunk is None:
                    open_streams.discard(name)
                    continue
                if name == "stdout":
                    consume_stdout(chunk)
                else:
                    streams[name].extend(chunk)

        def drain_nowait(batch):
            while True:
                try:
                    batch.append(events.get_nowait())
                except queue.Empty:
                    return batch

        open_streams = set(streams)
        try:
            with self._lock:
                if self._cancelled:
                    raise AGYError("AGY run cancelled", "cancelled")
                job = _WindowsJob()
                self._job = job
                process = _WindowsProcess(self._executable, argv, self._workspace, env, job)
                self._process = process
                self.launch_count += 1
            try:
                sup, cancel_ev, stop_ev, armed_at = self._start_windows_supervisor(
                    job, env, self.config.timeout_seconds
                )
                with self._lock:
                    self._supervisor = sup
                    self._cancel_event = cancel_ev
                    self._stop_event = stop_ev
                    if self._cancelled:
                        raise AGYError("AGY run cancelled", "cancelled")
                    if sup.poll() is not None:
                        verdict = read_sup_verdict()
                        if verdict and verdict.get("event") == "timeout":
                            raise AGYError("AGY run timed out", "timeout")
                        if verdict and verdict.get("event") == "cancelled":
                            raise AGYError("AGY run cancelled", "cancelled")
                        raise AGYError("External Windows supervisor exited before resume")
                    deadline = min(armed_at, time.monotonic()) + self.config.timeout_seconds
                    self._deadline = deadline
                    if expired():
                        raise AGYError("AGY run timed out", "timeout")
                    try:
                        job.resume(process.pid)
                    except AGYError:
                        if self._cancelled:
                            raise AGYError("AGY run cancelled", "cancelled") from None
                        if sup.poll() is not None:
                            verdict = read_sup_verdict()
                            if verdict and verdict.get("event") == "timeout":
                                raise AGYError("AGY run timed out", "timeout") from None
                            if verdict and verdict.get("event") == "cancelled":
                                raise AGYError("AGY run cancelled", "cancelled") from None
                        if expired():
                            raise AGYError("AGY run timed out", "timeout") from None
                        raise
                    process.close_thread_handle()
            except BaseException:
                process.close_thread_handle()
                self._kill_leader(process)
                raise
            for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
                reader = start_thread(threading.Thread(target=pump, args=(name, stream), daemon=True,
                                                       name=f"agy-{name}-reader"))
                readers.append((reader, stream))
            eof_deadline = None
            last_activity = time.monotonic()
            while open_streams:
                ensure_live()
                check_streams()
                now = time.monotonic()
                if self._idle_timeout_seconds > 0 and (now - last_activity) >= self._idle_timeout_seconds:
                    raise AGYError("AGY run timed out due to stream inactivity", "timeout")
                if eof_deadline is None and process.poll() is not None:
                    # Descendants may inherit pipes; don't wait for them indefinitely.
                    eof_deadline = min(deadline, now + 0.25)
                if eof_deadline is not None and now >= eof_deadline:
                    break
                idle_wait = max(0.001, (last_activity + self._idle_timeout_seconds) - now) if self._idle_timeout_seconds > 0 else 0.05
                wait = min(0.05, deadline - now, idle_wait, max(0.001, eof_deadline - now) if eof_deadline else 0.05)
                try:
                    batch = [events.get(timeout=max(0.001, wait))]
                except queue.Empty:
                    continue
                items = drain_nowait(batch)
                if any(chunk for _name, chunk in items if chunk):
                    last_activity = time.monotonic()
                consume(items)
            # Whichever way the loop ended (EOF or the post-exit grace period),
            # failures queued meanwhile and time spent in event callbacks count.
            check_streams()
            ensure_live()
            while process.poll() is None:
                ensure_live()
                time.sleep(0.005)
            # The leader has exited; stop any remaining descendants before draining pipes.
            self._stop_windows(job, process)
            # Quiesce readers, drain queued chunks first (preserve order), then drain
            # any remaining buffered stdout bytes so a trailing result is never dropped.
            try:
                unread = self._release_readers(
                    process, readers, stop,
                    on_readers_stopped=lambda: consume(drain_nowait([])),
                    on_stdout_chunk=consume_stdout,
                    state=state, state_lock=state_lock, limit=limit,
                )
            finally:
                released = True
            check_streams()
            with state_lock:
                total = state["total"]
            if unread is None:
                raise AGYError("Could not read AGY output")
            if total + unread > limit:
                raise AGYError("AGY output exceeded configured limit", "output_limit")
            if stop_ev is not None and sup is not None:
                self._set_win32_event(stop_ev)
                sup_stopped = True
                try:
                    sup.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    raise AGYError("External Windows supervisor did not confirm completion") from None
                verdict = read_sup_verdict()
                if verdict and verdict.get("event") == "timeout":
                    raise AGYError("AGY run timed out", "timeout")
                if verdict and verdict.get("event") == "cancelled":
                    raise AGYError("AGY run cancelled", "cancelled")
                if not verdict or verdict.get("event") != "stopped" or sup.returncode != 0:
                    raise AGYError("External Windows supervisor did not confirm completion")
            with self._lock:
                if self._cancelled:
                    raise AGYError("AGY run cancelled", "cancelled")
            if expired():
                raise AGYError("AGY run timed out", "timeout")
            result = self._result(bytes(streams["stdout"]), process.returncode)
            # Success is only reported if decided before the deadline/cancellation.
            with self._lock:
                if self._cancelled:
                    raise AGYError("AGY run cancelled", "cancelled")
            if expired():
                raise AGYError("AGY run timed out", "timeout")
            return result
        except AGYError:
            raise
        except (OSError, ValueError):
            raise AGYError("Could not run AGY") from None
        finally:
            self.duration_seconds = time.monotonic() - started
            # Each step runs even if an earlier one fails; the first failure wins.
            try:
                if job is not None:
                    self._stop_windows(job, process)
            finally:
                with self._lock:
                    sup_ref = sup if sup is not None else self._supervisor
                    cancel_ref = cancel_ev if cancel_ev is not None else self._cancel_event
                    stop_ref = stop_ev if stop_ev is not None else self._stop_event
                    if self._supervisor is sup_ref:
                        self._supervisor = None
                    if self._cancel_event is cancel_ref:
                        self._cancel_event = None
                    if self._stop_event is stop_ref:
                        self._stop_event = None
                    if self._job is job:
                        self._job = None
                try:
                    self._close_windows_supervisor(sup_ref, cancel_ref, stop_ref)
                finally:
                    if job is not None:
                        job.close()
                    if process is not None:
                        try:
                            if process.poll() is None:
                                self._kill_leader(process)
                        finally:
                            try:
                                if not released:
                                    self._release_readers(process, readers, stop)
                            finally:
                                process.close_thread_handle()
                                self._close_process_handle(process)
                                with self._lock:
                                    if self._process is process:
                                        self._process = None

    @staticmethod
    def _win32_sync_api():
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateEventW.restype = wintypes.HANDLE
        k.SetEvent.argtypes = [wintypes.HANDLE]
        k.SetEvent.restype = wintypes.BOOL
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.DuplicateHandle.argtypes = [
            wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
            ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        ]
        k.DuplicateHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        return ctypes, wintypes, k

    @classmethod
    def _set_win32_event(cls, event_handle) -> None:
        if event_handle:
            _, wintypes, k = cls._win32_sync_api()
            k.SetEvent(wintypes.HANDLE(int(event_handle)))

    def _start_windows_supervisor(self, job: _WindowsJob, env: dict[str, str], timeout_seconds: float,
                                  handshake_timeout: float = 5.0):
        python_exe = _supervisor_python()
        if not python_exe or not _SUPERVISOR_SCRIPT.is_file():
            raise AGYError("Could not start Windows deadline supervisor")
        ctypes, wintypes, k = self._win32_sync_api()
        cancel_ev = k.CreateEventW(None, True, False, None)
        stop_ev = k.CreateEventW(None, True, False, None)
        if not cancel_ev or not stop_ev:
            if cancel_ev:
                k.CloseHandle(cancel_ev)
            if stop_ev:
                k.CloseHandle(stop_ev)
            raise AGYError("Could not start Windows deadline supervisor")

        sup = subprocess.Popen(
            [python_exe, "-S", "-E", str(_SUPERVISOR_SCRIPT)],
            cwd=self._workspace,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            close_fds=True,
            creationflags=_CREATE_NO_WINDOW,
        )
        try:
            me = k.GetCurrentProcess()
            sup_proc = wintypes.HANDLE(int(sup._handle))

            def dup(handle, access):
                out = wintypes.HANDLE()
                if not k.DuplicateHandle(me, wintypes.HANDLE(int(handle)), sup_proc,
                                         ctypes.byref(out), access, False, 0):
                    raise OSError("DuplicateHandle failed")
                return int(out.value)

            payload = {
                "job": dup(job._handle, _JOB_OBJECT_TERMINATE | _JOB_OBJECT_QUERY),
                "controller": dup(me, _SYNCHRONIZE),
                "cancel_event": dup(cancel_ev, _SYNCHRONIZE),
                "stop_event": dup(stop_ev, _SYNCHRONIZE),
                "timeout_seconds": timeout_seconds,
            }
            sup.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            sup.stdin.flush()
            sup.stdin.close()

            ready_line = [None]
            read_err = [None]

            def read_ready():
                try:
                    ready_line[0] = sup.stdout.readline()
                except Exception as exc:
                    read_err[0] = exc

            thread = threading.Thread(target=read_ready, daemon=True, name="hea-supervisor-handshake")
            thread.start()
            thread.join(handshake_timeout)
            if thread.is_alive() or read_err[0] is not None or not ready_line[0]:
                raise AGYError("Could not start Windows deadline supervisor")
            msg = json.loads(ready_line[0].decode("utf-8", errors="strict"))
            if not isinstance(msg, dict) or msg.get("event") != "ready":
                raise AGYError("Could not start Windows deadline supervisor")
            armed_at = msg.get("armed_at")
            if not isinstance(armed_at, (int, float)) or isinstance(armed_at, bool) or not math.isfinite(armed_at):
                raise AGYError("Could not start Windows deadline supervisor")
            return sup, cancel_ev, stop_ev, float(armed_at)
        except AGYError:
            self._close_windows_supervisor(sup, cancel_ev, stop_ev)
            raise
        except Exception:
            self._close_windows_supervisor(sup, cancel_ev, stop_ev)
            raise AGYError("Could not start Windows deadline supervisor") from None

    @staticmethod
    def _read_supervisor_verdict(sup: subprocess.Popen) -> Optional[dict]:
        if sup.stdout is None or sup.stdout.closed:
            return None
        try:
            avail = _pipe_unread_bytes(sup.stdout)
            if avail is None or avail == 0:
                if sup.poll() is None:
                    return None
                data = sup.stdout.read()
            else:
                data = sup.stdout.read(avail)
            if not data:
                return None
            last = data.decode("utf-8", errors="replace").strip().splitlines()[-1]
            parsed = json.loads(last)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    @classmethod
    def _close_windows_supervisor(cls, sup, cancel_ev, stop_ev) -> None:
        _, wintypes, k = cls._win32_sync_api()
        try:
            if sup is not None:
                if stop_ev:
                    k.SetEvent(wintypes.HANDLE(int(stop_ev)))
                try:
                    sup.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        sup.kill()
                    except OSError:
                        pass
                    try:
                        sup.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
                for stream in (sup.stdin, sup.stdout, sup.stderr):
                    if stream is not None and not stream.closed:
                        try:
                            stream.close()
                        except OSError:
                            pass
        finally:
            for ev in (cancel_ev, stop_ev):
                if ev:
                    k.CloseHandle(wintypes.HANDLE(int(ev)))

    @staticmethod
    def _close_process_handle(process) -> None:
        """Close the leader's process handle now instead of at garbage collection.

        Only once the exit code is known: Popen then never touches the handle
        again. An unstopped leader keeps its handle (and identity) pinned.
        """
        handle = getattr(process, "_handle", None)
        if process.returncode is not None and handle is not None and hasattr(handle, "Close"):
            handle.Close()

    @staticmethod
    def _kill_leader(process) -> None:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise AGYError("Could not stop AGY process tree") from None

    @staticmethod
    def _stop_windows(job, process) -> None:
        job.terminate()
        if not job.wait_empty(2):
            raise AGYError("Could not stop AGY process tree")
        if process is not None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                raise AGYError("Could not stop AGY process tree") from None

    @staticmethod
    def _release_readers(
        process,
        readers,
        stop,
        budget=3.0,
        *,
        on_readers_stopped=None,
        stdout_buf: Optional[bytearray] = None,
        on_stdout_chunk: Optional[Callable[[bytes], None]] = None,
        state: Optional[dict] = None,
        state_lock: Optional[threading.Lock] = None,
        limit: Optional[int] = None,
    ) -> Optional[int]:
        """Stop the reader threads, drain remaining buffered stdout, and close pipes.

        A pipe write end held outside the job keeps ReadFile blocked, so the
        pending read is cancelled with CancelIoEx. CancelIoEx only affects I/O
        already pending: a reader that is between reads when it is issued would
        block again afterwards. ``stop`` bounds each reader to at most one more
        read, and cancellation is retried until the readers exit or ``budget``
        runs out. A reader that cannot be released is reported, never ignored;
        its pipe is left open because closing a descriptor under a blocked read
        is unsafe.

        When ``stdout_buf`` or ``on_stdout_chunk`` is supplied, any bytes still
        buffered in stdout's OS pipe (reported by ``PeekNamedPipe``) are drained
        non-blockingly after ``on_readers_stopped`` and before closing the pipe
        so a trailing terminal record is never silently discarded.

        Returns the number of bytes still unread in the pipes it closed without
        draining, or None if that could not be determined.
        """
        stop.set()
        for reader, _ in readers:
            reader.join(0.5)
        give_up = time.monotonic() + budget
        cancel = None
        while any(reader.is_alive() for reader, _ in readers) and time.monotonic() < give_up:
            if cancel is None:
                import ctypes
                import msvcrt
                from ctypes import wintypes
                cancel = ctypes.WinDLL("kernel32", use_last_error=True).CancelIoEx
                cancel.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
                cancel.restype = wintypes.BOOL
            for reader, stream in readers:
                if reader.is_alive() and not stream.closed:
                    try:
                        handle = msvcrt.get_osfhandle(stream.fileno())
                    except (OSError, ValueError):
                        continue
                    # FALSE/ERROR_NOT_FOUND just means no read is pending yet.
                    cancel(wintypes.HANDLE(handle), None)
            for reader, _ in readers:
                reader.join(0.02)
        busy = {id(stream) for reader, stream in readers if reader.is_alive()}
        unread = 0
        try:
            if on_readers_stopped is not None:
                on_readers_stopped()
            drain_stdout = stdout_buf is not None or on_stdout_chunk is not None
            if drain_stdout and process.stdout is not None and id(process.stdout) not in busy and not process.stdout.closed:
                while True:
                    avail = _pipe_unread_bytes(process.stdout)
                    if avail is None:
                        unread = None
                        break
                    if avail == 0:
                        break
                    if state is not None and state_lock is not None and limit is not None:
                        with state_lock:
                            remaining = max(0, limit + 1 - state["total"])
                        to_read = min(avail, remaining if remaining > 0 else 1)
                    else:
                        to_read = avail
                    chunk = os.read(process.stdout.fileno(), to_read)
                    if not chunk:
                        break
                    if state is not None and state_lock is not None and limit is not None:
                        with state_lock:
                            state["total"] += len(chunk)
                            if state["total"] > limit:
                                state["exceeded"] = True
                                break
                    if stdout_buf is not None:
                        stdout_buf.extend(chunk)
                    if on_stdout_chunk is not None:
                        on_stdout_chunk(chunk)
            streams_to_peek = (process.stderr,) if drain_stdout else (process.stdout, process.stderr)
            for stream in streams_to_peek:
                if stream is not None and id(stream) not in busy:
                    if unread is not None and not stream.closed:
                        pending = _pipe_unread_bytes(stream)
                        unread = None if pending is None else unread + pending
        finally:
            for stream in (process.stdout, process.stderr):
                if stream is not None and id(stream) not in busy and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if busy:
            raise AGYError("Could not release AGY output pipes")
        return unread

    def _stop(self, process: subprocess.Popen) -> None:
        with self._lock:
            if process.returncode is not None:
                return
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except PermissionError:
                if not _ExitObserver(process).has_exited():
                    raise AGYError("Could not stop AGY process group") from None
            # Do not reap the leader during the grace period. Its owned PID
            # pins the group identity, including when descendants ignore TERM.
            time.sleep(0.15)
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                if not _ExitObserver(process).has_exited():
                    raise AGYError("Could not stop AGY process group") from None
            process.wait(timeout=0.5)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if os.name == "nt":
                if self._cancel_event is not None:
                    self._set_win32_event(self._cancel_event)
                if self._job is not None:
                    self._job.terminate()
                return
            process = self._process
            if process is not None and process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def close(self) -> None:
        self.cancel()
