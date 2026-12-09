# Background sub-agent results: lossless in-turn injection and fused UI

Date: 2026-12-10
Task: 17fe9377-9136-4103-9fcf-3e8fa1be2481

## Problem

A background Hub sub-agent finished its turn and its result reached the parent
Chat through the inbox wakeup path. Two things made that feel wrong:

1. Delay. `notify_grace_seconds` was a fixed 2.0 s sleep, a busy parent refused
   the delivery with `InboxError(409, "Waiting for the current Chat turn")`, and
   the next attempt could only arrive on the coordinator's 3.0 s redrain pass.
2. Presentation. The composer listed pending receipts as a bare
   `<ul><li>… · queued</li></ul>`, and the delivered turn replayed as a right-side
   user bubble whose text started with the `[Hub Sub-agent Result]` provider
   prompt.

## Boundary contract (reviewed before implementation)

A design review was run through the shared primary sub-agent tier before the
state machine was written. Its decisions, and the ones kept deliberately
narrower, are:

- **Turn model — steered continuation chain.** An accepted injection is the
  existing steer boundary: the superseded turn closes with
  `status="cancelled"`, `steered=True`, `injected=True`, and
  `superseded_by_turn_id=<new turn>`, `_run_epoch` advances, adapter turn state
  migrates, and the new turn starts. Providers persist a real user row (Claude
  stdin, Codex `turn/steer`, MASO next turn), so a Hub turn boundary must exist
  for the record to belong to; injecting invisibly would desynchronise
  `turn_index` from the provider transcript.
- **Steer-First ordering.** The provider write happens *before* any Hub event is
  published. If the provider rejects (`steer_active_turn() -> False`) or the
  guard is unavailable, the call raises `NativeSteerUnavailable` and publishes
  zero events; `_active_turn_id`, `_run_epoch` and adapter state stay on the
  old turn. Nothing on this path may call `cancel_active_turn` /
  `_cancel_active_turn_locked`.
- **Never cancel.** Providers that cannot steer in place (Cursor, Antigravity,
  TraeX) and turns parked on an approval, question or MASO confirmation always
  take the turn-end handoff. `can_inject_active_turn_in_place()` additionally
  rejects `_blocking_approval_call_ids`, `has_pending_question()` and
  `_pending_confirmations`, because those turns still produce records and own
  the next input slot.
- **Goal ownership gate.** An active or blocked Goal still refuses delivery:
  folding a `hub_message` turn into a Goal continuation would close
  `goal.current_turn_id` with a boundary the Goal controller ignores and clear
  the Goal protocol sanitizer. Goal continuations already absorb waiting child
  results through `peek_subagent_context_for_steer(user_steered=False)`.
- **At-most-once.** `submission_started` is armed immediately before the
  provider write. A pre-write rejection is authoritative non-execution, so the
  fence is reopened and the intent is retried once at the boundary; a post-write
  uncertain ACK keeps the fence and parks as `uncertain` with no replay.

## Implementation

Backend

- `runtime/values.py`: `NativeSteerUnavailable` carries
  `authoritative_unaccepted`.
- `runtime/input.py`: `can_inject_active_turn_in_place()` plus the
  `delivery == "inject"` branch, Steer-First write, accepted-only publish, and
  `injected`/`superseded_by_turn_id` on the boundary payload. The provider
  submission step returns early once the input was already accepted.
- `api/routes/agent_stream/messages.py`: a cheap injectability pre-flight,
  `delivery="inject"` for `subagent_result`, Goal gate unchanged, prompt bodies
  stripped from the published metadata, and `NativeSteerUnavailable` mapped to a
  retriable `InboxError(409)`.
- `services/chat_message_inbox.py`: `note_runtime_ready`, a per-tab readiness
  sequence, bounded `0.1 → 1.6 s` probes capped by `redrain_seconds`, fence
  reopening on `unaccepted`, and `subagent_results[]` for single-child
  envelopes.
- `services/agent_stream/providers/session.py`: a synchronous turn-guard
  release listener fired from `_end_turn` (which every terminal path,
  including cancel and `acknowledge_turn_complete`, reaches).
- `services/subagent_parent_notify.py` / `services/subagents.py`: the grace
  window is skipped when the parent is idle and capped at 0.25 s when busy; the
  wakeup carries `status`/`provider`/`model`/`summary`; and edit-resend refuses
  a folded child-result turn.

Frontend

- `timeline/eventValues.ts`: parses `hub_message.subagent_results[]`, exposes
  `isSubagentDeliveryTurn` / `subagentDeliveryHeading` /
  `subagentDeliveryBody`, which strips the wakeup header, sibling-status block
  and closing instruction from the provider prompt.
- `components/ChatSubagentDeliveryCard.vue`: one compact system card per folded
  result (name, status badge, provider/model, summary, one-click full result,
  optional drawer jump).
- `components/ChatTurn.vue`: renders that card instead of the user bubble and
  refuses edit-resend for it.
- `components/ChatMessageInbox.vue` + `presentation/chatMessageInbox.ts`: titled
  delivery pills with breathing dot, `Delivering to active turn…` /
  `Ready · delivers after current step` wording, inline expansion and a drawer
  action, keeping the existing retry/error banner.
- `components/ChatSubagentWaitingFooter.vue`: same pill shape and wording for a
  pending delivery.

## Validation

- `./scripts/verify.sh all` (9/9). See the task report for the recorded output.
- `backend/tests/test_subagent_result_injection.py`: accepted injection (no
  cancel, boundary payload, no duplicate provider write), rejected injection
  (zero events, unchanged turn/epoch, never cancel), non-steerable and
  question-parked turns, fence reopening plus exactly-once retry, uncertain
  write never replayed, and the turn-guard listener.
- `frontend/tests/chatHubMessage.test.mjs`: provenance parsing, protocol-body
  stripping, delivery wording, inbox pill rendering/interaction, and the
  ChatTurn card wiring.

## Risks

- The accepted-but-provider-turn-already-finished window is closed by each
  provider's own re-check (`_turn_in_flight`, `expectedTurnId`, MASO generation)
  rather than by a Hub-side valve; a hypothetical hollow turn would fall to the
  existing 60 s accepted-turn reconciliation.
- Goal turns keep the pre-existing ownership gate: their child results arrive at
  the Goal continuation boundary, not mid-turn.
