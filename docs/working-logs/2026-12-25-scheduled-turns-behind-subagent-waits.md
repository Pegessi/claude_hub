# Scheduled Chat turns blocked behind sub-agent waits

## Symptom

A Chat that runs providers with background Sub-agents (the reported one is a Dot
Chat bound to Feishu) stopped honouring its `chat_turn` / `wait-for` /
`schedule` timers. Occurrences were recorded as `skipped` with
`superseded by a newer occurrence of this schedule`, so a timer that fired every
few minutes produced no turn for hours, while the Chat itself looked idle.

## Evidence

`~/.claude_hub/storage.sqlite3` (`scheduled_task_runs`) held 955 occurrences:
674 completed, 155 `probe_skipped`, 89 skipped because a newer occurrence
superseded them, 16 failed on real turn failures, 15 cancelled with the backend
runtime, and only 3 `waiting` — all three on archived Chats. So the runs were
not stuck in `waiting`; they were admitted, parked, and then superseded by their
own next occurrence before the park cleared.

Two independent parks produced that pattern.

### 1. A provider turn that only waits on native children still holds the guard

`MasoHttpSession` treats one Hub turn as one whole agent tree: the root
`agent_end` sets `_tree_end`, the reachable children stay in `_active_agents`,
and `TURN_COMPLETED` is only emitted once `hub_tree_settled`
(`services/agent_stream/maso_stream.py`) sees the tree quiet. So
`ProviderSession.turn_in_flight` stays `True` for as long as the children run,
even though the root reply already finished and the composer shows
`Waiting on N sub-agent(s)`.

Every due `chat_turn` / `wait-for` / `schedule` therefore hit
`api/routes/agent_stream/messages.py` `_submit`:

```python
if not injectable and await manager.turn_in_flight(session):
    raise InboxError(409, "Waiting for the current Chat turn")
```

The occurrence parked, and the next occurrence of the same timer superseded it
before the tree settled. That is the reported failure: the schedule did not
fail, it never got the turn lane.

### 2. A parked head fenced off the result that would release it

`ChatMessageInbox.pump` retries the tab FIFO head and returns as soon as it
parks. Only the Goal-ownership reason was special-cased: if the head waited for
Goal ownership, a finished child result behind it was probed first, because that
result is what resumes the Goal. A *scheduled* head parked for any other reason
— `waiting for the active Goal` from the scheduler preparation, or a transport
reason — returned immediately, so a result queued behind it was never probed.
The Goal therefore stayed parked on `waiting_subagents` while the only message
that could wake it sat `queued` behind the timer.

## Change

### The idle-root next-turn boundary

- `MasoHttpSession.idle_root_waiting_on_subagents` (`services/agent_stream/maso_http.py`)
  is the single predicate for that state: the guard is held, the root reply
  ended (`_tree_end`), at least one non-maintenance child is still active, no
  confirmation card is open, no POST is in flight, delivery is not uncertain,
  the stream generation is healthy and the reader task is alive.
- `ProviderSession.idle_root_waiting_on_subagents` defaults to `False`, so every
  other provider (whose turn unit really is the turn) keeps the old park.
- `TailerManager.idle_root_waiting_on_subagents` exposes the transport probe to
  the route layer.
- `api/routes/agent_stream/messages._submit`: a due item with
  `scheduled_run_id` is admitted when that probe is true, with
  `delivery="next_turn"`; every other message still gets
  `InboxError(409, "Waiting for the current Chat turn")`.
- `services/agent_stream/runtime/input.py`: the new `next_turn` delivery mode
  re-checks the boundary immediately before the write, closes the superseded
  turn as `completed` with `{steered, open_tree, subagents_running,
  superseded_by_turn_id}`, resets the watchdog/output slate for the new turn and
  delivers through `steer_active_turn` (MASO posts the queued root message with
  `send_timing: "next_turn"`). If the tree refuses that next turn it raises
  `NativeSteerUnavailable` so the timer parks; it must never fall into the steer
  path's `cancel_active_turn` fallback, which would abort children the timer does
  not own.

`steered` stays in the payload on purpose: `chat_message_inbox.completed` must
not read the boundary as a release (`note_runtime_ready`), the Goal controller
must not close the step (`services/goal_run/controller.on_turn_completed`), the
runtime must not clear MASO approval cards (`runtime/publication.py`), and the
frontend keeps the turn's open sub-threads attached to the continuation.

