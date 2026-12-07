# External Agents for Hermes

Two paired Hermes plugins (`external-agents` delegation backend, `external-agents-agy` model-provider) running AGY CLI behind native `delegate_task`. Pure Python stdlib + Hermes host APIs.

## Verification commands
- Single test: `python -m unittest tests.test_windows_runner.WindowsRunnerTests.test_real_ndjson_newline_is_accepted -q`
- Build & parity: `python scripts/build_plugins.py && git diff --exit-code -- plugins/`
- Stdlib fixtures (no Hermes): `python -m unittest tests.test_client tests.test_runner tests.test_packaging tests.test_stabilization_probe tests.test_windows_runner -v`
- Full suite (Hermes on `PYTHONPATH` or `hermes --run-module`): `python -m unittest discover -s tests -v`
- SQLite churn stress (client/Windows changes): `HEA_STRESS_SECONDS=5 python -m unittest tests.test_client -q`
- Plugin manifests: `hermes plugins validate plugins/external-agents --json` and `hermes plugins validate plugins/external-agents-agy --json`
- Hygiene: `git diff --check`

## Repository map (read on demand)
- Canonical runtime & entry points: `backend.py`, `provider_profile.py`, `hea_runtime/`
- Generated distribution (committed): `plugins/` via `scripts/build_plugins.py`
- Hybrid architecture & replay fence: `docs/design.md`
- Windows supervisor, Job Objects, Win32 SQLite pinning: `docs/adr/0001-deadline-supervisor-windows.md`
- Verified host & AGY evidence vs boundaries: `docs/COMPATIBILITY.md`
- Security boundaries & catalog disclosures: `SECURITY.md`, `docs/CATALOG.md`

## Constraints and pitfalls
- Always: edit canonical files (`backend.py`, `provider_profile.py`, `hea_runtime/`, `scripts/build_plugins.py`) and rebuild `plugins/`; keep zero third-party Python dependencies.
- Always: use public Hermes APIs only; preserve fail-closed behavior, explicit `allow_external_tools` consent, owner-only ACLs, and durable `jobs.sqlite3` no-replay.
- Always: keep Windows `.exe`-only resolution (no `.cmd`/`.bat`/CWD lookup) and external `python -S -E` deadline supervision (`hea_runtime/supervisor.py`).
- Ask first: modifying `.github/workflows/ci.yml`, adding dependencies, installing into a real Hermes profile, or running live `research/` probes.
- Never: edit `plugins/` manually without rebuilding; patch Hermes core or monkey-patch internals outside `research/`; weaken Win32 DACL or reparse-point checks; pass `--json-schema {}` to AGY (only root `type: object` works, requiring AGY's `finish` tool); commit `.env`, `jobs.sqlite3`, vendor logs, transcripts, or gitignored `research/` evidence.
- Pitfall: `tests/test_backend.py` and `tests/test_provider.py` require Hermes on `PYTHONPATH`; `tests/test_windows_runner.py` needs distlib `t64.exe` or `HEA_WINDOWS_TEST_LAUNCHER`; `tests/test_client.py` Win32 ACL checks can fail under restricted sandbox temp directories.
- Pitfall: `plugins/external-agents` and `plugins/external-agents-agy` must stay version-locked and validated together.

## Completion gate
- Before finishing, rebuild `plugins/`, verify `tests/test_packaging.py` and relevant stdlib/Windows suites (plus `HEA_STRESS_SECONDS=5` on client/Windows edits, and Hermes-backed tests + `hermes plugins validate` when Hermes is available), run `git diff --check`, and report exact commands, exit codes, skips, and unverified gates.
