# Contributing

Thanks for helping make external delegation easier to inspect and reproduce.
This is an early, opt-in integration, not a general unattended worker service.

## Useful contributions

- Minimal, sanitized compatibility reports from a trusted disposable workspace.
- Regressions for supervision (POSIX and Windows), replay refusal, JSON contracts, and job ownership.
- Clearer setup instructions and failure explanations.
- Adapter proposals that preserve ordinary `delegate_task` and public Hermes APIs.

Open an issue before introducing a new runtime, dependency, or architectural change. AGY is the only implemented adapter. Linux and Windows fixture suites do not establish live AGY CLI support on those platforms.

## Develop

Use a compatible Hermes installation (declared floor `>=0.22.5`; exact tested revision in [Compatibility](docs/COMPATIBILITY.md)). No third-party Python package installation is needed.

### Canonical vs. generated files

Canonical sources live in `backend.py`, `provider_profile.py`, `hea_runtime/`, and `scripts/build_plugins.py`.
Directories under `plugins/` are generated and committed so Git-based `hermes plugins install` works directly without a build step. Always edit canonical sources, rebuild `plugins/`, and include both in your PR. Never hand-edit generated files under `plugins/`.

### Verification commands

```bash
# POSIX
python3 scripts/build_plugins.py
git diff --exit-code -- plugins/
git diff --check
hermes --run-module unittest discover -s tests -v
```

```powershell
# Windows (plain Python runs stdlib + Windows supervisor fixtures; add Hermes repo/runtime to PYTHONPATH for backend/provider tests)
python scripts\build_plugins.py
git diff --exit-code -- plugins/
git diff --check
python -m unittest tests.test_client tests.test_runner tests.test_packaging tests.test_stabilization_probe tests.test_windows_runner -v
```

Notes on test requirements:
- `tests/test_backend.py` and `tests/test_provider.py` import Hermes modules and require Hermes on `PYTHONPATH` (or `hermes --run-module`).
- `tests/test_windows_runner.py` builds a native `.exe` fixture using distlib's `t64.exe` launcher (override via `HEA_WINDOWS_TEST_LAUNCHER`).
- `tests/test_client.py` includes an opt-in SQLite journal-churn stress test enabled via `HEA_STRESS_SECONDS=5`.
- Fixture CI (`.github/workflows/ci.yml`) runs only `test_client.py`, `test_runner.py`, `test_packaging.py`, and `test_stabilization_probe.py` on `ubuntu-latest` and `macos-latest`. It does not run Windows fixtures, Hermes-backed tests, or live vendor probes.

Validate both generated registrations in a disposable Hermes home:

```bash
hermes plugins validate plugins/external-agents --install-deps --json
hermes plugins validate plugins/external-agents-agy --install-deps --json
```

`--install-deps` is the catalog gate. This repository declares no extra Python dependencies; never mutate a user's Hermes environment to work around a failure.

## Pull-request checklist

- Add a failing regression before fixing behavior; run relevant tests and `scripts/build_plugins.py`.
- Use public extension points; no Hermes core patches, private helper calls, or runtime rebinding.
- Preserve fail-closed behavior, explicit consent, profile-local state, owner-only ACLs, and no automatic replay.
- Do not widen permissions, relax Win32 ACL/pinning checks, copy authentication files, add binaries, or silently fall back.
- Document externally visible behavior and distinguish offline fixture evidence from live vendor checks.
- Include exact commands and observed results; inspect staged diffs for private content.
- Never commit `.env`, local evidence, vendor logs, `jobs.sqlite3` databases, or credentials.

## Live tests need separate consent

`research/` contains opt-in host and vendor probes. Some host probes import internals strictly to characterize host behavior; those are not production API examples.
Live AGY probes use the official CLI login, can access tools/network, and may incur vendor usage. Run only after reviewing scope in an intentionally disposable workspace and home. Do not replay a failed or successful mutating job merely to improve a report.

Do not upload raw transcripts; provide sanitized assertions and limitations instead.
Report vulnerabilities through [SECURITY.md](SECURITY.md), not a public bug template.
All contributions are under the repository's [MIT license](LICENSE).
