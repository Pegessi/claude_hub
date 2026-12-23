# Working Log: Unified Model Selection and Env Preset on Feishu `/ai` and the Background Agent

Date: 2026-12-23
Branch: `feat/env-preset-feishu-ai-background-455a8e3f`
Base: `f5c2b2635` (`main`, after Subagent Priority env preset `2ad4b6ade..f5c2b2635`)

## Goal

Model selection was configured in scattered, mutually inconsistent ways. The Feishu
`/ai` panel offered Provider / Model / Thinking intensity but no Env Preset, and the
Background (Realtime) agent could not configure one at all, so a `/ai` assistant or a
triage agent that needed a proxy or a custom provider endpoint had no way to get one.
Several panels also hand-wrote their own Environment Preset `<select>`.

This change converges the controls into shared components and carries `env_preset`
end-to-end (persist, validate, inject at launch) for both Feishu surfaces.

## Contract

- Shared components, one implementation each:
  - `EnvPresetSelect.vue` — the only Environment Preset dropdown (option list,
    provider filtering, `Manage` entry, saved-but-unavailable value kept visible).
  - `ModelSelectionFields.vue` — Provider + Model + Reasoning effort + Fast + Env
    Preset for surfaces that store them as discrete scalar fields.
  - `UnifiedModelSelector.vue` keeps Model + Effort + Fast for launch-env surfaces and
    now renders the shared `EnvPresetSelect` when `showEnvPreset` is set.
- Provider filtering is derived from the env keys a preset sets
  (`presetProviderAffinity`), not from an allowlist: presets whose keys all belong to
  one provider namespace (`ANTHROPIC_`/`CLAUDE_`, `OPENAI_`/`CODEX_`, `MASO_`,
  `CURSOR_`, `TRAEX_`, `ANTIGRAVITY_`) are offered only for that provider, while
  generic presets (proxies, custom flags) are offered everywhere. Custom presets are
  therefore classified without maintaining a second list.
- Switching provider clears an incompatible preset instead of silently persisting an
  unusable pair (`envPresetSupportsProvider`).
- Backend `env_preset` is optional and empty means "no preset":
  - Feishu `/ai`: `FeishuAiCommandPatchInput.env_preset` (≤256), validated in
    `update_config`; an unknown value is a 400 `invalid_ai_command_config`. A value
    that becomes unresolvable *after* being stored degrades to `""` on read so an
    unrelated PATCH never fails.
  - Background agent: `RealtimePatch.env_preset` (≤256), validated in the route with
    422 `Invalid env_preset: …`; echoed in `config` and `effective_agent`.
- Layering is always preset first, then the caller's base env, then the provider's
  model/effort env keys, so a preset can add variables but never override a resolved
  model, effort or routed MASO endpoint.
- `/ai` carries the preset on `ParsedAiCommand.env_preset` → `effective_env`, which is
  the launch env every `/ai` path already uses. The Background agent passes
  `config.env_preset` into `resolve_ai_command_agent_env`, and its MASO
  priority-routing branch layers the preset underneath the routed env.

## Files

Backend: `services/env_preset_resolver.py` (`validate_env_preset_name`,
`normalize_env_preset_name`), `services/feishu_ai_command_models.py`,
`services/feishu_ai_command.py`, `services/feishu_ai_poller.py`,
`services/feishu_ai_workspace.py` (applies the preset on the tab-reuse path too),
`services/feishu_realtime_matching.py`, `services/feishu_realtime_agent.py`,
`api/routes/feishu_bot/ai_command.py`, `api/routes/feishu_bot/realtime.py`.

