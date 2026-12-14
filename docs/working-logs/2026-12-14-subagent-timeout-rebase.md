# Replaying the sub-agent time-budget work onto the inbox coalescing / wake-deadlock main

## Why this log exists

`feat(subagents): activity-aware time budget with wind-down, salvage and hot resume`
(commit `7473387bd`, 21 files, +2786/-60) was written against `aa30da813`. In the
meantime `main` gained three commits that touch the same surfaces from a different
direction — `9a161d8f2`, `b8a753ef0` and `54370e91d`: Goal blocked reasons and
`waiting_subagents` resumes, background child results injected into the live parent
turn, pump-time atomic coalescing/splitting of `subagent_result` envelopes,
UTF-8 byte budgets, the 0.25 s notify settle window, and read-only handoff
formatting. Replaying the feature therefore had to keep both contract families
intact, not merge text.

The replay was done as `git cherry-pick -n 7473387bd` inside a task worktree on
`54370e91d` (the feature branch has a single commit, so this is a linear rebase),
then the four conflicts were resolved by hand.

## Conflict matrix

| File | From `main` | From `7473387bd` | Resolution |
| --- | --- | --- | --- |
| `CHANGELOG.md` | Newest entries at the top of `## Released` | Feature entry | Feature entry inserted above `main`'s newest entry; every `main` entry kept verbatim |
| `backend/claude_hub/services/agent_stream/runtime/input.py` | `can_steer_active_turn_in_place`, `can_inject_active_turn_in_place`, Steer-First injection | `nudge_active_turn`, `turn_progress_snapshot` | Both kept: `main`'s guards first, the two new methods appended after them, one `TYPE_CHECKING` import added |
| `backend/claude_hub/services/subagent_parent_notify.py` | `TYPE_CHECKING` import, `SubagentGoalHandoff` + contextvar, coalescing/byte budgets, `repoint_subagent_notification` | `cast` import, `effective_parent_notify_status`, `project_turn_result` / `project_summary` / `project_record_turns` | Both kept; the projection reads the coalesced receipt through `messages._inbox` |
| `backend/claude_hub/services/subagents.py` | `notify_grace_seconds: float = 0.25` | `timeout_retention_seconds`, retention branch in `_finish_turn`, reaper | Constructor keeps both defaults; the retention branch and `main`'s delivery bookkeeping remain independent writers |

`backend/claude_hub/api/routes/agent_stream/dispatch.py` merged textually without a
conflict, but it is the one place where the two designs intersect at runtime; the
independent review of the replay found the defect described below there.

### Why coalescing does not lose a delivered timeout result

`ChatInboxSubagentsMixin._coalesce_ready_subagent_envelopes_locked` re-points the
absorbed envelope's turn at the survivor **before** it reports the absorbed envelope
as `cancelled`. `apply_parent_notification_terminal` matches turns by
`parent_notify_message_id`, so after the re-point the cancelled receipt matches
nothing and a merged result still projects `delivered` instead of `skipped`.
`test_subagent_timeout_delivery_coalescing.py` covers that ordering directly.

## Defects found while reviewing the replay, and their fixes

### 1. An injected child result left the external waiter on the superseded turn

Symptom: a Chat turn driven by an external waiter (Feishu bridge,
`dispatch_tab_chat_and_wait`) that receives a background child result in place
never returns; it runs until its deadline and then raises `TimeoutError`, and the
cancellation it issues targets the turn that already ended.

Root cause: `main` closes the injected turn with
`status=cancelled, steered, injected, superseded_by_turn_id=<continuation>` and the
waiter adopted the continuation only into `expected_turn_id`. The time-budget work
had replaced the event filter with `if event.turn_id not in accepted_turn_ids` and
had moved the progress probe, the wind-down nudge and `cancel_turn` onto
`live_turn_id`. Neither set nor id was updated on adoption, so every event of the
continuation was dropped and every probe asked about a turn the provider was no
longer running.

Fix (`dispatch.py`): adopting a continuation updates `expected_turn_id`,
`live_turn_id` and `accepted_turn_ids` together.

Test: `tests/test_subagent_result_injection.py::test_external_waiter_follows_the_injected_continuation_turn`.
It fails with `asyncio.TimeoutError` before the fix.

### 2. A failed hot-resume save consumed the 30-minute timeout lease

Symptom: after a timed-out sub-agent's resume fails to persist (for example a full
disk), the documented retry with the same `call_id` is rejected with
`409 Only subagents created with keep=true accept follow-up turns`, and the Chat
tab is never archived.

Root cause: `send()` dropped `record.retain_until` and cancelled the retention
reaper before `await self._save()` so the reaper could not close the Chat under a
live turn. The rollback path restored `record.turns` but not the lease or its
reaper.

Fix (`subagents.py`): the rollback restores `retain_until` and re-arms
`schedule_retention_reaper` for the timed-out turn, so a retry resumes normally
and an abandoned record is still archived.

Test: `tests/test_subagents.py::test_failed_save_keeps_the_timeout_lease_and_the_retry_resumes`.
It fails with `assert None == <lease>` before the fix.

## Verification

Worktree `~/claude_hub_worktree/rebase-afd58e33-sub-agent-main-25cfdb99`,
base `54370e91d`, head `ad38411ae` (replay) + the test/fix commits.

| Check | Command | Result |
| --- | --- | --- |
| Format | `env -u FORCE_COLOR bash scripts/verify.sh backend-format` | 854 files unchanged |
| Types | `env -u FORCE_COLOR bash scripts/verify.sh backend-types` | `Success: no issues found in 828 source files` |
| Docs | `bash scripts/verify.sh docs` | exit 0 |
| Full suite | `env -u FORCE_COLOR bash scripts/verify.sh backend-tests` | 9339 passed, 11 skipped, 0 failed (9350 collected, 8 shards) |
| Replay fidelity | `git show --stat ad38411ae` vs `git show --stat 7473387bd` | both 21 files, +2786/-60 |

`FORCE_COLOR` is unset for these runs because this environment exports
`FORCE_COLOR=3`; the isolated pytest subprocesses in `tests/test_ci_health.py`
read `stderr` lines that must start with `ERROR: `, and colour escapes break that
prefix. The same suite fails there with the variable set and passes without it.

The voice extra (`--extra voice`) is installed in the worktree virtualenv so the
default suite can collect `tests/test_voice_*` instead of erroring on `numpy`.
