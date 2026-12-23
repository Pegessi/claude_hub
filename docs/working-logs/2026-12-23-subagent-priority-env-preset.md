# Working Log: Optional Env Preset on Subagent Priority Entries

Date: 2026-12-23
Branch: `feat/subagent-priority-env-preset-2e12f283`
Base: `833eb1767` (`main`, rebased)

## Goal

Global Settings -> Subagent Priority lets an operator pin a provider and model for
both tiers. A provider entry could already select Claude/Codex/Cursor/MASO, but it
could not say *which endpoint or credential* that provider should use. This change
adds an optional Env Preset to each priority entry, so a Claude entry can route to a
custom preset such as `deepseek-v4.1-flash-1214`, and propagates that choice to every
consumer that routes work through Subagent Priority.

## Contract

- `SubagentModelPreference.env_preset` is optional, trimmed and capped at 200 chars;
  it is omitted from serialized settings when unset, so old files load unchanged.
- `GET/PUT/PATCH /api/subagents/settings` round-trip the field. PUT and PATCH reject
  unknown or unparsable presets with HTTP 400; PATCH validates only the lists it is
  given, so a preset deleted outside the dialog cannot block an unrelated patch.
- Candidate identity is `(provider, model, env_preset)`. Two Claude entries with the
  same model but different presets both survive selection and ranking.
- Routing merges the preset env and tags the candidate with the preset id. Consumers
  call `split_priority_env` at the launch boundary; the internal
  `CLAUDE_HUB_ENV_PRESET` marker never reaches a provider CLI.
- An explicit request `env_preset` (CLI/API/Goal override) replaces the stored entry
  preset: entry-contributed endpoint/credential keys are dropped instead of being
  mixed with the explicit preset. Re-asserting the same preset keeps its variables.
- A stored preset that no longer exists or no longer parses is skipped with a warning
  during routing; provider routing continues instead of failing the whole request.
- An entry may omit `model` and let the preset's model key supply it. An explicit
  entry model still wins over the preset model.

## Quota and heterogeneous review semantics

- `candidate_uses_custom_endpoint()` returns true only when the candidate carries an
  `env_preset` **and** its endpoint env key differs from the provider spec default.
  Such candidates skip the provider-wide `is_candidate_quota_exhausted` and
  below-reserve gates: a third-party preset does not consume the official Claude
  quota window. A preset that keeps the official endpoint stays under the guard.
- Heterogeneous review derives the model family from the candidate env
  (`ANTHROPIC_MODEL` and friends), so a Claude-provider entry whose preset points at
  a third-party model is classified as a different family from a Claude worker.

## Consumer coverage

Routing and launch sites updated: Workspace task auto-routing, `agent run` /
`SubagentService`, Cross-Review settings and target resolution, strict review,
Dot delegate/scouting/tidy, Feedback reaper, Demand Patrol triage and digest, and the
Feishu realtime agent (which strips the marker before exporting env). Dot's
`_resolve_default_delegate_target` now returns the routed env as its fifth element;
the helper moved to `services/dot/runtime/priority_target.py` to keep `work.py`
under the 1500-line ceiling, with re-exports preserving existing import/patch paths.

## Frontend

`SubagentSettingsDialog.vue` asks `useSubagentEnvPresetOptions()` (backed by the
existing `useLaunchEnvPresets`) for configured presets and shows a selector for
MASO, Claude, Cursor and TraeX, with an explicit "No env preset (provider default)"
option. Selecting a provider or adding a candidate resets the builder preset. Saved
candidates show a preset chip, and normalization preserves stored ids while leaving
legacy entries without the field unchanged. The builder row keeps a five-track
desktop grid and collapses to one column at the mobile breakpoint.

## Verification

- `./scripts/verify.sh all` (run through a copy of the script because the workspace
  sandbox refused to execute `scripts/verify.sh` in place): docs, checkout-safety,
  backend-format, backend-types, backend-tests, frontend-lint, frontend-types,
  frontend-tests, frontend-build — results recorded in the delivery report.
- `python scripts/check_ai_metrics.py --root .` — exit 0.
- The backend test environment needs the `voice` extra (`numpy`) for the default test
  scope; the suite fails collection without it.
- The sandbox exports `FORCE_COLOR=3`, which makes `tests/test_ci_health.py` fail its
  literal `ERROR: ` prefix check; validation runs with `FORCE_COLOR`/`COLORTERM`
  unset, matching CI's non-TTY behavior.

## Rework round 1

- Blind review found that `SubagentService.create` built its final
  `CrossReviewCandidate` without the resolved preset, so an exhausted native Claude
  quota rejected a custom-endpoint preset with 503; the candidate (and the
  preference candidate) now carry the effective preset, and regression tests cover
  both the stored-entry and explicit-request paths.
- `prepare_task_for_subagent` now accepts the effective preset, writes it on
  `WorkspaceTaskCreate`, and preserves it on rebound tasks (falling back to the live
  task preset when the caller has none). Tests assert a created task, a rebound task,
  and the no-new-preset fallback all keep the preset.

## Rework round 2

- Blind review P2: `DotWorkService.delegate` overwrote `env_preset` with the
  priority-routed value after capture, so the auto-resolved preset leaked into the
  `request_key` idempotency fingerprint (a routing change could reject an otherwise
  identical retry) and a replay did not restore the preset stored on the task.
  `delegate` now records `caller_env_preset` before routing, drops `env_preset` from
  the fingerprint payload unless the caller supplied one, and restores
  `replay_task.env_preset` on the replay branch, so both the replayed task and its
  start request keep the same endpoint. Regression tests:
  `tests/test_dot_service.py::test_delegate_auto_priority_env_preset_stays_out_of_creation_fingerprint`
  and `::test_delegate_request_key_replay_restores_task_env_preset` (both fail
  without the fix).

## Risks

- Browser-level visual verification at 390px was not run (no Chromium binary); the
  dialog grid is covered by source assertions only.
- `env_preset` is honored by the routing consumers listed above; any future consumer
  that copies only the model/effort tuple must call `split_priority_env` explicitly.
