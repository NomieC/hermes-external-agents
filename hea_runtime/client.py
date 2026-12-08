"""Text-only process facade with a durable at-most-once launch fence.

Vendor tools run inside AGY, never as Hermes tool calls. Native tool restrictions
are not a sandbox for that external agent. This adapter requires explicit consent.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any


class ClientError(RuntimeError):
    """A terminal, non-replayable external-agent request error."""

    def __init__(self, message, code="execution_failed"):
        super().__init__(message)
        self.code = code


_AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _normalize_agy_effort(value):
    """Normalize AGY reasoning effort, mapping none/minimal->low and ultra->max."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in _AGY_EFFORTS:
        return normalized
    if normalized in ("none", "minimal"):
        return "low"
    if normalized == "ultra":
        return "max"
    return None


_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_ACCESS_ALLOWED_ACE_TYPE, _ACCESS_DENIED_ACE_TYPE = 0, 1
_OBJECT_INHERIT_ACE, _CONTAINER_INHERIT_ACE, _INHERIT_ONLY_ACE = 0x1, 0x2, 0x8
_SE_DACL_PRESENT, _SE_DACL_PROTECTED = 0x0004, 0x1000
_OWNER_SECURITY_INFORMATION, _DACL_SECURITY_INFORMATION = 0x1, 0x4
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SE_FILE_OBJECT = 1
_TOKEN_USER, _TOKEN_OWNER = 1, 4
_FILE_READ_DATA = 0x1
_FILE_LIST_DIRECTORY, _FILE_READ_ATTRIBUTES = 0x1, 0x80
_FILE_SHARE_READ_WRITE = 0x1 | 0x2  # deliberately no FILE_SHARE_DELETE: a pinned name cannot be renamed/deleted
_OPEN_EXISTING, _OPEN_ALWAYS = 3, 4
_FILE_FLAG_BACKUP_SEMANTICS, _FILE_FLAG_OPEN_REPARSE_POINT = 0x02000000, 0x00200000
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_WIN32 = None


def _win32():
    """Lazily bind the few advapi32/kernel32 calls needed; stdlib ctypes only."""
    global _WIN32
    if _WIN32 is None:
        import ctypes
        from ctypes import wintypes
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ptr, out = ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        signatures = (
            (kernel32.GetCurrentProcess, wintypes.HANDLE, ()),
            (kernel32.CloseHandle, wintypes.BOOL, (wintypes.HANDLE,)),
            (kernel32.LocalFree, ptr, (ptr,)),
            (kernel32.CreateFileW, wintypes.HANDLE,
             (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ptr, wintypes.DWORD, wintypes.DWORD,
              wintypes.HANDLE)),
            (kernel32.GetFileInformationByHandle, wintypes.BOOL, (wintypes.HANDLE, ptr)),
            (advapi32.OpenProcessToken, wintypes.BOOL,
             (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))),
            (advapi32.GetTokenInformation, wintypes.BOOL,
             (wintypes.HANDLE, ctypes.c_int, ptr, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))),
            (advapi32.ConvertSidToStringSidW, wintypes.BOOL, (ptr, out)),
            (advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW, wintypes.BOOL,
             (wintypes.LPCWSTR, wintypes.DWORD, out, ctypes.POINTER(wintypes.ULONG))),
            (advapi32.GetSecurityDescriptorDacl, wintypes.BOOL,
             (ptr, ctypes.POINTER(wintypes.BOOL), out, ctypes.POINTER(wintypes.BOOL))),
            (advapi32.GetSecurityDescriptorControl, wintypes.BOOL,
             (ptr, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD))),
            (advapi32.SetNamedSecurityInfoW, wintypes.DWORD,
             (wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ptr, ptr, ptr, ptr)),
            (advapi32.GetNamedSecurityInfoW, wintypes.DWORD,
             (wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, out, out, out, out, out)),
            (advapi32.GetAclInformation, wintypes.BOOL, (ptr, ptr, wintypes.DWORD, ctypes.c_int)),
            (advapi32.GetAce, wintypes.BOOL, (ptr, wintypes.DWORD, out)),
        )
        for function, restype, argtypes in signatures:
            function.restype, function.argtypes = restype, argtypes
        _WIN32 = SimpleNamespace(ctypes=ctypes, wintypes=wintypes, advapi32=advapi32, kernel32=kernel32)
    return _WIN32


def _win_check(ok):
    if not ok:
        api = _win32()
        raise api.ctypes.WinError(api.ctypes.get_last_error())


