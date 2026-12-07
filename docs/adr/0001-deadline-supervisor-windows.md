# ADR 0001 — Windows Deadline Supervision and Job Object Containment

- **Status:** Accepted (Alternative B approved and implemented in local source on 2026-12-07; awaiting Windows CI wiring and live AGY CLI verification on Windows)
- **Date:** 2026-12-07
- **Scope:** Windows runtime and storage adaptation for `hermes-external-agents`; does not modify Hermes core or the official `agy` CLI.
- **Deciders:** Project maintainer and environment owner.

## Context

The initial Windows runner relied on a Windows Job Object paired with an in-process Python watchdog thread. Synthetic fixture testing demonstrated that a native callback holding the Python GIL can delay the in-process watchdog, allowing the child process to execute past the intended deadline. In addition, the deadline started only after `resume()`, and termination errors or blocked callbacks affected shutdown timing. Calling that guarantee a "hard process deadline" did not match observed behavior.

A Windows Job Object helps terminate associated processes, but it is **not a security sandbox**: processes spawned via external OS services (such as WMI) can sit outside the job, and the runner executes with the user's normal privileges. The threat model does not defend against malicious code running with the same user privileges.

Protocol and storage reviews also identified:
- Trailing buffered stdout bytes containing a second `result` event could be discarded during cleanup while returning `SUCCESS`.
- Cancellation and cleanup races around pipe closing and process reaping.
- Windows `jobs.sqlite3` identity/symlink/hardlink hazards and transient `delete-pending` races on SQLite journal/WAL sidecars.

## Goals and requirements

1. Specify the exact deadline start instant, semantics, and boundaries without claiming real-time or kernel-hard guarantees that cannot be demonstrated.
2. Terminate the Job Object on deadline even if a Python callback in the controller process holds the GIL, within observed Windows OS scheduling limits.
3. Fail closed if the supervisor fails to start, loses communication, or cannot establish required Job Object limits; never let the target process resume without active supervision.
4. Never return `SUCCESS` when stdout output is unvalidated, read errors occur, output caps are exceeded, cancellation happens, or the deadline expires.
5. Preserve cache and credential privacy without extracting vendor tokens, altering `agy`, or relaxing Win32 ACL checks.

No userspace mechanism guarantees real-time termination across OS sleep/hibernation, kernel faults, power loss, resource exhaustion, or supervisor launch failure. Precision and failure behavior must be defined and tested rather than assumed.

## Alternatives

### A — In-process Python watchdog thread, best-effort deadline

Keep the Python watchdog thread, fix protocol/cleanup/cancellation bugs, remove any "hard deadline" claim, and document GIL-related overshoot scenarios.

- **Pros:** Lower operational complexity; no auxiliary process or IPC handshake.
- **Cons:** A GIL-holding or blocked controller callback delays termination; fails requirement 2.
- **Cost/risk:** Lower implementation cost, explicit residual risk of post-deadline execution.

### B — External supervisor process owning Job Object termination

Run an independent supervisor process outside the controller Python interpreter and outside the target Job Object. The supervisor verifies Job Object limits, records a monotonic start timestamp before signaling readiness, and calls `TerminateJobObject` on deadline, cancellation, or controller exit. The target starts suspended inside the Job Object and resumes only after the supervisor confirms readiness.

- **Pros:** Watchdog clock and termination do not depend on the controller's GIL; controller crashes and blocked callbacks can be tested independently.
- **Cons:** Additional process, Win32 handles, and handshake states; bugs in handle inheritance, duplication, or teardown can leak handles or break `KILL_ON_JOB_CLOSE`.
- **Cost/risk:** Higher implementation and test surface; still not a real-time guarantee or OS sandbox.

### C — Native Windows timer / Job limit mechanism

Use a native Windows timer, wait callback, or Job limit for elapsed wall-clock time without a dedicated supervisor process.

- **Pros:** Avoids spawning an auxiliary supervisor process.
- **Cons:** Delicate Win32/ABI surface; CPU-time job limits are not wall-clock deadlines, and Python callbacks reintroduce GIL dependence.
- **Cost/risk:** Unverified feasibility; rejected in favor of prototyping and validating Alternative B.

