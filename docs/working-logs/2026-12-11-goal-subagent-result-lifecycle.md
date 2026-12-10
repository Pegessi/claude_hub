# Goal x background sub-agent results: one ownership state machine

Date: 2026-12-11
Task: 0b5679eb-44fb-4973-a7c2-6be042930da3
Base: `main@eaa8f6c73`

## Problem

A background Hub sub-agent result (`claude-hub agent run --background`, envelope
kind `subagent_result`) is delivered by the per-tab Chat inbox. Any Goal on the
same tab used a single blanket ownership gate: `api/routes/agent_stream/messages.py`
computed `goal_owns_tab` from `status in {active, blocked}` or
`dispatch_state != idle`, admitted the result only through
`_goal_turn_allows_injection`, and otherwise returned
`409 Waiting for Goal ownership to be released in Web Chat`.

That gate was written when no delivery path could join a Goal continuation. It
became wrong once an in-place Goal join existed, and it never distinguished the
two Goal owners:

- A **Hub-managed** Goal (`goal-continuation-v1`) dispatches its own turns. A
  parked result can be folded into the next continuation prompt by
  `_send_to_native` (`api/routes/agent_stream/dispatch.py`), so parking is a
  delay, not a loss.
- A **provider-native** Goal is never dispatched by the Hub. No continuation
  prompt will ever fold a parked result, so every `409` there is permanent for
  the lifetime of the Goal.

## Evidence

Audited: `messages.py` (`_submit`, `_blocked_subagent_delivery`,
`_goal_turn_allows_injection`), `api/agent_stream.py`
(`_notify_goal_turn_completed`, `observe_completion`),
`services/goal_run/{controller,native,prompts,policy}.py`,
`services/subagent_parent_notify.py`,
`services/agent_stream/runtime/{goal_protocol,input,session_state}.py`,
`api/routes/agent_stream/dispatch.py`, `services/chat_message_inbox.py`,
`frontend/src/features/chat/controllers/useChatGoal.ts` and the chat delivery
controller.

Live state was read strictly read-only (`file:...?mode=ro`), never written:

- `<runtime home>/storage.sqlite3`: 18,921 `turn_started` and 18,917
  `turn_completed` rows decoded with each stream's zlib dictionary
  (`streams.dictionary`). 855 turns were Goal continuations
  (`metadata.origin=goal`, `protocol=goal-continuation-v1`): 639 completed, 156
  cancelled, 37 failed, 22 steered-cancelled. **No Goal turn ever completed with
  `injected=True`**, so the in-place Goal join has never fired in production,
  while only 4 `turn_started` rows carried coalesced `hub_message.subagent_results`.
- `<runtime home>/goal_runs.json`: 60 Goals. Non-terminal: one Hub `paused`, two
  `provider_native` `paused`, one `provider_native` `blocked`. Every *active*
  provider-native Goal has `dispatch_state=idle` by construction
  (`services/goal_run/native.py`), so it always failed
  `_goal_turn_allows_injection` and could never receive a child result.
- `chat_messages.json`: 884 envelopes, none retained as `subagent_result`;
  parked intents are not recorded as errors, so the historical `409` count is
  not recoverable from the inbox. The Goal state machine above, not an error
  string, is the durable evidence.

## Conflict matrix

| Goal state | Old outcome | New outcome |
| --- | --- | --- |
| Hub active, live continuation, injectable | first result joins; a coalesced second result `409`s because the first injection replaced the turn metadata | any result joins the same continuation |
| Hub active, dispatch pending/dispatched, no live turn | `409` until the continuation starts | park; joins the continuation, which also folds parked results into its prompt |
| Hub active, idle, no turn lane | `409` forever | delivered as its own background turn |
| Hub blocked (needs input) | `409` forever | delivered as its own background turn; the Goal stays blocked and is never resumed or answered |
| Hub blocked (plan approval, strict review) | `409` | park (unchanged) |
| Hub active, `resume_after_turn`, waiting for the current turn | `409` (ownership) | park until the deferred continuation is dispatched (that continuation also folds the parked result into its prompt); a standalone turn would collide with it and pause the Goal as uncertain |
| Hub paused (including plan-pending) / usage- or budget-limited | delivered as an ordinary turn | unchanged: the tab is released, and a live user turn may still take an in-place join |
| Hub paused with an uncertain dispatch | `409` | park until the interrupted turn is reconciled |
| Steered plan-only / signal-recovery continuation | injectable (only the non-steered variant carries `skip_subagent_results`) | not injectable: `goal_turn_kind` keeps the read-only protocol |
| provider-native active, live turn | `409` forever | joins the live provider turn in place |
| provider-native active, no live turn | `409` forever | own background turn; the provider keeps its Goal |
| provider-native blocked / stop pending | `409` forever | park until the provider releases ownership |
| provider-native paused | delivered | unchanged |
| governed turn ends between admission and write | a new turn started, the Goal's next dispatch hit `turn is already in flight`, and the Goal was paused as `uncertain` | parked for the next continuation |

