# Model selection surfaces

Reference matrix of every place a user chooses an execution model, and how each
choice is stored. Use it before adding a new picker: the shared components below
already own the controls, so a new surface should compose them instead of
hand-writing another `<select>`.

## Shared components

| Component | Owns | Notes |
|---|---|---|
| `frontend/src/components/EnvPresetSelect.vue` | Environment preset dropdown (+ optional `Manage` entry into `EnvPresetManager`) | Single implementation of the preset list. Filters options by provider compatibility and keeps a saved-but-unavailable preset visible as `(unavailable)` instead of silently blanking. |
| `frontend/src/components/ModelSelectionFields.vue` | Provider + Model + Reasoning effort + Fast + Environment preset as native selects | For surfaces that store the choice as discrete scalar fields. Presentational: the caller resolves the option lists and owns model/effort normalisation. |
| `frontend/src/components/UnifiedModelSelector.vue` | Model + Reasoning effort + Fast as a searchable popover | For surfaces that store the choice inside a launch-env `KEY=VALUE` text blob (`readModelSelectionFromEnv` / `applyModelSelectionToEnvText`). |
| `frontend/src/composables/useLaunchEnvPresets.ts` | Preset catalogue (built-in + custom, backend-authoritative) and provider-compatibility helpers | `presetProviderAffinity` derives a preset's provider from the env keys it sets, so custom presets are classified without an allowlist. |

Provider-compatibility rule: a preset whose env keys all belong to one provider
namespace (`ANTHROPIC_`/`CLAUDE_`, `OPENAI_`/`CODEX_`, `MASO_`, `CURSOR_`,
`TRAEX_`, `ANTIGRAVITY_`) is offered only for that provider. A preset made of
generic keys (proxies, custom flags) is offered for every provider.

## Frontend entry points

| Surface | File | Provider | Model | Effort | Fast | Env preset | Persisted to |
|---|---|---|---|---|---|---|---|
| Agent config (Add Agent / TabBar / Resident / SessionCreator) | `components/AgentConfigFields.vue` | native select (agent type) | `UnifiedModelSelector` when `show-model-selector` | via selector | via selector | `EnvPresetSelect` (+ Manage) | caller: tab create (`POST /api/tabs`) / workspace PATCH |
| Feishu `/ai` | `features/feishu-bot/FeishuBotSettingsDialog.vue` | `ModelSelectionFields` | `ModelSelectionFields` | `ModelSelectionFields` | not supported by `/ai` providers | `ModelSelectionFields` → `EnvPresetSelect` | `PUT/PATCH /api/feishu/bot/ai-command` |
| Feishu Background/Realtime agent | `features/feishu-bot/FeishuRealtimeAgentSettings.vue` | `ModelSelectionFields` | `ModelSelectionFields` | `ModelSelectionFields` | not supported by triage providers | `ModelSelectionFields` → `EnvPresetSelect` | `PATCH /api/feishu/bot/realtime-events` |
| Task create | `components/TaskCreateDialog.vue` | native select | `UnifiedModelSelector` | via selector | via selector | `EnvPresetSelect` | `POST /api/workspaces/{id}/tasks` (`env_preset`) |
| Chat composer | `features/chat/components/ChatModelPicker.vue` | tab `agent_type` | menu | Thinking effort | switch | — | `POST /api/tabs/{id}/switch-env` (env only) |
| Subagent Priority | `components/SubagentSettingsDialog.vue` | native select | native select | native select | checkbox | `EnvPresetSelect` (shown only when `providerSupportsEnvPreset`, filtered by the selected provider) | `PUT/PATCH /api/subagents/settings` (`env_preset`) |
| Scheduled tasks | `features/scheduled-tasks/ScheduledTasksPanel.vue` | native select | — | — | — | `EnvPresetSelect` (filtered by the draft provider, stale value shown as `(unavailable)`) | `POST /api/scheduled-tasks` (`env_preset`) |
| Dot execution | `features/dot/DotExecutionEditor.vue` | native select | native select | native select | checkbox | `EnvPresetSelect` (+ Manage; `Custom (current values)` when the saved env matches no preset) | `PUT /api/dot/execution` (env only) |
| Switch env / Tab actions | `features/terminal/components/TabActionsMenu.vue`, `features/workspace/components/SwitchEnvDialog.vue` | — | via `env_text` | — | — | native select (+ Manage) | `POST /api/tabs/{id}/switch-env` (env only) |
| Codex model | `components/CodexModelSelector.vue` | — | native select | native select | checkbox | — | `env_text` keys (`CODEX_MODEL`, `CODEX_REASONING_EFFORT`, `CODEX_FAST`) |
| Cross-review candidates | `components/CrossReviewDialog.vue` | native select | native select | native select | chip | — | `PATCH /api/goals/cross-review-settings` |

