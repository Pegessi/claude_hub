# Working Log: Queue Feishu messages behind a busy Chat

Date: 2026-12-23
Branch: `feat/subagent-628f70d1`
Base: `f5c2b2635` (`main`)

## Goal

A Feishu message that arrives while the bound Chat is running another turn was
answered with 「Claude Hub Chat 正在处理其他消息或等待网页回答，本条消息尚未执行。」 and
then discarded. The user expectation is the opposite: the message should queue,
run automatically once the Chat is free, and the Sub-agent result that kept the
Chat busy must still reach the main Agent.

## Root cause

`api/routes/feishu_bot/message_dispatch.py` classified every `409 chat_busy`
rejection as a terminal failure: it replied the notice above, finished the batch
as `failed`, and consumed the dedup claim, so nothing re-dispatched the message.

The rejection itself is correct and must stay: `InputMixin.send_message`
(`services/agent_stream/runtime/input.py`) preempts a background wake/scheduled
turn for `origin="feishu"`, but refuses to cancel or steer a turn owned by the
user. A Sub-agent result handoff is exactly such a turn — it is delivered by the
Chat inbox as an ordinary `origin="hub_message"` turn — and cancelling it here
would silently lose the result the main Agent was meant to read. So the Feishu
ingress, not the Chat runtime, owed the queueing behaviour.

## Contract

- `TabDispatchReadiness` (`api/routes/feishu_bot/queueing.py`) is `idle`,
  `interaction` or `timeout`. `idle` is the only value that lets a claimed batch
  dispatch.
- `FeishuBotRouteBindings.wait_tab_dispatch_ready(tab_id, timeout_seconds,
  on_wait=...)` reports that readiness for the bound Chat. It polls the Chat's
  turn guard (`TailerManager.active_turn_id`) with `CHAT_QUEUE_POLL_SECONDS`
  and runs `on_wait` at most once, before the first wait that still has budget
  left, so the user learns the message is queued while it is still queued. A
  budget already spent when the Chat is busy answers `timeout` before that
  notice: posting 「本条消息已排队」 and then closing the wait at once would
  promise a queue the caller never gets.
- The active turn is classified with the single existing `_is_background_turn`
  definition: a background wake, tidy or scheduled turn reports `idle` because
  the send path already yields it to the user (`preempt_background_turn` and the
  atomic in-send fallback). Only turns the Bot must not cancel queue a message.
- A Chat whose provider question is open reports `interaction`: a Feishu turn
  can neither answer nor replace it, so waiting would hold the per-Chat FIFO for
  nothing.
- A Chat this probe cannot read reports `idle`: the dispatch attempt owns the
  accurate "Chat unavailable" answer, and the probe must never invent one.
- While a batch waits it keeps its per-Chat FIFO slot, so later messages queue
  behind it (`_MAX_TAB_QUEUE_WAITERS` still bounds the queue).
- `native_bridge_started` flips immediately before the native handoff. A
  shutdown during the queue wait therefore retires the batch as retryable
  (`ExternalDispatchRetired`) instead of burning the at-most-once claim.
- A send that loses the free-Chat race after the probe re-queues the same batch,
  bounded by `_CHAT_QUEUE_MAX_ATTEMPTS`.
- Every handoff attempt owns its latch. `_admit_batch_dispatch` clears
  `native_handoff_done` while it starts one, and the busy retry clears both
  `native_bridge_started` and `native_handoff_pending`. `_stop_superseded_answer`
  cancels the active turn only when `native_handoff_pending` is set and
  `native_handoff_done` is clear; a retry that inherited the failed attempt's
  already-set latch would cancel before its own handoff existed, so its turn
  would never be stopped and its text would be lost instead of carried.
- The queued state is never faked: `reaction_dispatch_started` fires only after
  the gate lets the batch dispatch, so a waiting message keeps the `OneSecond`
  (queued) reaction instead of the `Typing` (processing) one.
- Every terminal boundary answers with its own accurate wording — queued, wait
  exhausted (`排队等待超时`), waiting for a Web answer (no promise of a queue
  slot), Chat unavailable — and never claims the message ran or is still
  queued when it is not.

## Changes

- `api/routes/feishu_bot/queueing.py`: `TabDispatchReadiness`, plus
  `TabDispatchItem.queue_notice_sent` so one batch posts one queue notice.
- `api/routes/feishu_bot/bindings.py`: the `wait_tab_dispatch_ready`,
  `chat_queue_wait_seconds` and `chat_queue_retry_pause_seconds` bindings.
- `api/routes/feishu_bot/message_dispatch.py`: `_enter_chat_queue`,
  `_dispatch_batch_when_chat_free`, `_dispatch_batch_once`, `_notify_queued_batch`
  and the `_ChatQueueRejected` boundary reply; the batch now enters the queue
  before any quote/image work and only then trades its queued reaction for the
  processing one, and `_admit_batch_dispatch` re-arms the handoff latch per
  attempt.
- `api/routes/feishu_bot/chat_gate.py` (new): `tab_chat_gate`,
  `wait_tab_dispatch_ready` and the `ChatQueueGateBindings` mixin, with
  `CHAT_QUEUE_WAIT_SECONDS` (900 s), `CHAT_QUEUE_POLL_SECONDS` (0.5 s) and
  `CHAT_QUEUE_RETRY_PAUSE_SECONDS` (0.25 s). It is a separate module because
  `api/feishu_bot.py` already sat at the repository's 1500-line ceiling: that
  façade now only mixes the bindings in (2 changed lines).

