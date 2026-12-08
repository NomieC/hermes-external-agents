# ADR 0002 — ACP vs `--print` (`stream-json`) Spike

- **Status:** Accepted (Spike completed on 2026-12-07; decision is to keep `--print` (`-p`) and not migrate to ACP without a separate approved ADR)
- **Date:** 2026-12-07
- **Scope:** Protocol spike evaluating `agy acp --stdio` vs `agy -p --output-format stream-json` for `hermes-external-agents`.
- **Deciders:** Project maintainer and environment owner.

## Context

This plugin runs AGY CLI via non-interactive `--print` (`-p --output-format stream-json`). Because Antigravity also ships `agy acp` (Agent Client Protocol over stdio JSON-RPC) and Hermes `v0.23.6` ships ACP client primitives (`agent/acp_client.py`, `agent/acp_openai_bridge.py`, `plugin-catalog/antigravity-acp-provider.yaml`), a disposable spike was run to evaluate whether migrating this plugin to ACP is worthwhile.

## Spike Observations (2026-12-07)

1. **`agy.exe acp --help`** exposes `--stdio` (JSON-RPC transport), `--add-dir`, `--agent`, `--sandbox`, `--dangerously-skip-permissions`, `--process-per-session`, and `--log-file`.
2. **`agy.exe acp --stdio` `initialize` handshake** (`protocolVersion: 1`) returned:
   - `agentInfo`: `{"name": "Antigravity ACP Server", "version": "1.5.25"}`
   - `agentCapabilities`: `loadSession: true`, `promptCapabilities: {image: true, audio: false, embeddedContext: true}`, `sessionCapabilities: {resume, close, load, list, additionalDirectories, fork}`, `_meta.antigravity: {tier, systemPrompt.append, autoReview}`
   - `authMethods`: `oauth-personal`, `oauth-business`, `gemini-api-key`, `agent-platform`
3. **Hermes `v0.23.6` host** already contains `agent/acp_client.py`, `agent/acp_openai_bridge.py`, and `plugin-catalog/antigravity-acp-provider.yaml` outside this plugin.

## Trade-offs

- **ACP pros:** native multi-turn sessions (`load`/`resume`/`fork`), incremental streaming updates, image/embedded-context prompt capabilities, and client-routed tool permission prompts.
- **ACP cons (for this plugin):**
  - Replaces the stateless `--print` one-shot process boundary with a stateful bidirectional JSON-RPC session lifecycle.
  - Weakens or complicates the durable `jobs.sqlite3` single-shot no-replay fence (`started` -> terminal outcome without automatic retry).
  - Requires keeping a long-lived stdio protocol loop synchronized with the Windows `python -S -E` Job Object deadline supervisor (`ADR 0001`).
  - Duplicates capabilities already explored in Hermes's own ACP catalog entry (`antigravity-acp-provider.yaml`).

## Decision

Keep **`agy -p --output-format stream-json`** as the sole adapter protocol for `hermes-external-agents` (see [design.md](../design.md)). Do not implement ACP in this plugin without a new, explicitly approved ADR.
