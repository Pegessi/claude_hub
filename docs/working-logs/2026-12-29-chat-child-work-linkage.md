# Parent-Chat child work: one link from `task run` to the dock and the wake

## Symptom

A Chat fanned out two reviewed Workspace Tasks with
`claude-hub task run … --cwd … --no-auto-worktree --task-mode reviewed`, then
had to keep a manual `claude-hub wait-for` probe alive to learn when they
finished. The Chat's own dock showed no child work at all, and nothing woke the
Chat when the Tasks converged.

## Root cause: the Tasks carried no provenance

The Hub already has one parent-Chat child-work mechanism, and it reads exactly
one field to find a Chat's child work: `WorkspaceTask.source.tab_id`.

- `GET /api/tabs/{tab_id}/background-tasks` selects
  `task.source.tab_id == tab_id` (`api/tab_child_work.py`); the Chat dock
  (`useTabDelegatedWork` → `mergeTaskCardsIntoSubagentChips` →
  `ChatUnifiedWorkDock`) renders exactly that list, next to the Hub subagent
  rows, in one panel.
- `on_task_review_converged` → `_deliver_standalone_task_source_wakeup`
  (`services/subagent_task_lifecycle/{completion,wakeup}.py`) wakes
  `task.source.tab_id` once per `(task.id, review_cycle)` — the "task
  converged" message the Chat needs instead of polling.

Two dispatch surfaces set that field (`POST /api/tabs/{id}/dispatch-background`
and `dot delegate` in `services/dot/runtime/work.py`), and both already showed
up correctly. `claude-hub task run` / `task create` / `task start` never set it,
so the same Task record was invisible to the dock and had no wake target. A
read-only probe of the live Hub reproduced it: the Task carried
`source: null` and a live phase of `reviewing`, while
`/api/tabs/<chat>/background-tasks` and `/api/subagents?parent_tab_id=<chat>`
both returned `[]`.

`/api/subagents` was a red herring: it lists Hub subagent records
(`agent run --create-task`), never plain `task run` children. The unified
surface is the dock, which merges both record types — the Task half was simply
empty.

## Design: `source` is the single link, everything else already existed

No second panel, no second tracking rule. The fix closes the missing writer and
makes the existing reader live:

1. **Provenance at every dispatch surface.** `task create` / `task run` accept
   `--parent-tab-id`, defaulting to `$CLAUDE_HUB_TAB_ID` (the calling Chat).
   The CLI builds `source={"kind":"chat","tab_id":…}` when it knows the Chat; an
   explicit flag wins over `payload_json`, the environment fallback never
   overwrites provenance the caller stated, and `--parent-tab-id ""` dispatches
   deliberately unlinked. `task run` restates the same `source` on its start
   call, and `task start` accepts the flag too, so a Task created by any path
   can gain its parent Chat at the moment it is dispatched.
2. **First writer wins, and only for an admissible start.** `StartTaskRequest.source`
   is applied by `_adopt_task_source`
   (`services/workspace_manager/dispatching/start.py`) only when the Task has no
   `source` yet, so two Chats starting the same Task cannot steal each other's
   dock row or wake delivery. Adoption runs after the done/blocked/dependency
   checks but before the idempotent return, so a refused start leaves no row in
   the dock while an already-queued Task can still gain its parent Chat
   retroactively.
3. **One query, live phase.** `/api/tabs/{tab_id}/background-tasks` now returns
   the lifecycle phase (`phase`, `phase_reason`, `phase_reason_text`,
   `lifecycle_attention`, `phase_since`) and the worker session state
   (`session_id`, `session_status`) in the same row as the task status, so the
   dock no longer needs to re-derive state per row. `reviewing` and
   `awaiting_acceptance` are both `review` on the board, which used to render
   unfinished-looking "自动盲审中" for a delivery waiting on a person.
4. **Live revisions, no poll latency.** `services/child_work_events.py` keeps
   one monotonic revision per parent tab and compares a small digest per Task.
   The announcement hook sits in `_save_workspace_state` — the entry that
   standalone `create_task` / `delete_task` write through — so a child
   appearing in or disappearing from a Chat's dock bumps that tab immediately
   instead of waiting for the 6 s poll; `_save_state` suppresses the
   per-workspace hook and announces once after its own loop, and the
   Task-commit hook announces on commits. `GET /api/tabs/{tab_id}/child-work/events`
   (`api/tab_child_work.py`) streams those revisions as SSE
   (`hello`, `child-work`, keep-alive comments, `after_revision` for reconnect).
   Every live stream for a tab is registered, so one bump wakes all of them —
   the same Chat open in two browser tabs updates both.
   The frontend keeps ONE EventSource per tab (`useChildWorkRevision`, shared by
   the subagent list and the delegated-Task list) and re-queries both on a
   frame; polling stays as the fallback.
5. **Wake convergence unchanged.** With `source.tab_id` present, the existing
   standalone convergence wake delivers the `[Hub Task Result]` message to the
   Chat (deduplicated per review cycle), so a Chat no longer needs a
   hand-written `wait-for` probe for work it dispatched.

Prompt guidance was not touched: the link is recorded by the CLI itself, so the
runtime guidance budget (`hub_runtime_guidance_bytes` ≤ 4500) is unchanged.

## Verification

- `backend/tests/test_child_work_linkage.py` — CLI provenance for
  `create`/`run`/`start` (environment default, explicit flag, empty opt-out, and
  `payload_json` precedence), start-time adoption that never rewrites an
  existing source, the unified query returning `phase: reviewing` for a linked
  child while an unlinked Task stays invisible, revision bumps only on real
  transitions (including child deletion, and ignoring initiator Tasks), and the
  SSE stream replaying a revision the client missed while a client already at
  the current revision gets no replay.
- The two live-path follow-ups are pinned the same way:
  `test_single_workspace_write_announces_child_work_immediately` creates and
  deletes a child through `create_task` / `delete_task` (single-workspace
  writes) and asserts the tab revision bumps without a full-state save;
  `test_bulk_state_save_announces_child_work_once` counts the announcement
  calls and fails at two, proving the bulk save does not announce per
  workspace; `test_child_work_stream_wakes_every_concurrent_waiter` holds two
  live streams and asserts both receive the same transition, that closing one
  drops only its own waiter, and that the survivor still gets the next one;
  `test_stream_that_stops_after_hello_releases_its_waiter` covers the
  `hello`-only consumer. Each of these was confirmed to fail against the
  pre-fix behaviour (assert 0 == 1, a woken-only-first-waiter timeout, and
  assert 2 == 1 respectively) before being accepted.
- Wake-on-convergence itself is covered by the existing
  `test_subagent_task_lifecycle` case for a standalone Task carrying
  `source.tab_id`; this change is what makes `task run` produce that field.
- `frontend/tests/childWorkPhase.test.mjs` — every phase maps to the board status
  its labels read, `awaiting_acceptance` is the only "waiting for you" phase,
  and failure/question/vanished-owner are the only attention phases.

## Risks and limits

- The SSE stream is an accelerant, not the source of truth: a Hub that cannot
  open it (proxy buffering, older client) still converges through the existing
  6 s / 5 s polls.
- Revision announcements are in-process: a Hub restart starts revisions at 0,
  and the frontend treats `hello` as authoritative, so a stale local counter
  cannot loop.
- A Task dispatched from a Chat before this change still has no `source`; run
  `task start --parent-tab-id "$CLAUDE_HUB_TAB_ID"` on it (the only adoption
  point) to attach it retroactively.
