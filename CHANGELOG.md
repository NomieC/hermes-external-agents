# Changelog

## Unreleased (Windows Preview)

- Add external Windows deadline supervisor (`hea_runtime/supervisor.py`) launched with `python -S -E` outside the target Job Object so GIL-holding controller callbacks do not delay deadline termination.
- Launch Windows target processes suspended and atomically assigned to a Job Object via `CreateProcessW` (`CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT`, `PROC_THREAD_ATTRIBUTE_JOB_LIST`, `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`, no breakaway).
- Drain trailing buffered stdout via `PeekNamedPipe` through the NDJSON parser and validate `conversation_id` consistency in terminal `result` events.
- Harden Windows `jobs.sqlite3` storage in `hea_runtime/client.py` with `CreateFileW` pinning, reparse-point/directory/hardlink (`nNumberOfLinks == 1`) checks, Process `TokenOwner` verification, owner-only protected DACLs, and a bounded `2.0` s retry window for transient `delete-pending` sidecar races.
- Align `backend.py` Windows executable routing with native `.exe`-only resolution (no `.cmd`/`.bat`/`.ps1` shims, relative `PATH` entries, or CWD lookup).
- Add Windows supervisor and storage tests (`tests/test_windows_runner.py`, `tests/test_client.py`, `tests/test_backend.py`) and document the architecture in [ADR 0001](docs/adr/0001-deadline-supervisor-windows.md). Live end-to-end AGY CLI runs on Windows remain unexecuted.

## 0.2.0

Early-preview source update; publication does not update installed plugins.

- Forward the initial JSON output contract without asking for conflicting plain text. Only explicit object roots use AGY's `--json-schema`; other roots rely on the JSON-only prompt and Hermes validation.
- Preserve typed terminal failures and durable no-replay across client recreation.
- Correlate safe progress metadata with the exact stream conversation ID.
- Add owner-bound local `hermes external-agents status` diagnostics without exposing cached answers or launching AGY.
- Expand fixture and real-host contract regressions and opt-in lifecycle harnesses.
- Record bounded real AGY 1.5.2 coding acceptance, prior permission failures, and the qualification that the successful parent's actual schema argument was `{}`.
- Refresh onboarding, contribution/security guidance, fixture CI, and catalog disclosures.
- Version both packages together and declare the conservative Hermes `>=0.22.5` floor.

## 0.1.0

Initial public MIT implementation of opt-in AGY delegation through a native Hermes child wrapper, with two Git-installable registrations and no Hermes core patch.
