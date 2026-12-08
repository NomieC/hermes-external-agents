# External Agents for Hermes

**Keep Hermes as the orchestrator. Let AGY do the work.**

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Fixture CI](https://github.com/NomieC/hermes-external-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/NomieC/hermes-external-agents/actions/workflows/ci.yml)

Run Antigravity's own agent loop (`agy`) behind ordinary Hermes `delegate_task`, without patching or forking Hermes core.

- **Native entry point:** uses the existing Subagents backend picker (`external-agents`), not a replacement tool.
- **Real external execution:** AGY runs its own loop and tools; Hermes manages the child lifecycle and delivers the final result.
- **No automatic replay:** a durable SQLite job fence (`jobs.sqlite3`) prevents host retries from relaunching finished, failed, or interrupted jobs.
- **Inspectable source:** MIT-licensed Python with zero bundled vendor binaries and no third-party Python dependencies beyond Hermes.

**Early preview, opt-in.**
- **macOS arm64:** live end-to-end verified for foreground file reads and bounded coding with AGY `1.5.2` (historical checks `1.4.6`).
- **Windows:** process supervision (`hea_runtime/supervisor.py`), atomic Job Object containment, native `.exe` executable validation, and Win32 SQLite/DACL hardening are implemented and verified with synthetic/stress fixture tests (`Ran 158 tests`, `23` POSIX skips). **Live end-to-end AGY CLI runs on Windows have not been executed yet**; see [ADR 0001](docs/adr/0001-deadline-supervisor-windows.md).
- **Linux:** POSIX process-group supervision exists; not live vendor-tested.

[Install](#install) · [First task](#try-a-first-task) · [Permissions](#headless-agy-command-permissions) · [Diagnostics](#local-job-diagnostics) · [Compatibility](docs/COMPATIBILITY.md) · [Report a bug](https://github.com/NomieC/hermes-external-agents/issues/new?template=bug_report.yml)

> Independent community project. Not an official Hermes, Nous Research, Google, or OpenAI product. Not currently admitted to the Hermes plugin catalog.

## How it works

```text
Hermes parent
  -> ordinary delegate_task
  -> native Hermes child lifecycle wrapper
  -> External Agents backend + AGY model-provider client
  -> external deadline supervisor (Windows) / process-group runner (POSIX)
  -> AGY CLI autonomous loop and tools
  <- final result returned through native delegation
```

Hermes owns the child lifecycle and completion delivery. AGY performs the actual work. Vendor tool calls are **not** translated into Hermes tool calls or executed twice.

The repository builds two paired, self-contained registrations using Hermes's public extension APIs:

| Registration | Purpose |
| --- | --- |
| `external-agents` | Delegation backend (`kind: backend`); exposes **External Agents** in Subagents settings and `hermes external-agents status` |
| `external-agents-agy` | In-process model-provider client (`kind: model-provider`); launches, monitors, and supervises `agy` |

Direct replacement of Hermes's native executor middleware was rejected because it can bypass downstream checks. See [Compatibility](docs/COMPATIBILITY.md#historical-direct-executor-audit) and [Design](docs/design.md).

## Requirements

- **Hermes `>=0.22.5`** supporting delegation providers and custom external-process model-provider clients (originally verified against `v0.22.5+2996.g088f657`; see [Compatibility](docs/COMPATIBILITY.md)).
- **`plugins.isolation: in_process`** on the target profile. `external-agents-agy` creates an in-process provider client and cannot run under `plugins.isolation: host`.
- **Official `agy` CLI installed and logged in** via AGY's supported login flow:
  - **POSIX (macOS / Linux):** `agy` on `PATH` or an explicit path (`~/` supported).
  - **Windows:** native `.exe` binary (`.cmd`/`.bat`/`.ps1` shims, relative `PATH` entries, and current-working-directory resolution are refused). Set an absolute `.exe` path or ensure its directory is an absolute `PATH` entry.
  - Optional override: `HERMES_EXTERNAL_AGENTS_AGY_COMMAND` must match the plugin's configured `executable` setting.
- **Explicit workspace & local terminal policy:** `workspace` must be an existing directory; `terminal.backend` must be `local` (remote/container backends are refused).

This repository ships no vendor binaries or credentials and never inspects AGY credential stores.

## Install

Install **both** registrations from the same reviewed commit into the target profile (`-p <profile>`, or omit `-p` for default):

```bash
hermes plugins install NomieC/hermes-external-agents/plugins/external-agents-agy --ref <40-char-commit-sha> --enable
hermes plugins install NomieC/hermes-external-agents/plugins/external-agents --ref <40-char-commit-sha> --enable
```

For Windows preview builds from a branch/fork commit, point both commands to that exact commit SHA on the reviewed repo/fork. Review plugin code before enabling: Hermes plugins run as trusted in-process code, not sandboxed extensions.

Configure **Settings -> Plugins -> External Agents** (or via CLI with `hermes config set plugins.entries.external-agents.settings.<key> <value>`):

| Setting | Default | Bounds / Notes |
| --- | --- | --- |
| `workspace` | `""` | Required existing directory; working directory only, not filesystem confinement |
| `executable` | `agy` | Official `agy` CLI (native `.exe` on Windows; absolute path recommended) |
| `mode` | `plan` | `plan` or `accept-edits` (`accept-edits` still obeys AGY shell permissions) |
| `model` | `""` | Required explicit AGY model slug; no automatic fallback |
| `effort` | `low` | Adapter currently permits `low` effort only |
| `timeout_seconds` | `180` | `1` to `3600`; monotonic deadline (external supervisor on Windows; subject to OS scheduling) |
| `max_output_bytes` | `4000000` | `1024` to `16000000`; combined stdout/stderr limit |
| `allow_external_tools` | `false` | Must be `true` to acknowledge AGY's independent tools, login, and permissions |

Also confirm profile settings before delegating:
- `plugins.isolation`: `in_process` (never weaken `host` silently without accepting trusted in-process code)
- `terminal.backend`: `local`
- `delegation.backend`: `external-agents` (or select **Settings -> Model -> Subagents -> Backend -> External Agents**)

Keep your primary parent chat provider unchanged (`external-agents-agy` is not supported as a direct primary-chat provider). Start a **new** conversation after switching `delegation.backend`.

To restore native Hermes delegation:

```bash
hermes config set delegation.backend default
```

## Try a first task

Use a disposable, trusted workspace containing a small `hello.txt` file you can verify. Set `mode: plan`, set `model` explicitly, enable `allow_external_tools: true`, and start a new Hermes conversation.

Ask Hermes:

> Use ordinary delegate_task once with one foreground task. Ask the child to read hello.txt from the configured workspace with its built-in file reader, make no edits, run no shell commands, and return its exact contents. Do not start another delegation if it fails.

Compare the child's output against `hello.txt`. Stop on any vendor denial instead of retrying with another tool.

**Before a coding task:** inspect the target workspace, pre-declare permitted edits and commands, and configure narrow AGY permissions beforehand. See [Headless AGY command permissions](#headless-agy-command-permissions).

### Verification matrix

| Capability | Evidence | Boundary |
| --- | --- | --- |
| Ordinary foreground delegation | Live-verified on macOS arm64 (AGY `1.5.2`) | Native Hermes lifecycle wrapper still runs |
| Bounded coding | Live-verified on disposable fixture on macOS arm64 | Requires narrow, prearranged AGY command grants |
| JSON output | Direct runner & wrapper object-schema probes on macOS arm64 | Parent may still send `{}`; host validates JSON-only prompt output |
| Timeout & cancellation | Fixture tests (POSIX + Windows) + early-stop live probes (macOS arm64) | No write-phase cancellation or native UI stop parity claimed |
| Windows runtime & isolation | Offline Windows suite (`158 tests`, `23` POSIX skips): Job Objects, atomic launch, external supervisor, GIL-hold deadline kill, Win32 file pinning & ACLs | Real AGY CLI live probe on Windows not yet executed |
| Linux / other CLIs | POSIX process-group fixture tests | Not live vendor-tested; AGY CLI only |

## Windows supervision and storage model

On Windows (`os.name == "nt"`), the adapter avoids `CREATE_NEW_PROCESS_GROUP` / Python-GIL timer dependencies and weak directory ACLs:

- **Atomic Job Object containment:** the target executable starts suspended via `CreateProcessW` (`CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT`) with `PROC_THREAD_ATTRIBUTE_JOB_LIST` and an explicit `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` (no pre-assignment orphan window, breakaway flags forbidden, `KILL_ON_JOB_CLOSE` enforced).
- **External deadline supervisor (`hea_runtime/supervisor.py`):** launched with `python -S -E` outside the target Job Object. Validates job limit flags, arms a monotonic deadline before signaling `ready`, and calls `TerminateJobObject` on timeout, cancellation, or controller exit. Controller and supervisor fail closed if either side disappears.
- **Stream & protocol integrity:** buffered trailing stdout bytes are drained via `PeekNamedPipe` through the NDJSON stream parser with `conversation_id` consistency checks.
- **SQLite pinning & ACL hardening (`hea_runtime/client.py`):** verifies process `TokenOwner` == current user, opens/pins `jobs.sqlite3` via `CreateFileW` (`OPEN_ALWAYS`, reparse-point & backup-semantics flags, no `FILE_SHARE_DELETE`), rejects junctions/symlinks/directories/`nNumberOfLinks != 1` before setting owner-only protected DACLs, and uses bounded retry (`2.0` s) on transient Windows `delete-pending` sidecar races without relaxing ACL checks.

## Safety and limitations

- **Separate trust & permission domain:** AGY uses its own tools, instructions, network access, and cached login. Hermes tool filters do not restrict AGY inside its loop, and prompt text is not a security boundary.
- **No filesystem confinement claimed:** `workspace` is a working directory, not an OS sandbox. The runner passes `--sandbox` when supported by AGY, whose enforcement depends on AGY and OS version.
- **No automatic replay:** completed jobs return cached text (including for host schema-repair retries); failed, timed-out, cancelled, or truncated jobs remain terminal so mutating tasks are not re-executed.
- **JSON schema behavior:** root `type: object` schemas pass via `--json-schema` (which requires AGY's internal `finish` tool to remain permitted); `{}` or non-object schemas fall back to JSON-only prompt instructions + host validation.
- **Visible CLI args & local cache:** prompts passed on CLI arguments can appear to local process inspection while AGY runs. Results are stored unencrypted (owner-restricted permissions only) at `$HERMES_HOME/plugin-data/external-agents-agy/jobs.sqlite3`. Protect that directory as sensitive task output.
- **Headless compliance & single-user boundary:** per the [Antigravity FAQ](https://antigravity.google/docs/faq/) (checked `2026-12-07`; not legal advice), running `agy` unmodified as a headless tool/subagent is permitted, while using AGY as a raw model proxy or sharing/pooling accounts is not. Do not share a Hermes profile or AGY login cache across multiple users.

See [Compatibility](docs/COMPATIBILITY.md), [Design](docs/design.md), [Requirements](docs/PRD.md), [Security](SECURITY.md), and [ADR 0001](docs/adr/0001-deadline-supervisor-windows.md).

## Headless AGY command permissions

`accept-edits` approves workspace file edits, **not** shell commands. Headless print mode closes stdin and cannot relay interactive approval prompts to Hermes. Uncovered commands are soft-denied by AGY.

Follow AGY's [settings](https://antigravity.google/docs/settings?tab=cli) and [permissions](https://antigravity.google/docs/permissions?tab=cli) documentation (`permissions.allow` / `permissions.ask` / `permissions.deny`, or `/permissions` interactively) to configure narrow project rules beforehand. Do not strip safety restrictions or globally disable approvals to make a headless task pass.

## Local job diagnostics

Inspect recorded metadata for a job in the target profile:

```bash
hermes external-agents status --job <job-token> --session <hermes-child-session-id>
```

(`hermes -p <profile> external-agents status ...` when using a named profile.)

This is read-only and owner-bound to the **child** session ID: it reports state, duration, bounded failure code/message, sanitized progress metadata, and captured vendor `conversation_id` (`resume_command` opens that thread in `plan` mode on deliberate user action). It never relaunches AGY or exposes cached task answers.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Backend missing | Install and enable **both** `external-agents` and `external-agents-agy` at the same commit; set `plugins.isolation: in_process` and restart/start a new conversation |
| Executable unavailable / rejected | On Windows ensure `executable` resolves to a native `.exe` (not `.cmd`/`.bat` or CWD-relative); match `HERMES_EXTERNAL_AGENTS_AGY_COMMAND` if set |
| Local-terminal or consent refusal | Confirm `terminal.backend: local` and `allow_external_tools: true`; do not bypass remote/container policy |
| Command denied in AGY | Inspect AGY permissions for that workspace; headless mode cannot answer interactive approvals |
| JSON validation fails | Inspect child result; cached output is reused without replaying mutations |
| Timeout / cancel / `delete-pending` | Inspect `external-agents status`; prior external edits are not rolled back automatically |

Include sanitized versions, OS, child status, and minimal reproduction steps in bug reports. Never attach `config.yaml`, `jobs.sqlite3`, credentials, or raw logs. See [Security](SECURITY.md).

## Development and verification

Rebuild generated plugin packages before running tests or committing:

```bash
# POSIX
python3 scripts/build_plugins.py
hermes --run-module unittest discover -s tests -v
hermes plugins validate plugins/external-agents --install-deps --json
hermes plugins validate plugins/external-agents-agy --install-deps --json
```

```powershell
# Windows (with Hermes runtime workspace on PYTHONPATH)
python scripts\build_plugins.py
python -m unittest discover -s tests -v
hermes plugins validate plugins\external-agents --json
hermes plugins validate plugins\external-agents-agy --json
```

Generated directories under `plugins/` are committed so Git-based `hermes plugins install` works directly without a build step (`tests/test_packaging.py` enforces byte-for-byte parity with `scripts/build_plugins.py`). Windows supervisor tests use a distlib native launcher (`t64.exe` / `HEA_WINDOWS_TEST_LAUNCHER`) rather than calling live AGY.

Opt-in end-to-end probe against a live AGY binary: `research/run_live_probe.py --agy /absolute/path/to/agy` (requires `HEA_PARENT_BASE_URL`, `HEA_PARENT_MODEL`, and `HEA_PARENT_API_KEY`; review logs privately before sharing).

## Contributing and catalog status

Focused bug reports and reproducible test cases are welcome via [Issues](https://github.com/NomieC/hermes-external-agents/issues) and [Contributing](CONTRIBUTING.md). Community catalog admission details live in [docs/CATALOG.md](docs/CATALOG.md); no catalog PR has been submitted.

## Author and license

Fidel Brian Dava ([NomieC](https://github.com/NomieC)). [MIT](LICENSE).

Independent project. Not an official Hermes, Nous Research, Google, or OpenAI product.