Frontend: new `components/EnvPresetSelect.vue`, new `components/ModelSelectionFields.vue`,
`components/UnifiedModelSelector.vue`, `components/AgentConfigFields.vue`,
`components/TaskCreateDialog.vue`, `composables/useTaskCreateFlow.ts`,
`components/SubagentSettingsDialog.vue`, `features/dot/DotExecutionEditor.vue`,
`features/scheduled-tasks/ScheduledTasksPanel.vue`,
`features/scheduled-tasks/useScheduledTasksPanel.ts`,
`composables/useLaunchEnvPresets.ts`, `utils/feishuBotConfig.ts`,
`features/feishu-bot/FeishuBotSettingsDialog.vue`,
`features/feishu-bot/FeishuRealtimeAgentSettings.vue`.

Docs: `docs/MODEL_SELECTION_SURFACES.md` (coverage matrix), `CHANGELOG.md`.

## Tests

- `backend/tests/test_feishu_ai_env_preset.py` — persist/normalize, reject unknown,
  legacy document without the key, unrelated partial PATCH, unresolvable stored value,
  runtime injection and layering precedence, `parse_ai_command` propagation, and the
  route's 200/400 behaviour.
- `backend/tests/test_feishu_realtime_env_preset.py` — round-trip, unrelated write,
  legacy document, env override, PATCH echo/422, runtime injection, and the
  priority-routed branch keeping the preset underneath the routed env.
- `frontend/tests/feishuModelSelectionEnvPreset.test.mjs` — provider-scoped preset
  options, a single no-op option, incompatible preset cleared on provider switch,
  provider-agnostic preset preserved, and `env_preset` reaching the PATCH body on
  both panels.
- `frontend/tests/sharedEnvPresetPicker.test.mjs` — the shared picker's contract:
  one no-op option, `AgentConfigFields` clearing the launch env on an empty pick,
  `Manage` styling owned by the button, task creation and scheduled tasks filtering
  by provider and resetting an incompatible pick (with the compiled
  `resetIncompatibleEnvPreset` rule exercised directly), and every remaining picker
  delegating to `EnvPresetSelect`.
- `backend/tests/test_feishu_ai_command_workspace.py` — the tab-reuse path
  hot-switches a changed preset, drops the previous preset's variables and
  reconciles a cleared preset without re-provisioning.
- Rework additions in the two env-preset suites: a dry run never prints preset
  values (and still serializes after the preset is deleted), an unrelated realtime
  PATCH survives a deleted stored preset, and a preset-pinned MASO endpoint is not
  overwritten by discovery.

## Rework after independent review

The first review found one data-exposure defect and several functional gaps. All
were reproduced against the code before fixing:

- A dry run serialized the resolved preset **values** (`effective_env`), which can
  hold credentials, and re-resolved a deleted preset mid-turn. `to_dict()` now
  emits `env_preset` plus `effective_env_keys` (key names only, unresolvable ids
  ignored).
- Already-mapped `/ai` channels ignored `env_preset` changes: the reuse path
  resolved the env without the preset. It now strips the previous preset's
  variables (recorded as `env_preset` on the channel record), resolves with the
  new preset, and compares against the session's *live* env so clearing a preset
  still reconciles the session instead of leaving the old proxy active.
- An unrelated realtime PATCH 422'd when a stored preset had been deleted, because
  the route resolves the live agent. The stored value now degrades like the read
  path and the dangling reference is cleaned up on write; an explicitly supplied
  unknown value is still rejected.
- The explicit MASO branch discovered a service with an empty env and then
  overwrote `MASO_BASE_URL`, discarding a preset-pinned endpoint. Discovery now
  receives the preset env and the preset endpoint wins.
- The picker offered both "Default environment" (`""`) and the built-in "none",
  and choosing the empty option left stale preset variables in
  `AgentConfigFields`. The built-in is hidden whenever the empty option is shown,
  and an empty pick clears the launch env.
- Task creation, Subagent Priority, Dot execution and Scheduled tasks now use
  `EnvPresetSelect` with provider filtering; switching provider in task creation
  drops an incompatible preset.
- The `Manage` button styling moved next to the button (the parent's scoped rules
  could not reach it), and `fieldClass`/`selectClass` are forwarded.

### Round 2

The second review re-ran against the branch and confirmed the fixes above, then
found the remaining gaps below.

