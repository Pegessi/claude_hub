# Codex CLI catalog upgrade invalidation and app-server refresh

Task: `ba7ec22a-ee08-4640-a87a-21dfd95305ae`
Worktree: `claude-hub-codex-gpt-6-2-ba7ec22a`
Base: `3a623d79fa4cf8724b5f9bf3b1dddb81be4a08a3`

## Root cause

1. **Outdated local Codex CLI and unmanaged daemon version gating**:
   - The upstream Codex model endpoint filters `/backend-api/codex/models` and
     validates turn model IDs by `client_version`. When the local CLI binary on
     `PATH` (or a running background `codex app-server --listen unix://` daemon)
     was pinned to an older release (`0.163.0`), the server omitted newer
     generation models from `models_cache.json` and `model/list`, overwrote any
     newer `models_cache.json` back to `client_version: "0.163.0"`, and rejected
     explicit turns targeting those models with HTTP 400
     `model_not_in_accessible_catalog`.
   - Upgrading the global `@openai/codex` package to `0.173.0` and restarting the
     local `app-server` daemon immediately populated `models_cache.json` and
     `model/list` with the current generation models and reasoning effort levels.

2. **Stale in-memory `_DISCOVERED_CATALOG_CACHE` and persistent `app-server` state in `CodexConfiguredSession`**:
   - `CodexConfiguredSession._discovered_catalog_cache_key()` keyed the
     30-minute `_DISCOVERED_CATALOG_CACHE` only by
     `(agent_type, codex_home, network_fingerprint)`, ignoring changes to
     `models_cache.json` on disk. After `models_cache.json` was updated by a CLI
     upgrade, new and existing sessions continued merging the pre-upgrade
     `model/list` snapshot ahead of newly added cache models for up to 30
     minutes.
   - An already-started idle `CodexConfiguredSession` retained its pre-upgrade
     `_provider_model_options` (even across process replacement in `start()`)
     and did not restart its persistent `codex app-server --stdio` subprocess
     when selecting a newly cached model absent from the older process's
     `model/list`.

## Fix

- Include the tuple of cache-backed model IDs from `models_cache.json` in
  `CodexConfiguredSession._discovered_catalog_cache_key()` so on-disk catalog
  updates immediately invalidate `_DISCOVERED_CATALOG_CACHE`.
- Reset discovered model and mode state when `CodexConfiguredSession.start()`
  replaces a previous subprocess, and trigger a `_send_lock`-serialized recovery
  restart in `prepare_capabilities()` / `_prepare_for_send()` when an idle
  session's `models_cache.json` advertises new cache-backed models unknown to
  both `_discovered_disk_model_ids` and the running process's discovered
  catalog.
- When a session is busy (`_turn_in_flight`, `_send_lock` held, pending RPCs,
  or pending rotation), preserve `_provider_model_options` and
  `_discovered_disk_model_ids` during `prepare_capabilities()` so the un-restarted
  process is not queried to pollute `_DISCOVERED_CATALOG_CACHE` under the new
  key, and defer the recovery restart until the session becomes idle.
- Exclude models already present in `_discovered_disk_model_ids` from
  `stale_catalog_for_selected_model` in `_prepare_for_send()` so cache-only
  models do not trigger repeated `app-server` restarts on subsequent turns.
- Add regression coverage in `backend/tests/test_agent_stream_native.py`:
  - `test_codex_disk_catalog_upgrade_invalidates_discovered_cache_and_restarts_on_send`
  - `test_codex_disk_catalog_busy_session_defers_restart_without_polluting_cache`
  - `test_codex_disk_catalog_send_lock_race_and_cache_only_model_no_repeat_restart`
