# 2026-12-10 — Sub-agent Time Budget: Activity Renewal, Wind-Down, Salvage and Hot Resume

## Background

`claude-hub agent run` gave every subagent turn one fixed wall-clock limit. A
caller that did not pass `--timeout` got 30 minutes; a caller that wanted more
had to guess an upper bound. Two failures followed from that:

1. **A turn that was seconds from finishing was killed.** In one production
   session a subagent had merged nine conflicting files and was running its
   final two `pytest` rounds 44 seconds before a caller-chosen 2700-second
   limit expired. The adapter cancelled the provider turn, the record stored
   `final_text = null`, and the tab was archived three seconds later because
   `keep=false`. The caller received only "No final answer within 2700
   seconds", then spent eight tool calls inspecting git worktrees and logs to
   reconstruct what had been done.
2. **A result already accepted by the parent Chat still read `queued`.**
   `ChatMessageInbox` calls its terminal observer only for terminal states
   (`completed` / `failed` / `cancelled`). While the parent Chat was actively
   running the wakeup turn, its receipt was `accepted`, which is not terminal,
   so the subagent record kept projecting `parent_notify_status = "queued"`
   until the parent's whole turn ended.

The goal was not to give every turn unlimited time — that invites stuck turns
to run forever. The goal was to make the budget follow reality: renew while a
turn is genuinely working, warn it once before the deadline, recover what it
did when the deadline still wins, and keep the Chat briefly resumable instead
of destroying it.

## Design decisions

An architecture review by the shared primary Subagent Priority tier
(`claude-hub agent run --tier primary`) examined the existing contracts
(`models/subagent.py`, `services/subagents.py`,
`services/subagent_parent_notify.py`, `api/routes/agent_stream/dispatch.py`,
`services/agent_stream/runtime/{input,manager,watchdog}.py`,
`services/chat_message_inbox.py`, `cli/commands/subagents.py`) and fixed the
following parameters and boundaries.

| # | Decision | Parameter |
| --- | --- | --- |
| 1 | Raise the implicit budget; treat any budget of 60s or more as renewable | `SUBAGENT_DEFAULT_TIMEOUT_SECONDS = 45 * 60`; `SUBAGENT_RENEWAL_MIN_BASE_SECONDS = 60.0` |
| 2 | Renew in bounded steps only while the turn proves it is working | check window `min(300s, 25% of base)`; idle grace `min(180s, 25% of base)`; step `min(600s, 50% of base)`; total extension `min(3600s, base)` |
| 3 | Pull the deadline in when the turn stops making progress | model silence `600s`; a single open tool call `1200s`; in-flight work counts as progress for at most `900s` |
| 4 | Ask the model once to wrap up before the final deadline, without cancelling the turn | lead `min(120s, 15% of base)`; only for budgets of 180s or more; exactly once per turn; delivered by a non-cancelling in-place nudge |
| 5 | Recover a bounded summary instead of an empty error | tool counters, last 8 completed tools, up to 3 in-flight tools, last 1200 chars of output, last 400 chars of reasoning, git branch/commit/dirty files; rendered into the turn error, capped at 3200 chars |
| 6 | Read the working directory with one bounded, read-only git probe | `git status --porcelain=v1 -b` (≤ 0.30s) plus `git log -1 --format=%h %s` with the remaining budget; total ≤ 0.5s; missing directory or non-git checkout skips silently |
| 7 | Keep a timed-out subagent resumable, then archive it automatically | `SUBAGENT_TIMEOUT_RETENTION_SECONDS = 30 * 60`; lease persisted as `Subagent.retain_until`; reaper archives on expiry; startup reconciliation re-arms or closes it |
| 8 | Report what the parent Chat actually did with a wakeup | read-time projection: stored `queued` plus receipt `accepted`/`completed` reports `delivered`; receipt `cancelled` reports `skipped`; receipt `failed`/`uncertain` reports `failed` |
| 9 | Keep the change disjoint from the parallel notification/UI work | no edits to `messages.py`, `chat_message_inbox.py` or `frontend/`; `dispatch_tab_chat_and_wait` gains only opt-in keyword parameters |

### Turn state machine

```
RUNNING ──renewals──▶ RUNNING (timeout_seconds grows, renewal_count grows)
   │                        │
   │                        ├── wind_down (once, in-place steer)
   │                        │      └── provider continues under "<turn-id>:winddown"
   │                        ▼
   ├── COMPLETED  (final_text set, no salvage)
   ├── TIMEOUT    (final_text null, salvage set, error carries the digest)
   ├── FAILED     (error set)
   └── CANCELLED  (caller cancelled or shutdown)
```

### Record lease state machine

```
OPEN_ACTIVE ──turn completes, keep=false──▶ CLOSING_GRACE ──▶ CLOSED
OPEN_ACTIVE ──turn times out, keep=false──▶ RETAINED (retain_until = now + 30m)
RETAINED ──agent send inside the lease──▶ OPEN_ACTIVE (lease cleared, same Chat)
RETAINED ──lease expires / backend restart──▶ CLOSED (tab archived)
```

Every transition is persisted before the turn's completion event is set, so a
caller woken by the long poll or the parent wakeup always sees the salvage
digest and the lease.

### Where the code lives

- `models/subagent.py` — the public contract: budget constants, salvage
  models, `SubagentTurn.{initial_timeout_seconds,renewal_count,wind_down_issued,salvage}`,
  `Subagent.retain_until`, `SubagentTurnResult.{timeout_seconds,renewal_count,salvage,retain_until,resume_hint}`.