## Backend config surfaces

| Surface | Patch model | `env_preset` field | Validation | Runtime injection |
|---|---|---|---|---|
| Feishu `/ai` | `FeishuAiCommandPatchInput` (`api/routes/feishu_bot/ai_command.py`) | yes, `max_length=256` | `update_config` rejects an unknown/unparseable value with `invalid_ai_command_config` (400); a stored value that later disappears degrades to `""` on read so unrelated patches keep working | `parse_ai_command(default_env_preset=cfg.env_preset)` → `ParsedAiCommand.effective_env` → `resolve_ai_command_agent_env(..., env_preset=...)` |
| Feishu Background/Realtime agent | `RealtimePatch` (`api/routes/feishu_bot/realtime.py`) | yes, `max_length=256` | route rejects an unknown value with 422 `Invalid env_preset: …`; `env_preset: ""` clears; a stored value whose preset later disappears is echoed as `""` by the read path and cleaned up by the next write, so a reload or unrelated PATCH never resends a dead id | `resolve_realtime_agent` degrades the id with `normalize_env_preset_name` before layering, so both launch and inbound-event diagnosis keep working; the MASO priority branch layers it underneath the routed env via `merge_env_with_preset` |
| Subagent Priority | `SubagentModelPreference` (`models/goal_run.py`) | yes, per candidate | `_validate_priority_env_presets` before any write (400) | `split_priority_env` + `merge_env_with_preset`, internal marker split out |
| Workspace tasks | `WorkspaceTaskCreate` (`models/schema_domains/tasks.py`) | yes | shared resolver | task launch env |
| Scheduled tasks | `models/schema_domains/schedules.py` | yes | shared resolver | schedule dispatch env |

`env_preset` layering is always: preset variables first, then the caller's
explicit/base env, then the provider's model and effort env keys. A preset can
add unrelated variables but never overrides a resolved model, effort or routed
endpoint.

## Known gaps (not addressed by the unified-model-selection change)

These surfaces accept a preset selection in the UI but persist only the resolved
`env` dict, so the preset *id* is lost on reload and cannot be re-resolved:

- `PUT /api/dot/execution` (`ExecutionUpdate` has `agent_type` + `env`, `extra="forbid"`).
- `PATCH /api/workspaces/{id}` for the resident agent (`residentUpdatePayload` sends `resident_agent_env` only).
- `POST /api/tabs/{id}/switch-env` (`SwitchEnvRequest` has `env` + `solo_mode`).

`PUT /api/dot/execution` and the resident-agent panel render the shared
`EnvPresetSelect` (directly, and through `AgentConfigFields`), so selecting,
provider filtering and the Manage entry point behave like every other surface;
switch-env (`features/workspace/components/SwitchEnvDialog.vue`,
`features/terminal/components/TabActionsMenu.vue`) still hand-writes its own
`<select>`. In all three cases only the remembered preset identity is missing,
which is a backend contract gap rather than a picker gap.