## Invariants

1. A subagent result never cancels a provider turn: no `delivery="steer"`, no
   `cancel_active_turn`, no fallback that replaces in-flight work.
2. A subagent result never writes Goal status or `dispatch_state`; only the Goal
   controller mutates them from its own turn boundaries and user operations.
3. `goal.current_turn_id` advances only from a real injected boundary
   (`steered=true, injected=true, superseded_by_turn_id`), never from a delivery
   attempt.
4. The live Goal continuation is identified by the tailer's protocol-quarantine
   flag (`_goal_protocol_turn`), not by turn metadata that an injection replaces.
5. A result never competes with the Goal's dispatch lane: pending/dispatched
   dispatch always waits for that turn.
6. A parked result is retried by the inbox probe and, for provider-adopted
   Goal turns, immediately on the turn start; no state requires an unbounded
   wait while the Goal can progress.

## Implementation

- `api/routes/agent_stream/messages.py`: replace the blanket gate with
  `_background_result_goal_block(goal, session, live_turn=...)`, which returns a
  precise park reason per Goal owner and state. `_goal_turn_allows_injection`
  now proves the live turn is a Hub continuation through
  `tailer._goal_protocol_turn` plus `goal.current_turn_id == active_turn_id`;
  `_native_goal_turn_allows_injection` admits a live provider-native Goal turn.
  `_submit` marks an admitted join with `turn_metadata["goal_join"]`.
- `services/agent_stream/runtime/input.py`: an `inject` that was admitted as a
  Goal join raises `NativeSteerUnavailable(authoritative_unaccepted=True)` when
  the turn ended first, instead of silently starting a competing turn.
- `services/subagent_parent_notify.py`: a Hub Goal join appends a one-line Goal
  protocol reminder to the provider prompt, because the injection restarts the
  turn's assistant buffer and the continuation must re-emit its trailing
  `<goal-status>` block instead of paying a protocol-repair turn.
- `api/agent_stream.py`: a provider-adopted Goal turn `TURN_STARTED` wakes the
  inbox (`note_runtime_ready`) so a parked provider-native result joins that turn
  immediately. Hub-dispatched Goal turns persist their start without notifying
  post-persist observers, so they rely on the inbox probe.
- `messages.py` also binds the transport turn-guard listener on the park path,
  so a released Goal turn wakes its waiting result instead of relying on the
  probe timer.
- Review round 1 closed three regressions in the first admission draft: a
  deferred Hub resume (`resume_after_turn`) now parks instead of racing the
  Goal's own dispatch; paused and provider-limited Hub Goals release the tab
  again (including plan-pending Goals and in-place joins of a live user turn);
  and `_goal_turn_allows_injection` rejects `goal_turn_kind` `plan_only` /
  `signal_recovery` even when a steer removed the `skip_subagent_results` flag.

## Validation

- New `backend/tests/test_goal_subagent_result_lifecycle.py` (13 cases) covers
  the conflict matrix, `_submit` admission/`goal_join`/protocol reminder, the
  runtime park, and the turn-start wake.
  `tests/test_subagent_result_injection.py` and
  `tests/test_native_goal_inbox_integration.py` stay green.
- `scripts/verify.sh all`: 9/9 PASS (`docs`, `checkout-safety`,
  `backend-format`, `backend-types`, `backend-tests`, `frontend-lint`,
  `frontend-types`, `frontend-tests`, `frontend-build`). `backend-tests` ran
  9,078 collected tests across 8 shards: 9,067 passed, 11 skipped, 0 failed.
  The run needs `FORCE_COLOR` unset in this shell: this machine exports
  `FORCE_COLOR=3`, which makes pytest colorize captured stderr and breaks six
  pre-existing `tests/test_ci_health.py` assertions (reproduced unchanged on
  clean `main@eaa8f6c73`).

## Risks

- Provider-native results delivered as their own turn are ordinary provider
  turns. The provider's Goal stays active and resumes afterwards; nothing in the
  Hub pauses or rewrites it, but a provider that treats any user message as a
  goal-steering input would see the child result as user input.
- The live evidence cannot measure how often the old gate delayed a result,
  because parked intents leave no durable error row.
- A blocked Hub Goal now receives a background turn while its own status stays
  blocked. Plan approval and strict review remain closed, but work described by
  an already-authorized child result can proceed before the user answers the
  Goal's question; the Goal is not advanced, resumed or completed by it.
- Residual, not introduced here: the superseded-injection boundary and the
  continuation completion are observed by independent post-persist tasks
  (`runtime/publication.py:219-223`). If the continuation completion were
  processed before the boundary observer, `goal.current_turn_id` would still name
  the superseded turn and `_on_turn_completed_locked`
  (`services/goal_run/controller.py:887-891`) would drop it. A correct fix needs
  observer ordering or a lock-ordering change across the provider refresh, so it
  is left as a documented gap rather than guessed at in the controller.