- Reused `/ai` tabs now follow the preset in both directions. The channel record
  stores the *names* of the keys the preset contributed (`env_preset_keys`), so
  switching, editing or deleting an active preset strips exactly those keys from
  the live tab env and re-applies the new preset. Provider default values that the
  new preset sets (`DEFAULT_CLAUDE_LAUNCH_ENV`) are dropped first, because the
  caller's base env outranks the preset; a runtime-pinned `MASO_BASE_URL` is kept
  only when the new preset does not set one. A preset that becomes unresolvable
  after parsing degrades to "no preset" instead of failing the turn.
- `EnvPresetSelect` keeps a caller-supplied accessible name (`ariaLabel`), so the
  Dot editor's `Dot environment preset` label survives the migration, and maps a
  stored `none` to the empty option instead of leaving the control blank.
- The Feishu `/ai` and Background-agent panels normalize `env_preset` to `""` when
  hydrating a legacy payload, and the mocked browser checks gained the env-preset
  catalogue route plus the new PATCH key.
- The provider-switch reset lives in one place (`utils/envPresetGuard.ts`), used
  by task creation and by scheduled tasks; the scheduled draft resets synchronously
  so `startCreate()`/`startEdit()` hydration is never clobbered.

### Round 3

The third review confirmed the earlier fixes and asked for the last degradation
paths:

- `resolve_realtime_agent` degrades `config.env_preset` with
  `normalize_env_preset_name` before any preset use. That resolver also serves the
  read path and every inbound event (`diagnose_realtime_event`), so a preset deleted
  after selection no longer raises `EnvPresetNotFoundError` mid-triage.
- `realtime_settings_payload` echoes the degraded id in both `config.env_preset` and
  `effective_agent.env_preset`, while `FeishuRealtimeEventConfig.from_runtime()`
  keeps returning the raw stored value so `patch_settings` can still clean the
  dangling reference up.
- `FeishuBotSettingsDialog.applyAiCommandStatus` normalizes `env_preset` while
  building the payload config, next to `done_emoji`, instead of special-casing it in
  the scalar loop; the server snapshot therefore never holds `undefined`, and a
  reload with a server-side preset now updates an untouched draft.
- `ensure_execution_tab` resolves the same selection with the degraded preset id
  when `parsed.effective_env` raises, instead of falling back to `{}` and dropping
  the model, effort and provider defaults.

### Round 4

The fourth review confirmed rounds 1-3 and found two follow-on gaps on the reuse
path:

- A live tab stores proxy variables in both case spellings (`_clean_env` runs
  `with_proxy_env_aliases`), but the reuse base stripped only the spellings the
  channel record listed, so `local-proxy-7890 -> ''` or
  `local-proxy-7890 -> socks-proxy-1080` resurrected the old proxy from the
  lowercase alias. `_reuse_base_env` now strips both spellings of every proxy key
  in play, and the "did anything change" comparison runs on
  `with_proxy_env_aliases(...)` of both sides so an unchanged proxy preset no
  longer respawns the session every turn.
- Clearing `'' -> custom endpoint preset -> ''` on a reused Claude tab stripped
  `ANTHROPIC_BASE_URL` but kept the model keys, which suppressed
  `DEFAULT_CLAUDE_LAUNCH_ENV` in `resolve_ai_command_agent_env`; the reuse base now
  restores the stock defaults a fresh tab would launch with (never overriding an
  explicit non-preset value or a key the new preset sets).

## Known gaps

`PUT /api/dot/execution`, the resident-agent `PATCH /api/workspaces/{id}`, and
`POST /api/tabs/{id}/switch-env` still persist a resolved `env` dict rather than a
preset id, so those pickers apply the preset correctly but do not remember which one
was chosen. Dot and the resident panel share `EnvPresetSelect`; switch-env still
hand-writes its own select. See `docs/MODEL_SELECTION_SURFACES.md#known-gaps`.
