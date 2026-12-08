# Preparing a Hermes Community Catalog Submission

**Status: preparation only. No catalog PR has been sent and no admission is claimed.**

The official catalog is human-reviewed. The appropriate tier for this independent project is `community`, not `official` or `verified`. Publication on GitHub is not catalog review; check current upstream rules before submitting.

## Primary references

- [Submission guide](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/catalog-submission)
- [Canonical policy and entry schema](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/README.md)
- [Public plugin API](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/public-api)

## The paired-registration question

This repository delivers two self-contained Hermes registrations:

| Registration | Subdirectory | Public extension surface |
| --- | --- | --- |
| `external-agents` | `plugins/external-agents` | `DelegationProvider`, `register_delegation_provider`, local status CLI |
| `external-agents-agy` | `plugins/external-agents-agy` | `ProviderProfile`, `register_provider`, custom external-process client |

**Both are required at the same commit.** Ask upstream maintainers how to represent this paired dependency (two coordinated entries or a packaging change) before submitting. Do not assume catalog installation automatically pulls a companion entry. Each generated package includes its own onboarding `README.md` so subdirectory pages preserve root installation instructions.

## Disclosures for the proposed PR

- Launches the separately installed official AGY CLI via argument array. No vendor binary or self-updater is bundled.
- AGY executes its own autonomous loop, tools, commands, and network calls allowed by its policy. Hermes tool filters do not constrain AGY tools.
- The CLI loads its own global instructions, supported cached login, and files outside the workspace. This adapter never reads, refreshes, copies, or exposes token stores; `HOME`/`USERPROFILE` is retained for vendor runtime behavior.
- **Credential-policy review is unresolved.** Upstream rule 11 requires credentials through Hermes routes and forbids reading another tool's login. The adapter never reads AGY's login, but external-process execution lets AGY use its own supported login. Maintainers must evaluate whether this satisfies the policy. Per the [Antigravity FAQ](https://antigravity.google/docs/faq/) (checked `2026-12-07`; not legal advice), invoking unmodified `agy` as a headless tool/subagent is permitted, whereas raw model proxying and account sharing/pooling are prohibited.
- **Approval-boundary review is unresolved.** Execution requires explicit `allow_external_tools: true` consent; AGY permissions stay separate with no bypass flags, and headless approvals cannot be forwarded to Hermes.
- Requires trusted `plugins.isolation: in_process` and `terminal.backend: local`. Remote/container terminal backends and `plugins.isolation: host` are unsupported.
- Prompts are visible in CLI arguments. Profile-local `jobs.sqlite3` records store cached answers and bounded diagnostics under owner-only permissions (POSIX `0700`/`0600` modes; Windows protected DACLs with `CreateFileW` pinning), not encryption.
- No plugin telemetry is collected. AGY logging, usage, and billing follow vendor policy.
- The durable launch fence is per routed job and child session. Cancel and timeout do not roll back external edits.
- Live vendor verification covers macOS arm64 (`AGY 1.5.2`, historical `1.4.6`). Linux runs POSIX fixture CI only; Windows implements external deadline supervision, atomic Job Objects, native `.exe` checks, and Win32 SQLite pinning/DACLs with offline/stress fixture tests, while live Windows AGY CLI verification and Windows CI remain unexecuted.
- No custom Desktop UI is injected; the backend uses the existing Subagents picker and manifest settings UI.

## Immutable verification checklist

1. Review source and run a private-content scan. Commit source and rebuilt `plugins/` together, then push with owner authorization.
2. Pin an exact 40-character SHA with `git rev-parse HEAD` and inspect a fresh clone.
3. Validate both registrations in a disposable home:

   ```bash
   hermes plugins validate plugins/external-agents --install-deps --json
   hermes plugins validate plugins/external-agents-agy --install-deps --json
   ```

4. Exercise `hermes plugins install` against that SHA in a disposable home for both registrations and verify manifest parity.
5. Submit an owner-authorized PR to `NousResearch/hermes-agent` only after resolving the paired-registration and policy questions above.
6. Before each release, re-check the [Antigravity FAQ](https://antigravity.google/docs/faq/) to confirm headless subagent rules remain unchanged and update the verification date.

## Draft entry shape (non-authoritative)

Replace `<full-40-character-published-commit>` only with an audited commit SHA. `platforms` remains `[macos]` until Windows live AGY verification and CI are completed:

```yaml
name: external-agents
repo: https://github.com/NomieC/hermes-external-agents
sha: <full-40-character-published-commit>
subdir: plugins/external-agents
description: Route ordinary Hermes delegation to AGY through a native child wrapper.
maintainer: NomieC
tier: community
category: automation
title: External Agents for Hermes
version: "0.2.0"
requires_hermes: ">=0.22.5"
docs_url: https://github.com/NomieC/hermes-external-agents
platforms: [macos]
readme: true
known_issues:
  - Requires the external-agents-agy companion at the same commit.
  - Early opt-in preview; macOS arm64 is the only live-tested platform (Windows offline-tested only).
  - AGY owns tools and permissions; no approval bridge or proven OS containment.
  - Trusted in-process loading and local terminal policy are required.
capabilities:
  provides_tools: []
  provides_hooks: []
  provides_middleware: []
  requires_env: []
```