### The inbox head-of-line fix

- `services/chat_message_inbox._subagent_result_behind`: a head that is either
  Goal-ownership-parked or a scheduled occurrence yields when a
  `subagent_result`/`subagent_advisory` with a higher sequence is queued behind
  it. `pump` uses it in head selection (`parked_by_other_owner`) and in both
  park paths (`scheduled_prepare` rejection and the `_submit` exception path),
  so one pass can deliver the result that releases the head.

Deliberately unchanged: a Goal with `status=active` (even with an idle dispatch
lane) still owns the Chat for scheduled and manual turns
(`_prepare_scheduled_intent`, `api/routes/agent_stream/messages.py`, the manual
dispatch route), archived targets, open provider questions and a Feishu batch
that is still queued, preparing or dispatching (`feishu_dispatch_in_progress`)
still park, and ordinary messages keep strict FIFO order among themselves.

## Review rework

Review round 1 rejected the first commit for two reasons, both addressed here:

- **P0** — the real blocker was the MASO idle-root state above, not the Feishu
  gate. Implemented as the `next_turn` boundary with real-transport tests.
- **P1** — narrowing `feishu_dispatch_in_progress` to
  `reaction_dispatch_started and not reaction_finished` was a regression: a
  reserved batch still legalises its FIFO slot during the 1-5 s coalescing
  window and the 0.5 s `CHAT_QUEUE_POLL_SECONDS` wake window, so a scheduled turn
  could start and then be preempted and cancelled, permanently losing a one-shot
  `wait-for`/`--delay` timer. `api/feishu_bot.py` and its two contract tests in
  `backend/tests/test_feishu_channel_dispatch.py` are back at the pre-fix
  baseline.
- **P2** — the duplicated assertions are gone with that revert; the scheduling
  contract tests now install the real `inbox.scheduled_prepare`
  (`_prepare_scheduled_intent`) and cover a `subagent_result` arriving in the
  middle of the scheduled turn (parked, then delivered and resumed).

## Review rework 2

Review round 2 accepted the inbox head-of-line fix and the idle-root probe but
found the core goal still unmet for three delivery shapes, plus two state-machine
defects and one probe gap. All six were real:

- **P0 — Feishu-originated turns.** A Feishu batch that started the tree keeps
  `queue.active` for the whole tree, so `feishu_dispatch_in_progress` stayed true
  and every timer parked at the gate (`scheduling/chat_runs.py`,
  `api/routes/agent_stream/messages.py`) before the idle-root check was ever
  reached. `api/feishu_bot.feishu_turn_holds_chat` now separates *"a batch is
  coalescing, queued, not yet dispatched, or still answering"* (always holds the
  lane) from *"the batch's own turn already delivered its root reply"* (releases
  it). The boundary read is threaded into both call sites. The boundary
  `TURN_COMPLETED` also carries `assistant_text`/`final_text` now, so
  `dispatch_tab_chat_and_wait` resolves instead of raising *"Chat turn completed
  without assistant text"* and `DotService.sync_journal` keeps the reply.
- **P0 — inbox-originated turns.** Everything sent through `ChatMessageInbox`
  stays `accepted` until `hub_tree_settled`, and `pump` returned at
  `elif has_accepted: return`, so a second due timer never got probed.
  `ChatMessageInbox.scheduled_boundary_open` (wired to
  `_ScheduledChatRunsMixin._scheduled_idle_root_boundary`) lets `pump` probe a due
  scheduled head across `has_accepted`; ordinary messages still park.
- **P0 — child-killing preemption.** After the takeover the lane belongs to a
  background turn while the earlier turn's native children run, so a Feishu
  message, a Web steer, a Dot yield or a background preempt could reach
  `cancel_active_turn()` → `POST /control` + `/exit` and abort them all. The new
  `MasoHttpSession.native_children_running` (`ProviderSession` default `False`,
  `TailerManager.native_children_running`) is checked by
  `runtime/input.py`'s steer/Feishu branch and steer fallback,
  `dispatch.yield_dot_turn` and `dispatch.preempt_background_turn`: they queue on
  the open tree when the transport supports it and park otherwise, never cancel.