def _sid_string(sid):
    api = _win32()
    if not sid:
        raise OSError("Missing security identifier")
    text = api.ctypes.c_void_p()
    _win_check(api.advapi32.ConvertSidToStringSidW(sid, api.ctypes.byref(text)))
    try:
        return api.ctypes.wstring_at(text.value)
    finally:
        api.kernel32.LocalFree(text)


def _token_sid(information_class):
    """SID string from TOKEN_USER / TOKEN_OWNER of this process token (both start with a PSID)."""
    api = _win32()
    ctypes, wintypes = api.ctypes, api.wintypes
    token = wintypes.HANDLE()
    _win_check(api.advapi32.OpenProcessToken(api.kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)))
    try:
        size = wintypes.DWORD()
        api.advapi32.GetTokenInformation(token, information_class, None, 0, ctypes.byref(size))
        if not size.value:
            _win_check(False)
        buffer = ctypes.create_string_buffer(size.value)
        _win_check(api.advapi32.GetTokenInformation(token, information_class, buffer, size, ctypes.byref(size)))
        return _sid_string(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0])
    finally:
        api.kernel32.CloseHandle(token)


def _windows_user_sid():
    """SID string of the user owning this process token."""
    return _token_sid(_TOKEN_USER)


def _windows_token_owner_sid():
    """SID that becomes the owner of objects this process creates (TokenOwner)."""
    return _token_sid(_TOKEN_OWNER)


def _windows_security(path):
    """Return (owner SID, DACL protected?, [(ace type, flags, SID or None)]) read back from disk."""
    api = _win32()
    ctypes, wintypes = api.ctypes, api.wintypes
    owner, dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    error = api.advapi32.GetNamedSecurityInfoW(
        os.path.abspath(path), _SE_FILE_OBJECT, _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        control, revision = wintypes.WORD(), wintypes.DWORD()
        _win_check(api.advapi32.GetSecurityDescriptorControl(descriptor, ctypes.byref(control),
                                                             ctypes.byref(revision)))
        if not control.value & _SE_DACL_PRESENT or not dacl.value:
            # An absent or NULL DACL grants everyone full access.
            return _sid_string(owner.value) if owner.value else None, False, [(None, 0, None)]
        size_info = (wintypes.DWORD * 3)()  # ACL_SIZE_INFORMATION: AceCount, BytesInUse, BytesFree
        _win_check(api.advapi32.GetAclInformation(dacl, size_info, ctypes.sizeof(size_info), 2))
        aces = []
        for index in range(size_info[0]):
            ace = ctypes.c_void_p()
            _win_check(api.advapi32.GetAce(dacl, index, ctypes.byref(ace)))
            header = ctypes.cast(ace, ctypes.POINTER(ctypes.c_ubyte * 4)).contents
            kind, flags = header[0], header[1]
            sid = None
            if kind in (_ACCESS_ALLOWED_ACE_TYPE, _ACCESS_DENIED_ACE_TYPE):
                sid = _sid_string(ace.value + 8)  # ACE_HEADER (4) + ACCESS_MASK (4)
            aces.append((kind, flags, sid))
        return (_sid_string(owner.value) if owner.value else None,
                bool(control.value & _SE_DACL_PROTECTED), aces)
    finally:
        api.kernel32.LocalFree(descriptor)


def _windows_apply_private_dacl(path, directory):
    """Replace the DACL with one protected owner-only ACE (inheritable for directories)."""
    api = _win32()
    ctypes, wintypes = api.ctypes, api.wintypes
    sddl = "D:P(A;%s;FA;;;%s)" % ("OICI" if directory else "", _windows_user_sid())
    descriptor = ctypes.c_void_p()
    _win_check(api.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None))
    try:
        present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
        _win_check(api.advapi32.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present),
                                                          ctypes.byref(dacl), ctypes.byref(defaulted)))
        if not present.value or not dacl.value:
            raise OSError("Private DACL was not built")
        error = api.advapi32.SetNamedSecurityInfoW(
            os.path.abspath(path), _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION, None, None, dacl, None)
        if error:
            raise ctypes.WinError(error)
    finally:
        api.kernel32.LocalFree(descriptor)