- `services/subagent_timeout.py` — `TurnDeadlineController` (renewal, stall
  detection, one-shot wind-down), the wrap-up prompt, and the retention reaper.
- `services/subagent_salvage.py` — bounded event summary, the git probe, the
  rendered timeout error and the per-turn orchestration.
- `services/subagents.py` — wires the controller and salvage into `_execute`,
  applies the retention lease, accepts a resume in `send()`, and reconciles
  leases in `start()`.
- `services/agent_stream/runtime/{session_state,watchdog,input,manager}.py` —
  records live tool start times, exposes a read-only progress snapshot, and
  adds the non-cancelling `nudge_active_turn` primitive.
- `api/routes/agent_stream/dispatch.py` — the opt-in wait loop: renew, nudge
  once, follow any steered turn id, expire.
- `services/subagent_parent_notify.py` + `api/subagents.py` — the read-time
  delivery projection.
- `cli/commands/subagents.py` — 45m default, budget-aware progress notes,
  deadline that follows the server's reported budget, salvage and resume hint
  on timeout.

### Wind-down mechanics

The review first proposed reusing the user steer path
(`SessionTailer.send_message(delivery="steer")`). Measuring that path showed
why it is wrong for an automated notice: an in-place steer renames the stream
turn to `<turn-id>:winddown`, and when the provider rejects it the adapter
publishes a `failed` completion for that id, terminalizes the runtime snapshot
and clears the active turn id. The running work would then be untracked, and
the caller would see a failed turn instead of the answer it was about to
produce.

The wind-down therefore uses a dedicated, non-cancelling primitive:
`SessionTailer.nudge_active_turn(text, expected_turn_id)` under the send lock.
It:

- requires the transport to be in flight and the expected turn id to be the
  active one;
- requires the provider to support in-place steering (Claude, Codex, MASO);
- sends the notice through `transport.steer_active_turn` and returns whether
  the provider accepted it;
- never publishes a turn, never renames the turn id, and never falls back to
  cancelling the turn.

A rejected or unavailable notice is harmless: the wait loop keeps watching the
same turn, and the caller still receives the salvage summary if the deadline
wins. The notice is deliberately not shown as a user bubble in the subagent
Chat; the timeout error and the digest document that it was issued.

## Tests

Focused, deterministic, provider-free (no live Hub, no live provider):

- `backend/tests/test_subagent_timeout.py` — renewal inside the check window,
  the hard ceiling, silence not renewing, model-silence and hung-tool stalls
  pulling the deadline in, an open approval card never counting as a stall,
  one-shot wind-down, bounded wait slices, callback mirroring, and a broken
  callback never breaking the loop.
- `backend/tests/test_subagent_salvage.py` — tool pairing and failure counts,
  bounded tails, in-flight tools, the event budget, provider-specific payload
  shapes, total render bound, porcelain parsing (branch, detached HEAD, renames,
  untracked), missing/non-git directories, real `git init` snapshots, stream
  failures still producing a digest, and the timeout error carrying budget,
  digest and resume hint.
- `backend/tests/test_subagents.py` — a wind-down nudges the running turn once
  and keeps its turn id; a short budget or a refused notice never cancels early
  and the original turn ends at the deadline; a plain caller without a
  controller keeps the exact wall clock; a timeout stores the digest with
  `final_text = None` and stays resumable; an unresumed lease archives the tab;
  a lease survives a restart and closes on expiry; renewals are mirrored onto
  the record; the delivery projection reports `delivered` for an accepted
  wakeup while liveness still waits for the parent turn.
- `backend/tests/test_cli_subagents.py` — default 45m, salvage and resume hint
  on timeout, and a polling deadline that follows a renewing server budget.
- `backend/tests/test_subagent_runtime_guardrails.py` — a nudge delivers in
  place without touching turn identity, and refuses when the provider cannot
  steer or the turn id is no longer active.

## Verification

- Focused suites: `tests/test_subagents.py`, `tests/test_subagent_salvage.py`,
  `tests/test_subagent_timeout.py`, `tests/test_cli_subagents.py`,
  `tests/test_subagent_runtime_guardrails.py`,
  `tests/test_subagent_mode.py`, `tests/test_subagent_task_review_and_cap.py`,
  `tests/test_cycle3_rework_p1_regressions.py` — all pass.
- Related stream/Goal/Feishu suites (`test_agent_stream*`, `test_dot_*`,
  `test_feishu_ai_command.py`, `test_browser_goal_steer.py`) pass unchanged.
- `./scripts/verify.sh docs`, `backend-format`, `backend-types` and the full
  `./scripts/verify.sh all` gate.

## Risks and open items

- Effective budgets grow only for turns that emit real progress; a turn that
  is silently waiting on an external service still ends at its initial budget.
  The stall detector shortens that wait, but cannot distinguish "waiting on a
  slow network call" from "stuck", so it deliberately waits for the longer
  thresholds before acting.
- Wind-down depends on the provider accepting an in-place nudge. Cursor,
  TraeX and Antigravity do not support in-place steering; they rely on the
  salvage digest. A model may also ignore the notice and keep working, which
  is why the hard deadline and the stall detector remain authoritative.
- The wind-down notice is not recorded in the Chat timeline, by design: it is
  server guidance, not a user turn. Its effect is visible only through
  `wind_down_issued` on the result and the wrap-up answer the model sends.
- The delivery projection reads the live inbox receipt. After a backend
  restart the receipt is still persisted in `chat_messages.json`, so the
  projection remains correct; the durable turn status is still advanced only
  by the terminal observer.
