# Product Requirements

## Problem and outcome

Native Hermes delegation creates Hermes child agents. This project offers installable external execution using a vendor CLI's agent loop (currently AGY) behind ordinary `delegate_task`, without patching or forking Hermes core.

## Approved scope

- Independently distributable plugin repository with English-first documentation.
- Public plugin APIs only; no Hermes core changes or runtime monkey-patching.
- External CLI workers: launch, observe, bounded result delivery, and cancellation.
- Approved hybrid architecture: ordinary native delegation creates a Hermes child wrapper, while an `external_process` provider client invokes AGY's own agent loop.
- A registered `External Agents` delegation backend in the existing Subagents settings picker, with CLI settings in the plugin manifest schema.
- Real CLI smoke checks (where verified), contract/security tests, and truthful platform compatibility metadata.

## P0 acceptance criteria

1. An unmodified supported Hermes installation (`>=0.22.5`) loads both registrations through normal discovery.
2. At least one real AGY task runs safely and its output is independently verified.
3. Scope, permission, ownership, timeout, cancellation, and storage-hardening checks have explicit tests.
4. An actual model-issued `delegate_task` reaches AGY through the approved Hermes child wrapper.
5. Missing dependencies/auth, invalid executables, and unsupported policy requests return explicit fail-closed errors.
6. Secrets, credentials, and personal machine paths never enter release sources.
7. No hidden native fallback, fabricated vendor responses, or invented usage figures are presented as success.

## Exclusions for the preview scope

Dashboard UI injection, marketplace admission, unverified OS containment claims, automatic write-task replay, private credential discovery, unattended permission bypass, and autonomous publishing of runtime artifacts.

## Current gate outcome

- **macOS arm64 (AGY `1.5.2` / `1.4.6`):** Public backend and process-provider registrations pass `hermes plugins validate --json`. Real model-issued foreground delegation returned exact independently checked file contents and bounded coding edits through AGY with `schema_valid=true`. Fixture/host contracts cover ownership, replay refusal, timeout, early cancellation, output caps, and process-group cleanup.
- **Windows:** External deadline supervisor (`hea_runtime/supervisor.py`), atomic suspended `CreateProcessW` Job Object launch (`hea_runtime/runner.py`), native `.exe`-only routing (`backend.py`), and Win32 `CreateFileW` pinning, protected DACLs, and bounded `delete-pending` retry (`hea_runtime/client.py`) are implemented and verified with offline/stress fixtures ([ADR 0001](adr/0001-deadline-supervisor-windows.md)). Live AGY CLI execution on Windows and Windows GitHub Actions CI remain unexecuted.
- **Linux / other platforms:** POSIX process-group fixture tests pass in CI; live vendor execution and background/control parity are not claimed.

## Release policy

Implementation, offline fixture verification, live CLI verification, and release/catalog readiness are separate states. Any blocker or unverified platform gate is reported explicitly.