def _reject_reparse_point(path):
    if getattr(os.lstat(path), "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise ClientError("External-agent cache path is a reparse point (link/junction); refusing to use it.")


def _secure_windows_path(path, directory, missing_ok=False):
    """Fail closed unless `path` ends up owned by this user with a protected owner-only DACL.

    With `missing_ok` (SQLite sidecars, which other connections delete and recreate at any
    moment), the check is retried a bounded number of times while the name still refers to a
    live file, and stops only when the name is proven gone: absent, or delete-pending (a
    deleted file that no new open can reach). A PermissionError alone is never taken as
    "gone": a DACL that really denies us looks identical in Win32 terms, so the NTSTATUS
    decides, and a present-but-unverifiable sidecar still fails closed.
    """
    attempts = _SIDECAR_ATTEMPTS if missing_ok else 1
    failure = ClientError("Cannot ensure a private Windows ACL for the external-agent cache; refusing to open it.")
    for attempt in range(attempts):
        try:
            _secure_windows_path_once(path, directory)
            return
        except _NotPrivateYet:
            failure = ClientError("External-agent cache ACL is not private to the current user; refusing to open it.")
        except ClientError:
            raise
        except FileNotFoundError:
            if missing_ok:
                return
            failure = ClientError("Cannot ensure a private Windows ACL for the external-agent cache; "
                                  "refusing to open it.")
        except Exception:
            failure = ClientError("Cannot ensure a private Windows ACL for the external-agent cache; "
                                  "refusing to open it.")
        if not missing_ok:
            raise failure from None
        try:
            state = _windows_name_state(path)
        except Exception:
            raise failure from None
        if state != "present":
            return
        if attempt + 1 < attempts:
            time.sleep(0.001 * (attempt + 1))
    raise failure from None


class _NotPrivateYet(ClientError):
    """Read-back DACL is not private; may be a sidecar recreated after our write (retryable)."""


def _secure_windows_path_once(path, directory):
    _reject_reparse_point(path)
    user = _windows_user_sid()
    if _windows_security(path)[0] != user:
        raise ClientError("External-agent cache has a different owner; refusing to change or open it.")
    _windows_apply_private_dacl(path, directory)
    owner, protected, aces = _windows_security(path)
    allowed = [(kind, flags, sid) for kind, flags, sid in aces if kind != _ACCESS_DENIED_ACE_TYPE]
    private = (owner == user and protected and allowed and
               all(kind == _ACCESS_ALLOWED_ACE_TYPE and sid == user for kind, _, sid in allowed))
    inherit = _OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE
    if private and directory:
        private = any(flags & inherit == inherit and not flags & _INHERIT_ONLY_ACE
                      for _, flags, _ in allowed)
    if not private:
        raise _NotPrivateYet("External-agent cache ACL is not private to the current user; refusing to open it.")


_STATUS_DELETE_PENDING = 0xC0000056
_STATUS_NOT_FOUND = (0xC0000034, 0xC000003A)  # OBJECT_NAME_NOT_FOUND, OBJECT_PATH_NOT_FOUND
_SIDECAR_ATTEMPTS = 8
_SQLITE_DELETE_PENDING_BUDGET = 2.0
_NTDLL = None


def _windows_name_state(path):
    """Classify a name as 'present', 'absent' or 'delete_pending' from the exact NTSTATUS.

    Win32 maps STATUS_DELETE_PENDING (SQLite deleted its journal while another handle is still
    open) and STATUS_ACCESS_DENIED (a DACL that denies us) to the same ERROR_ACCESS_DENIED, so
    the name is opened with NtOpenFile, which returns the NTSTATUS itself. Only
    FILE_READ_ATTRIBUTES is requested (granted through the private parent's FILE_LIST_DIRECTORY),
    so a file whose own DACL denies us still opens and is reported 'present'. Unknown statuses raise.
    """
    global _NTDLL
    api = _win32()
    ctypes, wintypes = api.ctypes, api.wintypes

    class UnicodeString(ctypes.Structure):
        _fields_ = (("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT),
                    ("Buffer", ctypes.c_void_p))

    class ObjectAttributes(ctypes.Structure):
        _fields_ = (("Length", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                    ("ObjectName", ctypes.POINTER(UnicodeString)), ("Attributes", wintypes.ULONG),
                    ("SecurityDescriptor", ctypes.c_void_p), ("SecurityQualityOfService", ctypes.c_void_p))

    if _NTDLL is None:
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.RtlDosPathNameToNtPathName_U_WithStatus.restype = ctypes.c_long
        ntdll.RtlDosPathNameToNtPathName_U_WithStatus.argtypes = (wintypes.LPCWSTR, ctypes.c_void_p,
                                                                  ctypes.c_void_p, ctypes.c_void_p)
        ntdll.RtlFreeUnicodeString.restype = None
        ntdll.RtlFreeUnicodeString.argtypes = (ctypes.c_void_p,)
        ntdll.NtOpenFile.restype = ctypes.c_long
        ntdll.NtOpenFile.argtypes = (ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, ctypes.c_void_p,
                                     ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG)
        ntdll.NtClose.restype = ctypes.c_long
        ntdll.NtClose.argtypes = (wintypes.HANDLE,)
        _NTDLL = ntdll
    ntdll = _NTDLL
    name = UnicodeString()
    status = ntdll.RtlDosPathNameToNtPathName_U_WithStatus(os.path.abspath(path), ctypes.byref(name), None, None)
    if status:
        raise OSError("Cannot convert path to an NT path (NTSTATUS 0x%08X)" % (status & 0xFFFFFFFF))
    try:
        attributes = ObjectAttributes(ctypes.sizeof(ObjectAttributes), None, ctypes.pointer(name),
                                      0x40, None, None)  # OBJ_CASE_INSENSITIVE
        io_status = (ctypes.c_void_p * 2)()
        handle = wintypes.HANDLE()
        status = ntdll.NtOpenFile(ctypes.byref(handle), _FILE_READ_ATTRIBUTES, ctypes.byref(attributes),
                                  io_status, 0x7, 0x00200000)  # share all; FILE_OPEN_REPARSE_POINT
    finally:
        ntdll.RtlFreeUnicodeString(ctypes.byref(name))
    status &= 0xFFFFFFFF
    if status == 0:
        ntdll.NtClose(handle)
        return "present"
    if status == _STATUS_DELETE_PENDING:
        return "delete_pending"
    if status in _STATUS_NOT_FOUND:
        return "absent"
    raise OSError("Cannot classify external-agent cache entry (NTSTATUS 0x%08X)" % status)


def _close_pins(pins):
    if pins:
        api = _win32()
        while pins:
            api.kernel32.CloseHandle(pins.pop())


def _windows_file_info(handle):
    api = _win32()
    ctypes, wintypes = api.ctypes, api.wintypes

    class FileTime(ctypes.Structure):
        _fields_ = (("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD))

    class ByHandleFileInfo(ctypes.Structure):
        _fields_ = (
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", FileTime),
            ("ftLastAccessTime", FileTime),
            ("ftLastWriteTime", FileTime),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        )

    info = ByHandleFileInfo()
    _win_check(api.kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)))
    return info


def _windows_pin_directory(path, pins):
    """Open `path` itself (never a link target) without FILE_SHARE_DELETE and append the handle.

    While the handle is open, Windows sharing rules refuse any other open requesting DELETE
    access, so the directory entry cannot be renamed, deleted or replaced by a junction.
    """
    api = _win32()
    ctypes = api.ctypes
    handle = api.kernel32.CreateFileW(str(path), _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES,
                                      _FILE_SHARE_READ_WRITE, None, _OPEN_EXISTING,
                                      _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        _win_check(False)
    pins.append(handle)
    info = _windows_file_info(handle)
    if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise ClientError("External-agent cache path is a reparse point (link/junction); refusing to use it.")
    if not info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
        raise ClientError("External-agent cache path component is not a directory; refusing to use it.")


def _windows_pin_file(path, pins, create=False):
    """Open `path` itself without FILE_SHARE_DELETE, rejecting links/directories/hardlinks.

    FILE_READ_DATA (0x1) participates in Windows share-access enforcement (unlike
    FILE_READ_ATTRIBUTES alone), blocking concurrent DeleteFile/SetDisposition/rename.
    """
    api = _win32()
    ctypes = api.ctypes
    disposition = _OPEN_ALWAYS if create else _OPEN_EXISTING
    handle = api.kernel32.CreateFileW(str(path), _FILE_READ_DATA | _FILE_READ_ATTRIBUTES,
                                      _FILE_SHARE_READ_WRITE, None, disposition,
                                      _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        _win_check(False)
    pins.append(handle)
    info = _windows_file_info(handle)
    if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise ClientError("External-agent cache path is a reparse point (link/junction); refusing to use it.")
    if info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
        raise ClientError("External-agent cache database path is a directory; refusing to use it.")
    if info.nNumberOfLinks != 1:
        raise ClientError("External-agent cache database has multiple hard links; refusing to use it.")


def _any_sidecar_delete_pending(path):
    return any(_windows_name_state(Path(str(path) + suffix)) == "delete_pending" for suffix in _SQLITE_SIDECARS)


def _windows_pinned_cache_directory(data_dir, pins):
    """Resolve the parent once, pin every component root-to-leaf, then create/pin the cache dir.

    Links in ancestors are resolved before pinning and every pinned component must not be a
    reparse point, so later name-based calls (ACL APIs, SQLite and its sidecars) traverse exactly
    the pinned objects until the pins are closed. The cache directory itself must never be a link.
    """
    try:
        data_dir.parent.mkdir(parents=True, exist_ok=True)
        parent = Path(os.path.realpath(data_dir.parent, strict=True))
    except OSError:
        raise ClientError("Cannot create the external-agent cache directory.") from None
    target = parent / data_dir.name
    try:
        current = None
        for part in parent.parts:
            current = Path(part) if current is None else current / part
            _windows_pin_directory(current, pins)
        try:
            os.mkdir(target, 0o700)
        except FileExistsError:
            pass
        _windows_pin_directory(target, pins)
    except ClientError:
        raise
    except OSError:
        raise ClientError("Cannot pin the external-agent cache directory path; refusing to open it.") from None
    return target


def _prepare_private_database(data_dir):
    """Return (database path, pins); the caller must keep pins open until SQLite is closed."""
    if os.name != "nt":
        path = data_dir / "jobs.sqlite3"
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        data_dir.chmod(0o700)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        return path, None
    # Windows ignores POSIX mode bits for privacy; only a verified DACL counts.
    try:
        user, default_owner = _windows_user_sid(), _windows_token_owner_sid()
    except Exception:
        raise ClientError("Cannot read the process token; refusing to open the external-agent cache.") from None
    if default_owner != user:
        # New files (including SQLite sidecars) would be owned by another principal, e.g. the
        # Administrators group, whose members get implicit WRITE_DAC; do not create anything.
        raise ClientError("Process TokenOwner differs from the current user; refusing to create or open "
                          "the external-agent cache.")
    pins = []
    try:
        data_dir = _windows_pinned_cache_directory(data_dir, pins)
        path = data_dir / "jobs.sqlite3"
        _secure_windows_path(data_dir, directory=True)
        try:
            _windows_pin_file(path, pins, create=True)
        except ClientError:
            raise
        except OSError:
            raise ClientError("Cannot create or pin the external-agent cache database; refusing to open it.") from None
        _secure_windows_path(path, directory=False)
        for suffix in _SQLITE_SIDECARS:
            # Unconditional: missing_ok returns only on FileNotFoundError or an NTSTATUS-proven
            # absent/delete-pending name; access denied on a present sidecar fails closed.
            _secure_windows_path(Path(str(path) + suffix), directory=False, missing_ok=True)
    except BaseException:
        _close_pins(pins)
        raise
    return path, pins


def _default_runner(config):
    from .runner import AGYRunner, RunnerConfig
    return AGYRunner(RunnerConfig(**vars(config)))


class AGYClient:
    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True

    def __init__(self, *, workspace, data_dir, settings=None, runner_factory=None, **kwargs):
        self.api_key = "external-process"
        self.base_url = "process://hermes-external-agents"
        self.workspace = str(Path(workspace).resolve())
        self.data_dir = Path(data_dir)
        self.settings = dict(settings or {})
        self.runner_factory = runner_factory or _default_runner
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self.is_closed = False
        self._cancelled = threading.Event()
        self._runner_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._active = None

    @staticmethod
    def _ensure_schema(db):
        tables = db.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('jobs','job_details')"
        ).fetchone()[0]
        if tables < 2:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS jobs (token TEXT PRIMARY KEY, session TEXT NOT NULL, "
                       "state TEXT NOT NULL, response TEXT, created_at REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS job_details (token TEXT PRIMARY KEY, "
                       "workspace TEXT, executable TEXT, conversation_id TEXT, error_code TEXT, "
                       "error_message TEXT, duration_seconds REAL, progress TEXT)")
            db.commit()
            return
        columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)").fetchall()}
        if "created_at" not in columns:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE jobs ADD COLUMN created_at REAL")
            db.execute("UPDATE jobs SET created_at=? WHERE created_at IS NULL", (time.time(),))
            db.commit()

    @staticmethod
    def _prune_expired(db, retention_days):
        if isinstance(retention_days, bool) or not isinstance(retention_days, (int, float)) or retention_days <= 0:
            return
        cutoff = time.time() - (float(retention_days) * 86400.0)
        db.execute(
            "DELETE FROM job_details WHERE token IN "
            "(SELECT token FROM jobs WHERE state != 'started' AND created_at IS NOT NULL AND created_at < ?)",
            (cutoff,),
        )
        db.execute(
            "DELETE FROM jobs WHERE state != 'started' AND created_at IS NOT NULL AND created_at < ?",
            (cutoff,),
        )

    @staticmethod
    def _is_transient_sqlite_error(exc, path):
        if os.name != "nt" or not isinstance(exc, sqlite3.OperationalError):
            return False
        text = str(exc).lower()
        if "disk i/o error" in text or "unable to open" in text:
            return True
        try:
            return _any_sidecar_delete_pending(path)
        except Exception:
            return False

    @contextmanager
    def _database(self, deadline=None, resolved_path=None):
        if deadline is None:
            deadline = time.monotonic() + _SQLITE_DELETE_PENDING_BUDGET
        attempt = 0
        while True:
            path, pins = _prepare_private_database(self.data_dir)
            if resolved_path is not None:
                resolved_path[0] = path
            try:
                if os.name == "nt":
                    try:
                        while _any_sidecar_delete_pending(path):
                            if time.monotonic() >= deadline:
                                raise ClientError(
                                    "External-agent cache sidecar remained delete-pending; refusing to open database."
                                )
                            time.sleep(0.005)
                    except OSError:
                        raise ClientError(
                            "Cannot inspect external-agent cache sidecar state; refusing to open database."
                        ) from None
                    for suffix in _SQLITE_SIDECARS:
                        _secure_windows_path(Path(str(path) + suffix), directory=False, missing_ok=True)
                db = None
                try:
                    db = sqlite3.connect(path, timeout=5)
                    self._ensure_schema(db)
                except sqlite3.OperationalError as exc:
                    if db is not None:
                        db.close()
                    if self._is_transient_sqlite_error(exc, path) and time.monotonic() < deadline:
                        attempt += 1
                        time.sleep(min(0.05, 0.005 * attempt))
                        continue
                    raise
                try:
                    with db:
                        yield db
                finally:
                    db.close()
                return
            finally:
                _close_pins(pins)

    def _run_db(self, fn):
        deadline = time.monotonic() + _SQLITE_DELETE_PENDING_BUDGET
        try:
            initial_path = Path(os.path.realpath(self.data_dir.parent, strict=True)) / self.data_dir.name / "jobs.sqlite3"
        except OSError:
            initial_path = self.data_dir / "jobs.sqlite3"
        resolved = [initial_path]
        attempt = 0
        while True:
            try:
                with self._database(deadline=deadline, resolved_path=resolved) as db:
                    return fn(db)
            except sqlite3.OperationalError as exc:
                if self._is_transient_sqlite_error(exc, resolved[0]) and time.monotonic() < deadline:
                    attempt += 1
                    time.sleep(min(0.05, 0.005 * attempt))
                    continue
                raise

    def job_status(self, token, session):
        """Owner-bound diagnostic lookup; never returns prompts or cached response text.

        Metadata only: no argv, cwd-to-run or shell command. `executable` is the configured
        name as stored at launch (e.g. "agy" or a relative path), not the binary the runner
        resolved and validated, so turning it into a command could start another program
        (PATH order, a workspace-relative name, a .cmd shim via cmd.exe). Reopening the vendor
        thread from `conversation_id` is a deliberate user action outside this client.
        """
        def _lookup(db):
            row = db.execute("SELECT session,state FROM jobs WHERE token=?", (token,)).fetchone()
            if not row:
                raise ClientError("Unknown external-agent job.")
            if row[0] != session:
                raise ClientError("External-agent job belongs to another child session.")
            details = db.execute("SELECT workspace,executable,conversation_id,error_code,error_message,"
                                 "duration_seconds,progress FROM job_details WHERE token=?", (token,)).fetchone()
            return row, details

        row, details = self._run_db(_lookup)
        result = dict(token=token, session=session, state=row[1])
        if details:
            result.update(zip(("workspace", "executable", "conversation_id", "error_code", "error_message",
                               "duration_seconds", "progress"), details))
            result["progress"] = json.loads(result["progress"] or "{}")
        return result

    def _progress(self, token, session, progress):
        self._run_db(lambda db: db.execute(
            "UPDATE job_details SET conversation_id=COALESCE(?,conversation_id),progress=? "
            "WHERE token=? AND EXISTS (SELECT 1 FROM jobs WHERE token=? AND session=?)",
            (progress.get("conversation_id"), json.dumps(progress), token, token, session),
        ))

    @staticmethod
    def _output_schema(messages, response_format=None):
        # Public text contract appended by Hermes. The routing interface does not
        # expose output_schema; never reach into a live child's private attributes.
        if isinstance(response_format, dict) and response_format.get("type") == "json_schema":
            description = response_format.get("json_schema")
            schema = description.get("schema") if isinstance(description, dict) else None
            if not isinstance(schema, dict):
                raise ClientError("Cannot read the requested JSON output contract; no execution was attempted.")
            return schema
        marker = "OUTPUT CONTRACT (machine-validated):\n"
        for message in messages or []:
            if not isinstance(message, dict) or message.get("role") != "system":
                continue
            content = message.get("content")
            if not isinstance(content, str) or marker not in content:
                continue
            tail = content.rsplit(marker, 1)[1]
            for match in re.finditer(r"(?m)^\s*\{", tail):
                try:
                    schema, _ = json.JSONDecoder().raw_decode(tail[match.start():].lstrip())
                except ValueError:
                    continue
                if isinstance(schema, dict):
                    return schema
            raise ClientError("Cannot read the host JSON output contract; no execution was attempted.")
        return None

    @staticmethod
    def _prompt(messages, workspace, schema=None):
        output = ("Return ONLY a JSON value satisfying the supplied output contract, with no prose or fences. "
                  if schema is not None else "Return your final report as plain text. ")
        parts = ["You are the external AGY worker for a Hermes delegated task. "
                 "Use your own available tools to complete the task. " + output +
                 "Do not emit Hermes tool-call blocks or ask Hermes to repeat actions you already took. "
                 "Do not circumvent denied actions; report missing permissions and stop.\n"
                 f"Execution workspace: {workspace}\n"
                 "This is the explicitly configured external workspace; "
                 "wrapper working-directory metadata does not change this path. "
                 "Resolve task-relative paths here unless the task supplies another explicit path."]

        if schema is not None:
            parts.append("JSON output schema: " + json.dumps(schema, ensure_ascii=False))
        for message in messages or []:
            if not isinstance(message, dict):
                raise ClientError("External Agents accepts text-only messages.")
            content = message.get("content")
            if isinstance(content, list):
                if any(not isinstance(part, dict) or part.get("type") != "text" or
                       not isinstance(part.get("text"), str) for part in content):
                    raise ClientError("External Agents accepts text-only messages.")
                content = "\n".join(part["text"] for part in content)
            if content is not None and not isinstance(content, str):
                raise ClientError("External Agents accepts text-only messages.")
            if isinstance(content, str) and content.strip():
                parts.append(str(message.get("role", "context")) + ":\n" + content)
        return "\n\n".join(parts)

    @staticmethod
    def _completion(text, model):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=None,
                                                              reasoning=None, reasoning_content=None,
                                                              reasoning_details=None), finish_reason="stop")],
            usage=None, model=model,
        )

    def _create(self, **kwargs):
        if not self._request_lock.acquire(blocking=False):
            raise ClientError("External-agent client cannot accept concurrent requests.")
        try:
            return self._create_once(**kwargs)
        finally:
            self._request_lock.release()

    def _create_once(self, *, model="agy-default", messages=None, extra_body=None, stream=False, **kwargs):
        if self.is_closed or self._cancelled.is_set():
            raise ClientError("External-agent client was cancelled or closed; task was not replayed.")
        body = extra_body if isinstance(extra_body, dict) else {}
        settings = dict(self.settings)
        route_settings = body.get("hea_settings")
        if isinstance(route_settings, dict):
            settings.update(route_settings)
        workspace = body.get("hea_workspace", self.workspace)
        if not isinstance(workspace, str) or not Path(workspace).is_dir():
            raise ClientError("External Agents requires an existing workspace.")
        workspace = str(Path(workspace).resolve())
        if settings.get("allow_external_tools") is not True:
            raise ClientError("Enable allow_external_tools only after accepting AGY's separate tool/permission boundary.")
        if stream:
            raise ClientError("External Agents does not support response streaming in this version.")
        token, session = body.get("hea_job"), body.get("hea_session")
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ClientError("Missing trusted delegation job token; direct model use is unsupported.")
        if not isinstance(session, str) or not session or len(session) > 256:
            raise ClientError("Missing child session identity.")
        schema = self._output_schema(messages, kwargs.get("response_format"))
        prompt = self._prompt(messages, workspace, schema)
        max_prompt_bytes = settings.get("max_prompt_bytes", 24576)
        if isinstance(max_prompt_bytes, bool) or not isinstance(max_prompt_bytes, int) or max_prompt_bytes <= 0:
            raise ClientError("Invalid max_prompt_bytes setting.")
        if len(prompt.encode("utf-8")) > max_prompt_bytes:
            raise ClientError(f"External-agent prompt exceeds {max_prompt_bytes} bytes; reduce context before delegating.")
        def _claim(db):
            db.execute("BEGIN IMMEDIATE")
            self._prune_expired(db, settings.get("retention_days", 14))
            row = db.execute("SELECT session,state,response FROM jobs WHERE token=?", (token,)).fetchone()
            if row:
                if row[0] != session:
                    raise ClientError("External-agent job belongs to another child session.")
                if row[1] == "completed":
                    return row[2]
                details = db.execute("SELECT error_code,error_message FROM job_details WHERE token=?", (token,)).fetchone()
                if details and details[1]:
                    raise ClientError(details[1], details[0] or "execution_failed")
                raise ClientError("External-agent job already started or failed; automatic replay is refused.")
            db.execute("INSERT INTO jobs(token,session,state,created_at) VALUES(?,?,'started',?)",
                       (token, session, time.time()))
            db.execute("INSERT INTO job_details(token,workspace,executable) VALUES(?,?,?)",
                       (token, workspace, settings.get("executable", "agy")))
            return None

        cached = self._run_db(_claim)
        if cached is not None:
            return self._completion(cached, model)
        effort = settings.get("effort", "low")
        if not settings.get("effort_explicit"):
            reasoning_effort = _normalize_agy_effort(body.get("hea_reasoning_effort"))
            if reasoning_effort is not None:
                effort = reasoning_effort
        config = SimpleNamespace(command=settings.get("executable", "agy"), workspace=workspace,
                                 add_dirs=tuple(settings.get("add_dirs") or ()),
                                 project=settings.get("project", ""),
                                 mode=settings.get("mode", "plan"),
                                 timeout_seconds=settings.get("timeout_seconds", 600),
                                 idle_timeout_seconds=settings.get("idle_timeout_seconds", 0),
                                 max_output_bytes=settings.get("max_output_bytes", 1_000_000),
                                 model=settings.get("model", "" if model == "agy-default" else model),
                                 effort=effort, json_schema=schema,
                                 event_callback=lambda event: self._progress(token, session, event))
        runner = None
        started = time.monotonic()
        try:
            runner = self.runner_factory(config)
            with self._runner_lock:
                self._active = runner
                if self._cancelled.is_set():
                    runner.cancel()
            result = runner.run(prompt)
            if self._cancelled.is_set():
                raise ClientError("External-agent task was cancelled; automatic replay is refused.", "cancelled")
            if (result.status != "SUCCESS" or result.returncode != 0 or
                    not isinstance(result.response, str) or not result.response.strip()):
                raise ClientError("External agent did not return a successful terminal result.")
            response_text = result.response
            max_response_bytes = settings.get(
                "max_response_bytes",
                min(int(settings.get("max_output_bytes", 1_000_000)), 200_000),
            )
            if isinstance(max_response_bytes, int) and max_response_bytes > 0:
                encoded = response_text.encode("utf-8")
                if len(encoded) > max_response_bytes:
                    if schema is not None:
                        raise ClientError("AGY output exceeded its limit.", "output_limit")
                    notice = "\n\n[truncated: output exceeded limit]"
                    budget = max(0, max_response_bytes - len(notice.encode("utf-8")))
                    response_text = encoded[:budget].decode("utf-8", errors="ignore").rstrip() + notice
            duration = time.monotonic() - started

            def _complete(db):  # one transaction: success, response and duration or nothing
                db.execute("BEGIN IMMEDIATE")
                if db.execute("UPDATE jobs SET state='completed', response=? WHERE token=? AND state='started'",
                              (response_text, token)).rowcount != 1:
                    raise ClientError("External-agent job state changed during execution; refusing to record it.")
                db.execute("UPDATE job_details SET duration_seconds=? WHERE token=?", (duration, token))

            self._run_db(_complete)
            return self._completion(response_text, model)
        except Exception as error:
            from .runner import AGYError
            code = error.code if isinstance(error, (ClientError, AGYError)) else "execution_failed"
            messages = {"timeout": "AGY run timed out; actions may already have run. Automatic replay is refused.",
                        "cancelled": "AGY run cancelled; actions may already have run. Automatic replay is refused.",
                        "output_limit": "AGY output exceeded its limit. Automatic replay is refused.",
                        "protocol_error": "AGY returned invalid stream metadata. Automatic replay is refused."}
            message = messages.get(code, "External AGY execution failed; no automatic replay. Check CLI login and plugin settings.")
            try:
                def _fail(db):
                    db.execute("BEGIN IMMEDIATE")
                    # Only a still-started launch may become failed; never reclassify a durable success.
                    if db.execute("UPDATE jobs SET state='failed' WHERE token=? AND state='started'",
                                  (token,)).rowcount == 1:
                        db.execute("UPDATE job_details SET error_code=?,error_message=?,duration_seconds=? "
                                   "WHERE token=?", (code, message, time.monotonic() - started, token))

                self._run_db(_fail)
            except Exception:
                pass  # The row stays 'started', which still refuses automatic replay (fail closed).
            raise ClientError(message, code) from None
        finally:
            with self._runner_lock:
                self._active = None
            if runner is not None:
                runner.close()

    def cancel(self):
        self._cancelled.set()
        with self._runner_lock:
            if self._active is not None:
                self._active.cancel()

    def close(self):
        self.is_closed = True
        self.cancel()