## Acceptance criteria before release

- Document deadline start instant and observed tolerance; test the window between process creation and supervision handoff.
- Windows synthetic tests cover GIL-holding native callbacks, blocked event callbacks, pre-resume and supervisor startup failures, cancellation, timeout, output caps, supervisor death, controller crash, nested Job Objects, and handle-count bounds.
- Protocol tests cover undrained buffered stdout (`PeekNamedPipe`), duplicate `result` events, stdout read errors, and post-deadline results; none may return `SUCCESS`.
- SQLite pinning, hardlink/reparse-point rejection, protected DACLs, and transient `delete-pending` handling are verified without weakening ACL checks.
- Independent review approves design and tests; residual limits are documented, the Windows suite passes, and CI integration is handled separately.
- Any live `agy` CLI probe uses an isolated profile, explicit model, `effort: low`, and `mode: plan`, and is not represented as a sandbox proof or security certification.

## Decision

**Alternative B approved** after isolated Windows prototype validation, SQLite pinning/ACL hardening, and follow-up review fixes.

### Implemented in repository source

- **`hea_runtime/supervisor.py`**: Launches an external `python -S -E` supervisor outside the target Job Object, validates `KILL_ON_JOB_CLOSE` (and absence of breakaway flags) and finite positive `timeout_seconds`, sets `armed_at = time.monotonic()` before emitting `ready`, and waits on `[cancel_event, stop_event, controller]` via `WaitForMultipleObjects`, calling `TerminateJobObject` on timeout, cancellation, or controller death.
- **`hea_runtime/runner.py`**: Creates the suspended leader atomically inside the Job Object via `CreateProcessW` (`CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT` with `PROC_THREAD_ATTRIBUTE_JOB_LIST` and `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`, mutable `create_unicode_buffer`, and full pre-handoff unwind on failure). Releases `_lock` during handshake, bounds the controller deadline via `min(armed_at, time.monotonic()) + timeout_seconds`, snapshots/clears handles under `_lock` before closing the supervisor, ensures single-release reader teardown, drains buffered stdout via `PeekNamedPipe` through `_stream_lines`, and checks `conversation_id` consistency in `_result`.
- **`hea_runtime/client.py`**: Opens/pins the cache directory and `jobs.sqlite3` via `CreateFileW` (`OPEN_ALWAYS`, `_FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS`, no `FILE_SHARE_DELETE`), verifies Process `TokenOwner`, rejects reparse points, directories, and `nNumberOfLinks != 1` before applying owner-only protected DACLs, verifies schema read-only via `sqlite_master` when existing, and retries transient `delete-pending` sidecar races within `_SQLITE_DELETE_PENDING_BUDGET` (`2.0` s) without relaxing ACL verification.
- **`backend.py`, `scripts/build_plugins.py`, and `plugins/`**: Aligns executable resolution in `backend.py` with `_resolve_windows_executable` (`~` expansion, native `.exe` only, no CWD lookup) and rebuilds `plugins/` cleanly with UTF-8 / LF output.
- **`tests/test_windows_runner.py`, `tests/test_client.py`, `tests/test_backend.py`, `tests/test_packaging.py`, `tests/test_runner.py`**: Covers GIL-holding `ctypes.PYFUNCTYPE` callbacks, pre/post-resume failures, supervisor/controller crashes, nested Job Objects, `PeekNamedPipe` draining and mismatch/overflow handling, handle-leak bounds, file pinning/hardlink checks without DACL mutation, transient vs persistent `delete-pending` within `2.0` s, and byte-for-byte `plugins/` parity.

### Residual limits and pending gates

- Real-time OS scheduling, system sleep/hibernation, and OS-level filesystem/process sandboxing remain outside userspace guarantees.
- Windows tests do not yet run in GitHub Actions (`.github/workflows/ci.yml` runs Ubuntu and macOS fixture jobs only).
- Live end-to-end `agy` CLI execution on Windows has not been executed yet.