- **P1 — Steer-First.** `delivery="next_turn"` published `TURN_COMPLETED` and
  `TURN_STARTED` before the provider write, so a race or a refusal after those
  awaits orphaned the live tree. It now uses the same Steer-First block as
  `delivery="inject"`: write first, re-assert the boundary from the provider's own
  admission check immediately before the POST (via
  `next_turn_boundary_intact`, the part of the probe a queued write of ours cannot
  change), publish nothing on refusal, and clear `_submission_outcome_uncertain`
  for an authoritative pre-POST non-delivery.
- **P1 — boundary text and trackers.** The takeover completion carried no
  `assistant_text`/`final_text`, and `_reset_turn_watchdog_state()` wiped
  `_active_subagent_threads`, the active tool-call trackers and
  `_provider_retry_until` while the children were still running.
  `watchdog._reset_successor_turn_state()` resets only the answer slate and the
  clocks (`time.monotonic()`), and the superseded turn's reply is captured before
  the write.
- **P2 — reconnect window.** `idle_root_waiting_on_subagents` now also requires
  `not self._reconnecting_stream`.

## Review rework 3

Review round 3 identified five concurrency edge defects, all fixed with
real-component regression coverage:

- **P0 — open-tree Steer-First and `NativeSteerUnavailable` HTTP mapping.**
  In `runtime/input.py`, Web steering while `_native_children_running()` is true
  now runs through the Steer-First block (writing before publishing any turn
  boundary, passing images, cleaning up unpublished previews on failure, never
  tagging `"injected": True`, and never clearing `_active_turn_id` or calling
  `cancel_active_turn` on rejection). Feishu sends under
  `_native_children_running()` fail fast before any turn boundary with
  `NativeSteerUnavailable(authoritative_unaccepted=True)`. `dispatch.map_send_exception`
  now maps `NativeSteerUnavailable` to HTTP `409` with
  `X-Claude-Hub-Error-Reason: chat_busy`, so raced Feishu sends queue and retry
  instead of dropping. `retirement.cancel_turn` also accepts
  `transport._quarantined_turn_id` when a Steer-First POST becomes uncertain.
- **P0 — Feishu queue gate after scheduled takeover.** `chat_gate.tab_chat_gate`
  now checks `_native_children_hold_the_turn(session, manager)` for background
  turns and returns `(True, None)` busy, preventing Feishu from bypassing its
  queue gate and steering mid-turn into an actively streaming scheduled root.
  `MasoHttpSession.native_children_running` also stays true while `_tree_end`
  is pending settlement, so courtesy preemption cannot abort an already-finished
  scheduled tree during MASO's brief quiescence confirmation window.
- **P1 — `feishu_turn_holds_chat` coalesced batches and pre-handoff/retry races.**
  Replaced the `reaction_dispatch_started` check (set only on `batch[0]`, before
  preparation/attachments, and retained across `chat_busy` retries) with
  completed native handoff checks across all non-cancelled active items
  (`native_bridge_started`, `native_handoff_pending`,
  `native_handoff_done.is_set()`, `not reaction_finished.is_set()`), clearing
  `native_handoff_pending` on admission failure and aligning `active_turn_id`
  with the batch leader when available.
- **P1 — scheduled head starvation behind waiting `subagent_result`.**
  Narrowed `ChatMessageInbox.pump` so on an open idle-root boundary
  (`has_accepted and boundary_open`) the due scheduled head is probed first and
  yields to a waiting `subagent_result` only if the head itself parks (with an
  unconditional return if `sub_idx is None`).
- **P2 — `TailerManager` guards and stale comment.** Added
  `self.session_is_current(session)` to `idle_root_waiting_on_subagents` and
  `native_children_running`, added tailer `_blocking_approval_call_ids` /
  `has_pending_question()` guards to `idle_root_waiting_on_subagents`, and
  removed the stale comment on `runtime/input.py`'s fresh-turn `else:` branch.

## Tests

- `tests/test_maso_http.py::test_idle_root_waiting_on_subagents_tracks_the_open_tree`
  — real transport: true after the root reply with a live child, false while a
  confirmation card is open, false again once the tree settles.
- `tests/test_maso_http.py::test_next_turn_delivery_parks_while_the_root_still_owns_the_turn`
  — real transport: `delivery="next_turn"` raises `NativeSteerUnavailable` while
  the root is active, posts nothing and never hits `/control`.