## Evidence

- `backend/tests/test_feishu_bot_pool.py`: a busy Chat answers with the queue
  notice (and keeps the queued reaction) and then the real answer; a lost
  free-Chat race retries the same batch; a retried batch re-arms its handoff
  latch for the superseding stop; the provider-question and exhausted-wait
  boundaries answer without dispatching and without claiming a queue slot; the
  real probe waits for a user turn, ignores a background turn, reports
  `interaction`, and stays neutral for an unreadable Chat.
  `test_rejected_batch_does_not_mark_the_first_admitted_turn_as_followup` keeps
  its original job — a terminally rejected batch must not make the next message a
  `feishu_followup` — while the busy case moved to its own
  `test_busy_batch_keeps_its_queue_position_and_orders_the_followup`, and
  `test_cancellation_during_error_reply_...` was updated to the exhausted-wait
  wording.
- `backend/tests/test_feishu_channel_dispatch.py`:
  `test_chat_gate_queues_behind_user_turns_but_not_background_wakes` runs the
  real probe against the real `TailerManager` + `ProviderSession`: a
  `hub_message` turn blocks the gate (one notice) until `_end_turn`, and a
  `scheduled_task`/`yields_to_user` turn does not block it;
  `test_real_feishu_turn_parks_and_delivers_the_real_subagent_result` runs the
  reverse direction on the same real components: a real `origin=feishu` turn
  owns the guard while a finished child result goes through a real
  `delivery="inject"` send, is refused as `NativeSteerUnavailable` (what
  `messages._submit` maps to `InboxError(409)`) and parked as `waiting` by a real
  `ChatMessageInbox`, then is delivered to the transport once after `_end_turn`
  while the Feishu gate becomes eligible again.
- `backend/tests/test_chat_message_inbox.py`: a child result parks as `waiting`
  behind a Feishu-owned turn and is delivered exactly once after the turn guard
  is released; a queued message and a child result both survive a busy Chat and
  run in FIFO order.
- `backend/tests/test_feishu_bot_admission_guard.py`: the busy conflict keeps
  its "retry, do not re-pair" contract with the new wording.

## Validation

All commands ran in `~/claude_hub_worktree/subagent-628f70d1/backend`
(base `f5c2b2635`, venv restored offline with
`uv sync --frozen --extra dev --extra voice --offline`).

- `bash scripts/verify.sh backend-format` — PASS (891 files unchanged).
- `bash scripts/verify.sh backend-types` — PASS (`Success: no issues found in
  865 source files`).
- `bash scripts/verify.sh docs` — PASS, including the 1500-line ceiling that the
  `chat_gate.py` extraction respects (`api/feishu_bot.py` is 1499 lines).
- `bash scripts/verify.sh backend-tests -- tests/test_feishu_bot_pool.py
  tests/test_feishu_channel_dispatch.py tests/test_chat_message_inbox.py
  tests/test_feishu_bot_admission_guard.py tests/test_feishu_batch_admission.py
  tests/test_feishu_message_redelivery.py tests/test_feishu_post_fallback.py
  tests/test_check_ai_metrics.py` — PASS, 422 passed.
- Each new regression was checked against the pre-fix code: with the latch clear
  removed `test_a_retried_batch_owns_a_fresh_handoff_latch` fails on
  「each attempt starts with its latch released」, and with
  `reaction_dispatch_started` moved back before the gate
  `test_external_web_busy_queues_the_message_until_the_chat_turn_ends` fails on
  「the queued hint stays until the handoff」.
- `bash scripts/verify.sh backend-tests` — 9539 tests in 8 shards; seven shards
  green. Two environment/baseline failures remain, both reproduced without this
  change: `tests/test_ci_health.py` (6 nested-pytest failures, identical at base
  `f5c2b2635` in the same venv, `StopIteration` on a stderr line the plugin never
  writes) and one shard that passed all 1028 of its tests and then hung at
  interpreter shutdown (lingering socket thread), which the harness reports as
  an interruption.
- Frontend targets were not run: this worktree has no installed frontend
  dependencies, and the change touches no frontend file.

## Risks

- The queue waits for up to 900 s while the batch holds the per-Chat slot; the
  FIFO capacity response (`_MAX_TAB_QUEUE_WAITERS`) still bounds later messages.
- The probe polls instead of subscribing: it cannot replace the transport's
  single `_turn_guard_release_listener`, which the Chat inbox already owns.
- The reverse-direction integration test drives the real turn guard, transport
  and inbox, and mirrors `messages._submit`'s delivery step (`delivery="inject"`
  then `NativeSteerUnavailable` → `InboxError(409)`); `_submit`'s Goal, actor and
  `ensure_chat_runtime` preconditions are covered by `test_chat_message_routes.py`
  and are not re-run here.
- Turn classification reuses `_is_background_turn`'s evidence (tailer metadata,
  scheduled runs, inbox entries). A turn it cannot classify counts as user work
  and queues the message — slower, never lossy.
- `chat_busy` raised by Goal ownership policy is reported through the same
  queue path; the wording says the Chat is still processing another turn, which
  matches the user-visible situation but does not name the Goal.
