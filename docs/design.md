# Hybrid Integration Design

## Approved architecture

```text
Parent Hermes -> ordinary delegate_task -> native Hermes child AIAgent
              -> External Agents process provider -> AGY native agent loop
              <- one terminal text result <- native delegation completion
```

This project uses the native Hermes child wrapper rather than replacing Hermes's core executor, intercepting tool-execution middleware, overriding native tools, or translating vendor tool calls back into Hermes.

## Public extension surface

- `backend.py` (`external-agents`): registers an `ExternalAgentsBackend` (`DelegationProvider`) so the Subagents picker lists it and `hermes external-agents status` works read-only.
- `provider_profile.py` (`external-agents-agy`): registers `AGYProfile` (`ProviderProfile` with `auth_type="external_process"` and custom `create_client`), forwarding task/session identity via `build_extra_body`.
- Plugin configuration uses `plugin.yaml` `config_schema` under **Settings -> Plugins -> External Agents** (built by `scripts/build_plugins.py`).
- Host/vendor characterization probes remain isolated in `research/`, separate from production runtime code.

## Capability and trust boundaries

- Single adapter: AGY's `stream-json` print protocol, not ACP.
- Platform verification status:
  - **macOS arm64:** live-verified with AGY `1.5.2` (historical `1.4.6`) for foreground reads and bounded coding.
  - **Windows:** external deadline supervisor, atomic Job Object containment, native `.exe` resolution, and Win32 SQLite pinning/DACLs implemented and verified with offline/stress fixtures; live AGY CLI runs on Windows not yet executed.
  - **Linux:** POSIX process-group runner tested via fixtures; not live vendor-tested.
- Modes: `plan` and `accept-edits` only (`effort` supports `low`, `medium`, `high`, `xhigh`, `max`; default `medium`). No permission bypass or interactive approval relay.
- Whole-task delegation (anti-proxy contract): `external-agents-agy` is not a direct primary-chat provider (`supports_streaming=False`, `auth_type="external_process"`). `AGYClient` refuses requests without a trusted delegation `hea_job` token and child session so AGY always runs its own agent loop for the delegated task rather than acting as a raw model proxy.
- Explicit consent (`allow_external_tools: true`) and local terminal policy (`terminal.backend: local`, `plugins.isolation: in_process`) are mandatory and fail closed.
- `workspace` is a working directory, not an OS sandbox. Hermes tool allowlists do not restrict AGY's internal loop. Vendor login stays managed by AGY; this adapter never inspects or copies vendor token stores.

## Replay safety and diagnostics

Each routed task generates a plugin-owned job token bound to the child session and profile home, claimed durably in `jobs.sqlite3` before spawning an external process.
- Completed jobs return cached text on host retries (including schema-repair turns) without relaunching AGY.
- Failed, timed-out, cancelled, truncated, or interrupted jobs remain terminal so mutating work is never automatically replayed.
- Concurrency: `AGYClient` enforces an in-process single-flight lock (`blocking=False`) per data directory; parallel requests fail immediately with a busy error rather than queuing.
- `job_details` stores bounded, sanitized metadata (`workspace`, `executable`, stream-validated `conversation_id`, terminal error code, duration, allowlisted event metadata) readable only by the owning child session via `hermes external-agents status`.
- JSON schema handling forwards root `type: object` schemas via `--json-schema` (requiring AGY's internal `finish` tool to remain permitted); `{}` and non-object schemas fall back to JSON-only prompt instructions + host validation.
- Unknown vendor token/cost placeholders in Hermes results represent unknown billing, not zero cost.

## Process supervision and storage hardening

- **POSIX (`hea_runtime/runner.py`):** launches `argv` without a shell, minimal env allowlist, bounded stdout/stderr, monotonic wall-clock timeout, sticky cancellation, and bounded `TERM`/`KILL` cleanup against the owned process group before reaping.
- **Windows (`hea_runtime/runner.py`, `hea_runtime/supervisor.py`):** launches the target suspended via `CreateProcessW` (`CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT`) with `PROC_THREAD_ATTRIBUTE_JOB_LIST` and `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` (no breakaway, `KILL_ON_JOB_CLOSE` enforced). An external `python -S -E` supervisor outside the target Job Object validates Job flags, arms `armed_at = time.monotonic()` before emitting `ready`, and terminates the Job via `TerminateJobObject` on timeout, cancellation, or controller death. Trailing buffered stdout bytes are drained via `PeekNamedPipe` through `_stream_lines` with `conversation_id` consistency checks.
- **Storage hardening (`hea_runtime/client.py`):** POSIX applies owner-only `0700`/`0600` modes; Windows verifies process `TokenOwner`, opens/pins the cache directory and `jobs.sqlite3` via `CreateFileW` (`OPEN_ALWAYS`, reparse-point & backup-semantics flags, no `FILE_SHARE_DELETE`), rejects reparse points/directories/multi-link files (`nNumberOfLinks != 1`) before setting owner-only protected DACLs, and retries transient `delete-pending` sidecar races within a `2.0` s budget (`_SQLITE_DELETE_PENDING_BUDGET`) without relaxing ACL checks.

## Module layout

- `backend.py`: delegation provider, settings/policy validation, Windows `.exe` routing, `external-agents status` CLI.
- `provider_profile.py`: `AGYProfile` registration, terminal error classification, `UnavailableClient` fail-closed wrapper.
- `hea_runtime/client.py`: OpenAI-shaped facade, SQLite replay fence & diagnostics, POSIX/Win32 cache hardening.
- `hea_runtime/runner.py`: bounded AGY subprocess execution, NDJSON stream parser, POSIX process-group and Windows Job Object runners.
- `hea_runtime/supervisor.py`: standalone Windows deadline supervisor.
- `scripts/build_plugins.py`: generates committed packages under `plugins/external-agents` and `plugins/external-agents-agy`.