- `tests/test_maso_http.py::test_scheduled_next_turn_takes_an_idle_root_and_keeps_native_children`
  — real transport end to end: the new root is queued on the same stream, no
  abort is issued, the old turn closes as a completed steered/open-tree
  boundary, the child keeps its lifecycle events and the tree settles the
  scheduled turn with the timer's own answer.
- `tests/test_goal_subagent_result_lifecycle.py::test_scheduled_turn_fires_while_goal_waits_on_subagents_and_result_still_resumes`
  — real `GoalRunController` + real `ChatMessageInbox` + real
  `_prepare_scheduled_intent` and `_submit`: the due occurrence runs while the
  Goal is parked on `WAITING_SUBAGENTS`, a result arriving during that turn
  parks, and the result then resumes the Goal.
- `tests/test_goal_subagent_result_lifecycle.py::test_scheduled_submit_takes_the_idle_root_boundary_only`
  — the boundary admits only a due timer (`delivery="next_turn"`); an ordinary
  message keeps the 409 reason.
- `tests/test_goal_subagent_result_lifecycle.py::test_parked_scheduled_head_yields_to_a_result_that_joins_the_live_goal_turn`
  — a parked scheduled head no longer fences off the result that joins the live
  Goal turn, and the occurrence runs afterwards.
- `tests/test_maso_http.py::test_children_after_a_scheduled_takeover_are_never_aborted`
  — real transport: after a takeover, a Feishu message and a Web steer queue on
  the tree (one parks with `NativeSteerUnavailable` when the transport cannot
  queue) and no `/control` or `/exit` is ever posted; the child and its
  sub-thread stay live.
- `tests/test_maso_http.py::test_next_turn_takeover_publishes_nothing_when_the_boundary_closes`
  — real transport: a confirmation card that opens between the caller's re-check
  and the POST makes the write refuse with `NativeSteerUnavailable`, publishes no
  turn-2 event, keeps the tree guard, leaves `_submission_outcome_uncertain`
  false, and the timer succeeds once the card is answered.
- `tests/test_chat_message_inbox.py::test_due_scheduled_head_passes_an_accepted_turn_only_on_an_open_boundary`
  — a due occurrence behind an `accepted` turn is submitted once
  `scheduled_boundary_open` reports the tree boundary, and an ordinary message
  never is.
- `tests/test_feishu_channel_dispatch.py::test_feishu_turn_holds_chat_until_its_own_turn_crosses_the_boundary`
  and `::test_scheduled_turn_shares_a_feishu_turn_that_waits_on_its_children`
  — the Feishu gate releases only a dispatched batch on the boundary, and the real
  `_prepare_scheduled_intent` plus `_submit` reach the runtime instead of parking.
- `tests/test_agent_stream_preemption.py`
  — `yield_dot_turn` and `preempt_background_turn` keep a tree with native
  children, still preempt an ordinary background turn, and stay conservative when
  the probe raises.

## Risks

- Children that keep emitting lifecycle records after the boundary are stamped
  with the scheduled turn id: the tree is still one provider turn, so its status
  events follow the Hub turn that is active. This is the same attribution the
  existing in-place injection path already uses.
- The superseded turn is closed as `completed` (not `cancelled`) on purpose, so
  consumers that key off `status` see a finished root reply. Its `steered`
  payload keeps release, Goal and approval semantics from treating it as a turn
  end.
- A refusal after the boundary was published (the tree settles in the
  microseconds between the re-check and the POST) surfaces as one failed
  scheduled turn and parks the timer for the next boundary; it never cancels the
  tree.
- `waiting_reason` for a parked scheduled occurrence can be stale after the
  release; `pump` re-submits the waiting head on every pass, so the stale label
  is display-only until that pass.
- The boundary reply text is read before the queued write, so a provider delta
  that arrives in the microseconds between the write and the boundary publication
  is attributed to the superseded turn. The same window exists for the in-place
  injection path that already shipped.
- A second due timer admitted on the same boundary queues behind the first
  (`_awaiting_message_id` closes the probe until MASO accepts the message); it is
  retried on the next pump pass, never cancelled.
- Child lifecycle events that arrive after the boundary are stamped with the
  successor turn: one provider turn produces one Hub turn stream.
- A user message that arrives while the tree only waits on its children no longer
  aborts it. A Feishu message joins the dispatcher's own queue and retries until
  the tree is free, a Web steer steers in place, and a Web *new turn* gets the
  existing `409 chat_busy` answer the composer already handles. Killing the
  children to make room would have been the alternative.
