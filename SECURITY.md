# Security Policy

## Reporting

Do not put credentials, private prompts, cached task output, local configuration, vendor conversation identifiers, or exploit details in a public issue.

Use this repository's **Security -> Report a vulnerability** private reporting option if available. If unavailable, open an issue titled **Private security contact requested** containing only a request for a private channel, with no vulnerability details. The maintainer can arrange disclosure before you send sensitive material. There is no guaranteed response SLA or bug bounty.

Include the affected commit/version, a minimal sanitized reproduction, impact, and whether the issue concerns this plugin, Hermes, or the external CLI. Avoid using real credentials or private source to demonstrate an issue.

## Supported scope

This is an experimental project. Fixes target current `main` source; there is no promise of backports. MIT's warranty disclaimer applies. Validation and code review are not a security certification. Observed compatibility and unverified areas are documented in [Compatibility](docs/COMPATIBILITY.md).

## Trust boundaries

- Hermes plugins are trusted Python code loaded in-process, not sandboxed extensions.
- AGY runs its own agent loop and tool permissions. Hermes tool allowlists do not confine AGY tools, and prompt text is guidance, not access control.
- The configured workspace and `--sandbox` flag do not establish OS confinement. On POSIX, owned process groups are supervised; on Windows, atomic Job Object containment + an external deadline supervisor (`hea_runtime/supervisor.py`) terminate associated processes, but Job Objects are not a security sandbox and intentionally detached or OS-service-launched processes are not contained.
- On Windows, `executable` must resolve to a native `.exe` binary (`.cmd`/`.bat`/`.ps1` shims, relative `PATH` entries, and CWD resolution are refused).
- AGY uses its own supported authentication, global instructions, files, and network services. This adapter does not read, refresh, or copy vendor token stores. Because it relies on the OS user's cached AGY login, sharing a Hermes profile or cache across multiple users violates single-account boundaries.
- Prompts passed on CLI arguments are visible to local process inspection while AGY runs. Vendor logging and storage follow vendor policy. Never include secrets in tasks.
- Plugin-owned cached results in `jobs.sqlite3` are unencrypted task content protected only by owner-only permissions (POSIX `0700`/`0600` modes; Windows protected DACLs with `CreateFileW` handle pinning and reparse-point/hardlink rejection). These do not defend against code running as the same OS user.
- The durable launch fence is per routed job and child session. It prevents automatic relaunch of that job, not separate newly requested delegations. Timeout and cancellation do not roll back prior external edits. A vendor denial must not be circumvented with another tool.
- Headless vendor approval prompts cannot be forwarded to Hermes. Configure narrow intentional grants before authorized work; no blanket auto-approval is installed.
- Do not use this preview for untrusted repositories or unattended critical writes.

No vendor binary, self-updater, or plugin telemetry is included. Review both registrations at the same immutable commit before enabling them.
