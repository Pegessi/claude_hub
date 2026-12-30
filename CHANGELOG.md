# Changelog

> Each entry corresponds to a merge or significant commit on `main`.
> Reaching `main` is what releases a change, so every entry below is released;
> add new ones at the top of **Released**.
> For detailed bug analysis, see `docs/working-logs/` and `WORKLOG.md`.

## Released

### fix(ci): restore green GitHub Actions CI across `mypy`, `pytest`, and `browser-mocks`

- **Mypy optional `voice` extra (`backend/pyproject.toml`, `backend/claude_hub/services/voice/profiles.py`)**: add `"numpy"` / `"numpy.*"` to the existing optional-voice `[[tool.mypy.overrides]]` block alongside `sherpa_onnx` / `pypinyin` so CI runs installed with `--extra dev` (without `--extra voice`) pass full strict type checking without lowering mypy strictness, and wrap `apply_wsola_pace()`'s return value in `bytes(...)` (`profiles.py:317`) to eliminate `[no-any-return]`.
- **Backend pytest without `voice` extra & runtime bug fixes (`backend/tests/test_voice_*.py`, `claude_pretool_bash_hook.py`, `scripts/verify.sh`, `backend/tests/test_cli.py`, `backend/tests/test_verify_entrypoint.py`)**:
  - Remove top-level `import numpy as np` across 6 voice test files and remove module-level `pytest.importorskip("numpy")` from `test_voice_mode.py` / `test_voice_input.py` (which silently skipped 53+ pure-Python voice tests), replacing static PCM literals with stdlib `struct` / `bytes` and guarding only numpy-dependent tests/fixtures with `pytest.importorskip("numpy")`.
  - Fix a production `sys.path` shadowing bug in `backend/claude_hub/services/agent_stream/providers/claude_pretool_bash_hook.py`: running the PreToolUse hook directly placed `providers/` on `sys.path[0]`, causing sibling `providers/cursor_sdk.py` to shadow the installed PyPI `cursor-sdk` package (`test_claude_pretool_bash_hook_tiered_sleep_behavior`), and fix leaked `sleep 600` grandchildren in `backend/tests/test_probe_schedule_and_wait_for.py` (`set -m` + process-group termination) so serial CI (`shards=1`) cleans up its runtime without `runtime_still_in_use`.
  - Unset ambient `CLAUDE_HUB_TAB_ID` in `scripts/verify.sh` (`backend_tool_command` and `run_backend_pytest`), `test_task_create_body`, and `test_task_start_omits_none` (`backend/tests/test_cli.py`), with regression coverage in `backend/tests/test_verify_entrypoint.py`.
  - Add teardown cleanup fixtures to `test_workspace_consolidation_and_search.py`, `test_search_ranking_and_performance.py`, and `test_child_work_linkage.py` so mock `ttyd_manager.processes` entries (`tab-worker` -> `claude-hub-tab-work`) never leak into `test_workspaces.py` under serial CI execution (`shards=1`).
- **Browser mocked UI acceptance (`frontend/src/features/chat/components/ChatSubagentRow.vue`, `frontend/tests/chat_mock_routes.py`, 17 `frontend/tests/browser_*.py`)**:
  - Restore accidentally dropped `:data-testid="`subagent-row-${chip.key}`"` and `:data-kind="chip.kind"` attributes on `ChatSubagentRow.vue`.
  - Add shared `frontend/tests/chat_mock_routes.py` (registered in `scripts/verify.sh` `python_tools` for Black/isort/mypy) providing ambient Chat SPA mock responses (`/api/workspaces/board-overview`, `/api/tabs/<id>/background-tasks`, `/api/tabs/<id>/efficiency`, `/api/tabs/<id>/child-work/events` SSE), `empty_token_usage()`, and `recent_iso_utc()` for 48h hot-window sidebar fixtures.
  - Update the 17 failing browser runners for current UI contracts without relaxing assertions: add ambient/token-usage/task-events mocks, expand collapsed `WorkspaceAgentStatus` toggle, align `ChatUnifiedWorkDock` pill copy (`1 运行中` / `Subagents (2)`), `EnvPresetSelect` testid, `CrossReviewDialog` 4-pillar labels + deterministic `getAnimations()` settlement wait for the 220ms mobile bottom-sheet transition, backward conversation paging query in `browser_feishu_provenance.py`, and second manual tab fixture for `SessionCreator`'s `manualTabs`-scoped `cwdChoices` in `browser_chat_composer.py`.

### feat(workspace,cli,dot): auto-accept blind-review passes unless human decision or unmerged worktree is pending

- Add `auto_accept_on_pass: Optional[bool] = None` across `WorkspaceTask`, `WorkspaceTaskCreate`, `WorkspaceTaskUpdate`, `SubagentCreate`, `DelegateRequest`, frontend task types, and CLI creation/update surfaces (`--auto-accept / --require-acceptance` on `claude-hub task create`, `task run`, `task update`, `agent run --create-task`, and `dot delegate`), plus structured `requires_human_decision: bool = False` on `AgentReport` / `AgentReportCreate` (`claude-hub session report --requires-decision` and `<task-review>` JSON parsing in `services/workspace_manager/subagent_review.py`).
- Implement the shared predicate `evaluate_auto_accept_reviewed_task` / `should_auto_accept_reviewed_task` and `worktree_has_unmerged_commits` in `backend/claude_hub/services/workspace_manager/readonly_completion.py` (with `closed_reason="auto_accepted_on_review_pass"` and `task_transitions` causes `auto_accept_review_pass` / `sweep_acceptance`):
  - `--require-acceptance` (`auto_accept_on_pass=False`) always holds the task in `review` (`awaiting_acceptance`) for human acceptance.
  - `--auto-accept` (`auto_accept_on_pass=True`) auto-accepts clean `review_passed` tasks unless blocked, `needs_input`, `requires_human_decision`/`requires_human_judgment`, liveness attention, or an open question/approval card is active.
  - Default policy (`auto_accept_on_pass is None`) auto-accepts and closes `review_passed` tasks (and `triage_diagnose` completions) to `DONE` while releasing/archiving ephemeral sessions cleanly when there is no failure/blocker/human-decision hold and no unmerged or dirty local git worktree (`worktree_path` ahead of the workspace's default branch stays in `awaiting_acceptance` so unmerged feature branches are never prematurely closed).
- Preserve convergence notifications on auto-accept: parent Chat wakeups (`services/subagent_task_lifecycle/predicates.py`, `wakeup.py`) and Dot projections (`services/dot/runtime/common.py`, `obligations.py`, `work.py`, `prompts.py`) deliver the completion summary labeled `Status: done (auto-accepted)` without `pending_approval`, and `obligations.py` never adds auto-accepted `DONE` tasks to `attention_reminders.json`.
- Add `POST /api/workspaces/tasks/sweep-acceptance` (`api/workspaces.py`) and `claude-hub task sweep-acceptance [--workspace-id WS] [--dry-run]` (`cli/task_commands/lifecycle.py`) reusing the exact same predicate to inspect (`auto_accept` vs `keep_for_human: <reason>`) or close eligible `awaiting_acceptance` backlog tasks, and surface `requires_human_decision` / `auto_accepted_on_review_pass` labels in the workspace UI (`TaskReports.vue`, `triageProModel.ts`).
- Cover all policies, worktree merge checks, parent Chat / Dot convergence wakeups, blind-review `<task-review>` flags, CLI flags, and backlog sweep in `backend/tests/test_auto_accept_on_review_pass.py` and `frontend/tests/triageProModel.test.mjs`.

### feat(cli,search): add `claude-hub search` CLI and remove legacy `evo_topic` bypass hooks

- Expose Claude Hub's existing fast SQLite/in-memory global search (`GET /api/search`) as a top-level `claude-hub search QUERY` command (`backend/claude_hub/cli/commands/search.py`, registered in `backend/claude_hub/cli/main.py` with `HubClient.search` in `backend/claude_hub/cli/client.py`), supporting `--scope [all|chats|tasks|links]`, `-w`/`--workspace`/`--workspace-id`, `--include-archived`/`--no-archived`, `--hot-hours`, `-n`/`--limit` (`1..100`, default `15`), raw `--json` passthrough, and a compact secret-masked human/Agent digest with actionable `claude-hub tab history <id>` and `claude-hub task status <id> --brief` hints.
- Add a concise on-demand `claude-hub search "<term>"` pointer to `HUB_RUNTIME_GUIDANCE` and `SUBAGENT_HUB_RUNTIME_GUIDANCE` (`backend/claude_hub/services/agent_stream/providers/guidance.py`) while keeping both guidance blocks strictly within `context_budget.json` UTF-8 byte ceilings (`4466 <= 4500` and `3894 <= 4200`).
- Remove the redundant dual-track `backend/claude_hub/services/evo_topic.py` external script bypass and all Turn-1 / Task-assignment / Dot attention subprocess hooks across `agent_stream/providers/session.py`, `workspace_manager/` (`_base.py`, `prompts/assignment.py`, `dispatching/delivery.py`, `dispatching/queue.py`), and `dot/` (`context.py`, `runtime/obligations.py`, `runtime/session.py`) while preserving `"active_topics": []` in the attention snapshot schema for backward compatibility.
- Add CLI unit and real `/api/search` router integration tests in `backend/tests/test_cli_search.py`, update `backend/tests/test_cli.py`, `backend/tests/test_attention_topic_sleep_evolution.py`, and `backend/tests/test_subagent_task_lifecycle.py`.

### feat(cursor,agent-stream): add opt-in official Cursor Python SDK bridge transport (`cursor-sdk==1.7.0`)

- Lock `cursor-sdk==1.7.0` in `backend/pyproject.toml` and `backend/uv.lock`, and implement the opt-in `CursorSdkSession` (`backend/claude_hub/services/agent_stream/providers/cursor_sdk.py` and `cursor_sdk_helpers.py`) plus `CursorSdkNativeSession` (`backend/claude_hub/services/agent_stream/native.py`). Default Cursor Chat transport remains `CursorNativeSession` (`agent acp`); `CursorSdkNativeSession` is selected only when `session.cursor_transport == "sdk"`, `CLAUDE_HUB_CURSOR_TRANSPORT=sdk`, `CURSOR_TRANSPORT=sdk`, or `CLAUDE_HUB_CURSOR_SDK_TRANSPORT=1`.
- Launch the bundled `cursor-sdk-bridge` via `AsyncClient.launch_bridge(workspace=..., state_root=..., local=LocalAgentOptions(cwd=..., store=LocalAgentStoreConfig(type="jsonl", root_dir=str(state_root))))` using a per-session isolated `state_root` (`<runtime_home>/cursor-sdk/<session_id>/state` or `<CURSOR_SDK_STATE_ROOT>/<session_id>/state`), supply `DEFAULT_CURSOR_SDK_MODEL = "default"` when `CURSOR_MODEL` is unset, pass per-session `GROK_BUILD_API_KEY` / `CURSOR_API_KEY` on `AgentOptions` for both `AsyncAgent.create` and `AsyncAgent.resume`, enforce `_required_conversation_id` resume fencing while refusing to reinterpret legacy ACP `~/.cursor/acp-sessions/<sid>/store.db` IDs, and send turns with native base64 `SDKImage.from_data(...)` attachments and per-turn model/mode `SendOptions`.
- Normalize high-level SDK `run.stream()` messages (`system`, `thinking`, `assistant`, `tool_call`, `task` with `run_id`/`status`/`text`, `status`, `summary`, `usage`), `ToolCallSchema` `type` discriminators and `{status: "success" | "error", value | error}` result envelopes, plus terminal `RunResult` payloads into `CursorCliTranscriptAdapter` records (`TEXT_DELTA`, `THINKING_DELTA`, `TOOL_CALL_STARTED`, `TOOL_CALL_COMPLETED`, `APPROVAL_REQUIRED`, `STATUS`, `ERROR`, `TURN_COMPLETED` with non-double-counted token usage).
- Bridge local `LocalAgentOptions(on_tool_approval=..., custom_tools=...)` callbacks safely onto Hub's asyncio loop (`asyncio.run_coroutine_threadsafe` when invoked from `ToolCallbackServer`'s HTTP thread or a foreign loop): map `shell`, `write`, `delete`, `read`, and `mcp` `ToolApprovalRequest` callbacks into Hub permission cards (`Approve` / `Reject` / `Reject & Stop`) with `solo_mode` auto-approval outside `ChatMode.PLAN`, expose the custom `hub_ask_user` question tool while excluding built-in `askQuestion` (`disallowed_tools=("askQuestion",)`), suppress duplicate MCP `hub_ask_user` tool-call deltas, and resolve both through `answer_pending_question()` with idempotent duplicate-call and cancel/stop cleanup.
- Cover the transport in `backend/tests/test_cursor_sdk_transport.py` (22 offline unit, real `AsyncClient` validation, and real `ToolCallbackServer` loopback HTTP tests). See [the working log](docs/working-logs/2026-12-29-cursor-sdk-transport-spike.md).

### feat(chat,workspace): make `task run` child work visible and wake the parent Chat

- Record the dispatching Chat as the Task's provenance on every dispatch surface: `backend/claude_hub/cli/task_commands/creation.py::_parent_chat_source` derives `source={"kind":"chat","tab_id":…}` from `--parent-tab-id` (default `$CLAUDE_HUB_TAB_ID`), keeps an explicit flag above `payload_json`, and lets `--parent-tab-id ""` dispatch deliberately unlinked; `task create`/`task run` write it, `task run` restates it on start, and `task start` accepts the flag. `StartTaskRequest.source` plus `_adopt_task_source` (`services/workspace_manager/dispatching/start.py`) adopt it only when the Task has no provenance yet, so a second Chat cannot steal a dock row or a wake.
- Expose the live phase in the unified child-work query: `GET /api/tabs/{tab_id}/background-tasks` (`api/tab_child_work.py`) now carries `phase`, `phase_reason`, `phase_reason_text`, `lifecycle_attention`, `phase_since`, `session_id`/`session_status`, `review_cycle` and `task_mode` beside the board status, so `reviewing` and `awaiting_acceptance` stop collapsing into one `review` badge in the dock.
- Make that query live: `services/child_work_events.py` keeps one monotonic revision per parent tab from a per-Task digest, `_save_workspace_state` (the single-workspace entry behind standalone `create_task` / `delete_task`) and the Task-commit hook announce each real transition once (a bulk `_save_state` announces once after its loop rather than per workspace), and `GET /api/tabs/{tab_id}/child-work/events` (`api/tab_child_work.py`) streams those revisions as SSE (`hello`, `child-work`, keep-alive, `after_revision` reconnect); every live stream of a tab is registered, so one bump wakes all open browser tabs, not just the newest. `frontend/src/features/chat/controllers/useChildWorkRevision.ts` holds one EventSource per tab for both dock data sources, with the existing polls as fallback; `presentation/childWorkPhase.ts` is the single phase→display mapping (`awaiting_acceptance` is the only "等你验收" phase, `failed`/`needs_user`/`orphaned` the only attention phases).
- With `source.tab_id` present, the existing standalone convergence wake (`_deliver_standalone_task_source_wakeup`) delivers the `[Hub Task Result]` message to that Chat once per review cycle, replacing hand-written `wait-for` probes for work a Chat dispatched. Runtime prompt guidance is untouched (the CLI records the link itself), so `hub_runtime_guidance_bytes` stays under its 4500-byte ceiling.
- Cover it with `backend/tests/test_child_work_linkage.py` (CLI provenance for create/run/start, environment vs explicit vs payload precedence, adoption that never rewrites, phase in the unified row, unlinked tasks staying invisible, revision bump semantics including child deletion and initiator exclusion, SSE replay/no-replay/404) and `frontend/tests/childWorkPhase.test.mjs` (phase mapping, acceptance and attention predicates). See [the working log](docs/working-logs/2026-12-29-chat-child-work-linkage.md).

### fix(dot): let the nightly tidy finish, keep its prompt bounded, and fall back when a provider cannot start

- Give the isolated tidy turn the time a real tidy needs: `backend/claude_hub/services/dot/tidy.py` raises `_TIDY_TURN_TIMEOUT_SECONDS` from 300 s to 900 s. Recorded tidy turns took 302.5–705.0 s, so the old cap cancelled a healthy 78-tool-call pass mid-chain and every such night counted as a failed tidy.
- Make `DotStore.recent_journal(max_entries, max_chars)` (`backend/claude_hub/services/dot/storage/store.py`) bound the *whole* page instead of each entry: `max_chars` is now the character budget of the returned lines, each entry gets one `max_chars // max_entries` share (so a long paste cannot crowd out the turns before it), the newest talk spends the budget first, and the page stops when the budget is spent. At `_TIDY_JOURNAL_CHARS = 6000` the tidy prompt rebuilt from a 40-entry journal quotes at most 6000 characters of history instead of appending every entry truncated to 6000 (the observed prompt reached ~48 KB); `_TIDY_JOURNAL_ENTRIES` drops from 40 to 12 so that page still holds ~500 characters per entry, which is the length a real journal entry has (median ~700 in the live memory home, 214 entries measured). The default budget is 3200 characters — the ceiling the old per-entry cap allowed for a full 8-entry page, keeping 400 characters per entry as before — and `backend/claude_hub/services/dot/scouting_core.py` / `scouting.py` pass `MAX_JOURNAL_CHARS` (`MAX_JOURNAL_ENTRIES * 600`) so interest profiling keeps both its 600-character entries and its journal volume.
- Let one provider that cannot authenticate cost a retry, not the night: `default_tidy_model_caller` resolves the next Subagent Priority candidate with the failed provider excluded (same pool, `TRAEX` still out) and runs it in its own disposable ephemeral session, archiving each attempt. Only an authentication/startup refusal is retried elsewhere — a `Token expired`, `Authentication required` or `401` style fault — up to `_TIDY_MAX_ATTEMPTS` candidates; a timed-out turn, an approval request or a failed turn status is raised as before, so a second 900 s window never overruns the night, and the final error names every provider tried with its message masked.
- Cover the contracts in `backend/tests/test_dot_tidy.py`: the 900 s budget and its default on the turn runner, the journal total-character invariant for a 40 × 2000-character journal, a 5000-character paste that cannot crowd out the seven turns before it, a bounded prompt from a 40 × 5000-character journal, Cursor ACP `Authentication required` falling back to the next candidate in its own ephemeral session (both the session-creating path and each attempt being archived), the aggregate error naming every tried provider, and timeout/approval/failed-status faults *not* being retried elsewhere. See [the working log](docs/working-logs/2026-12-26-dot-nightly-tidy-budget-and-fallback.md).

### fix(quota,codex): recognize windowless ChatGPT Enterprise (`ent26`) readings across probe, CLI, routing and UI

- `backend/claude_hub/services/provider_quota.py`: accept Codex `token_count` `rate_limits` payloads that carry enterprise/account status signals (`plan_type`, `credits`, `spend_control_reached`, `rate_limit_reached_type`, `individual_limit`) even when `primary` and `secondary` windows are `None`, stopping the probe from skipping newer Enterprise sessions (`plan_type: "ent26"`) and falling back to older personal `pro` rollouts. Derive `state="over"` with a clear reason when `spend_control_reached` is true, `rate_limit_reached_type` is set, or `credits.has_credits` is false without `unlimited`, and `state="within"` otherwise; parse `individual_limit` when it carries a rolling window or bounded spend-control cap; and skip stale rollouts from a previous plan when `~/.codex/auth.json` has switched `chatgpt_plan_type`.
- `backend/claude_hub/cli/commands/rest.py`, `frontend/src/utils/quotaDisplay.ts`, and `frontend/src/utils/modelCatalog.ts`: render windowless Enterprise Codex accounts cleanly in `claude-hub quota` (`plan=ent26` + windowless note without an empty limit table), format `Enterprise (ent26)` plan notes and `Within limit` / `Limit reached` headlines in the Quota panel instead of misreporting `No data`, and surface `Available` / `Exhausted` badges with Enterprise plan tooltips in `UnifiedModelSelector`, Subagent Priority, and Cross-Review dialogs.

### fix(scheduling): let due Chat timers run while a Chat waits on Sub-agents, and keep finished results deliverable

- Let a due timer take the next-turn boundary of a provider turn that only waits on its native children: `MasoHttpSession.idle_root_waiting_on_subagents` (`services/agent_stream/maso_http.py`) reports the narrow state where the root reply already ended (`_tree_end`), at least one non-maintenance child is still active, no confirmation card is open, no POST is in flight and the stream is healthy; `ProviderSession` defaults it to False, `TailerManager.idle_root_waiting_on_subagents` exposes it, and `api/routes/agent_stream/messages._submit` admits a due `scheduled_run_id` item through MASO's non-aborting next-turn path instead of answering 409 `Waiting for the current Chat turn`. A MASO turn is the whole agent tree, so a Chat that reads as idle in the composer kept `turn_in_flight=True` for as long as its children ran — every `chat_turn`, `wait-for` and `schedule` occurrence due in that window was parked, then superseded by its own next occurrence before the park cleared.
- Keep that boundary honest and never abort the tree: `runtime/input.py` gains a `next_turn` delivery mode that closes the superseded turn as `completed` (payload `steered`/`open_tree`/`subagents_running`/`superseded_by_turn_id`, so nothing treats it as a release and the turn's open sub-threads stay attached, plus the superseded reply's `assistant_text`/`final_text` so a Feishu/Dot reply waiter and the Dot journal still get the answer), starts the scheduled turn from its own watchdog/output slate while the open tree's sub-agent and tool trackers survive (`watchdog._reset_successor_turn_state`), writes the queued message *before* publishing any turn boundary (Steer-First, like `delivery="inject"`), and — unlike the steer path — raises `NativeSteerUnavailable` to park the timer when the open tree refuses the next turn instead of falling back to `cancel_active_turn`. An active root, an open confirmation or provider question, an in-flight POST, an uncertain delivery, a stream in reconnect backoff and every non-scheduled message keep the existing 409 park.
- Let a Feishu-originated and an inbox-originated tree release timers too: `api/routes/feishu_bot/chat_gate.feishu_turn_holds_chat` holds the lane for a batch that is coalescing, queued, preparing, in-handoff, retrying after `chat_busy`, finishing its reply, or mismatched against the live `active_turn_id`, and releases it only when every non-cancelled active item completed native handoff (`native_bridge_started`, `native_handoff_pending`, `native_handoff_done.is_set()`, `not reaction_finished.is_set()`) for the batch leader's own idle-root boundary (used by `scheduling/chat_runs._prepare_scheduled_intent` and by `api/routes/agent_stream/messages._submit`), and `ChatMessageInbox.scheduled_boundary_open` (wired to `_ScheduledChatRunsMixin._scheduled_idle_root_boundary`) lets `pump` probe a due scheduled head across an `accepted` turn before yielding to a waiting `subagent_result` behind it.
- Never cancel or mid-turn steer a live open tree from a courtesy path: `MasoHttpSession.native_children_running` (`ProviderSession` default `False`, `TailerManager.native_children_running`) is consulted by `chat_gate.tab_chat_gate`, `runtime/input.py`, and `dispatch.yield_dot_turn` / `dispatch.preempt_background_turn`. A Feishu message queues behind a background turn whose tree still runs native children instead of steering into an actively streaming scheduled root (`input.py` rejects Feishu under `_native_children_running()` before any turn boundary with `NativeSteerUnavailable`, and `dispatch.map_send_exception` maps `NativeSteerUnavailable` to HTTP `409` with `X-Claude-Hub-Error-Reason: chat_busy` so raced sends queue and retry cleanly), while a Web steer runs Steer-First so a refusal publishes nothing, keeps `_active_turn_id` intact, cleans up unpublished previews, and never falls back to `cancel_active_turn`. `TailerManager.idle_root_waiting_on_subagents` and `native_children_running` also check `session_is_current` (and `idle_root_waiting_on_subagents` checks tailer approval/question guards).
- Let a parked head yield to the background result that releases it: `services/chat_message_inbox._subagent_result_behind` is the new predicate behind `pump`'s `parked_by_other_owner` head selection and both park paths (`scheduled_prepare` rejection and the `_submit` exception path). A head that is Goal-ownership-parked **or** a scheduled occurrence yields to a `subagent_result`/`subagent_advisory` queued behind it, while on an open idle-root boundary `pump` probes the due scheduled head first and yields only if the head itself parks. Ordinary messages keep strict FIFO order among themselves, and archived targets, open provider questions, an active Goal, and a pre-handoff or retrying Feishu batch still park as before.
- Cover the contracts with real components: `backend/tests/test_maso_http.py` drives the real `MasoHttpSession` + `SessionTailer` (the probe follows the open tree, an open confirmation and the reconnect window; `next_turn` parks with `NativeSteerUnavailable` and posts nothing while the root still owns the turn; the takeover queues the new root, posts no `/control` abort, closes the old turn as a completed steered boundary carrying its reply, keeps the child's sub-thread and lifecycle and settles the scheduled turn; a card opening before the POST publishes nothing and leaves no uncertain fence; a Web steer runs Steer-First and on rejection publishes nothing and never orphans the live tree; and end-to-end Feishu dispatcher + `tab_chat_gate` + MASO queues behind a scheduled takeover with live children instead of leaking scheduled root output), `backend/tests/test_goal_subagent_result_lifecycle.py` runs a real `GoalRunController` + real `ChatMessageInbox` + real `_prepare_scheduled_intent` and `_submit`, `backend/tests/test_chat_message_inbox.py` covers open-boundary admission and non-starvation behind a waiting `subagent_result`, `backend/tests/test_feishu_channel_dispatch.py` covers coalesced-batch, pre-handoff, retry, and turn-alignment gating, `backend/tests/test_agent_stream_preemption.py` covers preemption, `tab_chat_gate`, and `TailerManager` guards, and `backend/tests/test_feishu_protocol_client_bridge.py` covers `NativeSteerUnavailable` → HTTP `409 chat_busy`. See [the working log](docs/working-logs/2026-12-25-scheduled-turns-behind-subagent-waits.md).

### feat(chat): show the live writing speed after "N events so far"

- The live footer of a Chat turn now ends its second line with the model's current output speed — `23 events so far · ~48 tok/s` — so Thinking and streaming replies are legible in a way a bare stopwatch never was (`frontend/src/features/chat/components/ChatTurnWorking.vue`).
- Measure it from what actually arrives: all six providers stream `text_delta` / `thinking_delta` records carrying the incremental `text`, while an authoritative `output_tokens` counter exists only on the terminal `turn_completed` payload (`services/agent_stream/runtime/native_consumer.py`) and in the timing/usage reports. The new `frontend/src/features/chat/worklog/outputRate.ts` therefore estimates tokens (one per Chinese/Japanese/Korean character, one per four others — the split that keeps prose, an English answer and code comparable) and marks the figure with `~` plus a hover tooltip naming the method.
- Keep it honest over a whole session, not just the first second: samples are stamped with the provider's own write time over a 4-second window, so a hydration replay, a page refresh or a tab switch that back-fills old text contributes nothing to "now" (records the server compacted into one payload stamped with the first chunk's time are excluded outright, since they describe a run rather than an instant), while the last seconds of a turn that is still writing read as their own pace. A continuous run keeps one averaging span — it restarts only after a gap empties the window, so a steady pace cannot sawtooth at every window boundary. A turn that stops writing ages out of the window and the phrase disappears instead of freezing at its last value; a rate under 1 token/s, a broken timestamp, a NaN or an infinite span all print nothing.
- Fold the accounting into the pane's existing incremental pass (`frontend/src/features/chat/controllers/useChatTimeline.ts`): `accountObservedTurnEvents` keeps its per-turn `stream_sequence` mark (so a rescan or a detail read still never counts twice), records samples only for the newest turn and only for this turn's own deltas (a sub-agent thread writes for itself), and hands the footer a `turnOutputRate(turn, nowMs)` reader. The footer keeps owning its one-second clock, so a quiet turn silences itself without another event and the memoized turn above never re-renders for the tick; the phrase carries `font-variant-numeric: tabular-nums`.
- Share one server-timestamp reader (`parseServerTimestampMs` in `frontend/src/utils/duration.ts`) between the polled runtime status and the new window, so a serialized datetime without an offset is read as UTC instead of as the client's zone — otherwise the whole window would land hours away from "now".
- Tests: `frontend/tests/outputRate.test.mjs` (estimate range for English/Chinese/code, steady 50 tok/s, decay then hide, replayed minute reading as its own pace, stale deltas dropped on arrival, resumed burst after a pause, future-stamped stream staying finite, one-instant folding and the bounded window, never printing zero, UTC timestamp reading), `frontend/tests/chatTurnWorkingRate.test.mjs` (the real footer over a real reducer: the phrase after "events so far", hidden with no samples, dropped when a turn blocks on an approval, replayed history printing nothing while live text still does, and the tabular-nums/tooltip/one-second-clock source contract) and `frontend/tests/chatFeatureLifecycle.test.mjs` (the real pane: replayed history reports no speed, a live 50 tok/s stream reads near 50, a rescan records nothing twice, reasoning deltas count, and a turn that stops being live reports no stale pace).

### fix(feishu): queue a message behind a busy Chat instead of dropping it, and keep Sub-agent results deliverable

- Stop answering 「Claude Hub Chat 正在处理其他消息或等待网页回答，本条消息尚未执行。」 and discarding the message when the bound Chat is running a turn the Bot must not cancel: `api/routes/feishu_bot/message_dispatch.py` now takes the claimed batch through a queue gate before it prepares or sends anything, and re-queues the same batch when the send loses a free-Chat race, so a Feishu message waits behind the running turn instead of being refused (`_CHAT_QUEUE_REASON`, `_CHAT_QUEUE_MAX_ATTEMPTS`).
- Add the readiness seam `FeishuBotRouteBindings.wait_tab_dispatch_ready` (`api/routes/feishu_bot/bindings.py`) implemented in the new `api/routes/feishu_bot/chat_gate.py` with the new `TabDispatchReadiness` value type (`api/routes/feishu_bot/queueing.py`): it polls the bound Chat's turn guard (`TailerManager.active_turn_id`) for at most `CHAT_QUEUE_WAIT_SECONDS` (900 s), posts one 「本条消息已排队，将在该回合结束后自动执行」 notice through `on_wait` when the batch really waits, and reports `interaction` for a Chat whose provider question no Feishu turn may answer. `ChatQueueGateBindings` in that module supplies the three façade bindings, which keeps `api/feishu_bot.py` at its 1500-line ceiling.
- Keep user-first preemption unchanged: `chat_gate.tab_chat_gate` classifies the active turn through the single existing `_is_background_turn` definition, so a background wake, tidy or scheduled turn is still yielded by the send path (the gate reports free), and only turns the Bot must not cancel — a Sub-agent result handoff (`origin=hub_message`), a Web turn, another Feishu turn — make the message queue.
- Preserve at-most-once delivery: `native_bridge_started` now flips immediately before the native handoff (so a shutdown during the queue wait leaves the claim retryable through `ExternalDispatchRetired`), the single queue notice is posted once per batch, and queue state is never faked. `batch[0].reaction_dispatch_started` fires only after the gate lets the batch dispatch, so a waiting message keeps the queued reaction instead of the processing one. Every terminal boundary answers with what actually happened: `interaction` says the message did not run and never promises a queue slot it does not have, the exhausted wait says 「排队等待超时」 and a budget already spent when the Chat is busy reports that timeout before posting the queue notice, and the pre-existing unavailable-Chat conflict wording is unchanged.
- Keep each handoff attempt's latch its own: `_admit_batch_dispatch` clears `native_handoff_done` for the attempt it starts and the busy retry clears `native_handoff_pending`, so a newer Dot message superseding a retried batch waits for the retry's real handoff (`_stop_superseded_answer`) instead of cancelling before the turn exists. `test_a_retried_batch_owns_a_fresh_handoff_latch` asserts that predicate directly.
- Cover both directions and the boundaries in `backend/tests/test_feishu_bot_pool.py` (busy Chat queue → queued notice, queued reaction and then the answer; lost free-Chat race retried once; retried handoff latch; provider-question boundary; exhausted wait; a spent wait budget answering `timeout` with no queue notice; the real probe's background/user distinction; and the restored terminal-rejection guard that the next message is not a `feishu_followup`), `backend/tests/test_feishu_channel_dispatch.py` (the live gate waits for a Sub-agent result turn and never for a background wake; and a real Feishu turn parks a real `ChatMessageInbox` Sub-agent result through a live `delivery="inject"` send and delivers it once after the turn ends) and `backend/tests/test_chat_message_inbox.py` (a finished child result parks behind a Feishu turn and runs once afterwards; a queued message and a child result both survive a busy Chat in FIFO order).

### fix(feishu,sleep-evolution): send the approval digest as a renderable card 1.0 with plain-language digest v2 sections
- Hide the approvals when the Bot cannot receive a card callback: `push_to_tab` now passes `include_actions=bool(effective.callback_enabled)` into `promote_sleep_evolution_digest_card`, and `build_sleep_evolution_digest_card` / `build_sleep_evolution_digest_card_by_id` / `promote_sleep_evolution_digest_card` grew an `include_actions: bool = True` keyword (the default keeps today's buttoned card and the card PATCH path unchanged). With `include_actions=False` the card keeps its complete 1.0 structure, conclusion line, title line with the parenthetical change overview, the `- ` plain-language bullets, the MR entry and the batch line, and simply omits the per-item `action` element, so nobody is invited to press a button the tenant cannot deliver. A digest that carries no `recommendation` of its own then closes with a default line asking for a plain chat reply (「合并生效 第 1 项」/「驳回 第 2 项」); a digest that does carry one renders it verbatim.

- Root cause for the approval notification arriving without buttons: `build_sleep_evolution_digest_card` emitted a **Schema 2.0** card (`schema`/`body.elements`). `im/v1/messages` answers such a payload with `code=0`, then Feishu renders it as the client-upgrade placeholder (title plus "please upgrade your client"), so the body and all three callback buttons were dropped — silently, with no Hub-side error. A card **1.0** payload (`config`/`header`/`elements`) renders natively for the same Bot and chat, which a send-and-read-back check confirms: the stored message body now carries the batch line, item sections and six real `button` elements. `build_sleep_evolution_digest_card` therefore emits card 1.0 and keeps `update_multi` so card PATCH updates still work; buttons carry the callback payload in `value` (card 1.0 hands it back as `action.value`), so `card.action.trigger` handling is unchanged.
- Render digest v2 without breaking v1, in the label-light layout the maintainer picked after reviewing rendered samples: one clean `**结论**：{summary}` line on top, then a quiet `` `digest-…` · 候选 N 项 · 待处理 M 项 `` line (no bold `**批次**` label). Each item is a single title line — `` **1. `[skill_patch]` 标题（Draft MR !54，2 文件 +120/-40，自测全绿）**  🟡 待确认 `` — so the raw `outlet` token keeps its code style inside square brackets instead of being translated into a Chinese label, and `change_summary` (falling back to `change_stats`/`diff_stat`) rides in Chinese parentheses on that same line instead of owning a `改动统计`/`改动与验证` line. The body is a plain `- …` list: `highlights` render as 2-4 bullets that keep their bold/inline code and are cut at a sentence/clause boundary rather than mid-word; `mr_url` closes the list as `` - **MR 链接**：[查看 MR](url) `` (`[MR !57](url)` when the number is known, `MR !57` when only that is); and an optional top-level `recommendation` (older `footer`/`footer_note`/`note` aliases still work) closes the card as `**建议**：…`. A v1 item that only carries `title` + `friction_evidence` still renders: its numbered points become the same `- ` list with the provenance prefix ending in `:` dropped, and an item with no outlet and no statistics degrades to a title line with no code tag and no invented change line (`待查看 diff` is never printed). `[合并生效]`/`[看 diff]`/`[驳回]` stay attached to every item and the byte-budget degradation still folds items with an explicit note.
- Keep machine-local paths off the card: a `/home/<user>/…` or `/Users/<user>/…` value anywhere in the rendered text (title, summary, evidence, statistics) is collapsed to `~` before it reaches Feishu, and secrets are still masked. The item target scope is no longer rendered at all, so it cannot leak either.
- Make the promotion diagnosable instead of silent: `push_to_tab` logs that it promoted to the digest card (or that the digest JSON is missing/unreadable), accepts 4-16 hex-character digest ids case-insensitively, and falls back to the summary notice (instead of losing the notice) when the card build raises.
- Cover the card contract in `backend/tests/test_attention_topic_sleep_evolution.py`: the v2 conclusion line and quiet batch line, the single title line that carries the bracketed `outlet` token and the parenthetical change summary, the `- ` highlight list that keeps inline markdown and ends with the MR entry, the `**建议**：` recommendation, the absence of the old `**目标**`/`**改了什么**`/`**踩坑证据**`/`改动统计` labels, v1 `friction_evidence` bullets with path redaction and the no-outlet degradation (no invented change line, no `待查看 diff`), the 1.0 element layout with `action`-wrapped buttons and no callback value on disabled buttons, byte-budget folding, the widened digest-id match, and the promotion/fallback log lines.

### feat(feishu,model-selection): unify model selection components and support Env Preset on `/ai` and the Background agent

- Add two shared frontend components and route every relevant surface through them: `EnvPresetSelect.vue` is now the single Environment Preset dropdown (option list, `Manage` entry, and a saved-but-unavailable value kept visible instead of blanking the control), and `ModelSelectionFields.vue` renders Provider + Model + Reasoning effort + Fast + Env Preset for surfaces that store the choice as discrete scalar fields. `AgentConfigFields.vue`, `UnifiedModelSelector.vue`, `TaskCreateDialog.vue`, `SubagentSettingsDialog.vue`, `DotExecutionEditor.vue`, and `ScheduledTasksPanel.vue` delegate to the shared preset picker instead of hand-writing their own `<select>`, so every one of them filters options by the active provider; the Feishu `/ai` dialog and the Background/Realtime agent settings now use `ModelSelectionFields`, which removes three hand-written provider/model/effort dropdowns from each panel. The picker shows exactly one "no preset" choice — the built-in `none` is hidden whenever the empty option is offered — and an empty pick clears the launch env instead of leaving the previous preset's variables active.
- Presets are filtered by provider compatibility derived from the env keys they set (`presetProviderAffinity` in `useLaunchEnvPresets.ts`): a preset whose keys all belong to one provider namespace (`ANTHROPIC_`/`CLAUDE_`, `OPENAI_`/`CODEX_`, `MASO_`, `CURSOR_`, `TRAEX_`, `ANTIGRAVITY_`) is offered only for that provider, while generic presets (proxies, custom flags) are offered everywhere, so custom presets need no separate allowlist. Switching provider clears an incompatible preset rather than persisting an unusable pair.
- Persist and validate an optional `env_preset` end-to-end. `POST`-equivalent writes reject unknown or unparseable presets (`validate_env_preset_name` in `services/env_preset_resolver.py`): `PUT/PATCH /api/feishu/bot/ai-command` returns 400 `invalid_ai_command_config`, `PATCH /api/feishu/bot/realtime-events` returns 422 `Invalid env_preset: …`; empty clears the selection. A preset that becomes unresolvable *after* being stored degrades to `""` on read (and is cleaned up by the next write), so a deleted preset never blocks an unrelated edit on either surface.
- Inject the preset at launch for both surfaces, including on an already-running target. `/ai` carries it on `ParsedAiCommand.env_preset` into `effective_env`, the env every `/ai` launch path already uses, and an already-mapped tab now hot-switches when the preset is added, changed or cleared: the channel record keeps the *names* of the keys a preset contributed, so switching, editing or deleting an active preset replaces exactly those variables — including provider defaults the preset overrides — and the session is reconciled even when nothing else changes. Only key names are stored; preset values never appear in a persisted config or an API response, and a preset that disappears after being stored degrades to "no preset" instead of failing the turn. Proxy variables are stripped and compared in both case spellings, so switching or clearing a proxy preset cannot resurrect the previous proxy from its lowercase alias and an unchanged proxy preset never triggers a redundant respawn; clearing a custom-endpoint preset restores the provider defaults a fresh tab would launch with. The Background agent passes `config.env_preset` into `resolve_ai_command_agent_env`, its MASO priority-routing branch layers the preset underneath the routed env, and its explicit MASO branch hands the preset env to discovery so a preset-pinned `MASO_BASE_URL` is not overwritten. Dry runs and recorded runs report the preset id plus resolved key *names* (`effective_env_keys`), never the values, so preset credentials cannot leak through `POST /api/feishu/bot/ai-command/dry-run` and a deleted preset no longer breaks result serialization. Layering is preset first, then the caller's base env, then the provider model/effort keys, so a preset can add variables but never overrides a resolved model, effort or routed endpoint. Cover the whole chain in `backend/tests/test_feishu_ai_env_preset.py`, `backend/tests/test_feishu_realtime_env_preset.py`, and `frontend/tests/feishuModelSelectionEnvPreset.test.mjs`; document the full surface/backend matrix, including the remaining surfaces that persist only a resolved `env`, in `docs/MODEL_SELECTION_SURFACES.md`.

### fix(chat): restore compact frosted-glass Subagents rail card and avoid bottom composer/banner overlap

- `ChatUnifiedWorkDock.vue`: restore the content-hugging frosted-glass floating card style for `.work-dock-rail` (`top: 38px; right: 8px`, hairline border, `--ch-radius-lg`, translucent `--ch-color-surface-raised` with `backdrop-filter: blur(8px)`, elevation shadow, entrance animation with reduced-motion fallback), removing the full-height `bottom: 84px` stretch and bare `border-left` line that cut across the bottom efficiency banner and composer.
- `presentation/workDockLayout.ts`: restore `CHAT_COLUMN_PX = 900`, `RAIL_MIN_PX = 230`, `RAIL_MAX_PX = 300`, and `RAIL_GUTTER_INSET_PX = 24` so wide-screen rails never horizontally overlap the centered `860px` chat/composer column (`>= 36px` clear gap), and compute dynamic `max-height` bounds for both the wide-screen rail and the desktop popover against the live bottom dock inset measured from `.structured-timeline` (observed via `ResizeObserver` and `MutationObserver` across tab switches, efficiency banners, Goal bars, inbox cards, and multi-line composer growth).
- Restore `localStorage` persistence (`claude-hub:subagent-rail-collapsed`) for wide-screen rail collapse state, and split `.subagent-rail` out of the borderless footer `main-bg` / `border-top-color` rule in `theme-treatments.css` so illustrated palettes render it as a crisp raised card (`--ch-color-surface-raised`).
- Keep the unified Task + Subagent list (`ChatSubagentList`), shared `isAwaitingAcceptance` predicate, Peek/Steer drawer, mobile bottom sheet, and narrow/split-pane popover left-edge anti-clipping intact; expand `frontend/tests/unifiedWorkDockPending.test.mjs` with CSS regression guards and runtime layout sweeps across pane widths, pane heights, and bottom dock insets.

### fix(tabs,fork): make one "Fork from here" click create exactly one session and stop the list repeating it

- Add a client idempotency key to the fork endpoint: `ForkTabRequest.request_id` (≤128 chars) is forwarded to `ttyd_manager.fork_tab(..., request_id)`, which keeps per `(source tab, request id)` records in `services/terminal_runtime/manager/create.py`. A replay returns the tab the first delivery created, a duplicate that arrives while the first attempt is still running joins it through `asyncio.shield`, and a record whose tab was deleted, archived or expired (`settings.fork_idempotency_ttl_seconds`, default 900) never answers — a fresh fork is honest. The attempt runs in its own task, so a client that gives up (its own 30-second bound, a page reload) no longer cancels a fork halfway and strands an orphan tab; its retry then finds the completed record instead of creating a second session. Clients that send no key keep the previous per-call behavior, so an intentional second fork of the same turn still works and `max_forks_per_tab` is unchanged.
- Move fork mutual exclusion into the terminal store (`frontend/src/stores/terminal/index.ts`): `forkTab` joins a running request for the same fork point instead of sending a second POST (the pane-local lock died with every KeepAlive eviction while the request kept running), reuses one generated key (`helpers.generateRequestId`) for a retry after a timeout, and exposes reactive `isForkInFlight(tabId)` so every pane disables its Fork buttons. `helpers.ts` adds the key generator.
- Insert fetched sessions idempotently: `upsertTabAtTop` replaces the blind `tabs.value.unshift` in create, duplicate, fork and handoff-new-tab, so a poll-started `GET /api/tabs` snapshot that already contains the new session no longer leaves two rows for one tab id.
- Chat UI: `controllers/forkGate.ts` combines the pane ordinal with the store lock; `ChatTimeline.vue` now watches the shared `forkBusy` in the turn `v-memo` (it watched only `forkingOrdinal === ordinal`, so every other turn kept its pre-fork enabled button), and `ChatTurn.vue` disables the button on `forkBusy` with a title that explains the disabled state.
- Cover the race end to end: `frontend/tests/forkFromTurn.test.mjs` (duplicate delivery sends one POST, retry replays the key, a confirmed fork is not replayed, a snapshot-listed fork keeps one row), new `frontend/tests/chatForkGate.test.mjs` (gate rules and the memo/disabled wiring), `backend/tests/test_ttyd_manager.py` (replay, concurrent duplicate, distinct keys, missing key, expiry, archived target, retryable failure) and `backend/tests/test_tabs.py` (route forwards the key, optional body).

### fix(chat): render the expanded Subagents panel so "N 待验收" rows are actually visible

- `ChatUnifiedWorkDock.vue`: the wide-screen Subagents rail is now teleported into the `.terminal-pane` box instead of rendering inside `.pane-chrome`. Rendered in place, its `top: 40px; bottom: 84px` offsets resolved against the 24px-high absolutely positioned chrome row, so the rail was clamped to zero height and expanding the "N 待验收" pill showed an empty panel. The rail keeps `box-sizing: border-box` and `z-index: 3` (above `.pane-structured`, below `.pane-chrome`).
- Bound the desktop popover to the measured pane height (the `ResizeObserver` now tracks it as well as the width) so `.terminal-pane`'s `overflow: hidden` can no longer clip rows in short panes.
- Anchor the desktop popover to `.pane-chrome` instead of the dock while it is open (`is-popover`), and clamp its `max-width` to the measured pane width: the dock is the left-most chrome child, so on 519-620px panes (769-870px viewport with the sidebar) or 2x1 split panes the 376px panel used to start past `x=0` and lose its left column (status dots, row titles) to `overflow: hidden`.
- Define "waiting for acceptance" once (`isAwaitingAcceptance` in `presentation/subagentJump.ts`) and use it for the pill counter (`subagentWorkDockBreakdown`) and the row action label (`ChatSubagentRow.vue`), so the number on the pill and the acceptance rows the list renders cannot drift apart.
- Cover the reported four-pending state (Task cards, Subagent fallback records, duplicate/archived children, native rows), the pane-anchoring contract and the shared predicate in `frontend/tests/unifiedWorkDockPending.test.mjs`.

### feat(subagents): support an optional Env Preset on Subagent Priority entries

- Add optional `env_preset` to `SubagentModelPreference` (`models/goal_run.py`): stored in `subagent_settings.json` (legacy `cross_review_settings.json` stays readable), omitted from JSON when unset, trimmed, capped at 200 chars, round-tripped by `GET/PUT/PATCH /api/subagents/settings`, and rejected with HTTP 400 when the referenced preset does not exist or cannot be parsed (PATCH validates only the supplied lists, so a deleted preset never blocks unrelated edits).
- Carry the preset through every priority consumer: `resolve_priority_target`, Cross-Review candidate selection/targets, Workspace task auto-routing, `claude-hub agent run`/`SubagentService`, strict review, Dot delegate/scouting/tidy, feedback reaper and Demand Patrol triage/digest. Routing merges the preset env and records the preset id; launch sites split the internal marker with `split_priority_env` so the marker never reaches a provider CLI. An explicit request `--env-preset`/`env_preset` replaces the stored entry preset instead of mixing its credentials, and an entry whose preset was deleted is skipped with a warning rather than failing provider routing.
- Keep dedupe and identity preset-aware (`candidate_identity` = provider/model/env_preset), so a Claude entry with the default env and another with a custom preset coexist. Quota Reserve Guard now treats a preset that redirects the configured provider endpoint as a custom endpoint and skips the provider quota window, and `SubagentService.create` evaluates that same resolved preset (stored entry or explicit request) in its quota candidates instead of the bare provider/model pair; heterogeneous review derives the model family from the merged preset env, so a Claude entry pointing at a third-party model is still a valid heterogeneous reviewer. Task-bound subagents persist the effective preset on both newly created and rebound `WorkspaceTask` records (falling back to the existing task preset), so continuation respawns against the same endpoint.
- Keep Dot `delegate` idempotent when the preset comes from priority routing: the auto-resolved preset launches the task and its session but stays out of the caller-intent fingerprint, and a `request_key` replay restores the preset stored on the task instead of falling back to the provider-default env.
- Frontend (`SubagentSettingsDialog.vue`, `useSubagentSettings.ts`, `modelCatalog.ts`): show a preset selector for MASO/Claude/Cursor/TraeX (`useLaunchEnvPresets`, with a provider-default option), preserve legacy entries without the field, render a preset chip on saved candidates, and keep the builder grid single-column at 390px. Cover storage, routing, precedence, quota and screenshot-free interaction in `backend/tests/test_subagent_priority_env_preset.py` and `frontend/tests/subagentPriorityEnvPreset.test.mjs`.

### perf(tabs,sidebar): eliminate `/api/tabs` cold-start git subprocess storm and sidebar blank flash on reload

- Replace per-`cwd` `git rev-parse` subprocess storms in `services/workspace_identity.py` and `services/workspace_manager/workspaces/lifecycle.py` with a pure-filesystem `.git` directory / gitfile + `commondir` resolver (`_try_pure_fs_git_identity`, falling back to `git` subprocesses only for bare or non-standard layouts), thread-safe bounded LRU+TTL caches for `git_repo_identity` and `discover_workspace_member_paths` (`clear_workspace_identity_caches`), and a cached `_WorkspaceAttributionIndex` (`find_best_workspace_for_local_path`), cutting cold-cache workspace attribution on real host workspaces from `907 ms` (`412` `git` subprocesses) to `5.5 ms` (`0` subprocesses) for active `cwd`s and from `14.18 s` (`6,407` `git` subprocesses) to `15.5 ms` (`0` subprocesses) for archived `cwd`s.
- Add per-`(fingerprint, cwd)` singleflight deduplication, stale-while-revalidate caching (`600s` fresh TTL / `24h` stale fallback), and bounded `probe_budget_seconds` (`0.25s`) with background cache warming to `_attach_display_workspaces` in `api/tabs.py` so concurrent `/api/tabs`, `/api/tabs/archived`, and `/api/search` requests never duplicate probes or block HTTP responses on slow paths.
- Persist sanitized manual tab summaries (`claude_hub_cached_manual_tabs_v1`) and track `hasLoadedTabs`, `isFetchingTabs`, and `tabsLoadError` in `frontend/src/stores/terminal/` (`helpers.ts`, `index.ts`) and `ChatSidebar.vue`, rendering cached chat sessions with a sync/reconnect status banner (`正在连接后端并同步会话…` / `正在重连后端并恢复会话…`) instead of flashing `"No chat sessions yet"` while initial `/api/tabs` is loading or reconnecting.

### style(topbar): remove redundant dormant-count and Cmd+K pills from top bar

- Remove `.tab-dormant-pill` (`休眠 X · +Y`) from `TabBar.vue`/`tab-bar.css` and the standalone `⌕ ⌘K` pill from `App.vue` `.app-mode-tools` (the sidebar already surfaces dormant sessions and `⌘K` search), moving the click-accessible `Quick search (⌘K)` entry into `AppExtensionActions.vue` (`⋯` overflow menu).

### fix(efficiency): fix hydrated context inflation, provider usage normalization, step TTFT outliers, and model-aware 4-state banner

- Replace `read_conversation_tail(compact=True)` hydration in `GET /api/tabs/{tab_id}/efficiency` (`api/tabs.py`, `services/agent_stream/store.py`, `services/agent_stream/efficiency_projection.py`, `services/efficiency_hydration.py`) with `AgentStreamStore.read_efficiency_projection()`: uses `stream_kind(name, kind, sequence)` `UNION ALL` queries for the last 10 `turn_started`/`turn_completed` boundaries and compaction/wait `status` rows, bounds tail tool/approval reads to only the latest turn with bulky result payloads stripped (skipping tool bodies entirely once `recent_step_ttft_ms` and `effective_compaction_count` are persisted), and falls back to pure-index `count(*)` on `tool_call_started` when legacy turns lack `last_call_input_tokens` so multi-step cumulative inputs never inflate past 1M and multi-tool turn durations never freeze as single-step latency.
- Persist single-call watermarks, cache hit ratios, verified effective compaction counts, and median/baseline step TTFT (`last_call_input_tokens`, `last_call_cache_hit_ratio`, `effective_compaction_count`, `recent_step_ttft_ms`, `baseline_step_ttft_ms`) uniformly across normal and synthetic `TURN_COMPLETED` paths (`runtime/native_consumer.py`, `runtime/watchdog.py`, `runtime/retirement.py`, `runtime/session_state.py`), keeping `observe_efficiency_event(TURN_COMPLETED)` before stamping with `_saw_single_call_this_turn` to avoid stale Turn N-1 carry-over, creating `usage` dicts safely when absent, and prewarming rebuilt `SessionTailer` trackers via `read_efficiency_projection()` (`runtime/session.py`) so historical `compaction_count` survives idle reaping and restarts.
- Fix per-provider usage extraction, idempotent normalization, and step TTFT accuracy (`models/agent_stream.py`, `services/efficiency_tracker.py`, `services/agent_stream/antigravity_events.py`, `claude_jsonl.py`, `transcripts/codex.py`, `transcripts/codex_items.py`, `providers/session.py`, `runtime/publication.py`): pass `"cached_tokens"` from Antigravity to prevent 2x cache double-counting; limit `raw_input + cached + cache_write` in `normalize_provider_usage` to raw `source in {"claude", "cursor"}` records without `"input"` so `session_timing_parser` re-normalization is idempotent and Cursor low-cache turns compute accurately; filter MASO single-call extraction to non-dropped `post_llm_response`/`turn_end` and require a real `>=15% AND >=15K` token drop before confirming `context_condensed`; emit durable `context_compacted` status events for Claude `compact_boundary` and Codex `thread/compacted`/`contextCompaction`; support Cursor `usage/model_call` and mark unmetered ACP turns `metering_unavailable`; stop TTFT wait on `THINKING_DELTA` (preferring MASO native `ttft_ms`), group parallel tool batches by `message_id`/`step_id`, replace 6-step arithmetic mean with median TTFT, defer Turn-1 wait until after prefix IO and subprocess spawn, and clear open Codex `request_user_input` calls on `APPROVAL_RESOLVED`.
- Add `services/model_context_profiles.py` (`ModelContextProfile` registry for Claude 200K/1M + dynamic 1h TTL, Codex 272K/500K + 272K cliff, Gemini 1M + 200K cliff, and conservative default fallback), upgrade `evaluate_main_chat_banner` to four states (`idle_cache_cold`, `compaction_drift`, `price_cliff_crossed`, `context_heavy_slow`), serialize `last_activity_wall_at` and `cache_ttl_seconds` on `EfficiencySnapshot.to_dict()`, and upgrade `ChatEfficiencyBanner.vue` and `chatEfficiency.ts` with cache-hit badges (`311K · 97% 缓存 · 4s 首响`), one-shot TTL-based idle refresh scheduling, and `(tabId, turnCount)`-scoped `Set<string>` dismissal per `reason:severity`.

### fix(chat): align mobile Subagents chrome pill to 24px sibling controls and unify bottom-sheet drawers

- Unify `ChatUnifiedWorkDock.vue` `.work-dock-pill` with `.pane-session-name` and `FeishuBindingPanel` `.trigger` (`24px` `--pane-chrome-control-size`, matching raised surface, hairline border, and soft elevation shadow), replacing the oversized `@media (pointer: coarse) { min-height: 36px }` rule with an invisible `::after` touch hit-slop, restoring left-of-session-name chrome placement and responsive `.pane-chrome` width in `TerminalPane.vue`, and dismissing open reveals on mobile/desktop breakpoint transitions.
- Compact `ChatSubagentSheet.vue` (`56dvh` / `420px` cap, unified `Subagents` header) and add `@media (max-width: 768px)` bottom-sheet styling with grip handle to `WorkPeekSteerDrawer.vue` so mobile Task inspection matches the native bottom-sheet overlays.

### feat(subagents,tasks): unify Subagent execution engine with on-demand WorkspaceTask lifecycle hooks

- Extend Subagent and WorkspaceTask contracts (`models/subagent.py`, `models/schema_domains/tasks.py`, `api/subagents.py`, `cli/commands/subagents.py`, `cli/client.py`): add optional `task_id`, `create_task`, `task_title`, `task_goal`, `task_worktree`, and `task_mode` fields on `SubagentCreate` (and matching `--task-id`, `--create-task`, `--task-title`, `--task-goal`, `--worktree/--no-worktree`, `--task-mode` CLI options on `claude-hub agent run`), bidirectional `Subagent.task_id` <-> `WorkspaceTask.subagent_id` linkage, live `task_status` and `pending_approval` projection on `SubagentSummary` (`GET /api/subagents`), and `POST /api/subagents/{subagent_id}/accept-task` with atomic reciprocal ownership and approval-state validation.
- Add the `services/subagent_task_lifecycle/` package and wire three lifecycle hooks across `services/subagents.py`, `services/subagent_turn_ops.py`, `services/subagent_parent_notify.py`, `services/subagent_timeout.py`, `services/task_lifecycle.py`, `services/work_pipeline.py`, `api/workspaces.py`, `api/routes/workspaces/execution.py`, and `services/workspace_manager/` (`_normalize.py`, `_review.py`, `_task_execution.py`, `_task_updates.py`, `subagent_review.py`, `reports/review_requests.py`, `dispatching/continuation.py`, `dispatching/delivery.py`, `dispatching/queue.py`, `dispatching/start.py`, `messaging/delivery.py`, `tasking/abort.py`, `tasking/followup.py`, `tmux/board.py`, `monitoring/liveness.py`):
  - **Detach on parent archive**: task-linked subagents bound to an active Task survive parent Chat archive/deletion across startup reconciliation, mid-create/post-spawn races, real-time retirement listeners, and child close cascades, finishing execution and blind review into Pending Approvals while marking retired-parent notifications `skipped` (or delivering normally if the parent is restored).
  - **Blind-review convergence wakeup**: defer parent Chat wakeup for `reviewed` Tasks until independent blind review converges (`passed` or `blocked`), route P0/P1 rework back into the same Subagent conversation (or fenced replacement when prior worker closed) via cycle-aware continuation without waking the parent mid-rework, preserve `Task:`/`Branch:`/`Review:`/`Approval:` headers across inbox coalescing, defer and automatically drain TaskMailbox follow-ups arriving during finalization or active blind review, and provide cycle-scoped idempotent source-tab wakeups for standalone `task.source.tab_id` Tasks.
  - **Bidirectional closure, ownership fencing & crash safety**: synchronize Task acceptance (`DONE` / `mr_merged` / readonly auto-complete / bulk review cleanup), abort, and deletion to close/cancel the linked Subagent (including cancellation-safe `finally` guards and save-before-close persistence in board reconciliation), fail/recover orphaned `WORKING`/`QUEUED`/`REVIEW` Tasks on explicit subagent close/cancel or Hub restart/shutdown interruption, enforce reciprocal dispatch/messaging ownership fences, verify reviewed branch/HEAD before `auto_push_remote`, and protect workspace persistence with 3-way readback classification, full-equality CAS rollback/compensation, and unpublished durable record tracking.
- Converge execution guidance (`services/agent_execution_policy.py`, `services/agent_stream/providers/guidance.py`) onto unified Subagent-first delegation (plain `agent run` for read-only work with no Task; `--create-task --worktree [--task-mode reviewed]` or `--task-id` for tracked deliveries; remove local `execution_control=initiator` bookkeeping prompts) within existing context byte budgets, backed by `backend/tests/test_subagent_task_lifecycle.py` (40 end-to-end and concurrency/crash-recovery tests).

### feat(chat): unify Subagents work dock, in-place Peek & Steer drawer, and attempt-scoped Triage Pro

- Replace the split top-bar subagent pill and bottom `ChatBackgroundTasksBar` / `ChatBackgroundDispatchButton` with a single `ChatUnifiedWorkDock.vue` (`Subagents` header, unified active/attention/approval badge breakdown via `subagentWorkDockBreakdown`, strict per-`taskId` deduplication onto the primary active subagent chip, synthetic fallback `linkedTask` cards beyond `/background-tasks[:8]`, and `.pane-chrome` flex baseline alignment).
- Add global `WorkPeekSteerDrawer.vue` (`z-index: 1020`, focus trap/restore, Escape guard for IME/`<dialog open>`/QuickSearch) for `<100ms` in-chat inspection and control of both ManagedSession and sessionless Subagent-backed `WorkspaceTask` records (`/workspaces/tabs/{tab_id}/stream/events`, `/subagents/{id}/steer`, `/subagents/{id}/cancel`, `/subagents/{id}/accept-task`, `/workspaces/tasks/{id}/continue`, `/workspaces/sessions/{sid}/stream/cancel`, and non-empty `/abort` reason), decoupling `actionBusy` via `actionSeq` and fencing `resolveTaskNeedsAttention` on `lifecycle.phase`.
- Fix `usePendingApprovals.ts` post-approval cleanup route (`/cleanup`), remove invalid `failed` from `canAbort`, normalize naive UTC ISO timestamps (`parseUtcTimestampMs`) and newest-first `/status` report ordering (`newestActiveReport`), prioritize `manual_abort_reason` over stale `latest_progress`, and pass attempt-filtered reports into `WorkspaceTriagePro` deliverables and milestones.

### fix(workspace): batch bulk review cleanup and bulk tab archive so dozens of records close in seconds without blocking the event loop

- Replace the per-task loop in `POST /api/workspaces/tasks/bulk-cleanup-review` (`services/workspace_manager/readonly_completion.py`) with one transition per workspace (`_transition_review_tasks_batch_to_done`): every affected workspace is staged, snapshot-guarded and committed once for its tasks and sessions instead of once per task, plus at most one coalesced flush for the Chat sessions it archives. A 30+ task sweep therefore stops rewriting every workspace (an indented `state.json` per workspace plus its derived `snapshot.md`) dozens of times. Rollback keeps the `_snapshot_report_intake_workspace` contract: one pre-mutation snapshot covers both staging loops as well as the commit, and each archived session's rollback image is reported from inside `_archive_session_locked` at the moment memory flips to `archived` (`on_archived` hook), because the lifecycle task is shielded and a caller cancelled while waiting for it still reaches that transition; the flush itself runs in a shielded `finally`. A failed flush therefore restores (and then quarantines) only the sessions that still carry its `archived_at` marker, and puts back only the Workspace pointer fields this batch cleared instead of the whole pre-loop row.
- Make candidate discovery bounded: `readonly_no_code_change` is decided purely in memory, the remaining tasks that carry a `worktree_branch` on a local-target workspace are deduplicated by `(repo, branch)` and checked through `asyncio.Semaphore(8)` instead of one serial `git` chain per task, and a task is reported as `mr_merged` when its branch is merged and only otherwise as `stale_over_<N>h`. `dry_run` returns before any transition work while still answering those merge checks.
- Add `ttyd_manager.defer_state_save()` (`services/terminal_runtime/manager/state.py`, `_request_state_save()` in `archive_tab`): batched callers coalesce N `tabs.json` / `tab_order.json` rewrites into a single flush. Live scopes are tracked as a set of tokens, so two batches that overlap across `await` can exit in any order — the scope that leaves the set empty flushes, and no scope can strand the guard closed. `POST /api/tabs/bulk-archive` (`api/tabs.py`) archives candidates concurrently (8) inside that scope and keeps the caller's original id order in `archived_ids` / `skipped_ids`.
- Narrow hot-path single-workspace writes: `_archive_session_locked`, `_unarchive_session_locked`, `_delete_session_locked`, `_quarantine_failed_session_deletion` and the Chat pause/resume paths (`services/workspace_manager/sessions/lifecycle.py`, `sessions/cleanup.py`, `_chat.py`) call `_save_workspace_state(workspace_id)` instead of the full `_save_state()`, and fall back to the full entry whenever the Workspace index row itself changed (`_clear_retired_session_pointers` now reports which pointer fields it cleared), per the `_persistence.py` index/rollback contract. Quarantine keeps the full save because it runs after a *failed* write, where the index and the workspace state can already disagree; batched callers pass `persist=False` and re-commit once. `_archive_session_locked(persist_state=False)` also stops building the per-session rollback deep copy that it would immediately discard.
- Stop the sidebar and header cleanup buttons from swallowing failures (`frontend/src/composables/usePendingApprovals.ts`, `WorkspacePendingApprovals.vue`, `WorkspaceHeader.vue`, `ChatSidebar.vue`): `bulkCleanupWorkspace` returns a structured result (`ok`, `dry_run`, `matched_count`, `closed_count`, `status`, `errorReason`), aborts on a client timeout, deduplicates concurrent clicks, and refreshes the pending-approval cache without awaiting it even when the gateway times out or the second click legitimately returns `closed_count === 0`. Timeouts, HTTP errors and genuine zero-match results produce distinct warning/error/success/info notifications, the active workspace board is realigned after a timeout or a non-zero close, and the module-level card cache refreshes on window focus, tab visibility, active-tab switches and mode switches with a 30 s stale window, bounded by its own abort timeout so a hung gateway cannot pin the sidebar spinner. See the [working log](docs/working-logs/2026-12-22-bulk-review-cleanup-and-archive-batching.md).

### feat(search): accelerate Cmd+K global search and upgrade MR/Eval relevance ranking & rich context UI

- Eliminate `GET /api/search` event-loop and cache bottlenecks (`api/search.py`, `api/tabs.py`, `services/agent_stream/store.py`, `services/mr_status_cache.py`): replace full-tab `TTYDProcess.to_schema()` construction with lightweight `_TabRecord` snapshots; convert `_DISPLAY_WS_CACHE` from a 2048-entry full-clear dict into a thread-safe 8192-entry LRU `OrderedDict` and lazily resolve display workspaces only for matched tabs (preserving recency order and filtering `workspace_id` before stream scans and archived summary budgets); replace the unfiltered `SELECT id, name, dictionary FROM streams` full-table scan in `_bounded_stream_content_search` with 32-stream batched `WHERE name IN (...)` queries; defer SQLite `dictionary` BLOB reads on `_STREAM_SUMMARY_CACHE` hits under WAL `BEGIN` snapshots; and add a thread-safe, 32 MiB-bounded immutable incremental `_TaskReportSearchIndex` that pre-extracts links and tracks O(1) field signatures with immediate invalidation on add/update/in-place mutation/delete.
- Fix `MR · 评测` link flooding and sparse results (`api/search.py`, `services/search_links.py`, `services/mr_status_cache.py`, `services/demand_patrol/models.py`, `daily_digest.py`): replace arbitrary insertion-order `len(link_hits) < limit` truncation and `force_include=field_hit` body flooding with strict Tier 0 (`direct` URL / `!IID` / `#IID` / repo / non-blocking `mr_status_cache.peek()` title & `source_branch`), Tier 1 (`context` Markdown anchor / table / heading / anti-bleed ±160-char local window), and Tier 2 (`source_title` with `_MAX_TIER2_PER_SOURCE = 5` diversity cap), global sorting before slicing, canonical MR/Arena URL deduplication (`related_sources_count`), and rich link payloads (`link_ref`, `repo`, `mr_iid`, `mr_state`, `mr_ci_status`, `context_snippet`, `source_title`, `branch`, `updated_at`, `match_tier`, `match_reason`, and top-level `elapsed_ms`).
- Upgrade `QuickSearchModal.vue` and `frontend/src/utils/quickSearch.ts`: render layered MR/Eval cards (`repo !iid` badge, readable title, cached `Open`/`Merged`/`Closed` state badge with theme tokens, 2-line XSS-safe highlighted local context snippet, source task/chat attribution, workspace/branch/match-reason/timestamp metadata, compact URL hint, `writeClipboard` copy action, and Jump-to-Source navigation), add IME composition protection, panel-wide keyboard navigation, non-flickering refresh transitions with latency display, and stale-hit/debounce guards.

### feat(efficiency,handoff): unify Copy Link with `<0.2s` zero-LLM clean-tab handoff, add `claude-hub tab history` compact digest, and enforce subagent tiered escalation

- Add O(1) `LiveEfficiencyTracker` (`services/efficiency_tracker.py`, wired into `NativeChatTransport` and `GET /api/tabs/{tab_id}/efficiency`) tracking single-call input tokens (`last.input_tokens` on Codex/MASO without cumulative multi-step inflation), recent 3-step LLM latency, compaction count, read/search streaks, repeated file re-reads, and idle cache-cold windows. Keep main manual Chat sessions strictly free of mid-session prompt injections (preserving prompt cache) and surface a non-intrusive 32px bottom bar (`ChatEfficiencyBanner.vue`, `StructuredPane.vue`) only when idle `>=20m` with `>=60K` context, `>=120K` context with `>=25s` average step wait, or `>=2` context compactions; enforce two-stage subagent anti-bloat escalation (`Stage 1` single `subagent_advisory` hint and `Stage 2` auto-stop at `160K` context or unrecovered streak via `SubagentTimeoutService` with structured partial handoff).
- Unify `Copy Link` (`frontend/src/utils/deepLink.ts:buildTabShareText`) and one-click clean-tab continuation (`POST /api/tabs/{tab_id}/handoff-new-tab`, `services/context_handoff.py`, `stores/terminal/index.ts`): remove external lightweight-LLM HTTP summarization so handoff completes deterministically in `<0.2s` with zero extra model calls, creating a fresh Chat tab in the same workspace/`cwd`/provider/model and pre-filling the composer (cursor focused at the end, never auto-sent) with the upgraded `Copy Link` deep-link header + `<0.2s` live snapshot (Turn 1 original goal, recent 2–3 turns, lock-free `git --no-optional-locks` branch/dirty files/`diff --stat`, and running child subagents) + a direct `claude-hub tab history <source_tab_id>` continuation prompt.
- Add compact, secret-redacted (`<= 12 KiB`) multi-turn conversation digest endpoints (`GET /api/tabs/{tab_id}/history` and `GET /api/workspaces/tabs/{tab_id}/stream/digest`) and CLI `claude-hub tab history <tab_id> [--turn <N>] [--search <keyword>]` (`cli/commands/rest.py`, `cli/client.py`, bounded by `cli/output.py` 8 KiB head+tail truncation) backed by `tab_stream_identity` so both standalone Chat tabs and workspace-managed Chat sessions return latest compaction summary + all turns' `turn_started`/`turn_completed` summaries + edited files without flooding context with raw tool outputs. See the [working log](docs/working-logs/2026-12-21-live-efficiency-handoff-subagent-escalation.md).

### feat(schedule,cli): add zero-token pre-probe `schedule watch`, `wait-for` async condition primitive, sleep guards, and 8KB CLI output truncation

- Add zero-LLM-token pre-probe execution (`probe_cmd`, `probe_cwd`, `probe_timeout_seconds`, `probe_trigger_on`, `no_probe_reason`, `auto_delete_after_trigger`, `expires_at` in `models/schema_domains/schedules.py` and `services/workspace_manager/scheduling/probe.py` + `dispatcher.py`) that runs local shell checks in an isolated process group before waking any LLM session: non-matching probes record `probe_skipped` at zero token cost, while matching probes prepend masked, bounded `[Probe Triggered]` stdout/stderr to the wake message. Expose `claude-hub schedule watch` as the default affordance and enforce an `exit 2` CLI gate on recurring `chat_turn` schedules created without `--probe-cmd` or `--no-probe-reason` (preserving backward compatibility for existing persisted schedules).
- Add top-level `claude-hub wait-for` (`cli/commands/wait_for.py`) to register one-shot `auto_delete_after_trigger` condition watches (default `--trigger-on zero` with `--timeout` auto-expiry notification) in `<0.2s` so agents yield the turn instead of blocking in synchronous `sleep` loops; pair with tiered `sleep >= 60s` guidance/interception in `services/agent_stream/providers/shell_signal_guard.py` and `claude_pretool_bash_hook.py` while keeping short `<= 15s` sleeps silent.
- Bound non-JSON `claude-hub` CLI text output to 8 KiB head+tail (`cli/output.py`, spilling full output to `0600` `/tmp/claude_hub_cli_out_*.txt` with `rg`/`sed` slice hints unless `--full` is passed), add fuzzy subcommand typo suggestions (`cli/main.py`), and add `claude-hub dot journal --tail-entries N` (`cli/commands/dot.py`) to avoid whole-journal re-reads.

### feat(dot,feishu): add unified attention graph, action-level backoff, feedback/tidy isolation, evo topic snapshot, and sleep evolution card loop

- Build a unified attention snapshot (`build_unified_attention_snapshot` in `services/dot/runtime/obligations.py`, wired into `services/dot/context.py` and `services/dot/runtime/session.py`) fusing three live signals—48h hot manual mainline chats clustered by workspace/project (reusing `df2f0e752` activity/grouping rules while filtering archived, subagent, managed role, `system_internal`, and completed Feishu triage tabs), live user-decision obligations (filtering zombie `todo` tasks), and active `evo_workspace` research topics (`services/evo_topic.py`, `<=1.5s` offline timeout)—with `mask_secrets` scrubbing and `TURN_PACK_MAX_BYTES` enforcement. Add action-level reminder counters (`attention_reminders.json` in `services/dot/storage/memory.py`) that auto-park unacknowledged actions once `remind_count >= 2` (muting Mon–Thu daily patrols and listing parked items once on Friday weekly cleanup to ask keep/drop).
- Decouple background feedback extraction from foreground chat activity (`services/workspace_manager/_feedback.py`): remove the global `_feedback_chat_busy()` and foreground session starvation lock in `_feedback_foreground_busy()`, guard strictly against re-entrant feedback reaper concurrency, and bound incremental batches to at most 5 records per tick. Isolate Dot's periodic memory tidy (`services/dot/tidy.py`, `DotWorkService.run_isolated_tidy`, `scheduling/dispatcher.py`) so scheduled/manual tidy runs execute in a disposable one-shot background worker session instead of appending to or rotating the resident Dot Chat tab.
- Automatically inject a masked, Turn-1 `evo_workspace` topic snapshot (`services/evo_topic.py`, `<=1.5s` timeout, zero overhead when absent or unmatched) once per session/task startup for cwds belonging to `evo_workspace` (including `member_paths`, sub-repos, and linked Git worktrees) in `services/agent_stream/providers/session.py`, `prompts/assignment.py`, and `dispatching/delivery.py` without mutating fixed system prompt prefixes on subsequent turns.
- Add the Sleep Evolution Feishu interactive card builder and idempotent callback coordinator (`services/sleep_evolution.py`, wired into `api/routes/feishu_bot/card_actions.py`) supporting `[合并生效]` (`accept`), `[看 diff]` (`diff`), and `[驳回]` (`reject`) Schema 2.0 callback buttons with operator binding authentication, `(digest_id, item_id, decision)` single-flight + terminal-state idempotency locks, background execution of `sleep_evolution.py apply-decision`, card state patch-back, and secret-masked/truncated diff + MR replies. See the [working log](docs/working-logs/2026-12-21-unified-attention-topic-sleep-evolution.md).

### feat(workspace): streamline top bar, hot/dormant chat tiering, multi-repo workspace grouping, Cmd+K search, and approval cleanup

- Keep internal workspace role sessions (`orchestrator`, `reviewer`, `dispatcher`, `worker`) and sub-agent tabs out of the top `TabBar` and main manual chat list (`managedChatSurface.ts`, `terminalStore`, `GET /api/tabs?include_internal=false`), while tucking background/system sessions inside a collapsible on-demand drawer in the Workspace page (`WorkspaceAgentStatus.vue`, `WorkspacePage.vue`). Add automatic 2-hour idle archiving for completed, unpinned Feishu `/ai` and realtime triage tabs (`services/feishu_triage_cleanup.py`, `POST /api/tabs/sweep-feishu-triage`, periodic monitor sweep) and 48-hour hot/dormant tiering for manual chats (`chatGroups.ts`, `TabBar.vue`, `ChatSidebar.vue`), converging top-bar tabs to at most 15 hot entries and folding idle chats into per-workspace collapsible dormant drawers with one-click wake and single/bulk archive (`POST /api/tabs/bulk-archive`).
- Support multi-repo workspaces and display-only workspace grouping for manual chats without changing runtime ownership (`display_workspace_id` / `display_workspace_name` on `TerminalTab`, `member_paths` on `Workspace`, automatic `<workspace>/repos/*` symlink discovery in `services/workspace_identity.py`), fix broad parent-directory over-absorption (such as a workspace rooted at `~` swallowing unrelated child directories), and add a dry-run-capable lossless workspace merge tool (`services/workspace_manager/workspaces/merge.py`, `POST /api/workspaces/merge`, `claude-hub workspace merge --to ... --from ... [--dry-run|--apply]`) that preserves per-task/per-session `cwd` and Git repository isolation while migrating tasks, sessions, reports, tabs, mailbox events, lessons, and stream namespaces.
- Add lightweight SPA global search (`Cmd+K` / `Ctrl+K`) directly over the existing `storage.sqlite3` without splitting databases or causing full-page reloads (`api/search.py`, `QuickSearchModal.vue`, `quickSearch.ts`), covering active, dormant, and archived chats, tasks, Git branches/worktrees, and MR/Arena links with smooth in-place tab wake/restore.
- Reduce review backlog and friction: auto-complete read-only / no-code-change tasks on `review_passed` (`services/workspace_manager/readonly_completion.py`), add bulk historical/merged/read-only review cleanup (`POST /api/workspaces/tasks/bulk-cleanup-review`, `WorkspaceHeader.vue`), show compact 3-line pending-approval cards with inline approve/reject controls at the top of each workspace group (`WorkspacePendingApprovals.vue`, `usePendingApprovals.ts`), add one-click in-chat background task dispatch carrying recent conversation summary (`POST /api/tabs/{tab_id}/dispatch-background`, `ChatBackgroundDispatchButton.vue`, `ChatBackgroundTasksBar.vue`), and run lightweight sub-repo deterministic pre-review verification (`services/task_verifier.py` wired into `subagent_review.py`). See the [working log](docs/working-logs/2026-12-17-workspace-consolidation-and-cmdk.md).

### fix(voice): make wake words actually wake the session and show what Standby heard

- Add a streaming `sherpa-onnx` bilingual (zh-en) Zipformer keyword spotter (`services/voice/kws.py`, model provisioned by `scripts/voice-models.sh`, `kws_threshold=0.2` / `kws_score=1.0` from measured 24-positive/22-negative sweeps) as the primary standby detector, keeping VAD + SenseVoice text matching as the fallback when the model is absent. Standby now detects short wake words that ASR renders as filler (`"Fairy"` -> `Fy.`, `"Hey Ted"` -> `黑蛋。`), resets the decoder stream per hit so one utterance wakes once, and caches spotters per word set with a 60 s retry throttle on load failure.
- Fix the three real causes of "wake word does nothing": the wake gate was skipped entirely for utterances the intent layer classified as filler noise (`session.py` gated on `action != "ignore"`, so an isolated `Ted`/`Fairy` never reached the matcher); `vad_min_speech_seconds` was hardcoded to `0.25`, which dropped isolated wake words that Silero segments at `0.28-0.73 s` (now configurable, default `0.12`); and enabling **Wake word** with the microphone off left Standby with no audio at all (`onWakeEnabledChange` now starts capture).
- Make Standby observable instead of silently dropping speech: `wake_heard` frames (`text`, `matched`, `source`, `reason`), the panel's `Heard "…"` notice, per-utterance INFO logs, rejection of sub-second text-only matches (`wake_word_unconfirmed`) while the spotter is loaded, and a standby hint that suggests the longest (most reliable) configured wake word. `teddy` was demoted to a greeting-only alias so "Teddy bear is on the sofa." no longer wakes the session, and `pypinyin` is added to the `voice` extra so Mandarin wake words can be encoded phonetically.
- Keep the wider gate bounded: `_wake_gate_needed(...)` matches filler utterances only in standby and only when the clip is short (`<= 1.2 s`), so long ambient speech never re-enters the fuzzy matcher, and `HybridSpeechEngine.keyword_spotter(...)` delegates to the CPU engine so the GPU voice service keeps handling ASR and TTS only. The panel acceptance (`frontend/tests/browser_chat_voice.py`) passes in an owned Vite + Chromium run.
- Keep the keyword spotter honest about *addressing* the assistant and make its
  wake coverage bilingual: the spotter is armed with the greeting-stripped stem
  plus Mandarin transliterations (`Ted` -> `泰德`, `Fairy` -> `菲莉`) and encodes
  mixed phrases ("你好 Ted") by running `en.phone` and `ppinyin` per script run,
  matching the model's own keyword format. A hit whose transcript neither starts
  with a wake word nor is a short isolated phrase — "I talked to Ted yesterday
  about the project." (spotter fires 1.6 s in), "Did you ask Fairy about the
  meeting?", or the prefix collision "Teddy bear is on the sofa." — now reports
  `wake_word_ambient`, returns to Standby and drops the utterance instead of
  sending ambient speech as a chat turn. A short text-only match is rejected only
  when it comes from the Mandarin homophone skeleton, so correctly transcribed
  greeting forms ("Hi Ted", "你好 Ted") and transliterations ("泰德") wake. The
  engine caches one spotter per word set but hands every session its own decoder
  stream, no longer caches a missing model (the 60 s retry works again), resets
  the stream on wake/standby/policy changes and session teardown, never throttles
  matched `wake_heard` frames, and Standby rejections no longer raise the
  "Background noise ignored" interruption notice.
- Verified with the real chain (Silero VAD + SenseVoice + KWS through `VoiceSession.accept_audio`): 17/18 scripted cases behaved as expected, ambient EN/ZH chatter produced 0 wakes, and commands keep their trailing instruction. See the [working log](docs/working-logs/2026-12-13-voice-wake-word.md).

### feat(subagents): activity-aware time budget, wind-down, salvage summary and hot resume

- Replace the fixed 30-minute subagent wall clock with a 45-minute initial budget that renews in bounded steps (`min(600s, 50% of base)`, total extension `min(3600s, base)`) while a turn keeps emitting real model or tool output, and pulls the deadline in on model silence (`600s`) or a hung tool call (`1200s`). A 45m turn may earn at most another 45m; a budget below 60s never renews.
- Ask the model once, two minutes before the final deadline, to stop starting work and answer, through a non-cancelling in-place nudge (`SessionTailer.nudge_active_turn`) that never publishes a superseded turn, never renames the turn id and never falls back to cancelling the running turn; a rejected notice simply leaves the turn running to its deadline.
- When the deadline still wins, record a bounded salvage summary instead of an empty error: tool counts, the last eight completed tools, up to three in-flight tools, the last visible output and reasoning text, and the working directory's branch, latest commit and dirty files, read with one read-only git probe capped at 0.5s and skipped for non-git directories.
- Keep a timed-out subagent resumable for 30 minutes (`Subagent.retain_until`) so `claude-hub agent send ID --prompt ...` finishes the job in the same Chat; an unresumed lease archives the tab automatically and startup reconciliation re-arms or closes it, so no tab leaks.
- Report `delivered` as soon as the parent Chat's inbox receipt is `accepted` or `completed` instead of staying `queued` until the parent turn ends, while liveness still waits for that turn.
- Keep an external waiter on the turn that is actually running when a background child result is injected into it in place: `dispatch_tab_chat_and_wait` adopts the continuation turn id for its event filter, activity probe, wind-down notice and cancellation instead of waiting on the superseded id until the deadline, and a resume whose state cannot be persisted restores the 30-minute timeout lease and its reaper so retrying with the same `call_id` still resumes the same Chat. See the [rebase working log](docs/working-logs/2026-12-14-subagent-timeout-rebase.md).
- `claude-hub agent run --timeout` now defaults to 45m, prints budget and renewal progress, follows the server's reported budget instead of abandoning a renewing turn, and prints the salvage summary and resume hint on timeout. See the [design and verification notes](docs/working-logs/2026-12-10-subagent-timeout-lifecycle.md).

### fix(goal): distinguish Goal blocked reasons so strict-review Goals do not deadlock background sub-agent delivery

- Add an explicit `GoalBlockedReason` (`worker`, `needs_input`, `waiting_subagents`, `plan_approval`, `signal_recovery`, `strict_review`, `strict_review_push`) on `GoalRun`, cleared automatically by `GoalRunStore.put()` whenever a Goal leaves `blocked`. Centralize delivery gating predicates in `services/goal_run/policy.py` so `api/routes/agent_stream/messages.py` blocks `subagent_result` delivery only for actual plan-approval, strict-review decision, or strict-review branch-push holds rather than any `blocked` Goal with `strict_review=True`. Legacy persisted snapshots (`blocked_reason=None`) stay backwards-compatible without DB migration by gating only on explicit review evidence (message prefix or exhausted review/push counts).
- Support explicit `<goal-status state="waiting_subagents">` intent (`goal_signals.py`, `goal_run/prompts.py`, `goal_run/controller.py`) so ordinary `<goal-status state="blocked">` worker turns stay `blocked_reason=worker` even when unrelated sub-agents are pending on the same tab (unrelated results still deliver asynchronously as standalone turns without auto-resuming an externally blocked Goal). Auto-resume explicit `waiting_subagents` Goals via `GoalRunController.resume_for_subagent(..., step_id=item.turn_id)`, reusing the inbox envelope's durable `turn_id` before provider write so post-write crash recovery correlates directly with provider evidence, preserving `strict_review_cycle` and `strict_review_rounds`, folding the dispatching and queued sibling results into the continuation prompt, and rolling back cleanly to `BLOCKED(waiting_subagents)` on any pre-write rejection. Wire `GoalRunController.set_on_tab_ready_callback` to `ChatMessageInbox.note_runtime_ready` so releasing or settling a Goal wakes parked inbox envelopes immediately instead of waiting for the next poll tick.
- Eliminate contradictory frontend status pills by sharing `ChatMessageInbox` receipts through `chatInboxKey` (`StructuredPane.vue`), suppressing `ChatSubagentWaitingFooter`'s duplicate `"delivering to this chat…"` pill while the inbox owns a `subagent_result` receipt, mirroring the backend hold matrix in `goalSubagentDeliveryHoldReason`, and rendering `"Waiting on sub-agents"` in `GoalStatusBar` for `blocked_reason === 'waiting_subagents'`.
- Move compact handoff formatting responsibility to sub-agent runtime guidance (`guidance.py` -> `SUBAGENT_HUB_RUNTIME_GUIDANCE`, within the 4,200-byte context budget) and simplify `subagent_parent_notify.py` by removing regex heading/bullet/code-fence rewriting: the backend keeps only fixed metadata envelopes, multi-result coalescing, lossless passthrough within budget, and hard character/UTF-8 byte truncation (`1.6k` single / `4.8k` coalesced / `16k` hard ceiling) with an intact `Full output: claude-hub agent result <id> <turn_id>` pointer. Enforce per-item UTF-8 byte packing (`format_coalesced_subagent_wakeup_bounded` / `refresh_subagent_wakeup_message_bounded`) and split oversized or legacy multi-entry envelopes atomically before standalone dispatch (`ChatInboxSubagentsMixin` in `chat_message_inbox_subagents.py` + `messages._submit`), persist pump-time coalescing across all involved envelopes in a single SQLite `BEGIN IMMEDIATE` transaction before emitting terminal notifications, allow `ChatMessageInbox.pump` to select a ready `subagent_result` behind a head ordinary message held solely by `GOAL_OWNERSHIP_WAITING_REASON` while preserving transport hard gates and ordinary-message FIFO, add a bounded 0.35s sibling burst window, and align Goal/runtime prompts plus frontend header/closing stripping (`eventValues.ts`). See the [working log and conflict matrix](docs/working-logs/2026-12-12-goal-subagent-strict-blocked.md).

### feat(timing): catch MASO Code Mode, interrupted-turn, queue and first-turn-injection losses in Execution Efficiency

- Parse MASO `exec`/`wait` payloads instead of counting them as one opaque tool call: single-call `exec` chains, sequential inner calls without `Promise.all`, `yield_time_ms`/`cell_id` polling and internal sleep loops, and `data`/JS/embedded-`python -c` payload retries each become their own detector with a playbook. On the real 7-day window (53 sessions, 948-950 turns) `serial_single_steps` goes 35 -> 3,113 and 8,611 `exec` calls decompose into 4,256 single-call steps, 4,720 unbatched inner calls, 441 polling calls (17.8M ms) and 40 payload errors, none of which the panel could see before. A `wait(cell_id=...)` poll is not counted as an `exec` container, and Python-specific evidence (`file "<string>"`, `Traceback`, `python -c`) is required before a failure is filed as embedded Python, so JavaScript/JSON parse errors in the same text stay JS.
- Cost the turns that never close: 21 turns with no completion whose tab saw a restart or a system-cause interruption (32.1M ms sunk), 97.0M ms of non-completed turn time overall, and 83.3M ms of provider `retrying` silence, summed over contiguous stall spans so normal execution between two sporadic retries is not charged to the provider. Each carries a per-turn cause and restart count, so a lost runtime is distinguishable from a provider stop.
- Give waiting an owner: inbox envelopes in `uncertain`/`waiting` (8 stalls / 307,196 ms, 2 waiting / 725,298,245 ms) and `hub_events` liveness attention (10 events) feed `unblock-inbox-head-of-line`. Released fences are skipped, an envelope whose `updated_at` never advanced is timed to the window end instead of dropped, and liveness events are bounded to the analysed window. Two envelopes are 725M ms of blocked time and are reported separately from `total_estimated_save_ms`, which stays recoverable work only.
- Add first-turn fixed-injection and context-pressure detectors: the largest repeated `turn_started` prompt per `tab:provider` (p90 5,887 / max 12,522 chars over 53 sessions), 129 condensing events and 304 turns that re-sent more than 2M input tokens. Context pressure is measured on re-sent tokens rather than prompt size because the provider reports one cumulative `usage.input` per turn; a 200k single-request ceiling flagged 785 of 950 turns. Paired condensing events are counted once, and the distilled payload gains `err_ctx` (last 400 chars of a failed `exec`/`wait`) so embedded `python -c` tracebacks are not misfiled as JS syntax errors.
- Report recency so old debt cannot bury a new failure: every playbook carries `active_24h_occurrences`, `active_24h_impact_ms`, `last_seen_at`, `provider_occurrences` and `active_24h_by_provider`, ranking is active-first, and a `TimingRecencySummary` names `active_playbooks`/`stale_playbooks`. The same window now leads with `surface-provider-retry-stalls` (107 fresh hits) and `batch-maso-exec-single-calls` (737 fresh hits) instead of the historical `replace-sync-polling-with-async` (473 occurrences, no new ones), and emits 9 playbooks instead of 4 for 99.8M ms of estimated savings instead of 54.2M ms.
- Make a lost provider runtime traceable instead of countable: interrupted and retry-stall records now carry `started_at`/`last_at` (rendered in the report timezone), `liveness_attention` keeps one record per alert with its clock and task id, and the system-cause matcher covers provider stream loss (`MASO event stream disconnected; remote execution was not stopped`, 18 occurrences in one day that used to read as human cancellations). On the two live `:11004` restarts of 2026-12-11 this turns a bare KPI into three orphaned turns that all stop at 15:51 with 5m33s / 3m10s / 36s of sunk time, and the 15:54 `task_stalled` alerts that followed them. `exec` `data` entries are counted for both shapes in the store (`{name, content}` 767, `{key, value}` 107), with the mixed-shape rejection classified as `maso_exec_data_schema`.
- Surface it in both channels: `TimingEfficiencyPanel.vue` gains a recency strip with `active_24h_turns`/`errors`/`sunk_ms`/`single_steps`, an Active-24h badge plus provider chips and last-seen time per playbook, and fold sections for the exec pattern, interruption, retry, queue, injection and context records; `claude-hub timing insights` renders the same sections in Markdown. The change is additive, so `schema_version` stays `1.0`; the analytics SWR keys carry `FORENSIC_DISTILL_VERSION`, so a widened payload never serves a snapshot cached in the previous shape.
- Split `session_timing_forensics.py` (2,243 lines, over the 1,500-line ceiling) into the analyzer (~1,265) plus `session_timing_detectors.py` (constants and pure helpers), `session_timing_playbooks.py` (`PlaybookInputs` + the threshold chain + active-first ranking) and `session_timing_markdown.py`; `session_timing_stats.py` drops 1,661 -> 1,456. No `LEGACY_LINE_BUDGETS` exemption is used.
- Fix defects the new detectors and an independent design review exposed: an `UnboundLocalError` on `dur_ms` in the turn-error branch (production only survived by reusing a stale value), a crash when `exec` payload errors existed without a JS syntax cluster (`js_cl["examples"]` on a `None` lookup), embedded-`python -c` failures classified as JS syntax errors, a forensic cache written without its distill version so it never hit, retry stalls measured as `max - min` (158.1M ms, and 0 ms for a single retry), and Code Mode savings counted twice across the serial and single-`exec` playbooks.
- Close the accounting holes an independent re-review found in the same upgrade, all confirmed on the real store. Inbox fences were parsed with the caller's display timezone although `created_at` is host-local, timed to `updated_at` while still stuck, and counted as head-of-line even when `ChatMessageEnvelope.blocks_queue` says a scheduled run never owns the tab FIFO: `--tz UTC` inflated 307,196 ms into 19,530,804,274 ms (39 rows, 226 days), whereas the fixed collector yields 2 blocking fences and 43 parked ones under both timezones, times a live fence to the window end, and orders blocking rows first so a parked envelope cannot push them out of the capped table. Fence age is priced to at most one hour per envelope in the playbook, while `queue_stall_ms` keeps the truthful exposure, so a nine-day-old envelope no longer becomes the largest "saveable" item on the panel. Code Mode steps are removed from the serial playbook's *impact* and *occurrence* as well as its saving, and only turns that actually emit an entry are counted, so `active_24h_occurrences <= occurrence_count` and `sum(provider_occurrences) == occurrence_count` hold for every playbook (serial 268 occurrences / 4.5M ms instead of 299 / 61.7M ms). The payload playbook now prescribes `exec({code, data: [{key, value}]})` / `DATA[key]`, names `{name, content}` only as the failing shape, and is scoped to the three MASO `exec` clusters so a non-MASO CLI typo no longer triggers it. Interaction detection also catches a bare `interrupted`, `409`/`410` disconnects and turns that stop with no `turn_completed` and no error (28 turns / 38.3M ms, up from 21 / 32.1M ms, with "stream ended without turn_completed or error" as the cause and a 30-minute grace so a live turn is not booked as sunk). Fixed injection is priced once per session at its full prompt size and additionally reads Turn-1 provider usage, so a human Chat whose visible prompt is 2 chars but whose first step prefilled 189,450 uncached tokens is now reported (5 sessions, 350,745 uncached tokens per step at the maximum). `timing_compare_key` carries `_forensic_payload_version()`, and `frontend/tests/tokenUsageMenu.test.mjs` renders the panel to assert the recency strip, Active-24h/stale badges, provider chips, parked-vs-blocking queue rows and the forensic fold. A second re-review packet examined the older `11319acd9`; the four classes it still saw were already fixed in `aa0b2f1b4`, and the three narrower defects it did find are fixed here: a MASO `event stream disconnected` error is classified as `runtime_dropped` instead of `other_provider_error` (`provider_delivery_failures` 20 -> 27 on the real 7d window), `maso_exec_data_schema` requires the `data`-entry contract so a bare `TypeError: expected string value` no longer fires the payload playbook, and `_report_tz` parses fixed-offset labels (`UTC+08:00`, `+0530`) before `ZoneInfo`, so a client that sends only `utc_offset_minutes` no longer gets every forensic table stamp rendered in UTC. See the [wall-clock decomposition and validation](docs/working-logs/2026-12-11-execution-efficiency-forensics.md).

### fix(chat): keep a failing tool command from killing the resident provider

- Stop a tool command from terminating the provider CLI it runs under. `agy` runs each Bash-tool command as `bash -c` in a direct child, and a single-command shell tail-call `exec`s it, so the CLI *is* the command's parent: a service's own exception helper calling `psutil.Process().parent().send_signal(SIGTERM)` on a failed worker therefore killed the CLI (`error: interrupted`, turn lost, test output dropped). The CLI offers no shell hook (measured: an inherited `$SHELL` and a `PATH` wrapper are ignored, its child `PATH` is rewritten, `--settings shellPath` is rejected, and an inherited `SIG_IGN` does not survive because the Go runtime installs its own `SIGTERM` handler), but it does pass `BASH_ENV` through to the tool shell. New `shell_signal_guard` module: Hub points `BASH_ENV` at a content-addressed hook that `exec`s a supervisor (`python -I -S`) in the tool shell's own pid, the guard runs the command in a fresh process group with the same descriptors, and `signal.sigtimedwait` + `siginfo.si_pid` distinguish a downward cancel (kernel, provider, Hub → forwarded to the group, drained with a `SIGKILL` escalation so a `TERM`-trapping descendant cannot outlive the leader, and reported the way an unguarded `bash -c` reports it by dying by the same signal) from an upward misfire from inside the command's tree (absorbed and logged, command keeps running, provider survives). Nothing else moves: same pid, same descriptors, no redirection, no `setsid`, cwd untouched, and the only environment edits are `BASH_ENV` plus the guard's own `CLAUDE_HUB_SHELL_GUARD_*` / `_guard_*` variables (the hook un-exports its `_guard_*` scratch variables before the command starts and restores the shell options it borrowed, so `bash -a` cannot see them and `bash -x` cannot trace them), `$0` and `$@` are passed through as the `-c` name slot (and `-e`/`-u`/`-x`/`-f`/`-C`/`-a`/`pipefail` carried across the extra shell level), so `bash -c cmd name a b` sees exactly what it would without the guard, and the exact `-c` string is preserved so a tail-call `exec` inside the command is unchanged. The overlay is installed on a copy of the environment at the single spawn seam (`ProcessSession._spawn_environment`), so it never enters `_configuration_fingerprint` and a subclass that overrides `_build_provider_env` cannot drop it; a launcher script such as `agyx` keeps sourcing its own startup file instead of consuming the hook (including an explicitly inherited `BASH_ENV=~/…`), only a `-c` tool shell applies the CLI's implicit `~/.bashrc` (so the user's interactive setup cannot re-run on every launch), and an overlay that declines (unmeasured provider, escape hatch, missing interpreter) scrubs the guard variables and gives back the `BASH_ENV` the hook was wrapping, instead of leaving a live hook behind or deleting the provider's own startup file. Absorbed and forwarded signals are written to a bounded, rotated `logs/shell-signal-guard.log` under the runtime home. Guarded provider environments also drop `SSH_CLIENT`/`SSH2_CLIENT`, because bash prefers `~/.bashrc` over `BASH_ENV` when it believes a remote shell daemon started it (measured: with either marker the hook never ran, while `SSH_CONNECTION`/`SSH_TTY` are harmless). Enabled only for `antigravity`, the provider whose hook was measured; `CLAUDE_HUB_DISABLE_SHELL_SIGNAL_GUARD=1` disables it. End-to-end on a real pytest run whose worker threads raise: baseline `status=ERROR error=interrupted exit 1 response ""` versus guarded `status=SUCCESS`, exit code 255 and the complete `AttributeError: '_Stream' object has no attribute 'device'` traceback delivered to the agent.
- Reap a tool command when its provider dies, instead of orphaning it. The CLI starts every tool shell in a **new session**, so the process-group teardown Hub already performs (`killpg(provider_pgid, …)`) cannot reach a running command. The guard watches its parent and terminates the command's group (grace, then `SIGKILL`) as soon as the provider disappears, so a Stop or a dying turn no longer leaves the command running.
- Make an unrequested provider death legible. `_terminate_process` now takes the caller's `reason` (`stop`, `turn-cancel`, `turn-rollover`, `spawn-admission-abort`, `start-relaunch`, `conversation-rotation`, `turn-recovery-abort`, `turn-recovery-rollover`), logs pid/pgid/returncode with it, and remembers it in `_last_teardown_reason` (cleared on every spawn), so a signal death with no requested teardown is provably not a Hub stop. `_describe_returncode` reports `provider was killed by SIGTERM` instead of `exited with code -15`, and the Antigravity transport logs a warning and annotates the turn failure with the *likely* origin, hedged and conditioned on whether the guard was actually installed (a `SIGTERM`-class signal has a plausible origin in a command the CLI started when the guard was absent and a likelier origin outside that command's own bash tool shell when it was installed and would have absorbed it, while for a signal the guard cannot intercept `SIGKILL`/`SIGSEGV`/`SIGABRT` the text names a direct target of the CLI, an external kill, the OOM killer and a crash without asserting which). See the [measurements and review notes](docs/working-logs/2026-12-11-provider-tool-shell-signal-guard.md).

### fix(antigravity): recover the intermittent "Verification Required" 403 challenge instead of failing the turn

- Classify the upstream verify-account challenge as a transient, retryable condition. `agy` maps an intermittent `streamGenerateContent` HTTP `403` / `PERMISSION_DENIED` with the wording `Verify your account to continue.` onto its `AuthResult_VerificationRequired` path and emits the bare result error `Verification Required`; its retry predicate only retries `408`/`429`, so it exits without any in-process retry, and the Hub's generic `403` fatal rule then failed the turn. The next freshly spawned process reusing the same token and account serves normally with no re-login, proving the challenge is server-side and transient rather than a real permission loss.
- Add `_is_account_verification_challenge()` in `services/agent_stream/antigravity_events.py` and exempt the challenge in `_has_non_retryable_antigravity_error()` before the generic `PERMISSION_DENIED`/`forbidden`/`403` markers, and return retryable for it in `_is_retryable_antigravity_error()`. The provider's existing bounded in-turn recovery (`_should_retry_result`, inactivity and EOF paths) then rotates the process and resumes with `--conversation <id>` and the continuation prompt, so no provider change is needed. A genuine `403` without the verify wording stays non-retryable, keeping the carve-out narrow.
- When the bounded retries are exhausted, `_actionable_verification_error()` replaces the opaque literal with guidance to complete verification in a browser and resend, noting that conversation history is preserved; the string carries no account identifier, credential, email or internal host. Add 11 regression cases covering classifier recognition, generic-403 non-retryability, mid-turn recovery with continuation, exhaustion guidance and no-retry on a genuine denial. See the [evidence chain and validation](docs/working-logs/2026-12-11-antigravity-verification-required.md).

### perf(quota): serve provider quota stale-while-revalidate and stop the Antigravity probe from blocking the panel

- Split the reading from the cache: `services/provider_quota.py` still knows how to read Codex, MASO, Cursor and Antigravity, while the new `services/provider_quota_cache.py` owns per-provider TTLs, single-flight probes, one small JSON snapshot per provider under the runtime home (`cache/provider_quota/`, owner-only, atomic write) and a self-chaining warm-up timer that stops once nobody has read quota for 15 minutes. A warm read is a dict lookup: `/api/quota` measured 1.10 ms median (p95 1.33 ms) over 20 samples with all four providers cached, and 1.07 ms median across 20 simulated restarts, because the snapshot hydrates on the first access instead of waiting for a probe.
- Serve a cached reading immediately and refresh behind the request. An expired snapshot is returned marked `stale` and a single-flight probe is started; a response that still has a newer reading on the way now carries `refreshing` (serialized only when true), so the panel paints real numbers and updates one card in place. `refresh=true` waits at most 3 seconds before answering with the cached value plus `refreshing`, so the button can no longer hang on the slowest provider: measured 3,004 ms for a single provider and 3,007 ms for all four forced concurrently, against 18,756 ms before. The one request that has no snapshot anywhere waits a bounded 1.5 seconds and then shows a loading card instead of an outage; measured 1,508 ms cold against 25,428 ms before.
- Antigravity now asks the CLI's native quota command (`agyx usage --json`) and falls back to the print-mode `/usage` prompt only when the installed CLI reports an unknown subcommand or flag. On this host the subcommand measured 11.8-15.4 s against 12.1-28.8 s for print mode, whose tail produced the reported 30 s timeout; the probe budget is now 90 s and always runs off the request path. Restored snapshots release any window whose `resets_at` has already passed, never carry a `refreshing` flag across a restart, and report a previous outage as stale rather than current. CLI stderr is never copied into a message, exception or log line, and failure classification still distinguishes a timeout from a lost login.
- `QuotaMenu.vue` polls only providers that reported `refreshing` (bounded at 90 s), clears that timer on close and unmount, and says "Checking this provider again" instead of claiming a refresh returned the same reading for a background poll it never asked for. A first read renders as progress, not as an unavailable provider.
- Keep the warm-up honest under review: a background probe no longer counts as somebody reading the panel (so the timer chain really stops after 15 idle minutes), releasing a rolled-over window re-summarises the provider so routing cannot read it as still exhausted without ever clearing a staleness the reading already carried (an all-expired window becomes `unknown` + stale), a restored `not_configured` reading is never called stale while a restored outage is retried by the very next read and cached only for the short retry TTL, a refresh or poll that comes back `refreshing` cannot leave a false "same reading" notice, polling opens its 90 s budget only on an open or an explicit refresh (never per tick) and resumes after a close-and-reopen, background polls stay silent so Refresh keeps working, and backend shutdown cancels the timers and probes it owns, awaiting each probe so its CLI subprocess is reaped before the loop closes. See the [measurements and validation](docs/working-logs/2026-12-11-provider-quota-swr.md).

### perf(chat): tail-first conversation hydration, backward event pages, and linear tab-list scans

- Add backward (`direction=backward`/`before_sequence`) conversation paging to both `/tabs/{id}/stream/events` and `/sessions/{id}/stream/events`. `ConversationHistoryIndex` now shares one projection between the unchanged forward page and a new `conversation_tail_page` that walks `ORDER BY sequence DESC` from the tail, keeps the oldest touched turn whole (bounded at `limit * 2`), and reverses into transcript order. `AgentStreamEventPage` gains additive `has_older`/`previous_sequence`; a backward page's `next_sequence` is the stream tail, so it is still a safe live resume cursor. Backward reads are durable-history only: they never probe capabilities or start a tailer, and they require `view=conversation`.
- Open Chat on the newest turns in one round trip instead of walking the transcript forward. A cold mount now issues one 800-event backward page, paints it before any capability resolves, and pages older turns on demand from `Load earlier messages`; the live `/wait` + SSE cursors resume from the tail the page reported. On the production state (2,592 streams, 4.9M `stream_events`) the largest conversation cold open drops from 35 round trips / 6,306 ms / 12.89 MB to 1 round trip / 27 ms / 0.26 MB over the same HTTP endpoints on the same data — 233x faster to first paint with 79x less payload — and the four largest conversations go 219x, 38.6x, 37.6x and 15.0x faster server-side. Replaying the real payloads through the client strategies and the real timeline reducer moves time-to-first-paint from 3,786 ms to 24 ms. Measure with `backend/scripts/profile_conversation_load.py` (read-only `mode=ro` profiling plus `--export`) and `frontend/scripts/bench_chat_hydration.mjs`.
- Harden the Chat stream client around partial history: `loadOlderHistory` is generation-guarded and cancellable, merges older pages into one ordered transcript without re-adding rows an expanded turn detail already owns, never moves the live cursor, and recovers once from a page that contains only hidden rows (cold start does the same, bounded); `Load earlier messages` stays available while older history exists, keeps the scroll anchor, and yields to a `Latest` click that lands mid-fetch; an SSE connection now re-opens from the current cursor with bounded backoff and only refreshes that budget when the previous connection actually stayed up, so a server that greets and closes no longer retries every second; a surface that never hydrated is no longer cached as an empty conversation. `Fork from here` sends the provider `turn_id`, which the Hub resolves to the conversation-wide turn position, so a partially hydrated transcript cannot fork the wrong turn.
- Fix two ordering/bounding defects found by independent review of the first backward implementation: the `(turn_id, tool_call_id)` visibility memos are only sound on an ascending scan (a descending scan could leak a hidden process completion into the transcript or drop a visible one), and the per-page turn/attribution caps now apply in both directions so a hidden-heavy tail cannot scan a whole stream. Review of the rework closed two data-loss paths it exposed: a cold-start recovery page no longer donates its stream tail as the live cursor (only the unbounded tail page the client actually scanned does, so events appended meanwhile are still delivered), and the older-page filter for an expanded turn detail now matches `turn_id` as well as the sequence span, so interleaved turns inside it survive. `_read_conversation_tail_page` also reads before probing, so a retained legacy JSONL no longer costs an extra connection per backward page. A further round closed the descriptor consequence of the same split: a bounded backward page reports each touched turn up to the stream tail at its own read time, so newly discovered descriptors are clamped to the scanned cursor (a detail read can no longer fetch sequences the live cursor is about to deliver and show them twice, measured as cursor 13 against `last_sequence` 15) while a turn the pane already knows is left untouched — widening its descriptor would invalidate an in-flight detail read and strand it at `loading`, and the live suffix above the cursor arrives with its own events anyway.
- Make tab reads linear: `TTYDManager.list_tabs` tests saved-order membership against a set instead of the order list (31.0 ms -> 1.6 ms for a 2,600-id order, identical order and content), and `_valid_pinnable_tab_ids` reads four runtime record fields instead of materialising a `TerminalTab` schema for every live and archived tab (2,463 archived tabs cost 19.7 ms of pure validation per sidebar-preferences request). See the [measurements and validation](docs/working-logs/2026-12-11-conversation-load-and-timeline.md).

### fix(chat): keep background sub-agent results from blocking, pausing or steering a Goal

- Replace the blanket Goal ownership gate in `api/routes/agent_stream/messages.py` with a state-aware admission (`_background_result_goal_block`): a finished child result joins a live Goal continuation in place, runs as its own background turn when no Goal turn lane exists (including an active, idle or user-blocked Hub Goal, while a paused or provider-limited Hub Goal keeps releasing the tab), and parks with a precise reason only for a state it must not bypass (plan approval, strict review, a deferred resume awaiting the current turn, a provider stop, a provider-owned block). A provider-native Goal, which the Hub never dispatches, no longer deadlocks every result behind `409 Waiting for Goal ownership`.
- Identify the live Hub Goal continuation by the tailer protocol-quarantine flag and `goal.current_turn_id` instead of mutable turn metadata, so a coalesced second result still joins the same continuation after the first injected envelope replaced that metadata, and a resumed continuation no longer faults on a missing protocol marker.
- Mark an admitted Goal join with `turn_metadata["goal_join"]` and make `runtime/input.py` park it when the continuation ended before the write, instead of starting a competing turn that made the Goal's next dispatch fail and paused the Goal as uncertain. A Goal join also carries a one-line protocol reminder so the restarted turn re-emits its `<goal-status>` block, a provider-adopted Goal turn start wakes the inbox so a parked provider-native result joins immediately, and a parked result binds the turn-guard listener instead of only polling. See the [conflict matrix and validation](docs/working-logs/2026-12-11-goal-subagent-result-lifecycle.md).

### fix(storage): stop whole-document rewrites from starving the Hub event loop

- Commit Chat inbox state per changed envelope instead of re-dumping, re-parsing and diffing the entire inbox on every state touch. `ChatMessageInbox._save` had serialized all 5,867 envelopes (~16 MB of row JSON) twice and scanned the whole `document_rows` table for each commit; `_change`, admissions, coalescing and retention now name the envelopes they touched and `write_document_slice` writes only those rows. Measured on a copy of the production store: one waiting-state commit 273 ms -> 0 ms when nothing material changed and ~5 ms when it did, an appended envelope 17 ms (was a full dump), the authoritative full commit 265 ms -> 89 ms (no JSON round-trip), and cold restore 698 ms -> 370 ms. Expired receipts compact in the same pass that expires them (keeping the nested `(call_id, fingerprint)` pairs a coalesced `subagent_result` fences), capped per pass so a historical inbox cannot stall the loop, and a row merge that replaces a field it also merges, or appends onto a moved tail, is refused instead of applied (one field can still be updated in place and appended to in one commit). A receipt that just expired is committed even when it had nothing left to compact.
- Treat an unchanged parking reason as "no new durable state": a re-probed parked intent keeps its `updated_at` (so timeout fences keep measuring real progress) and defers any in-place counter to the next material commit instead of rewriting the inbox.
- Bound terminal-receipt history: expired tombstones keep their replay-guard identity but drop `turn_metadata`, `status_url`, `label` and `error`, and retention reuse a single clock snapshot per pass, so years of terminal receipts no longer inflate the document or the pass.
- Add `local_storage.write_document_slice`/`document_collection_size`: one `BEGIN IMMEDIATE` transaction that replaces whole top-level fields, updates named list records by their stored identity, appends new records, drops stale rows of replaced fields, skips rows whose bytes match their stored digest, and raises `DocumentNotSliceable` whenever the stored shape cannot absorb the merge so callers fall back to the authoritative full write.
- Commit patrol observations by record: session status refresh, Task liveness claims, lifecycle marks, attention notices and report reconciliation each write the rows they touched (~6 ms) instead of rewriting the 8,533-row workspace document twice per change (~1.6 s per patrol tick). `persist=False` mailbox events are appended in the same commit and their waiters wake only after it lands; the derived Markdown snapshot is refreshed by a whole-state commit at least every 60 s, and any shape the row write cannot express falls back to `_save_workspace_state`.
- Measured on isolated copies of the production documents (5,903 inbox envelopes, 8,533-row workspace) with a 130 s run that observes four real terminal sessions, four parked Chat retries and one real transition per tick: one patrol tick 2,112 ms -> 30.5 ms, event-loop stall 2,538 ms -> 692 ms at the once-a-minute snapshot commit (~1 ms otherwise), `/health` p99 2,070 ms -> 1.43 ms, session-list p99 2,065 ms -> 1.50 ms. See the [measurement and validation](docs/working-logs/2026-12-11-inbox-and-patrol-commit-stalls.md).

### fix(chat): stop an ambiguous inbox receipt from owning its tab's queue

- Split durable delivery evidence into `chat_delivery_evidence.py`: a `delivery_rejected` completion without `delivery_uncertain` now reports `rejected` (the submit failed before the transport confirmed a provider write) while a rejection carrying `delivery_uncertain` stays ambiguous (`started`), and a later real terminal edge still wins. `rejected` is deliberately *not* treated as proof that no prompt landed, because stdin-based providers can fail after the write.
- Give a direct `uncertain` receipt a durable exit in `ChatMessageInbox.reconcile` without replaying it: `queue_released` is set by a proven rejection, by an idle provider plus a strictly newer real turn (ordered by stream sequence, never by wall clock), or by a 10-minute bounded window. `pump()` ignores a released receipt when deciding the tab fence, so later Hub messages drain, while the card stays visible for an explicit Dismiss or Retry.
- Add `POST /api/workspaces/tabs/{tab_id}/messages/{message_id}/dismiss` (bare `DELETE` stays unsent-only), keep `POST .../retry` for an explicit resend under a fresh `hub-message-<id>-r<n>` turn id, and expose Dismiss/Retry with a bounded action error plus a "later messages continue" status in `ChatMessageInbox.vue`. Both actions read the durable turn first and refuse a live or already-finished delivery; question-answer and background-child receipts never offer them. See the [incident notes](docs/working-logs/2026-12-10-chat-message-inbox-uncertain-recovery.md).

### feat(context): load workspace state, CLI detail and docs on demand instead of at Turn 1

- Stop asking every worker to read the full workspace `snapshot.md` on Step 1. Assignments, bootstrap, review and recovery prompts now carry a bounded inline state summary (task counts plus up to three active-task one-liners) and this task's own `status`/`review_cycle`/blockers/uncertain-delivery state; the snapshot file stays a cross-task lookup reached through `claude-hub task status <id> --brief` only when history is actually needed.
- Bound the derived snapshot itself (`MAX_SNAPSHOT_TASKS` 32->10, `MAX_SNAPSHOT_SESSIONS` 24->12, shorter excerpts, 24 KB hard ceiling with counted omissions) so a 40-task workspace renders 16.7 KB instead of 77.7 KB, while keeping the committed state hash, ownership, blockers, latest-report state, next step, heading and `Source SHA-256` contract that the board, Feishu cards and CLI rely on.
- Slim `HUB_RUNTIME_GUIDANCE` (6,185 B -> 4,334 B), `EXECUTION_POLICY` (1,802 B -> 1,462 B), the interactive-question system prompt (1,259 B -> 915 B) and the worker/reviewer bootstrap prompts (1,780 B -> 1,133 B): capability map, contract-first disjoint fan-out (roughly 3+ independent files or isolated read-only/heavy work, one writer per scope, evidence handoff), tool batching and hard guardrails stay inline while per-command tours move to `--help`.
- Fold the duplicated report/curl/`call_id` essay in the assignment prompts into one CLI example plus a valid fallback JSON body, and add `claude-hub session report --acked-call-id` with retry semantics in `--help` so the ACK contract is discoverable on demand.
- Add inline cold-recovery evidence (latest worker report state, cycle and changed-file count plus the last blocking review excerpt) so a cleared worker no longer depends on the file to know what persisted.
- Trim `AGENTS.md`/`CLAUDE.md` from 8,086 B / 125 lines to 4,464 B / 42 lines (byte-identical), moving the five-layer map, session-command detail and navigation index into [entry-doc reference details](docs/AGENT_WORKFLOW.md#entry-doc-reference-details), and lower the matching `context_budget.json` ceilings (now version 2) with new snapshot/summary/entry-doc limits. Measured Hub-owned Turn-1 text drops 26.1% (reviewed) to 29.4% (autonomous complex); the Step-1 snapshot read drops from 15.7 K to 4.5 K tokens at most and disappears for ordinary starts. See [measurement and validation](docs/working-logs/2026-12-10-progressive-context-disclosure.md).

### feat(analytics): add persistent SWR snapshot cache, single-pass timing bundle, `schedule --delay`, and bottleneck execution guardrails

- Add persistent Stale-While-Revalidate (SWR) compressed snapshot caching (`backend/claude_hub/services/analytics_swr_cache.py`, `<runtime_home>/cache/analytics_swr/*.swr`) with atomic `tmp -> os.replace` writes, an L1 in-memory LRU cache, single-flight background revalidation on TTL expiry or local calendar-day rollover, monotonic generation fencing on `refresh=true`, and low-priority startup/background prewarming across `today`, `7d`, `30d`, and `all` (`main.py`), while preserving underlying per-file `(mtime_ns, size)` incremental parsing, `(thread_id, message_id)` deduplication, and per-message local dates.
- Add single-pass `GET /api/timing/bundle` (`backend/claude_hub/services/session_timing_bundle.py`, `api/timing.py`, `session_timing_worker.py`, `TimingEfficiencyPanel.vue`) with `bundle_stream_index_scope()` stream-index reuse (`session_timing_rollup.py`), `precomputed_after` window reuse (`session_timing_stats.py`), and shared `timing_bundle` SWR group coalescing across `/bundle`, `/overview`, `/insights`, and `/compare` (plus 4-window sibling projection on `/api/token-usage`) so opening or switching windows no longer queues three serial subprocess requests behind `Semaphore(1)`.
- Add `--delay <duration>` (such as `30s`, `5m`, `2h`, `4h`, `1h30m`) to `claude-hub schedule create` and `claude-hub schedule update` (`backend/claude_hub/cli/commands/schedule.py`), and normalize timezone-aware ISO `run_at` timestamps (`+08:00`, `Z`, etc.) to local naive `datetime` across schedule models and registry/dispatcher comparisons (`models/schema_domains/schedules.py`, `workspace_manager/scheduling/{registry,dispatcher}.py`, `_workspaces.py`) so offset-bearing `run_at` payloads no longer raise HTTP `500`.
- Add concise execution discipline guidance in `agent_stream/providers/guidance.py`, `dot/prompts.py`, and `goal_run/prompts.py` (within `context_budget.json` byte ceilings) covering non-blocking `--delay` scheduling over long synchronous `sleep`/`while` polling, parallel read-only tool batching, durable background subagents/Hub Tasks for `>15m` subtasks, and `data: [{name, content}]` (`DATA[name]`) for multiline or backtick payloads in MASO `exec`, alongside bounded backoff retry (`request_idempotent_with_retry` in `maso_http.py` and `provider_quota.py`) for idempotent `GET` probes encountering transient `httpx.RemoteProtocolError` or `httpx.ReadError` without replaying non-idempotent `POST` deliveries. See [design and validation](docs/working-logs/2026-12-10-analytics-swr-and-bottlenecks.md).

### feat(chat): deliver background sub-agent results into the live turn and fuse them into the timeline

- Add a strict `delivery="inject"` path in `runtime/input.py` (with `can_inject_active_turn_in_place`) that writes a finished child result into the active parent turn through the provider's native steering channel (Claude stream-json stdin, Codex `turn/steer`, MASO next turn) with Steer-First ordering: the provider write happens before any Hub event, so a rejected injection publishes nothing, keeps the superseded turn/epoch/adapter state untouched, and never reaches `cancel_active_turn`. Approval/question-parked turns and providers without native steering always take the turn-end handoff instead.
- Shorten the parent wakeup: `notify_grace_seconds` drops from `2.0` to a `0.25` settle window that is skipped entirely when the parent has no turn in flight, and the inbox now learns about a released turn guard from a runtime listener (`ProviderSession._turn_guard_release_listener`), a readiness sequence, and bounded `0.1–1.6 s` probes instead of the fixed `3.0 s` redrain. An authoritative pre-write rejection reopens the durable `submission_started` fence so the result is retried exactly once at the boundary.
- Give every envelope a structured `hub_message.subagent_results[]` entry (name, turn, status, provider/model, bounded summary) even for a single child, expose `kind`/`subagent_id`/`subagent_name` on the receipt contract, and keep the bulky provider prompt out of the published timeline metadata.
- Fix three delivery gaps found in review: `ChatMessageInbox.pump` no longer stops at an accepted item (only `dispatching`/`uncertain` block the tab, and a `subagent_result` may still join an accepted turn while ordinary messages wait); an injectable child result now passes the Goal gate for an active, non-strict-review, non-read-only Goal continuation, keeping the Goal protocol quarantine and advancing `current_turn_id`/`pending_step_id`/`plan_turn_id` (or `provider_owned_turn_ids` for provider-native Goals) to the continuation turn; and an injection re-checks the turn guard after `before_send`, restores `_quarantined_turn_id` on rejection, turns pre-write provider failures into an authoritative retriable rejection instead of stranding the receipt in `uncertain`, and carries claude-native interrupted-turn context on acceptance.
- Replace the composer's bare `<ul><li>… · queued</li></ul>` receipt list with titled delivery pills (`Delivering to active turn…`, `Ready · delivers after current step`, error state with recovery) that expand in place and open the sub-agent drawer, and render delivered child results as a fused timeline card (`ChatSubagentDeliveryCard.vue`) instead of a right-side user bubble carrying `[Hub Sub-agent Result]` protocol text. Editing such a turn is refused server-side. See the [design notes](docs/working-logs/2026-12-10-subagent-result-injection.md).

### fix: capture interrupted work before planned restart drains

- Treat an idle managed Chat as active while its child agents run or their result notifications await delivery. This preserves the task recovery budget and protects the waiting worker from retirement.
- Resume verified working task Chats once and requeue interrupted blind reviews in the same review round when the operator opts into planned restart recovery.
- Drain manual and managed Chat streams concurrently under the shutdown deadline. If a blind review fails to resume, continue restoring the other reviews and Chats.
- Save eligible Chat turns as soon as input admission closes. Bound component shutdown times so a slow monitor or WebSocket connection leaves time for stream teardown. See the [restart recovery notes](docs/working-logs/2026-12-09-planned-restart-recovery.md).

### feat(antigravity): add bounded in-turn transient error recovery and conversation continuation

- Add bounded in-turn retry and `--conversation <id>` continuation (`_MAX_TURN_RECOVERY_RETRIES = 2`, `_TURN_RECOVERY_RETRY_DELAYS = (0.5, 1.0)`) in `backend/claude_hub/services/agent_stream/providers/antigravity.py` and `antigravity_events.py` for transient upstream HTTP `404` (`NOT_FOUND`), timeouts (`DEADLINE_EXCEEDED` / `stream idle timeout`), stream/connection drops (`EOF` / `connection reset` / proxy EOF / `5xx` `UNAVAILABLE` / `INTERNAL`), and non-cancelled abnormal process exits, while strictly excluding authentication, location/eligibility, Solo Mode permission, quota (`429`), invalid model/argument, and TLS certificate errors.
- Send a continuation prompt on `--conversation <id>` restarts when tool or sub-agent steps have already run in the active turn, replay the original prompt with preserved `_inflight_images` on cold-start failures before `init`, emit `STATUS` retry notifications (`provider_status="retrying"`), register retry backoff windows in `WatchdogMixin._note_raw_provider_wait` (while dropping late `retry_status` records during `cancel_turn` teardown), accumulate per-step token usage across retry attempts, and suppress duplicate terminal completions when `agy` exits after emitting `result`.
- Normalize `agy` `step_type="subagent"` (`invoke_subagent` with `subagent_info`) and sub-agent management tool steps (`send_message`, `manage_subagents`) into `TOOL_CALL_STARTED`/`TOOL_CALL_COMPLETED` and `STATUS(provider_status="subagent_lifecycle")` events, track active native sub-agents, child transcript progress, and `agy` stderr background-task wait notices (`root agent idle; waiting ... for N background task(s)`) in `AntigravitySession.has_pending_background_work()` and `WatchdogMixin._waiting_for_external_activity()` so long-running native sub-agents do not trip `STREAM_INACTIVITY_TIMEOUT_S`, and route genuinely silent stream stalls through bounded in-turn recovery (`recover_active_turn_after_inactivity`) before falling back to inactivity reaping. See [design and validation](docs/working-logs/2026-12-09-antigravity-transient-error-recovery.md).

### feat(timing): add isolated session timing analytics, Efficiency & Bottlenecks UI, and paired replay benchmark

- Add read-only Agent execution timing, system bottleneck attribution, and forensic root-cause mining (`backend/claude_hub/services/session_timing*.py`, `api/timing.py`, `cli/commands/timing.py`) over existing SQLite `stream_events` (`stream_kind` indexed pruning, zero schema migration) and durable Hub documents, exposed via `GET /api/timing/{overview,sessions/{id},tasks/{id},insights,compare}` and `claude-hub timing overview|session|task|insights|compare` (plus Dot `TOOL_GUIDE` wiring).
- Upgrade `compare_timing_windows_sync` (`backend/claude_hub/services/session_timing_stats.py`) with per-step normalized geometric-mean / session-clustered Bootstrap 95% CIs, provider-mix TVD (`> 0.15`) confounding suppression, and SQLite Goal `strict_review_history` + Workspace Task `review_passed`/`review_failed` Pareto quality guardrails, paired with a 20-task offline frozen replay benchmark (`backend/evals/harness_efficiency_golden_v1.json` and `backend/scripts/harness_paired_eval.py`).
- Integrate a low-bandwidth `Efficiency & Bottlenecks` second tab into `TokenUsageMenu.vue` (`TimingEfficiencyPanel.vue` and `timingEfficiencyDisplay.ts`: 4-state verdict banner, 3 Pareto KPI cards, Top-3 actionable playbooks, collapsed secondary folds, and lazy modal-open fetching), backed by an out-of-process `nice -n 19` single-flight analytics worker (`session_timing_worker.py`, owner-scoped kill-on-cancel, zero `uvicorn` GIL contention) and collision-proof persistent incremental sidecar SQLite rollups (`session_timing_rollup.py`). See [design and validation](docs/working-logs/2026-12-08-session-timing-analytics-v1.md).

### fix(feishu): eliminate MainThread CPU burn from per-request SSLContext reloads and realtime cache scans

- Cache thread-local default `ssl.SSLContext` instances in `backend/claude_hub/services/proxy_rules.py` (`default_ssl_context` / `ssl_context_cache_key`, keyed by thread ID plus `(SSL_CERT_FILE, stat, SSL_CERT_DIR, stat)`) and pass them via `verify` in `create_async_client` so outbound HTTPX transports stop re-parsing CA bundles from disk on every client creation while remaining thread-safe and rotation-aware.
- Share a module-level, event-loop-scoped `WeakKeyDictionary` pool of `httpx.AsyncClient` instances across `FeishuWebClient._do_request` calls (`follow_redirects=False`) in `backend/claude_hub/services/feishu_web_session/client.py` with a stateless `_NullCookieJar`, neutral `base_url`, FastAPI lifespan shutdown (`close_pooled_feishu_http_clients` in `main.py`), and transparent per-request fallback for `follow_redirects=True` or monkeypatched `create_async_client`.
- Sync transport chat/alias tables once per call and filter cached messages by `from_id in owner_ids`, scope, `_is_newer_reply` / active window, and chat-key membership before invoking `describe()` in `FeishuRealtimeEventRouter.has_owner_replied` and `owner_active_in_p2p` (`backend/claude_hub/services/feishu_realtime_events.py`).

### fix(subagents): prevent Hub subagent tabs from leaking into manual Terminal/Chat session lists

- Stop stripping `subagent_id`/`parent_tab_id` on viewed subagents (`SubagentService._close_after_grace`), archived restore (`RetirementMixin.unarchive_tab`, now rejecting manual restoration with HTTP `409`), or web-origin turns (`dispatch.py`), backfill legacy `subagent_id` from `CLAUDE_HUB_SUBAGENT_ID` during state load (`state.py`), reconcile `parent_tab_id`-only orphans at startup, reject/drop subagent IDs from sidebar pins (`api/tabs.py`), and exclude Hub subagents by default from `claude-hub tab list`, `claude-hub tab status` (`--include-subagents` to opt in), and Feishu tab cards.
- Exclude `isSubagentTab(tab)` (`subagent_id || parent_tab_id`) from `manualTabs`, `chatTabs`, `archivedManualTabs`, `archivedManagedTabs`, `activeTab`, and pane assignments in `frontend/src/stores/terminal/index.ts` (as well as `App.vue` Terminal empty-state and `SessionCreator.vue` `cwdChoices`) while preserving manual new/duplicated/forked sessions, include `subagent_id`-only blind reviewers in Agent Workspace's `Subagents` view and `Needs you` -> `Agents` scope (with `sub` badges and inline reply disabled), and replace pane-switching/unarchiving subagent jumps (`useParentSubagents.ts`, `useWorkspaceRuntime.ts`, `ChatNativeSubagentOverlay.vue`, `ChatHubSubagentLink.vue`, and `?tab=` deep links in `App.vue`) with a read-only `HubSubagentInspectorDrawer.vue` detail drawer.

### feat(cross-review): refactor Cross-Review & Slim to Blind-Review-First with worktree/model-routing fixes and timeline cards

- Switch `cross_review_slim` (`not plan_first`) in `GoalRunController` and `strict_review.py` to a cold-start **Blind-Review-First** workflow: launch Round 1 blind review asynchronously on Goal start without running an author Turn 1 first, strip the worker completion claim and checkpoint from Round 1 so the reviewer receives only objective facts (original user intent and verification commands/exit codes from `AgentStreamStore`, repo path, branch, `merge_base..HEAD` full SHAs and file diff stats) plus a five-dimension adversarial code review and subtractive-refactoring checklist, dispatch the original author only on `BLOCK` (with `<= 2000`-char bounded author response and `prev_head..HEAD` incremental diff on Round 2+), and keep the read-only reviewer session open (`keep=True`, closing failed attempts) for follow-up questions.
- Expand Git/worktree discovery in `strict_review.py` to support both `*_worktrees?/<slug>` and nested `worktrees/[<repo>/]<slug>` layouts plus parent-tab recent tool directories verified via `git rev-parse --show-toplevel`, prefer `origin/HEAD` / `origin/main` / `origin/master` / `origin/develop` before local branches when computing `merge_base`, raise `_MAX_GIT_SUMMARY_CHARS` to `6000`, and scale the review timeout dynamically from `900s` to `1800s` for large diffs (`> 20` files or `> 1000` changed lines).
- Harden reviewer candidate ranking and parameter pass-through in `cross_reviewer.py` and `strict_review.py`: keep unexhausted (`remaining > 0`) user-configured `preferred_candidates` strictly ahead of unconfigured fallback tiers (`below_reserve` sorts only within each tier), prioritize cross-vendor/major-architecture reviewers ahead of same-vendor variants, exclude auto-discovered lightweight/fast models (`superfast`, `flash`, `fast`, `mini`, `lite`, `nano`, `haiku`, `small`, `instant`, `turbo`) from strict-review auto fallback pools, resolve active worker model `spec_key` across all providers (`get_spec(tab.agent_type).model_env_key`), load `cursor_models` on `effort` or `fast`, and forward `fast` to `SubagentCreate`.
- Add an optional single-run reviewer override control (`strict_review_reviewer`) to `CrossReviewDialog.vue` and render full `PASS` / `BLOCK` coverage, untruncated summaries, `P2`/`P3` slimming suggestions, and an **Open review session** jump action directly in the main Chat stream via `GoalCrossReviewCard.vue` (and `GoalStatusBar.vue`). See [design and validation](docs/working-logs/2026-12-09-cross-review-slim-blind-first-worktree-routing.md).

### fix(subagents): enforce soft-TTL quota windows, align Lightweight tier fallback, and add `agent run --tier`

- Isolate per-window rollover staleness onto `QuotaLimit.stale` in `provider_quota.py` (`_QUOTA_CACHE_TTL = 120.0`, `_QUOTA_HARD_STALE_TTL = 900.0`) so a single elapsed bucket no longer marks an entire `ProviderQuota` stale while sibling windows remain active, and trust recent (`as_of <= 15m`) soft-TTL cached readings in `cross_reviewer.py` (`is_candidate_quota_exhausted` / `is_candidate_below_reserve`) whenever a limit's `resets_at` is still in the future while automatically releasing elapsed (`resets_at <= now`) windows.
- Align `resolve_priority_target("lightweight")` with the Settings contract (`lightweight_candidates -> preferred_candidates -> _live_maso_candidates(lightweight=True) -> _live_maso_candidates() -> _available_cli_candidates`) and partition `quota_reserve_percent` within configured preferences before unconfigured fallbacks; derive unpinned `AgentType.ANTIGRAVITY` family from its model catalog instead of hardcoding `"argon"`, merge shipped `_STATIC_MODELS` defaults into `_static_options` in `native.py`, propagate resolved `fast=True` across Workspace tasks / `dot delegate` / `SubagentService`, infer providers from priority preferences and catalogs on model-only `dot delegate --model`, fix `ANTHROPIC_MODEL` and `spec_key` active-tab model lookups in `subagent_review.py` / `_review.py`, and reuse idle Workspace reviewers in `cross_targets` priority rank order.
- Remove the `AgentType.ANTIGRAVITY` `solo_mode=False` override in `claude-hub agent run`, add `--tier primary|lightweight` (`SubagentCreate.tier`) across CLI and `SubagentService._resolve_subagent_defaults`, and refine `EXECUTION_POLICY`, `_AGENT_RUN_GUIDANCE`, `goal_run/prompts.py`, `dot/prompts.py`, and `LIFECYCLE_RECIPE` within context byte budgets so heavy subtasks default to provider-less `claude-hub agent run` while preserving short local read-only native lookups and bounded exploratory fan-out inside subagents. See [design and validation](docs/working-logs/2026-12-09-subagent-priority-quota-and-agent-run-tier.md).

### feat(antigravity): default Antigravity sessions to Solo Mode across frontend and backend launchers

- Keep `soloMode` enabled by default when selecting Antigravity in `AgentConfigFields.vue` and `SessionCreator.vue` (and restore `soloMode = true` when switching from `terminal` or `maso` to a solo-capable provider), include `antigravity` (and `cursor`) in `WorkspaceTriagePro.vue` handoff Chat `soloMode` defaults, and fall back to solo-capable defaults when `solo_mode` is omitted in `TabActionsMenu.vue` and `useWorkspaceAgentManager.ts`.
- Default `solo_mode=True` for new Antigravity tabs, processes, CLI `tab create`, and `SubagentService` subagents (`TerminalTabCreate`, `TTYDManager.create_tab`, `TTYDProcess`, `cli/commands/rest.py`, `cli/commands/subagents.py`, `services/subagents.py`) while omitting `solo_mode` in `claude-hub agent run --provider antigravity` when `--solo/--no-solo` is not passed so parent-Chat `solo_mode=False` inheritance is preserved, respecting explicit `solo_mode=False` opt-outs, and continuing to omit `--dangerously-skip-permissions` in Plan mode.

### fix(harness): preserve delivery rejection details, gate quarantined dispatch, and inject Turn-1 env snapshot

- Preserve `submit_exception` `error_class` and secret-redacted `detail` on `ERROR` and `TURN_COMPLETED` (`delivery_rejected=True`) events in `backend/claude_hub/services/agent_stream/runtime/input.py` with fresh UTC timestamps (`replace(ctx, now=datetime.now(timezone.utc))`).
- Gate queued and scheduled `ChatMessageInbox` dispatch in `backend/claude_hub/api/routes/agent_stream/messages.py` (`ensure_chat_runtime`) when a transport remains quarantined (`capabilities().recovery_required`) or on a failed stream generation (`_stream_failed_generation == _stdout_generation`) after attempting non-destructive MASO delivery reconciliation (`_finish_conversation_adoption` / `_reconcile_uncertain_delivery`).
- Inject a bounded (`<= 1024` bytes), zero-secret, read-only (`git --no-optional-locks`) Turn-1 startup environment snapshot (`cwd`, `git` root/branch/dirty count, repo `.venv` paths, and workspace guidance/ignore anchors) once on local sessions in `backend/claude_hub/services/agent_stream/providers/guidance.py` and `session.py`.

### fix(maso): prevent false-positive silent-stream reaping during KeepAlive backoff and stale attention hints on follow-up turns

- Normalize MASO `status_record` SSE notifications (`KeepAlivePlugin` retry backoff and recovery) into in-place `STATUS` snapshots (`provider_status="retrying"` / `"recovered"`) in `MasoEventAdapter`, track scheduled retry sleep windows (`_provider_retry_until`) in `WatchdogMixin` so backoff sleeps up to 600s suppress false-positive `STREAM_INACTIVITY_TIMEOUT_S` reaping and advance `_last_event_at` to the wake timestamp (clearing only `"main"` on root generation activity so concurrent sub-agent retry windows are preserved), and probe MASO `/status` from `MasoHttpSession._watch_settlement` during quiet in-flight turns to emit `hub_tree_waiting` when remote execution is still active.
- Add bounded exponential-backoff retry for `GET /status` (`_request_status_with_retry`) and automatic SSE stream reconnection with `Last-Event-Id` replay and idempotent state catch-up (`_reconcile_reconnect_state`) in `MasoHttpSession` while remote sessions or sub-agent trees are active, and reconcile post-root-completion disconnects non-destructively (`_status_can_reconcile_delivery`) without aborting running sub-agents on follow-up continuation.
- Restart stopped `SessionTailer` consumer loops on `send_message()` even when `_hard_failed` is `False` (such as after `_reap_active_turn_locked`), report `AgentRuntimeStatus.WORKING` from `_native_runtime_snapshot` while a new turn's submission is in flight (`_submission_in_progress` / `_active_turn_id`), stamp `TerminalAgentStatus.sampled_at` as aware UTC (`datetime.now(timezone.utc)`) in `ManagerStatusMixin`, ignore pre-turn `runtimeSample` snapshots (`sampled_at < turn.startedAt`) in `runtimeStatusFor` / `ChatTurnWorking.vue`, and coalesce concurrent `fetchAgentStatuses()` calls in `agentStatusPolling.ts`.
- See [investigation and validation](docs/working-logs/2026-12-08-maso-stream-silent-and-followup-recovery.md).

### feat(voice): smooth 4009 session takeover, dynamic Hub/Dot prompt context, and wake-word continuous mode

- Replace hard 4009 rejection on same-Chat WebSocket reconnects or cross-window takeovers in `backend/claude_hub/api/voice.py` and `frontend/src/features/chat/voice/useVoiceSession.ts` with serialized per-tab handoff: evict the superseded connection with `code="superseded"` and close code `4010` (which releases audio hardware and never auto-retries), wait up to 5s for the prior session's history commit and native inference cleanup, and remember pre-`ready` client closures so rapid `Dot <-> Companion` mode switches never get stuck in `Unavailable`.
- Enrich `VoiceCompanion` (`backend/claude_hub/services/voice/companion.py` and `HubChatBridge.companion_context` in `api/voice.py`) with concise Claude Hub platform mechanics, bilingual ASR homophone anchors (`CloudHub` -> `Claude Hub`, `泰德` -> `Ted`, `菲莉` -> `Fairy`, `多特` -> `Dot`, `盲审`, `待验收`), and bounded (`<= 1600` chars) secret-redacted dynamic session context: injecting the custom secretary identity (e.g. `Ted`), active Focus priorities, and open Tracked Hub Tasks on the Dot tab, or the Workspace, primary agent, active Goal, and linked Hub Tasks on ordinary Workspace tabs.
- Add an optional Wake-Word + Continuous Follow-Up state machine (`standby -> awake -> follow_up`) in `backend/claude_hub/services/voice/wake.py`, `session.py`, `preferences.py`, `config.py`, and `ChatVoicePanel.vue`: persisting wake policy in `voice/preferences.json` (`PUT /api/voice/wake-policy` and WebSocket `wake_policy`), stripping wake prefixes on one-shot `[wake word] + [command]` utterances, opening a timed `awake` window on wake-only calls, entering an auto-renewing post-TTS `follow_up` window for multi-turn conversation, returning immediately to `standby` on dismiss phrases (`没事了`, `退下吧`, `that's all`) or timeout, blocking unwoken barge-in/ducking in `standby`, and bypassing wake words on Hold-to-talk and typed text. See [design and validation](docs/working-logs/2026-12-08-voice-companion-handoff-context-wakeword.md).

### fix(steer): unify cross-provider in-place steer readiness and preserve subagents across Chat and Goal steers

- Unify in-place steer readiness probing on `ProviderSession.can_steer_in_place()` across `SessionCore`, `MasoHttpSession`, `CodexProtocolSession`, and `ClaudeSession` (exposed via `SessionTailer.can_steer_active_turn_in_place` and `TailerManager.can_steer_active_turn_in_place`), eliminating MASO-specific private `getattr` checks in `api/goal_runs.py` and preventing `runtime/input.py` and `api/routes/agent_stream/dispatch.py` from emitting false `steered=True` edges when runtime state (such as Codex `_pending_questions` or a non-reusable Claude process) requires a cancel-and-resend fallback.
- Steer active `provider_native` Goals (`NativeGoalCoordinator.mutate(..., "steer")` and `api/routes/goal_provider.py`) in place via `delivery="steer"` (`turn/steer`) without calling `set_goal({"status": "paused"})` or `stop_turn()` (`turn/interrupt`) when `can_steer_in_place` is `True` (pausing via `before_steer_fallback` before `cancel_active_turn` and resuming `active` if in-place steer falls back under `_send_lock`), preserving running Codex native `spawnAgent` subagents, and fold waiting `ChatMessageInbox` `subagent_result` items into non-read-only automatic Goal continuation turns (`turn_metadata.origin == "goal"`, `user_steered=False`) in `dispatch.py`.
- Retire cancelled Cursor ACP `subagent_spawned` child session IDs in `CursorCliTranscriptAdapter._clear_turn_state`, clear in-flight reasoning on `CodexOwnership._clear_turn_state`, retain multi-steer discarded turn IDs on `TraexSession`, and synchronize Claude `Agent` terminal lifecycles and cancelled standalone subagent tool cards across steered turns in `frontend/src/features/chat/timeline/reducer.ts` and `subthreads.ts`.
- See [cross-provider matrix and validation](docs/working-logs/2026-12-08-cross-provider-steer-subagent-convergence.md).

### fix(goal-steer): preserve running MASO native subagents during active Goal steering

- Skip pre-cancellation (`manager.cancel_turn()` -> `POST /api/sessions/{id}/control`
  `{"action": "abort"}` + `POST /api/sessions/{id}/exit`) in `GoalRunController.steer()`
  / `_cancel_goal_turn(..., for_steer=True)` when the active turn can be steered
  in-place (`_can_steer_goal_turn_in_place`), so `_dispatch_goal_turn` hands the
  steered turn directly to `SessionTailer.send_message(..., delivery="steer")`
  (`MasoHttpSession._steer_text` with `send_timing="next_turn"`) both while the
  root agent is running and while it is IDLE waiting on `_watch_settlement` for
  native subagent `SendMessage` reports.
- Ignore superseded in-place steered turn completion edges (`steered=True`) in
  `_notify_goal_turn_completed`, `GoalRunController.on_turn_completed`,
  `RetirementMixin._publish_turn_completion` (`consume_turn_usage`), and
  frontend `useChatGoal.ts` / `chatGoalObservation.ts` so active and deferred
  Goals stay active, parent + child token usage migrates across steered epochs,
  and running subagents are not marked `Stopped` or `Sub-agent cancelled`.

### fix(token-usage): reconcile Hub and provider-native subagent token accounting

- Flush in-flight main and child sub-thread usage onto `TURN_COMPLETED` events via
  `AgentStreamAdapter.consume_turn_usage` in `retirement.py` and `watchdog.py`,
  preserve pre-turn `(run_epoch, None)` Codex child usage when `turn_id` binds,
  and retain pruned subagent lineage in `subagents.json["archived_lineage"]`.
- Roll up 1st/2nd-level Hub subagents, retired workspace parent `tab_id` links,
  and `subagent-reviewer:sa-<id>` task reviewers into parent Chats and Tasks,
  and reconcile local MASO `Task`/`Fork` children, Claude `toolUseResult.usage`
  and `subagents/agent-*.jsonl`, Codex `parent_thread_id` rollouts, and Cursor
  `store.db` native subagents with incremental file-signature caching and exact
  `Main + Child == Totals == sum(by_model)` conservation.

### fix(chat): preserve unpersisted interrupted turn context across Steer and Stop

- Track per-provider turn persistence on cancellation across Cursor ACP
  (`store.db` `ConversationStateStructure.turns` checkpoint count), Claude
  (`system/init` and `.claude/projects/<slug>/<sid>.jsonl` user record count,
  cleaning up `queue-operation`-only stubs before `--session-id` relaunch),
  Codex (`turn/start` acceptance and thread verification), and MASO
  (`POST /messages` acknowledgment, `message_injected` confirmation for queued
  steers, and `_rotated_conversation_seed` inclusion of in-place steered turns).
- Automatically prepend unpersisted interrupted user prompts, image attachments,
  completed tool call summaries, and partial assistant drafts inside a
  sentinel-wrapped `<<<INTERRUPTED_TURN_CONTEXT_V1>>>` block on the next turn
  while restoring first-turn `<claude_hub_instructions>` when the first turn was
  rolled back, without duplicating history when in-place steering or provider
  persistence already retained the turn.
- Keep `turn_started.summary` (`visible_text`), `turn_started.attachments`, and
  transcript normalization/fork paths free of internal continuation blocks.

### fix(codex): invalidate discovered model cache and restart stale app-server on CLI catalog upgrades

- Key `_DISCOVERED_CATALOG_CACHE` in `CodexConfiguredSession` (`services/agent_stream/providers/codex.py`) by the on-disk `models_cache.json` model-ID tuple alongside `(agent_type, codex_home, network_fingerprint)` so CLI upgrades that add new models to `models_cache.json` immediately invalidate the 30-minute discovered `model/list` cache instead of demoting newly added models behind stale `model/list` snapshots.
- Reset discovered model/mode metadata when `CodexConfiguredSession.start()` replaces a terminated `codex app-server --stdio` process, and trigger a clean `_send_lock`-serialized recovery restart in `prepare_capabilities()` and `_prepare_for_send()` when an idle session's running `app-server` predates newly cached models in `models_cache.json` (deferring restart without polluting `_DISCOVERED_CATALOG_CACHE` while a turn is in flight, and avoiding repeated restarts for cache-only models).
- See [investigation and validation](docs/working-logs/2026-12-02-codex-catalog-refresh.md).

### fix(voice): bound Companion cold-start stream catch-up and compaction timeouts

- Add `AgentStreamStore.tail_pivot()` and `HubChatBridge._fast_forward()` so
  cold-start (`since < 0` or `history_reset`) and large catch-up gaps on
  long-lived Chat tabs fast-forward cleanly to the trailing 64-event window
  while preserving cursor anchor validation and `bridge.recall()` access to
  older stream events.
- Pass `interactive=False` with a `>= 30s` timeout from `voice_websocket`
  `summarize()` into `stream_reply()`, disable aggressive `(2.0, 3.0, 5.0, 8.0)`
  first-token read timeouts for large/non-interactive compaction requests, remove
  per-page `schedule_compact()` calls from `VoiceSession._respond()` catch-up
  loops, and add exponential failure backoff in `VoiceCompanion.compact()`.

### feat(voice): enable Voice Companion mode on Dot Chat tabs

- Remove the `is_dot` direct-only restriction across `backend/claude_hub/api/voice.py`
  (`_validate_mode`, `GET /api/voice/status`, `PUT /api/voice/companion-llm`,
  `POST /api/voice/tabs/{tab_id}/ticket`, and WebSocket `companion_llm` /
  barge-in classifier handling) while ensuring `HubChatBridge.relay()` also
  yields Dot's system turn and wakes the inbox pump when a relayed instruction
  is durably queued or waiting on a Dot tab.
- Update `ChatVoicePanel.vue` and `useVoiceSession.ts` so Dot tabs display the
  **Dot / Companion** route switcher and **Companion provider / model** selector,
  honor `mode === 'companion'` without forcing `'direct'`, and label the message
  target `Dot` in direct mode and `Companion` in companion mode.

### feat(quota): Cursor balance and spend-limit quota collection and UI display

- Query Cursor's read-only ConnectRPC `aiserver.v1.DashboardService`
  (`GetCurrentPeriodUsage` with `includePooledUsage`, `GetPlanInfo`, and
  `GetCreditGrantsBalance`) using local Cursor CLI credentials
  (`~/.config/cursor/auth.json` / `~/.cursor/cli-config.json` / `CURSOR_HOME`),
  normalizing USD cent balances (`spendLimitUsage`, `planUsage`, and
  `creditGrantsBalance`) into `ProviderQuota` (`plan`, `credit_balance`,
  `enforcing`, and `QuotaLimit` windows).
- Expose `cursor` across `GET /api/quota`, `GET /api/models/catalog`,
  `claude-hub quota [--provider cursor]`, `QuotaMenu.vue`,
  `UnifiedModelSelector.vue`, `ChatModelPicker.vue`, and quota-reserve routing
  (`is_candidate_below_reserve` / `computeProviderQuotaBadge`), prioritizing
  personal spend/included limits over shared team pools unless the team pool is
  exhausted.

### fix(config): allow shared backend/.env keys across Settings and VoiceSettings

- Set `extra="ignore"` on `claude_hub.config.Settings.model_config` so a shared
  `backend/.env` containing `CLAUDE_HUB_VOICE_*` or other subsystem/launcher
  variables loads cleanly during startup without raising `ValidationError:
  extra_forbidden`, while preserving validation on all declared `Settings` fields.
- Declare `tts_stream: bool = True` on `VoiceSettings` so `CLAUDE_HUB_VOICE_TTS_STREAM`
  is parsed directly from the process environment or `backend/.env`.

### fix(voice): upgrade sherpa-onnx to 2.0.3 and refine CPU mixed-language prosody

- Upgrade `sherpa-onnx` / `sherpa-onnx-core` from `1.13.8` to `2.0.3` so Kokoro
  multi-language TTS tokenizes mixed Chinese-English clauses continuously through
  `lexicon-us-en.txt` + `lexicon-zh.txt` instead of fragmenting code-switched
  words into isolated `espeak-ng` utterances with reset pitch and extra pauses.
- Replace space-separated compound splitting with a dedicated Misaki-IPA
  engineering lexicon (`lexicon-tech-en.txt`) ordered ahead of `lexicon-us-en.txt`
  plus a cached runtime English morphological inflection supplement (`-s`/`-es`/`-ies`,
  `-d`/`-ed`/`-ied`, `-ing`), preventing `TokenizeFromLexiconStr` from dropping
  inflected words or misreading technical acronyms while guarding 2-letter
  uppercase prefixes (`XPath`, `UIKit`) against recursive CamelCase splitting.
- Smooth multi-clause CPU streaming prosody: keep `、` enumerations intact in
  `SentenceSplitter`, balance `>20`-unit unpunctuated spans at syntactic Chinese
  conjunction boundaries before C++ Kokoro hard-splits them, normalize `IPv4`/`IPv6`
  and `重` (`chóng`) technical polyphones, replace abrupt inter-clause boundary jumps
  with cosine micro-fades, capped silences and natural breath pauses, add a 20 s
  WebSocket `ping`/`pong` keepalive, and support SHA-256 atomic in-place upgrades of
  `kokoro-fairy-v1_0` via `CLAUDE_HUB_FAIRY_CPU_MODEL_SRC` in `scripts/voice-models.sh`.

### feat(chat): optional direct and companion voice modes

- Open a default-off text/voice panel, then explicitly enable microphone and
  playback. Direct mode talks to the existing Chat agent; Dot uses direct mode
  exclusively. Ordinary Chats can select a companion to discuss and relay work.
- Companion history and actual delivery receipts survive closing. Incremental
  worker updates, bounded compaction and original-record lookup preserve context
  without keeping a companion running for every Chat.
- Local Silero VAD, SenseVoice ASR and Kokoro TTS run through the optional
  sherpa-onnx voice extra. Text remains usable when audio is unavailable.
- Durable delivery acknowledgments preserve unconfirmed drafts. Truncated model
  output cannot relay partial commands, speech failures do not block delivery,
  and interrupting playback does not cancel accepted work. Pane changes release
  resources, with one microphone owner across active panes.
- Companion model settings and opt-in prompt caching are documented in
  [VOICE_MODE](docs/VOICE_MODE.md).
- Long replies use acknowledged playback frames instead of overflowing the
  browser buffer or truncating the answer. VAD alone no longer stops narration;
  non-speech events and playback echoes are filtered, explicit stop phrases
  affect only audio, and uncertain overlapping speech needs confirmation.
- Optional GPU voice service (`scripts/voice-service.sh`): Qwen3-ASR-1.7B with a
  coding-term context cuts recognition error from 0.177 to 0.109 CER. The Hub
  uses it while healthy and falls back to its CPU models per request, so hosts
  without a GPU are unaffected. GPU speech uses Qwen3-TTS-1.7B (voice Serena)
  through vLLM-Omni's OpenAI-compatible speech API, at about 0.09 real-time
  factor; Kokoro remains the CPU fallback.
- Cloned voice profiles: a Voice selector offers fixed voices served by Qwen3-TTS
  Base. Profiles come from a voice description or an owned recording. A
  speaker-embedding check regenerates sentences that drift to another voice.
- Voice v2 UI, latency, accuracy and CPU mode: redesigned voice panel with live
  microphone input meter, `GPU`/`CPU` engine badge, per-browser `Engine`
  (`Auto`/`CPU`) and `Speed` (`1×`/`1.15×`/`1.3×`) selectors, `Hold to talk`
  with instant utterance `flush`, candidate `Edit` into draft, and collapsible
  transcript. Progressive first-clause TTS synthesis + 1-ahead prefetch,
  non-blocking background history compaction, short-phrase LRU caching, SQLite
  stream-summary caching, homophone echo suppression, expanded wake-word/stop
  recognition, and natural speech normalization for commits/URLs/units/flags/pipes.
  `scripts/voice-service.sh` and `scripts/voice_service/server.py` also support
  standalone CPU operation (`VOICE_DEVICE=cpu`, ONNX or tuned PyTorch CPU) with
  HTTP/1.1 keep-alive and `/v1/audio/speech`.
- Streaming speech overlap, two-stage barge-in intent, per-Chat/global companion
  provider & model selection, and ZZZ Fairy-style voice presets: Direct mode
  narrates primary `text_delta` clauses incrementally via `DirectStreamNarrator`
  while the agent is still generating (skipping code, tables, and Hub Goal
  control blocks), `_speak_pending` overlaps synthesis across queued sentences
  without waiting for browser drain between clauses, and `OpenAISpeechClient` /
  `CloneSpeechClient` stream `speech.audio.delta` SSE PCM chunks (~240 ms first
  audio). Overlapping speech uses a 0 ms deterministic noise/backchannel/echo
  and command gate plus a bounded 0.6 s zero-thinking LLM classifier to separate
  active interruptions, stops, room side-talk/noise, and uncertain candidates,
  paired with 180 ms debounced playback ducking. Companion mode adds persisted
  per-Chat and global-default Provider/Model selection (`PUT /api/voice/companion-llm`
  and live WebSocket switching, highlighting low-latency fast-relay companion
  models with thinking disabled at ~280 ms TTFT), and `profiles.py` /
  `scripts/voice-profile.py` add `zzz-fairy` AI persona presets, profile
  ordering, and `fairy_comms` digital-terminal vocal FX.
- CPU low-latency streaming and distilled Fairy CPU voice: `SherpaSpeechEngine`
  streams sentence-preserving clauses (`split_cpu_tts_clauses`) with `~390 ms`
  first-audio latency, `240 ms` natural inter-sentence breath pauses, C++
  native `callback` early abort on barge-in (`~375 ms` release), zero-OOV
  technical lexicon normalization, automatic selection of distilled
  `kokoro-fairy-v1_0` (`fairy_cpu` at `1.0×` studio cadence alongside
  `kokoro_zh`), and custom-voice endpoint routing for fine-tuned Qwen3-TTS
  profiles, with `local_runtime_settings.json` hot-reload and `CLAUDE_HUB_VOICE_DEFAULT_VOICE`
  default GPU profile routing.

### fix(subagents,inbox): coalesce pending subagent wakeups, retire collected notifications, and fix sticky failed-deliver states

- Coalesce multiple unsent (`queued` / `waiting`) `subagent_result` notifications for the same parent Chat tab into a single consolidated wakeup envelope in `ChatMessageInbox.enqueue_subagent_result()`, and refresh `[Parent Sub-agents Status]` at dispatch time (`messages.py`, `subagent_parent_notify.py`) so the parent Chat receives all ready subagent results plus live sibling subagent statuses in one turn instead of serially queueing $N$ separate turns.
- Retire unsent `subagent_result` notifications from `ChatMessageInbox` (`retire_subagent_result`, `retire_collected_turn_notification`) and mark `parent_notify_status = "skipped"` when the caller collects a terminal subagent turn via `claude-hub agent result` (`GET /api/subagents/{id}/turns/...`), preventing already-handled subagent results from firing obsolete turns after a long parent turn or Goal review finishes.
- Separate subagent execution failure (`turn.status == "failed" | "timeout"`, surfaced via `SubagentSummary.last_summary` / `last_error`) from parent notification delivery failure: map cancelled parent notifications to `parent_notify_status = "skipped"` instead of `"failed"`, heal legacy `"Parent notification cancelled"` records on startup, treat already-accepted parent wakeup turns as delivered even if the parent turn is later stopped or fails (in both `completed()` and `reconcile()`), filter `lastCallerCollected` turns out of `failedDeliveries` / `pendingDeliveries` in `subagentJump.ts`, include `'queued'` notifications in `pendingDeliveries` and 2s active polling (`useParentSubagents.ts`), preserve failed lifecycle status for auto-closed subagents in `hubSubagentThread.ts`, and add a `Dismiss` button in `ChatSubagentWaitingFooter.vue`.
- Synchronize subagent state across user `steer` interruptions (`dispatch.py`, `subagent_parent_notify.py`, `chat_message_inbox.py`, `messages.py`, `input.py`, `manager.py`): fold unsent (`queued` / `waiting`) `subagent_result` envelopes and fallback-steered in-flight wakeup context plus live `[Parent Sub-agents Status]` into the steered turn's provider prompt (keeping `visible_text` unchanged) and mark absorbed envelopes `"completed"` (`parent_notify_status = "delivered"`) so pre-steer wakeups never hijack the Chat after the steered turn ends; treat in-place active-steered wakeup turns (`steered=True`) as `"completed"` without waking the inbox mid-steer; and keep `TailerManager.turn_in_flight()` true across fallback-steer teardown via `_steer_in_progress`.

### feat(models): unify model Fast mode across Codex, Cursor, Claude Code, UI selectors, and CLI

- Add unified Fast capability metadata (`supports_fast`, `fast_provider_model_id`, `current_fast`, and `ProviderSpec.fast_env_key`) across `/api/models/catalog`, `StreamCapabilities`, and all provider adapters:
  - **Codex**: detect Fast support from `serviceTiers` / `additionalSpeedTiers` in both live app-server `model/list` and `~/.codex/models_cache.json`, persist `CODEX_FAST=1`, inject `serviceTier="fast"` on `thread/start`, `thread/resume`, and `turn/start` (and explicit `serviceTier="default"` when hot-toggling Fast off), track `thread/settings/updated`, and pass `-c 'service_tier="fast"'` in terminal launches only when supported.
  - **Cursor**: collapse paired `-fast` model slugs (both effort families and standalone pairs such as `composer-2.5` / `composer-2.5-fast`) onto a single base model option with `supports_fast=True` and advertised `fast_provider_model_id` (never fabricating unadvertised `-fast` slugs), strip zero-width characters from labels, and fix bare `composer-2.5` default fast classification in `_parse_cursor_model_spec`.
  - **Claude Code**: expose `CLAUDE_FAST_MODE=1` and inject `{"fastMode": true}` via `--settings` / launch settings JSON only for Opus 4.8+ / default on Anthropic endpoints, never for unsupported models or custom proxy endpoints.
- Propagate `fast` across hot env switching (`CODEX_FAST`, `CLAUDE_FAST_MODE`), `SubagentModelPreference`, `SubagentCreate`, `CrossReviewCandidate`, `WorkspaceTask*`, `StartTaskRequest`, `DelegateRequest`, and `--fast/--no-fast` CLI options on `agent run`, `task create/run/start/update`, and `dot delegate`.
- Wire a single Fast mode toggle into `UnifiedModelSelector.vue`, `ChatModelPicker.vue`, `CodexModelSelector.vue`, `SessionCreator.vue`, `AgentConfigFields.vue`, `DotExecutionEditor.vue`, `TaskCreateDialog.vue`, and `SubagentSettingsDialog.vue` (visible only for Fast-capable models, with in-place capability refresh via `HOT_MODEL_ENV_KEYS` so toggling Fast never tears down active Chat streams).

### fix(goals,ui): decouple cross-review settings from live probes and open CrossReviewDialog instantaneously via SWR cache

- Decouple `GET`/`PUT`/`PATCH /api/goals/cross-review-settings` and
  `/api/subagents/settings` (`backend/claude_hub/api/goal_runs.py`) from
  blocking live provider catalog and quota probes: settings endpoints now read
  persisted defaults plus in-memory cached provider metadata/quotas immediately
  (`~2–9 ms` instead of `~4.8 s`) while detached background refreshes warm the
  caches without cancelling slow CLI probes (`agent --list-models`,
  `agyx models`, `agyx -p /usage`) on short request timeouts.
- Add non-blocking cache snapshots and shielded background refreshes in
  `provider_quota.py` (`snapshot_cached_provider_quota`,
  `read_provider_quota_best_effort`) and `agent_stream/native.py`
  (`cached_model_catalog_for`, `schedule_model_catalog_refresh`,
  `cancel_model_catalog_refresh_tasks`), trigger non-blocking startup prewarm
  in `main.py` lifespan, and prevent a slow Antigravity quota query from
  discarding fast Codex/MASO readings in `read_cached_quota_map`.
- Converge frontend `SubagentPrioritySettings` state into
  `frontend/src/composables/useSubagentSettings.ts` (shared cache, request
  coalescing, write-revision stale-GET guard, `claude-hub:subagent-settings-updated`
  synchronization, and idle prewarm scheduled from `App.vue`). Update
  `CrossReviewDialog.vue` to reuse cached defaults immediately on open without
  resetting `settingsLoaded` or flashing `Loading defaults…`, while silently
  revalidating in the background and preserving fail-closed error blocking on
  explicit HTTP/payload failures.

### fix(frontend): teleport nested Manage Environment Presets and Switch Environment modals to body

- Mount `EnvPresetManager.vue` inside `<Teleport to="body">` (`z-index: 1200`, `min-width: min(640px, 100%)`, immediate `visible` draft hydration, and capture-phase `Escape` ownership) so opening **Manage Environment Presets** from **Create New Session** (`SessionCreator.vue`) or **Resident Agent** (`ResidentAgentDialog.vue`) escapes the parent `.modal` / `.workspace-modal` `520px` transform-animated containing block without left/right `60px` clipping, and pressing `Escape` or clicking the backdrop closes only the top-most child modal.
- Wrap the **Switch Environment** modal (`.tam-overlay`) in `TabActionsMenu.vue` in `<Teleport to="body">` (matching `.tam-panel` and `.tam-delete-overlay`), raise `TaskEditDialog.vue` (`.task-edit-modal-overlay`, `z-index: 1050`) above teleported `TaskDetailDialog.vue` (`z-index: 1000`), and import `shared-dialogs.css` before component overrides in `ArtifactPreviewDialogs.vue` so `960px` Markdown preview width and `1400`/`1450` overlay stacking take effect.

### fix(feishu): tighten realtime triage intent filtering and suppress non-actionable topic replies

- Tighten Beat 1 realtime triage intent guidance (`triage_prompt` in `feishu_realtime_agent.py`) to default to `skip` unless a message explicitly asks the owner a concrete question, requests the owner's review/confirmation/decision, or reports a concrete fault/error/task needing troubleshooting—silently skipping rhetorical reactions (such as `'两个agent互改mr？'`), group-thread bystander chatter and context-free follow-ups in `topic_reply`, FYI review/progress notices (such as `'给你的mr提了一堆意见'`), bare links, and `cc`-only mentions so they neither push cards nor trigger `'Investigation could not be completed'` fallback cards.
- Suppress group topic replies directed exclusively at other `@`-mentioned colleagues before invoking realtime triage or patrol candidates (`feishu_realtime_events.py`, `demand_patrol/feishu_triage.py`), expand `is_courtesy_or_ack_only` (`feishu_realtime_matching.py`) for self-progress/cc acknowledgements, and normalize literal newlines and field lengths in `_parse_realtime_decision` (`feishu_realtime_agent.py`).

### fix(feishu): route Web session and media HTTP clients through proxy_rules and load uncached thread roots

- Route `FeishuWebClient._do_request`, `FeishuWebUserTransport.download_message_image`, and `download_user_image` through `proxy_rules.create_async_client` (extending `create_async_client` with `follow_redirects`) so IPv6 CIDR entries in `NO_PROXY` / `no_proxy` (`fe80::/10`, `fd00::/8`) never raise `httpx.InvalidURL: Invalid port: ':'` during Feishu Web session gateway, frontier ticket, or image requests.
- Fetch and cache the topic root message via `messages_by_id` in `FeishuWebUserTransport.list_messages_page(container_id_type="thread")` when the root is not yet in `_msg_cache`, and pass `seeded_context=None` in `POST /api/feishu-bot/ai-command/dry-run` when real target IDs are supplied without synthetic `context_messages`, so group topic `/ai` commands always include the topic starter's merge-request / commit / document references.
- Guard `parse_frontier_frame` against non-protobuf or unknown-wire-type frames on `msg-frontier` so non-IM frames do not tear down the WebSocket connection.

### fix(cursor,agent_stream): sanitize NO_PROXY entries, harden ACP session/load recovery, and unblock hard-failed native tailers

- Strip empty comma/whitespace-separated entries from `NO_PROXY` / `no_proxy` in `normalize_no_proxy` (`proxy_rules.py`, `provider_proxy.py`) and `sanitizeNoProxyEnv` (`cursor_acp_preload.cjs`) so trailing commas or blanked segments never cause Cursor CLI's bundled `global-agent` (`isUrlMatchingNoProxy`) to throw `Invalid NO_PROXY pattern.` during `authConfig.initSharedServices()` and fail `session/load` with JSON-RPC `-32603` (`session_services_initialization`).
- Log underlying `initSharedServices()` errors to stderr in `cursor_acp_preload.cjs`, add exponential backoff and in-process `session/load` retry in `CursorSession` (`providers/cursor.py`, `cursor_helpers.py`), and automatically fall back to `session/new` while persisting recovered conversation history to `seed_sidecar` (`_recover_seed_history_from_store`, `write_seed_sidecar`, `_discard_recovery_seed`) and treating `store.db`-less shells with unconsumed seeds as `empty_shell` so pre-prompt restarts never fail with RPC `-32602`.
- Allow `TranscriptConsumerMixin._poll_once` (`runtime/transcript_consumer.py`) and `InputMixin.send_message` (`runtime/input.py`) to retry starting/recovering a stopped native transport when `_hard_failed` is set, preventing `TailerManager._get_or_create` from deadlocking `/stream/wait` and `/stream/send` in permanent HTTP 409 after a transient startup failure.

### feat(feishu): add Bot-level shared system prompt and per-member group channel isolation

- Add an optional `system_prompt` field (up to 16,384 chars) to Feishu Bot pool
  entries (`BotEntry`, `EffectiveBot`, `FeishuBotSummary`, `PATCH /api/feishu/bot/bots/{bot_id}`)
  and expose it in `FeishuBotSettingsDialog.vue` so a Bot can inject shared
  `<feishu_bot_instructions>` initialization guidance into every Feishu channel's
  `feishu-v3` provider text while keeping the visible Chat message clean and
  preserving exact `provider_text_for_stored_turn` edit-resend reconstruction.
- Extend `per_channel` group bindings (`BotBinding.member_open_id`,
  `claim_group_member`, `bind_group_member`, `FeishuAutoChatCreator.check_group_member_limits`,
  and `format_group_member_tab_name`) so the first speaker in a bound group
  claims the group's initial Chat tab and subsequent distinct group members
  automatically provision isolated Chat tabs (`Feishu · <group> · ou…xxxx`)
  alongside private DM channels on the same Bot, resolving or auto-creating
  a corresponding Workspace (`workspace_id` on `BotEntry`, defaulting to
  `Feishu · <bot.name>`).
- Add `Copy Link` buttons (`buildWorkspaceShareText` / `buildTabShareText`)
  to `WorkspaceHeader.vue`, `WorkspaceAgentStatus.vue`, `WorkspaceTriagePro.vue`,
  and `TaskDetailActions.vue` (with `?workspace=<id>` deep-link routing in
  `App.vue`) for referencing and dispatching Workspace/Task/Session contexts
  to other agents.
- Add AI-friendly `claude-hub feishu bot list|configure|groups` CLI subcommands
  so agents can create/update Feishu Bots (credentials, `single`/`per_channel`
  mode, `system_prompt` via flag or file/stdin, `workspace_id`, and group
  binding) in a single command with automatic CAS `expected_revision` handling.

### fix(agent_stream,chat): enable lossless MASO in-turn steering during subagent execution and sync cross-turn subagent lifecycles

- Enable `supports_active_steering=True` for `AgentType.MASO` (`providers/spec.py`), implement `MasoHttpSession._steer_text` (`agent_stream/maso_http.py`) to deliver steered prompts via `POST /api/sessions/{id}/messages` (`send_timing="next_turn"`) over the open SSE stream without calling `abort`+`exit` or killing running subagents, track `_pending_message_ids` across steers while preserving `.maso-delivery.json` uncertain-delivery quarantine and explicit Stop teardown, and implement `MasoEventAdapter.migrate_turn_state` (`agent_stream/maso_events.py`) to carry streaming message accumulators and turn token usage across steered epochs.
- Keep subagent threads and running tools open across `steered` turns (`frontend/src/features/chat/timeline/subthreads.ts`, `reducer.ts`, `types.ts`, `eventValues.ts`), synchronize child lifecycle transitions (`active` -> `completed` / `failed` / `cancelled`) back to earlier turns in the steered chain and settle remaining subthreads on final turn completion or explicit user Stop, suppress `■ Stopped` / `interrupted` badges on steered turns (`ChatTurn.vue`, `chatTurnPresentation.ts`), and replace `'Waiting for sub-agent activity'` on terminal prose-less subthreads with terminal status headlines (`chatSubagentPresentation.ts`, `nativeSubagentRows.ts`, `nativeSubagentDock.ts`).
- Relax local MASO token-usage probe timeout from `0.4s` to `1.5s` in `_fetch_maso_session_usage()` (`backend/claude_hub/services/token_usage.py`) and retain per-`base_url` last-known-good `(maso_session_usage, maso_session_models)` snapshots so transient `/api/token-usage` or `/api/sessions` timeouts fall back cleanly without overwriting cached usage with empty dicts or blacklisting healthy MASO instances.

### feat(status): classify active Goal waits and auto-waking Hub subagents as Working

- Project Hub-managed active Goal progression (`strict_review_in_progress`,
  pending continuation dispatch, deferred resume) and auto-waking Hub subagent
  waits (running `notify_parent != "never"` subagents, pending grace-window
  deliveries, and live queued/dispatching/accepted `subagent_result` inbox
  messages) as `working` in `/api/tabs/status` with descriptive activity labels
  (`Cross-reviewing (round X/Y)`, `Continuing Goal`, `Waiting on N sub-agent(s)`,
  `Delivering sub-agent result`) without mutating underlying `turn_in_flight`
  busy semantics or overriding `pending_question`, `attention`, or `offline`.
- Recognize active Goal strict-review subagents in `ChatSubagentWaitingFooter`
  so the footer reports Goal auto-resume instead of `"Auto-resume off"`.

### feat(subagents): unify parent-Chat wakeup, runtime guardrails, and waiting status across providers

- Add framework-level parent-Chat wakeup for Hub subagents (`notify_parent:
  "auto" | "always" | "never"`, defaulting `--background` to `always`), with
  a 2s auto-mode grace period so background/uncollected child completions
  automatically queue a `kind="subagent_result"` turn through
  `ChatMessageInbox` without double-waking synchronous callers that already
  collected the result during an active turn.
- Add durable delivery status tracking (`parent_notify_status`,
  `parent_notify_message_id`, `parent_notify_error`, `parent_notified_at`),
  startup reconciliation for stale `pending` deliveries, terminal inbox
  observer callbacks, and `POST /api/subagents/{id}/notify-parent` for manual
  delivery or retry; keep Goal strict-review and Workspace blind-review
  children explicitly `notify_parent="never"`.
- Extend the agent-stream runtime guardrails across all providers (Claude,
  Codex, Cursor, Antigravity, MASO): `SessionCore.has_pending_background_work()`,
  active native subagent thread tracking in `watchdog.py` (exempting
  `STREAM_INACTIVITY_TIMEOUT_S` while preserving the hard ceiling and guarding
  active-turn EOF replay), and unified idle-reap protection
  (`_native_idle_protected()` + persistent `ClaudeSession` idle-process reap
  deferral) while native or Hub subagents are active.
- Add `ChatSubagentWaitingFooter.vue` at the bottom of the idle parent Chat
  timeline to display active background subagents (matching the working
  indicator), pending/queued auto-resume notices, and one-click
  `Deliver to chat` recovery when delivery fails; expose the same delivery
  status/action in `ChatNativeSubagentOverlay.vue` and render descriptive
  `receipt.label` headers in `ChatMessageInbox.vue`.

### feat(dot,prompts): add TurnPack consecutive-turn incremental diff and CI context byte budget guards

- Upgrade `build_turn_pack` in `backend/claude_hub/services/dot/context.py` and `DotSessionService` in `backend/claude_hub/services/dot/runtime/session.py` to record per-session snapshot fingerprints across `Focus`, `Tracked work`, `Memory`, and `Pending obligations`, emitting compact 1-line unchanged markers or `+` added / `~` changed / `-` removed deltas on consecutive turns while automatically refreshing full baselines on first turn, session rotation, turn-span ceiling, or idle time gap (`> 30m`) and rolling back snapshots on preempted (`yield_turn`) or failed/cancelled turns.
- Add `backend/claude_hub/services/workspace_manager/prompts/context_budget.json`, `budget.py`, and `backend/tests/test_context_budget.py` to lock UTF-8 byte ceilings for Dot `SessionPack`, `TurnPack` baseline/incremental diff, Worker bootstrap/assignment prompts, Blind Reviewer prompts, and CLI runtime guidance blocks in CI.
### fix(usage): attribute multi-provider daily token usage accurately and lead with Total Tokens (Gross)

- Add `services/token_usage_enrichment.py` and update `services/token_usage.py`, `services/token_usage_helpers.py`, and `services/agent_stream/claude_jsonl.py` to: (1) unify Claude JSONL main and standalone `subagents/*.jsonl` parsing under one canonical `(thread_id, message.id)` merger that retains the latest/final valid usage and per-message timestamps across multi-day subagents (recovering all ~95.3M gross across the 41 local subagent transcripts); (2) reconcile Hub turns with Claude JSONL turns by first matching/excluding already-metered Hub turns and anchoring remaining JSONL usage to date-aligned unmetered completed turns; (3) distribute MASO session backfill and rotated/retired MASO segments (`~/.maso/sessions/<id>/index.json`) per segment against date-aligned turns; (4) conserve measured Cursor ACP `latestRootBlobId` `token_details.used_tokens` minus already-metered turns across unmetered completed turns; and (5) cache parsed historical enrichment by `(path, mtime_ns, size)` plus cached ISO timestamp parsing for `<40ms` warm `/api/token-usage` queries.
- Make Total Tokens (`gross_total` = all input including cached + output) the primary headline metric across the top-bar `Today` trigger badge, modal primary KPI card, 7d daily trend chart, provider summary badges strip, breakdown tables (`By Chat`, `By Task`, `By Provider`, `By Model`, `Child Agents`), `TaskOverview.vue`, and backend sorting while displaying `Effective` (`uncached_input + output`) and `Cache Hit %` alongside.
### feat(agent_stream): persistent Claude bidirectional stream-json with idle reaping and native active steering for Codex & Claude

- Upgrade `ClaudeSession` (`AgentType.CLAUDE` in `ProviderSpec`) from per-turn `CLI_ONESHOT` to a persistent bidirectional `stream-json` subprocess that keeps `stdin` open across turns, reaps idle processes after `idle_process_ttl_s` (4 minutes) with seamless `--resume` on the next user turn, and transparently rebuilds on unexpected EOF (including bounded active-turn auto-recovery before output/side effects while preserving the same `user_message_uuid`).
- Add `supports_active_steering` to `ProviderSpec` / `SessionCore`, wire native `turn/steer` RPC (with smooth fallback to `turn/interrupt` and old-turn wait-state cleanup) in `CodexProtocolSession` and in-turn `SDKUserMessage` `stdin` steering in `ClaudeSession`, and route `delivery="steer"` through a unified native active-steering branch in `runtime/input.py` with `migrate_turn_state` accumulator/tool attribution migration across epochs.
### perf(restart,startup): accelerate manual UI service restart from >60s to ~10.3s–14.3s end-to-end Ready

- Parallelize `vue-tsc --noEmit --incremental` and `vite build` in `frontend/scripts/build.mjs` (`18.7s -> 11.5s` cold) and add SHA-256 content-digest caching across `src/`, `public/`, `test/harness/`, `scripts/build.mjs`, `index.html`, `package.json`, `pnpm-lock.yaml`, `tsconfig*.json`, and `vite.config.ts` with v2 `dist/` output manifest & HTML asset integrity verification (`18.7s -> 0.35s` when frontend inputs are unchanged), while tightening `ServiceLauncher` and `ServiceRestartDialog.vue` poll intervals (`0.25s -> 0.1s` and `1000ms -> 300ms`).
- Exit open `/stream/wait` long-poll and `/stream/live` SSE loops immediately when `service_restart.is_restarting()` or `_native_input_shutting_down` is true (`services/service_restart.py`, `api/routes/agent_stream/observation.py`), eliminating the 3.0s `UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN` wait during `ServiceLauncher.stop_backend()`.
- Batch `ttyd_manager.start_all_tabs()` session existence and `session_created` discovery into a single `_tmux_list_session_created()` / `_tmux_list_sessions()` call instead of spawning `879 + 102` per-tab `tmux has-session` subprocesses, pass `session_exists` into `TTYDProcess.start()`, and batch `_refresh_tmux_server_environment()` into one chained `tmux` command (`14.7s-15.6s -> 1.25s`).
- Defer `.settings.json` launch file writes for archived/chat tabs during `TTYDManager.__init__` (`0.38s -> 0.076s`), cache `infer_package_repo_root()` in `runtime_isolation.py`, reuse already-validated models and raw payload in `WorkspaceManager._load_state()` and `render_workspace_snapshot()` (`5.05s -> 1.20s`), pre-initialize `ChatMessageInbox` via `asyncio.to_thread` before calling `_admit_scheduled_intents()` in `start_inbox()`, cache `_scan_durable_turn_state()` by `(db_file, logical_name, generation, max_lifecycle_seq)`, scope session-status/recovery/pump state saves to changed workspaces, skip terminal `DONE`/`FAILED` tasks in monitor liveness checks, yield to the event loop between workspaces, cache `WebPositionReplay` state with copy-on-write persistence rollback, and deduplicate `/api/token-usage` snapshots with fast Pydantic JSON serialization.

### feat(usage): upgrade Token Usage dashboard with Today B-unit badge, 7d daily trend chart, time-range filtering, and 390px mobile sheet

- Add `formatCompactTokens` (`>= 1e9` formatted with `'B'` units such as `1.2B` / `1.92B`) in `frontend/src/utils/tokenUsageDisplay.ts`, and update the top-bar `TokenUsageMenu` trigger badge to display Today's effective token usage (`Today <count>`) in the resolved local/`Asia/Shanghai` day boundary.
- Extend `GET /api/token-usage` and `services/token_usage.py` (with helper module `services/token_usage_helpers.py`) with timezone-aware daily bucketed time-series (`daily_series`), pre-aggregated and queryable time-range windows (`today`, `7d`, `30d`, `all`), `today_totals`, and non-leaking session-level MASO backfill windowing.
- Redesign `TokenUsageMenu.vue` with a segmented time-range switcher defaulting to `7d`, an interactive SVG daily line/area trend chart with main-agent comparison and day-level callout inspection, range-reactive KPI cards and breakdown tabs (`By Chat`, `By Task`, `By Model`, `Child Agents`) with proportional share bars, and a zero-overflow 390px mobile bottom-sheet layout.

### feat(dot,models): unify two-tier model priority, HubEventStream, on-demand preferences, and frontend model selector

- Extend `SubagentPrioritySettings` with two-tier priority queues (`preferred_candidates` for Primary work and `lightweight_candidates` for Lightweight triage/scouting/reaping), configurable `quota_reserve_percent` (default `15%` automatic reserve guard), advertised model-variant/suffix effort resolution (`maso`, `cursor`), and `GET /api/models/catalog` + enriched `/api/subagents/settings` payloads; route `agent run`, `dot delegate`, auto-routed Workspace tasks, Cross-Review heterogeneous family selection, Feishu realtime agent, demand patrol/digest, Dot scouting Stages 1 & 2, and feedback reaper through one unified priority resolver.
- Converge frontend model, reasoning effort, quota badge, and env-preset selection onto `modelCatalog.ts`, `useModelCatalog.ts`, `UnifiedModelSelector.vue`, and an upgraded two-tier `SubagentSettingsDialog.vue` across `AgentConfigFields`, `SessionCreator`, `CodexModelSelector`, `ResidentAgentDialog`, `TaskCreateDialog`, `DotExecutionEditor`, `FeishuRealtimeAgentSettings`, and `ChatModelPicker`, plus `summary_zh` rendering in Workspace triage views.
- Replace Dot's fragmented notification pipes (`inbox.json`, `index.sqlite.events`, `work.py` polling report-diff loop, and `[Dot ` string-prefix wake parsing) with a single SQLite-backed `HubEventStream` (`hub_events` + `hub_event_cursors` in `storage.sqlite3`) fed by post-commit `deliver_task_notice` without `_WATCHER_COVERED_REASONS`, structured `event_wake` + `target_seq` cursor ack on uninterrupted turn completion, and `23:30–09:00` quiet-window `deliver_after` deferral while keeping transactional `TaskMailbox` and `ChatMessageInbox` intact.
- Upgrade Dot's preference & memory engine to `unicode61` bilingual indexing (`>=2`-char ASCII identifiers preserving `CI`/`MR`/`PD`/`KV` + overlapping Chinese 2-char bigrams, episodic `w-result-*` isolation, `scope` × `shared_with_workers` deterministic worker/reviewer guardrail injection across Workspace tasks, writable `SubagentService` runs, and Goal `strict_review`, near-duplicate hints, and `--supersedes`), add zero-shadow-table obligation scanning over live `WorkspaceTask` + `Focus(steps, waiting_on, remind_count)` with clean read-only task auto-acceptance, standardize concise 3-line delegation/continuation receipts plus `AgentReport.summary_zh`, and support `verified_review_subagent_id` review dedupe (reusing a verified heterogeneous subagent blind review with 0 P0/P1 blockers) and P0/P1-only rework enforcement.

### refactor(cli,workspaces): streamline CLI command surface, O(1) lookups, and per-task session config

- Reduce top-level CLI groups from 19 to 13 by removing UI-only `filesystem`
  (`fs`), `clipboard`, `system`, and `terminal` groups and consolidating
  `feedback` into `lessons` (`context | list | get | create | delete | sources |
  capture | reap | config`) and `patrol` into `dot patrol [--run]`.
- Separate cross-provider Subagents (`agent run | send | result | list | cancel |
  close`) from Workspace-managed sessions (`session create | list | status |
  logs | send | report | archive | unarchive | delete`), and add Chat transcript
  support (including archived sessions) to `session logs` and `tab logs` plus
  `tab list --archived` / `tab archive` / `tab unarchive`.
- Consolidate `workspace` (`list | ensure | status [--full] | update | delete |
  attachment-get`) and `task` (`task run` 1-step isolated task launcher without
  shared-pool reuse; unified O(1) `task status [--reports N | --brief]`;
  `task list [--all-workspaces] [--tree] [--root]`; `<task_id>`-first `events
  [--wait]`, `ack`, `followup`, `handoff`, and `progress` with fresh-call CAS
  auto-read and fail-closed `--call-id` retry guards), plus read-only unambiguous
  `cwd` workspace resolution across commands.
- Persist `model`, `env_preset`, and `cwd` on `WorkspaceTask` / `StartTaskRequest`
  so `start_task` and `DotService.delegate` share one per-task ephemeral session
  provisioning path, and add O(1) `GET /api/workspaces/tasks/{id}`,
  `GET /api/workspaces/tasks/{id}/status`, and `GET /api/workspaces/sessions/{id}`
  routes.

### feat(subagents): unify default subagent priority in Settings and simplify Cross-Review & Slim

- Move subagent provider/model/effort priority configuration to global
  `Subagent Priority` settings (`SubagentSettingsDialog.vue` via the top-right
  Extensions menu and `/api/subagents/settings`, keeping
  `/api/goals/cross-review-settings` as a compatibility alias) so normal
  delegation (`claude-hub agent run` / `POST /api/subagents` when provider or
  model is omitted), Goal cross-review, and Workspace `resolve_cross_reviewer_target`
  share one default preference source while explicit user `--provider`, `--model`,
  `--effort`, and `env` / `env_preset` model/effort overrides win, excluding
  authoritatively `over` or `not_configured` providers during automatic selection.
- Remove redundant per-run candidate lists (`strict_review_candidates`),
  reviewer mode matrices (`single` / `dual`), and multi-preset ceremony in favor
  of one lightweight `cross_review_slim` entry (`CrossReviewDialog.vue`,
  `prompts.py`, `strict_review.py`) focused on bugs/correctness, elegant and
  reasonable design, restraint against overengineering/defensive bloat, and
  performance, while preserving legacy `readonly_brief` read-only and no-push
  invariants across saved settings (`default_preset`), failed/malformed dialog
  hydration, conflict-safe `PATCH` preference updates, persisted store loads,
  resumes, and steers.

### feat: streamline task delegation contracts, subagent blind reviews, and agent roles

- Add first-class `goal`, `done_when`, and `out_of_scope` task contract fields
  across API, CLI (`task create`, `dot delegate`), and task creation/edit UI,
  automatically synthesizing an approved `GoalPacket` without pausing for a
  pre-implementation plan approval round unless `pending_review` is explicit.
- Route local Workspace task implementation reviews through clean, seatless
  Chat subagents with quota-aware cross-model selection, blind-review evidence
  rules (`P0`/`P1` blocking only; `P2` non-blocking), Worker false-positive
  rebuttal guidance, and a two-round automated rework cap guarded in liveness.
- Default `dot delegate` on local Chat-capable providers to `chat` + `ephemeral`
  with non-pushing `auto_worktree` on Git workspaces, emit a 4-line contract
  receipt, and retire mandatory post-task `dot review` bookkeeping prompts.
- Default Workspace tasks to isolated per-task `ephemeral` sessions (local
  Chat-capable providers default to `chat`), removing the shared resident worker
  pool, busy-time auto-queuing, cross-seat rebalancing, `Manage Agents`, and
  task-level `Dispatch agent` / `Clear context` UI baggage.
- Archive task-owned Chat sessions on `Done` (stopping runtime while retaining
  transcripts and `conversation_id` for inspection), automatically unarchive
  and resume them when a follow-up task sets `related_task_id`, and physically
  delete orphan sessions on `Delete` or explicit `task cleanup`.
- Make `agent create` seatless by default (`ephemeral=True`, `reuse_existing=False`),
  skip cold-start `bootstrap_prompt` check-in turns on non-resident execution
  sessions, and collapse legacy `worker`/`dispatcher`/`reviewer` UI selectors.

### fix(chat): speed up Chat session switches and hot model updates

- Keep live `/stream/live` and `/stream/wait` subscriptions open when updating hot model or reasoning-effort environment keys (`switch-env`), apply optimistic model selection updates with atomic rollback instead of blocking on a full `/api/tabs` reload, pre-populate warm capability hints synchronously before incremental history catch-up resolves while syncing updated capabilities back into cached history snapshots, and suppress zero-delay `Updating conversation…` banner flashes during sub-250ms stream reconciliations while preserving immediate `Stop turn` availability.
- Replace the hardcoded 1s `ttyd` startup sleep and 500ms `_configure_tmux` sleep with fast localhost port readiness probing and a single compound `tmux` option command, coalesce concurrent in-flight `/stream/capabilities` preparations, eliminate duplicate capability preparation on pending `/stream/live` streams, cache Codex discovered model/mode catalogs across sessions with one-shot foreground cold-start budgets and byte-verified `models_cache.json` parsing reuse, and refresh native Cursor/Antigravity model catalogs in the background before TTL expiry.
- Batch `/api/tabs/status` polling with a single `tmux list-panes` snapshot for session liveness and active foreground commands, bounded `capture-pane` concurrency without redundant `has-session` checks, single-connection SQLite stream summary batch reads, per-poll binary availability memoization, and pre-indexed open workspace task lookups; reuse initialized SQLite connection state without re-acquiring the global schema lock, batch `list_tabs` unread turn checks, fast-path empty incremental conversation pages, and pre-filter hidden shell events with batched turn detail counts.
### feat(usage): add token-usage visibility by Chat, Task, model, and child-agent work

- Normalize and deduplicate provider token counters across MASO (`post_llm_response`
  root and child sub-agent calls), Codex/TraeX (`thread/tokenUsage/updated` and
  rollout `token_count` cumulative deltas across multi-step turns and sub-threads),
  Claude Code (`input_tokens + cache_read_input_tokens + cache_creation_input_tokens`,
  sub-agent assistant turns, and `modelUsage`), Antigravity, and Cursor on the
  existing `turn_completed` stream event path.
- Add `GET /api/token-usage` over the single SQLite `stream_events` and workspace
  state source of truth, rolling up input, uncached input, cache hits, cache
  writes, output, reasoning, and effective totals by Chat, Workspace Task, model,
  and child-agent work, with explicit `complete` / `partial` / `unavailable`
  coverage states for unmetered turns.
- Add the compact Token Usage menu and modal in App Extensions, inline per-turn
  usage pills in Chat timelines, and a Token Usage section in Workspace Task
  detail views.

### fix(cursor): retain recovery progress and refresh failed runtimes

- Surface real ACP reconnect progress and original terminal error diagnostics,
  preserving the SDK's separate retry budgets and checkpoint/cancellation rules.
- Resume the same conversation on a fresh process before the next user send
  after exhausted transport recovery or authentication errors; never replay a
  failed user prompt automatically.
- Resolve retriable errors after background-completion handling finishes, so
  a successful followup in the same prompt is not marked failed or restarted,
  including followups that end without new text or tool updates.

### feat(feishu): backfill shared realtime cards and quiet active p2p conversations

- Render Source as plaintext chat/sender names with IDs; preserve the fast Summary
  while Investigation and Suggested reply update in the same shared card.
- Persist card identity and follow-up obligations, quote-reply after silent PATCH,
  and fall back to a standalone conclusion when card identity/PATCH is unavailable.
  Owner replies no longer cancel promised conclusions; cleanup preserves completed
  answers and cancellation.
- Coalesce p2p bursts after 75 quiet seconds and silence new p2p triage for 15 minutes
  after normal owner participation (both configurable). Group triggers and owed
  conclusions are exempt; casual commentary without an open request is skipped.
- Keep deferred messages in the existing replay journal and avoid advancing catch-up
  checkpoints past undelivered queue entries.
- Separate answered and unanswered p2p messages before coalescing, using full reply
  ordering metadata. A targeted /ai reply suppresses only its quoted message and
  leaves other pending questions on their own quiet-window deadline. Generated /ai
  result echoes do not count as human replies or start active-conversation silence.

### fix(goals): queue steering while strict cross-review finishes

- Preserve an active strict reviewer when users steer; retain ordered messages
  and bounded image attachments, then deliver the completed review outcome and
  user input together to the main agent, including after PASS or reviewer error.
- Keep explicit stop/pause/cancel/manual-complete cancellation semantics.
  Acknowledge queued input without fake worker turns or stuck optimistic messages,
  and distinguish healthy queued images from recovery-required attachments.

### fix(goals): preserve recoverable turn failures for explicit resume

- Keep transport delivery uncertainty and retryable failure metadata across the
  completion observer instead of irreversibly failing the Goal. Pause without
  automatic replay; retain uncertain turn identity for existing reconciliation
  before explicit resume. Unrecoverable failures and user Stop keep their semantics.
- Cover native stream loss during root execution and child waits, status-monitor
  loss, child failures, duplicate completions and cold recovery with isolated tests.

### fix(dot): leave recipe briefs free of hardcoded acceptance checklists

- Retire the `## Recipe acceptance checklist` section and its `acceptance_checks`
  data from `format_task_brief`, superseding the built-in checklists added with the
  session-pack fix; a recipe now only swaps the Goal Packet plan line, so delegated
  agents keep their own acceptance judgment and the caller's done-when list stays
  the contract.

### feat(feishu): guide realtime investigation in two beats

- Send a situational heads-up before read-only investigation, then deliver a grounded follow-up; direct questions can receive a single answer.

### fix(chat): align sub-agent dock rows, route managed Chat unarchive, and prevent hidden Needs you sessions

- Refactor `ChatSubagentRow` into a 2×3 CSS Grid so the timestamp and `View ›` action align to a shared right edge without overlapping the summary line, and fade the narrow gutter rail action via `opacity` instead of `display: none` to prevent hover layout jitter.
- Route managed Chat `unarchiveTab` and `deleteTab` calls through the Workspace session APIs, fail closed when Workspace session identity is missing, clear stale `?tab=` query parameters after tab switches or failed deep-link restores (without interfering with attachment preview history), remove duplicate full-width error banners in `App.vue` and `WorkspaceSummary.vue`, and separate Personal vs. Workspace tabs in `ArchivedSessionsPanel` and the sidebar archive counter.
- Auto-expand a collapsed `Needs you` group in the Status sidebar view when switching back to Status or when a new unread/waiting session arrives, fix collapsed group header tooltips (`Click to expand`), and highlight the collapsed `Needs you` count badge.

### feat: configurable Cross-Review & Slim Goals

- Add workflow presets, reviewer priorities and optional dual consensus to the existing Goal review gate, with saved runtime defaults and a lazy Chat setup dialog.
- Bind optional push continuation to the reviewed clean feature-branch checkout, and invalidate approval on interruption or candidate changes. Ambiguous worktrees skip automatic pushing, and repeated verification failures stop the Goal.
- Bound automatic push attempts across incomplete turns and changes during review; explicit user recovery starts a fresh budget.
- Preserve queued steering through single/dual review and recoverable push-turn failures. Dual consensus requires two valid verdicts; missing Chats cannot authorize a push.
- Hydrate saved workflow choices without losing scope notes, and use the shared effort-request contract with an explicit provider-fallback disclosure.

### feat(feedback): replace board reaper task with silent turn and inline bilingual top-3 lessons

- Replace board-visible `WorkspaceTask(internal_kind="feedback_reaper")` dispatch with a single-flight silent background ephemeral Chat turn using public-safe MASO catalog selection (`CLAUDE_HUB_FEEDBACK_MODEL` / `CLAUDE_HUB_PATROL_MODEL` / advertised lightweight high-reasoning model) with read-only CLI fallback and guaranteed ephemeral session archival.
- Retire leftover unfinished legacy `feedback_reaper` board tasks automatically on workspace load and hide legacy reaper entries from Kanban board views without breaking history serialization.
- Align workspace lesson retrieval tokenization with overlapping 2-character CJK bigrams plus ASCII path/identifier tokens, require concise bilingual tags for non-English evidence, and inline actionable `applies_when` / `do` / `avoid` fields directly for at most Top-3 high-confidence relevant lessons (`<= 1,200` chars; `0` chars when irrelevant) across worker assignment, reviewer, and strict-review prompts with `(lesson_id, task_id)`-deduplicated hit and completion success tracking.
- Polish `claude-hub lessons create` to auto-derive `--summary` from `--title` + `--do` and allow direct CLI/API persistence without `--evidence-task-id`, and update `lessons summarize` and frontend feedback status presentation for silent background runs.

### fix(dot): prevent session pack mid-card truncation and add recipe acceptance checklists

- Compact `TOOL_GUIDE`, rebalance session pack budgets, and fit every section by whole lines so user preference and concept cards never truncate mid-line and `session_pack_cuts` reflects actual omissions.
- Add built-in acceptance checklists for `eval_and_report` and `triage_diagnose` task briefs in `format_task_brief`.

### feat(feishu): triage realtime messages in background agents

- Retire scheduled Feishu polling while preserving daily digests and WebSocket controls.
- Run realtime questions and issue links in bounded ephemeral Workspace Chats, with live-catalog execution settings shared with the `/ai` assistant.
- Send useful summaries and suggested replies through the bound Bot; retain passive context for Dot without waking its interactive Chat.

### perf: speed up backend verification

- Run the default backend suite in isolated, coverage-merged shards on supported hosts; preserve focused single-process runs and bypass proxies for loopback tests.

### fix(cursor): recover transient ACP interruptions

- Delay transient turn errors until recovery and RPC outcome are known, and retain startup timeout diagnostics.

### test: stabilize mocked browser acceptance

- Wait for exact Markdown code fade endpoints and verify that the restored HTML
  preview link can receive a click in both documents before opening it.

### fix(cursor): recover empty ACP sessions

- Replace an unrecoverable empty ACP shell after a restart while preserving fail-closed recovery for conversations with history.

### fix(goals): recover missing completion signals without false failure

- Accept protocol-only Markdown wrappers while rejecting inline quotations and trailing prose.
- Preserve full Markdown and nested-tag context before applying the protocol output budget; quoted/indented blocks and fences opened before the tail window cannot complete a Goal or latch the watchdog.
- Treat Goal tags as protocol rather than HTML blocks, retain invalid outer-tag nesting, and take checkpoint/plan metadata only from the whitespace-contiguous terminal envelope.
- Repair missing status signals once, preserve the original evidence for Strict review, and request input rather than fail or infer completion when recovery remains ambiguous.
- Allow explicit completion of idle historical protocol failures on desktop and phone, without reopening real execution failures or claiming an automatic review pass.

### fix(maso): archive remote sessions with Hub lifecycle

- Synchronize confirmed MASO HTTP identities after Tab and Workspace
  archive/restore/delete commits, including temporary scouts and reviewers.
- Serialize best-effort archive requests, protect shared live references and
  unfinished adoption journals, and retire rotated identities only after
  durable adoption. First allocation now retains a recoverable adoption journal
  instead of sending on an identity whose persistence failed.
- Keep local lifecycle transitions independent of remote outages and retain
  remote history for restore; no background session sweep is introduced.
- Restore journal-only allocations without requiring another model turn, and
  capture verified old-session retirement before permanent deletion removes
  adoption evidence, while preserving shared-owner and resumable-journal guards.

### feat(feishu): expose WebSocket event controls and health

- Toggle personal-account Feishu events in Dot, Feishu settings, or the CLI and see connection and replay health.
- Apply runtime changes immediately while keeping personal `/ai` and the Web session's CLI patrol suppression independent.
- Suppress Bot conversations, automated senders, and signed personal `/ai` replies before they wake Dot.
### feat(feishu): show a busy reaction while /ai runs

- Default to a busy reaction on the command message, then remove it after the reply. Progress replies are opt-in. Successful replies add `DONE` by default, and an empty completion reaction setting disables it.
- Isolate new group topics by command message until Feishu returns the topic ID. Preserve session routing and busy-reaction cleanup when recovering a completed turn.

### feat(feishu): route Dot events through Web position replay

- Evaluate personal-account WebSocket messages and recover missed messages by Web-native positions; keep CLI patrol separate when a Web session is configured.
- Preserve numeric message identity across real-time delivery and replay, including P2P and participated topics.

### fix(feishu): protect reply delivery and context

- Reject replies when the group mode is unknown, distinguish uncertain sends from read failures, and disclose missing quoted context.
- Page mention searches without stalling and split user-client models to keep the module maintainable.

### fix(feishu): preserve quoted message context

- Include reply identifiers and the referenced message text or card summary in Bot Chat turns, including interrupted turns.
- Retain recent Bot card originals for quotes when Feishu returns only its client-upgrade placeholder.

### fix(feishu): distinguish topic-group replies and verify Bot chat mappings

- Match official Web Messenger topic-group reply flags and complete the PutMessageRequest envelope schema.
- Accept explicit Web-to-Bot chat mappings only for Bot-visible groups, and reject numeric owner IDs as Bot OpenIDs.

### fix(feishu): diagnose Web gateway rejections and recover auto replies

- Record bounded, sanitized gateway error codes, request structure and trace IDs in logs and `/ai` run reasons without response bodies, message text or credentials.
- Allow `auto` replies rejected by the Web gateway to use configured Bot replies through explicit message/chat mappings or the permitted owner DM fallback. Preserve explicit Web routing and never retry uncertain delivery or server errors through a Bot.

### fix(workspace): reconcile terminal Chat deliveries without impersonating worker ACKs

- Add an authenticated operator API for individually closing retained processing
  envelopes against durable accepted-turn terminal evidence. Keep failed and
  completed dispositions separate from receiver ACK and Task/review acceptance.
- Persist actor, reason, operation identity and evidence atomically with outbox
  closure; preserve original envelopes and prevent replay after restart. Reject
  stale bindings, active/uncertain deliveries and mismatched stream evidence.
- Close initialization and historical reviewer deliveries against their session
  lifecycle, preserving original mailbox provenance when known and never
  attributing legacy messages to the resident's currently assigned Task.

### fix(feishu): recover group binding after lookup failures

- Accept group details that omit the requested chat ID and keep group reload available after a binding error.

### fix(maso): reconcile idle uncertain delivery and close locally rejected turns

- Allow `MasoHttpSession` to auto-reconcile an acknowledged uncertain-delivery quarantine sidecar (`post_acknowledged=true`) before a new send only when MASO confirms the session tree is idle both before and after `GET /api/sessions/{id}/messages/pending/{message_id}` returns `404` with no intervening activity; keep unacknowledged POSTs (`post_acknowledged=false`) fail-closed against auto-reconciliation, and let explicit Stop (`cancel_active_turn`, including cold and legacy targeted Stop) clear quarantine synchronously by deleting pending messages, aborting/exiting the session, and rotating to a fresh MASO session via a crash-safe sidecar adoption journal with re-armed runtime guidance and prior-turn context seeding when POST acknowledgment was uncertain.
- Surface persisted MASO delivery quarantine (`uncertain` or `abort_required`) as `attention` (`Delivery uncertain — stop or inspect session`) and structured `StreamCapabilities` (`recovery_required`, `quarantined_turn_id`) across direct-tab and managed-chat runtime snapshots, and drive composer Stop recovery from authoritative capability/event state with confirmed teardown rather than English error strings.
- Distinguish in-flight submission uncertainty from pre-delivery local rejections in `runtime/input.py` so turns rejected before reaching the provider (including retries and scheduled turns under an existing quarantine) immediately emit `error` and `turn_completed(status="failed", delivery_rejected=True)` without leaving open ghost turns.

### fix(feishu): distinguish main-chat quotes from topic replies

- Start a requested topic on the command itself, preserving existing topics and restored-thread reply identity. Preserve explicit protocol thread coordinates (including zero and root position) on message reads and Frontier frames, so THREAD-group replies with positive chat positions retain their existing topic.

- Deliver personal `/ai` direct, rich-text and quoted images through the existing native Agent attachment input. Download under the message owner's Web/OAuth identity, enforce attachment limits and retain image provenance; image read failures remain explicit.
### fix(dot): deliver notifications and poll personal mentions

- Select the currently routed bot binding and poll personal mentions with a durable watermark.

### fix(dot): prefer strong scouting verification models

- Rank high-reasoning models ahead of base and inexpensive fallback choices.

### feat(dot): proactive interest radar and DeepSeek->strong-model scout funnel

- Add `services/dot/scouting.py` + `scouting_core.py`: a self-contained pipeline
  that derives an evolving two-line interest radar (LLM training/inference
  engineering; frontier Agent/harness tooling) from local Dot journal, cards,
  focus and the newest active Hub chat tab titles (archived/internal tabs
  excluded, with CJK-aware matching), persisting profile + URL/topic dedupe
  ledger + run history in `<dot home>/scouting.json` outside the resident
  session/turn packs.
- Stage 1 fans a cheap MASO `configured scouting model` model (endpoint
  resolved via `discover_maso_service`) across primary sources and re-scores
  deterministically; low-score or already-seen runs short-circuit with zero
  Stage 2 calls and zero notifications. At most two leads reach a strong Stage 2
  verifier (default `configured verifier model`, with a family-diverse fallback
  chain), which checks turn status and only notifies verified primary-source
  items past the Speak-Bar; the rest are filed silently. Dry runs never write the
  seen ledger or notify, and failed verification/delivery is withheld for retry.
- All web/model content is untrusted read-only input with strict URL/JSON
  validation, prose/truncation-tolerant parsing and type coercion.
- Expose `claude-hub dot scout profile|run [--dry-run]` and
  `GET/POST /api/dot/scout/profile|/scout/run` (dry-run defaults on). Adds 35
  unit tests; production Dot home and Feishu are untouched.

### feat(dot): receive external events and bridge personal Lark updates

- Accept authenticated events with durable deduplication and per-source sliding quotas.
- Route urgent events through Dot's guarded wake path and keep normal and digest events in the inbox.
- Add a supervised personal Lark bridge and Codebase/Merlin callback sender.

### fix(cursor): recover model discovery after transient failures

- Retain the last discovered Cursor catalog during probe failures and retry a
  non-cacheable catalog when the model picker opens; log probe failure classes.

### fix(cursor): preserve verified Chat conversations on resume failure

- Show an explicit continuation error when Cursor ACP cannot load the verified
  conversation and preserve the binding for the next attempt.
- Retry transient ACP startup failures once on a fresh process, resuming the
  verified conversation when one exists. Give native Chat transports their
  full idle window after a turn completes so headless follow-ups can reuse them.

### fix(runtime): preserve configured model fallbacks

- Preserve configured review and patrol fallbacks and private historical model variants
  when live catalogs are unavailable or omit previously configured options.
- Extend the public history audit to inspect complete histories including merge parents.

### fix(feishu): reuse sessions for reply-created /ai threads

- Key Chat provisioning, dispatch locks and turn metadata by the thread created by
  the interim reply; bind a final-only thread receipt to the same session.
- Keep separate main-chat-created threads isolated and retain main-chat reuse
  when no thread identity is available.


### chore(security): prepare public-safe runtime defaults

- Move installation-specific model and gateway settings to private runtime configuration,
  discover available models at runtime, and add a configurable history audit tool.

### fix(feishu): preserve thread replies and MASO service identity

- Honor thread replies in P2P web sessions and preserve thread roots on follow-up replies.
- Prefer discovered Codex models for implicit /ai provider changes instead of unverified synthetic suggestions.
- Persist the MASO endpoint discovered for managed Chat tabs, replace sessions with mismatched live transports, roll back failed switches, and identify transport failures without exposing request data.
- Retain incoming web thread metadata across fresh /ai transports when message lookup is unavailable.

### feat(feishu): integrate native Python Feishu web-session user-identity transport (`larkweb` / `LarkAgentX` protocol) for `/ai`

- Add the native Python `backend/claude_hub/services/feishu_web_session/` package (`protocol_schema.json`, `codec.py`, `rich.py`, `qr.py`, `store.py`, `client.py`, `adapter.py`) ported from `example/project` (`extensions/lark-desk/internal/web`), implementing pure-Python `proto2` wire encoding/decoding (with recursive singular embedded-message merging, whole-value last-key-wins map entry assignment, and `google.protobuf` wire golden parity), ISO/IEC 18004 QR code generation (terminal half-block Unicode + SVG data URI), QR login initiation and polling (`/accounts/qrlogin/init` and `/accounts/qrlogin/polling`) with pre-request generation capture so neither pending `start_login` nor pending `poll_login` can survive logout, `frontier_ticket` validation and 64-bit safe `/accounts/web/user` profile lookup (distinguishing transient HTTP/gateway errors from definite 401/403 auth rejection and binding invalidation/writeback to credential fingerprints), AES-256-GCM encrypted `0600` credential persistence with strict secret redaction (`[REDACTED]`), truthful unlink failure propagation, and `~/.larkx/credentials.json` import, `msg-frontier` WebSocket push frame/gzip decoding and listener integration, feed/chat/topic-thread/message history pull (`PullThreadsByIDsRequest` + `PullThreadMessagesByPositionsRequest`), authoritative OpenAPI `om_`/`oc_` to numeric web ID alias resolution, owner identity isolation (`is_web_session_authorized_for_owner`), `OnIt`/`DONE` reactions, and `PutMessageRequest` user-identity replies with `FeishuDeliveryUncertainError` classification on post-submit transport errors.
- Expose web-session auth lifecycle across the CLI (`claude-hub feishu ai-command web-login [--switch-owner]`, `web-status`, `web-logout`, and `configure --send-mode auto|web_session|openapi`), REST API (`/api/feishu/bot/ai-command/web-session/*` and `/api/feishu-bot/ai-command/web-session/*`), and Settings UI (`FeishuBotSettingsDialog.vue` / `feishuBotConfig.ts`), and wire `send_mode` (`auto` | `web_session` | `openapi`) consistently across `FeishuAiCommandConfig`, `FeishuUserClient` (`should_use_web_session()`), `FeishuAiCommandService`, and `FeishuAiPoller` so `/ai` can read context, react, and reply in-place as the authenticated user (with the `🤖 AI 代答，仅供参考` footer) in any 1v1 DM, ordinary group chat, or group topic thread without `im:message.send_as_user` or a bot in the chat while preserving existing OpenAPI + `bot_fallback` behavior.
- See [design and validation](docs/working-logs/2026-11-19-feishu-web-session-ai.md).

### feat(feishu): create personal `/ai` Chat sessions inside an Agent Workspace

- Route assistant-created personal Feishu `/ai` Chat tabs into an Agent Workspace instead of the
  ungrouped Terminal/cwd list. New tabs are now provisioned as managed `WORKER` Chat sessions
  (`workspace_id` + `workspace_role` + `managed_session_id`) so they render under the workspace and
  survive restart, and turns dispatch through the managed Chat tailer while preserving the
  `feishu-ai-<message_id>` turn id and metadata (`backend/claude_hub/services/feishu_ai_workspace.py`,
  `backend/claude_hub/services/feishu_ai_command.py`).
- Add an optional `workspace_id` to the `/ai` config (REST PATCH + CLI
  `feishu ai-command configure --workspace-id/--clear-workspace-id`). When unset, `/ai` reuses an
  existing workspace named `Feishu /ai` or creates it on demand; a pinned-but-missing id warns and
  falls back rather than failing silently. Old configs without the field keep working, channel→tab
  reuse and model/effort hot-switch are preserved, durable interrupted-command recovery reads both
  managed and legacy stream namespaces, and direct-Chat-only providers (TraeX) keep the standalone
  tab path (`backend/claude_hub/services/feishu_ai_command_models.py`,
  `backend/claude_hub/api/routes/feishu_bot/ai_command.py`, `backend/claude_hub/cli/commands/feishu.py`).
- Harden managed-session lifecycle: provision each `/ai` channel with `reuse_existing=False` so
  distinct Feishu chats/threads never share one idle `WORKER` session; create the default `Feishu /ai`
  workspace with `allow_duplicate=True` to avoid `DuplicateWorkspaceError`; forward the /ai cwd only
  when admissible for the resolved workspace (`safe_session_cwd` — empty `cfg.cwd` or an
  out-of-workspace path defers to `workspace.path` with a warning instead of crashing
  `ensure_workspace_agent`), and only reuse an existing `Feishu /ai` workspace whose path allows the
  cwd; verify the backing managed session is live before reusing a mapped record (re-provisioning when
  stale/archived); and raise `ExternalDispatchRetired` on a safe-to-retry cancellation so the
  interrupted-command dedup claim is released for replay
  (`backend/claude_hub/services/feishu_ai_workspace.py`).
- See [design and validation](docs/working-logs/2026-11-18-feishu-ai-workspace-sessions.md).

### fix(feishu): replace `/ai` plain-text Model input with Provider-linked dropdown and fix live `/ai` P2P/WS/230002 trigger & delivery

- Replace the plain-text Model `<input>` (`data-testid="feishu-ai-model-input"`) in `FeishuBotSettingsDialog.vue`'s Personal `/ai` Assistant section with a dynamic Provider-linked logical Model `<select>` consistent with the Chat UI model selector (`StreamModelOption` / `provider_model_options` across `claude`, `codex`, `traex`, `maso`, `cursor`, and `antigravity`), mapping persisted MASO/Cursor variant IDs (e.g. `gemini-example-model-1dd583607df6_reasoning_high`) without falsely marking unmodified server tuples dirty, preserving custom/current unlisted model IDs, supporting live MASO `mode="default"` per-model effort variants (`example-model-75c87952ca70`, `example-model-051bc3aafde0`, `gpt-example-model-d050a243e4ed`, `example-model-dedfefd51120`, `example-backend` + dynamic catalog registration) alongside empty-model `Provider default` (`model=""`) normalization across model-bound (`maso`, `cursor` -> `(provider, "", "")`) vs. `ENV_KEY` (`codex`, `traex` -> `(provider, "", effort)`) providers, syncing per-model `reasoning_effort` options (disabling effort selection when unsupported), and expanding MASO (`gemini-example-model-1d11bad5f3fe`, `example-model-dedfefd51120`) and Codex/TraeX (`max`, `ultra`) validation (`frontend/src/features/feishu-bot/FeishuBotSettingsDialog.vue`, `frontend/src/utils/feishuBotConfig.ts`, `backend/claude_hub/services/feishu_ai_command_models.py`, `backend/claude_hub/services/feishu_ai_command.py`, `backend/claude_hub/api/routes/feishu_bot/ai_command.py`).
- Fix the verified live `/ai 你好` discovery, cross-app owner verification, and `230002` delivery gaps: pass `types="p2p,group"` in `FeishuUserClient.list_chats()` so active P2P chats are polled alongside group chats, supplement empty `watch_chats` in `FeishuAiPoller.poll_once()` with bounded owner message-search discovery (`search_messages_page` / `search_messages(..., from_ids=[owner_open_id])`, skipping completed/pending/in-flight/watermarked/non-owner hits before applying the per-tick `get_message` budget and paginating across pages), verify cross-app WebSocket `/ai` candidates authoritatively via `get_message()` under `cfg.app_id` (without display-name or unverified local alias matching), and handle definite `230002` (`bot not in chat`) on `/ai` replies via an enabled non-tombstoned chat-bound pool bot or owner direct message (`receive_id_type="open_id"`) while preserving `auto_invite_bot_to_chat=False` by default, pool tombstone fail-closed checks, and single-identity uncertain-delivery invariants (`backend/claude_hub/services/feishu_user_client.py`, `backend/claude_hub/services/feishu_ai_poller.py`, `backend/claude_hub/services/feishu_ai_command.py`, `backend/claude_hub/services/feishu_bot.py`).
- See [investigation and validation](docs/working-logs/2026-11-18-feishu-ai-model-selector-and-live-trigger.md).
### fix(chat): bound native sub-agent running state to its parent turn

- Close unresolved child activity on parent completion or a newer turn, preserving
  explicit terminal outcomes and preventing late replay from reviving old dots.
- Invalidate child thinking and dock caches together; preserve genuinely live
  unfinished-turn activity. Cover stored MASO replay, negative-oracle regression,
  and completed/live browser rendering without changing provider transport.
### perf(verify): run the standard targets concurrently with attributable logs

- `./scripts/verify.sh all` schedules its nine standard targets through a bounded
  pool (`CLAUDE_HUB_VERIFY_JOBS`, default 4) instead of a serial loop, so
  `backend-tests` no longer holds the run while `docs`, `checkout-safety`,
  `backend-format`, `backend-types` and the four frontend targets wait. Measured
  back to back on one shared host: 310.37s -> 248.70s (-19.9%); the same overlap
  on a faster coverage tracer moved 243.70s -> 178.81s (-26.6%)
  (`scripts/verify.sh`, `verify-speedup-report.md`).
- Every result stays attributable: each target publishes an atomic
  `<target>.status` receipt that the scheduler reads instead of inferring a
  verdict from child ordering, stdout and stderr stay separate and prefixed
  `[<target>]`, per-target logs are retained (`CLAUDE_HUB_VERIFY_ALL_LOGS`), and
  a per-target wall-clock table is printed at the end.
- Loggers are forked by the scheduler subshell and handed to the target as
  inherited descriptors. Forking them from the target instead makes
  `check_verify_runtime.py` see live owned children, retain the runtime and fail
  the target; the repository's own verify fixtures catch that.
- No target, flag, scope or test selection changed: `-xvs`, coverage, mypy and
  eslint scope and the default/labeled focused split are untouched, and
  `CLAUDE_HUB_VERIFY_JOBS=1` restores the serial order for flake triage.
### fix(maso): retain native child wake-ups on the session stream

- Keep MASO SSE subscribed across root IDLE and child SendMessage wake-ups;
  complete display turns only after tree-aware quiescence, and adopt late root
  starts as attributed live/persisted turns instead of dropping their output.
- Preserve the subscription without viewers, feed verified child-wait liveness
  to the stream manager, and stop treating active resumed sessions as permission
  to abort. Explicit Stop retains the cancellation/finalizer fence.
- Quarantine interrupted/uncertain delivery without aborting unrelated native
  work. MASO has no atomic pending-RPC settlement signal; see the protocol and
  validation boundaries in [the working log](docs/working-logs/2026-11-18-maso-native-wakeups.md).

### feat(feishu): support bot tenant fallback for `/ai` without `im:message.send_as_user`

- Remove `im:message.send_as_user` from `RECOMMENDED_AI_COMMAND_SCOPES` so `lark-cli auth login` commands succeed on Feishu apps that do not enable the restricted `im:message.send_as_user` permission in the Feishu Developer Console (`services/feishu_user_client.py`).
- Resolve bot `app_secret` strictly for the selected/authorized `/ai` app (`record.app_id` or `preferred_app_id`) from the user token record, `lark-cli` encrypted keychain (`appsecret_<appId>.enc`), or an enabled `FeishuBotPoolStore` entry (`_pool_bot_secret_state`, `resolve_app_secret_for_app`, `resolve_fallback_bot_configs` in `services/feishu_user_token_store.py`, `services/bot_pool/store.py`), preserving `app_id` on deleted pool tombstones and failing closed on pool state read errors while rejecting disabled pool bots and never sweeping or auto-inviting unrelated bots (`auto_invite_bot_to_chat=False` by default).
- Preserve honest `can_send_as_user` (`has_send_as_user_scope`) vs `can_send` (`send_mode="bot_fallback"`) preflight semantics and require non-empty reply `message_id` receipts (`FeishuDeliveryUncertainError`) across `evaluate_scope_preflight()`, `require_send_as_user_scope()`, `send_as_user()`, `reply_as_user()`, `FeishuAiCommandService.handle_message()`, and `FeishuBotSettingsDialog.vue` so `/ai` reads context and adds/deletes emoji reactions using the user token (`im:message`, `im:message.reactions:write_only`) while sending/replying via the single authorized bot `tenant_access_token` when `im:message.send_as_user` is not granted (`services/feishu_user_client.py`, `services/feishu_ai_command.py`, `frontend/src/features/feishu-bot/FeishuBotSettingsDialog.vue`).

### fix(dot): preserve durable schedules across conversation and tab replacement

- Direct Dot and native Chat scheduled follow-ups to Hub `chat_turn` schedules,
  never provider-native `CreateCronJob`. Hub-owned MASO sessions now disable
  `cron.enabled` on creation and confirm it before sending, including resumed
  sessions, without removing the provider's required exit/finalizer fence.
- Migrate every Dot-bound `chat_turn` schedule with wake/tidy schedules during
  backend replacement and deleted-tab recovery. Preserve IDs, timing, messages,
  enabled state and run history; roll custom targets back on failure/restart.
- Keep deleted-but-still-Dot-owned targets fenced before setup begins and after
  rollback, so scheduler ticks cannot disable schedules or consume one-shots.
  Deleted-tab setup still upgrades retired standing defaults and reports
  replacement conflicts/unavailability as HTTP 409/503 instead of unhandled errors.
- MASO must expose per-session runtime options with an effective `cron.enabled`
  switch (verified against the local v0.9.0 API); unsupported endpoints fail
  before message delivery. Existing provider-native jobs are not converted into
  Hub schedules and must be recreated explicitly if still needed.

### fix(codex): merge cached models with live discovery and current fallbacks

- Read visible local Codex cache entries with model-specific reasoning efforts,
  merge them with live app-server metadata, and include 6.2 Sol/Astra and the
  current 6.x IDs in the static fallback. Keep hidden models excluded and reread
  cache changes without cross-session catalog leakage.
- Expose the pre-start catalog for local session creation and preserve exact
  selections through initial thread configuration and existing Chat model
  switching. Catalog membership does not assert account entitlement.
- See [investigation and validation](docs/working-logs/2026-11-18-codex-model-catalog.md).

### fix(patrol): route Feishu patrol triage to an Agent Workspace Chat session and filter out bot notifications

- Route `diagnose_message()` (`services/demand_patrol/feishu_triage.py`) through an ephemeral Workspace Chat `ManagedSession` (`ensure_workspace_agent(..., bootstrap=False)` + `_run_workspace_triage_turn`) in the configured patrol workspace (`PatrolConfig.workspace_id`, defaulting to `evo_workspace` `9b6725ac-68fa-4111-8ea9-b729764c6e97`, with `patrol_workspace_id` alias support and first-available workspace fallback) and auto-archive the workspace session in a `finally` block (with quarantine + `PatrolTriageDiagnosisError` retained-session evidence on combined or standalone archive failure, per-candidate error isolation, and retained-session reconciliation before spawning any replacement) instead of creating standalone Terminal `SubagentService` records.
- Filter out automated bot/app/system senders and notification cards (including `Codebase Assistant`, `Example Person`, `Example Person`, `Example Person`, `Example Person`, `Example Person`, and bot P2P chats) in `_candidate()` and `filter_unanswered()` before LLM triage while giving authoritative human senders (`sender_type="user"` or `id_type` in `open_id|user_id`, with `ou_*` sender ID and no bot flags) precedence ahead of all display-name and card-text heuristics, and retry-safely purge legacy `Patrol triage: *` subagent records and tabs on `SubagentService` startup (`services/subagents.py`).

### fix(antigravity): suppress false trailing API error banners after completed replies

- Track per-turn tool/response/error step ordering (`saw_tool_step`, `post_tool_text`, `saw_error_step`, `saw_error_after_response`) in `AntigravityEventAdapter` (`services/agent_stream/antigravity_events.py`) and suppress false `result.status = "ERROR"` banners when `agy`'s `steps.BuildJSONOutput` / `LastStepError` contaminates a completed turn's `result` with an earlier recovered `API error (attempt N): ...` retry notice or trailing `streamGenerateContent` EOF.
- Preserve genuine failure surfacing when a turn produces no substantive post-tool reply, when `agy` marks the response with `(response may be truncated)`, or when an unrecovered `error_message` step occurs after the last `agent_response` step (`tests/test_antigravity_native.py`).

### fix(patrol): fix Feishu @mention proactive patrol pipeline (RC1-RC6) for live `lark-cli` output

- Format `lark-cli im +messages-search` `--start` and `--end` flags with second precision (`isoformat(timespec="seconds")`) in the configured patrol timezone, floor `_search_start()` to the minute so minute-precision `create_time` boundaries never drop messages, and surface sanitized CLI `stderr`/JSON error details on `CommandError` while failing closed on unrecognized structures and redacting quoted sensitive keys and URL userinfo (`services/demand_patrol/feishu_triage.py`, `services/demand_patrol/commands.py`).
- Attach `ZoneInfo(state.config.timezone)` in `_timestamp()` when `lark-cli` returns naive local `"YYYY-MM-DD HH:MM"` timestamps, replace unfiltered all-chat search with bounded scoped discovery (`--is-at-me`, `--chat-type p2p`, `--sender <uid>`, plus descending window-aware pagination via `lark-cli im +threads-messages-list --thread <thread_id> --order desc` for exact participated group threads) so busy windows, >500-message noisy groups, and >500-message long-history threads never trigger the truncation deadlock while preserving P2P and participated-thread follow-ups, and require matching thread/`reply_to` conversation evidence in `_is_answered_by()` while broadening `_ACTIONABLE` for real Chinese triage phrasings and `larkoffice.com` / `compute.example.invalid` URLs.
- Match `_PREFERRED_MODEL` against both `option.id` and `supported_reasoning_efforts[].provider_model_id` in `diagnose_message()`, include `chat_id`, `thread_id`, and `reply_to` in `_diagnosis_prompt()`, and widen `TriageDiagnosis.reply_draft` validation bounds to `20..600` characters.

### fix(mobile-ui): anchor modal dialogs to visualViewport and scroll focused inputs above sticky footers

- Anchor mobile/coarse-pointer modal and sheet overlays (`.modal-overlay`,
  `.workspace-modal-overlay`, `.goal-dialog-backdrop`, `.quota-modal-backdrop`,
  `.task-detail-overlay`, `.tam-overlay`, `.subagent-sheet-backdrop`,
  `.native-subagent-backdrop`, `.inbox-sheet-backdrop`, `.goal-sheet-backdrop`,
  `.dot-overlay`, `.archive-overlay`, and native `<dialog>[open]`) directly to
  `top: var(--visual-viewport-offset-top, 0px)` and
  `height: var(--visual-viewport-height, 100dvh)` with `overflow: hidden` in
  `overlays.css`, replacing the `inset: 0` + `padding: 0 0 var(--keyboard-height, 0px)`
  bottom-sheet rule that subtracted keyboard height a second time when the
  layout viewport resized or left `.modal` pushed above `visualViewport.offsetTop`
  over a blank blurred padding gap.
- Broaden `.app` `position: fixed; top: var(--visual-viewport-offset-top, 0px)`
  in `shell.css` across all modes on `@media (max-width: 768px), (any-pointer: coarse)`
  (not only Chat panes), and replace remaining raw `100dvh` / `70dvh` modal height
  bounds in `TaskCreateDialog.vue`, `shared-compact-layout.css`,
  `ResidentAgentDialog.vue`, `AgentDirectoryDialog.vue`, `TaskDetailDialog.vue`,
  `EnvPresetManager.vue`, `feishu-bot-settings-dialog.css`, `AppearanceDialog.vue`,
  and `tab-actions-menu.css` with `--visual-viewport-height`, and set
  `.file-browser-list` `min-height: 0` in `session-creator.css` and
  `AgentDirectoryDialog.vue` (with compact single-row mobile `.file-browser-path`
  chrome in `AgentDirectoryDialog.vue`) so populated directory lists keep a
  usable scroll area and expose their final rows above the sticky footer when
  the soft keyboard reduces `visualViewport` height to 340px–300px.
- Enforce `font-size: max(var(--ch-font-size-md), 16px)` on editable fields inside
  modals and mobile sheets (including `.inbox-sheet` / `.inbox-reply-input` and
  `.dot-panel`) on mobile/coarse viewports so focusing an input never triggers iOS
  Safari auto-zoom, make `.dot-panel` scrollable across its identity/execution/patrol
  editors and body on mobile viewports, and add `syncModalViewportScroll` /
  `computeModalFieldScrollDelta` (`frontend/src/utils/mobileInputFocus.ts`, wired
  into `App.vue` `visualViewport` and `focusin` listeners while preserving the
  `largestVisualViewportHeight` keyboard baseline when layout and visual viewports
  shrink together) so focused inputs inside modals scroll into the visible region
  above sticky action footers while keeping window and backdrop scroll at `0`.

### fix(mobile-ui): suppress automatic text-input focus on mobile/coarse-pointer dialogs and model picker

- Add `shouldAutoFocusTextInput` (`frontend/src/utils/mobileInputFocus.ts`) and gate
  automatic text-input focus across `SessionCreator.vue`, `TaskCreateDialog.vue`,
  `WorkspaceEditorDialog.vue`, `TaskEditDialog.vue`, `GoalSetupDialog.vue`, and
  `useChatSettings.ts` (`toggleModelMenu`), so opening a modal or tapping non-input
  selector/toolbar buttons on mobile (`<= 768px` or `(any-pointer: coarse)`) never
  pops up the soft keyboard unless the user explicitly taps a text field.
- Move initial mobile focus onto the non-editable modal container (`tabindex="-1"`)
  in `GoalSetupDialog.vue`, `SessionCreator.vue`, `TaskCreateDialog.vue`,
  `WorkspaceEditorDialog.vue`, and `TaskEditDialog.vue`, and guard `GoalStatusBar.vue`
  mobile sheet close focus restoration so opening `Edit Goal` from the sheet keeps
  `Escape` / `Tab` focus trapped inside the dialog instead of stranding focus on
  background Goal controls.
- Lower `.mobile-controls-overlay` `z-index` from `1000` to `800` in
  `MobileControls.vue` so the terminal keyboard backdrop blur and floating controls
  never cover `SessionCreator` or `CloseTabDialog` (`.modal-overlay` at `z-index: 1000`),
  and remove conflicting `@media (max-width: 640px)` `.modal-overlay`/`.modal` geometry
  overrides in `session-creator.css` and `CloseTabDialog.vue` so mobile modals use
  the shared `overlays.css` bottom-sheet layout and `--visual-viewport-height` sizing.
### fix(feishu): preempt background wake/scheduled turns on user Feishu messages and eliminate busy rejection replies

- Preempt active background turns (`scheduled-*`, `wake`/`tidy`, `scheduled_task`, `yields_to_user`) on Dot and bound Chat tabs when a user Feishu message arrives (`preempt_background_turn` in `api/routes/agent_stream/dispatch.py`), and atomically cancel any in-flight background turn inside `InputMixin.send_message` (`await_teardown=True`) instead of returning HTTP 409 `chat_busy` (`"Claude Hub Chat 正在处理其他消息或等待网页回答，本条消息尚未执行。"`).
- Defer scheduled `chat_turn` dispatches while Feishu batches are coalescing or active on the target tab (`feishu_dispatch_in_progress`), and synchronize `_stop_superseded_answer` with `native_handoff_done` (`api/feishu_bot.py`, `api/routes/feishu_bot/message_dispatch.py`) plus turn-scoped `_teardown_turn_id` in `RetirementMixin.cancel_turn` so rapid consecutive user Feishu messages cleanly supersede and coalesce `[上一条]` carryover during background turn preemption.

### feat(chat): classify Chat sessions active within the last 4 hours into `Review`

- Keep read, idle Chat sessions active within the last 4 hours (`<= 4h`) in `Review`
  (`TerminalAgentStatus.review_state = "recent_active"` on backend `/api/tabs/status` and
  `CHAT_RECENT_REVIEW_WINDOW_MS = 4 * 60 * 60 * 1000` in `utils/chatGroups.ts`), so active
  research and local coding iterations stay in the `Review` bucket instead of dropping into
  `Done` immediately after reading a reply, and settle automatically to `Done` after 4 hours
  of inactivity unless holding an open MR or active Task review.

### feat(feishu): personal `/ai <instruction>` command workflow with configurable provider, model, and reasoning_effort

- Add `FeishuUserTokenStore` (`services/feishu_user_token_store.py`) and
  `FeishuUserClient` (`services/feishu_user_client.py`):
  - Persist Feishu OAuth user tokens at rest with AES-256-GCM encryption
    (`0600` key file), request `DEFAULT_FEISHU_OAUTH_SCOPES` (including
    `im:message.send_as_user` and `offline_access`) on `/api/auth/login`, accept
    access-only OAuth tokens when `offline_access` is omitted, exchange/refresh
    via OAuth v2 / OIDC v1 / legacy v1 (`/open-apis/authen/v1/refresh_access_token`)
    with fallback when v2 returns `20026` for legacy v1 refresh tokens, and
    persist only granted scopes (`api/auth.py`, `auth/feishu.py`).
  - Import local `lark-cli` user tokens from `~/.lark-cli/config.json` and the
    AES-256-GCM encrypted keychain under `~/.local/share/lark-cli/` honoring
    `currentApp` profile precedence, coordinate single-use refresh rotation and
    all async token resolution/preflight/OAuth-save entrypoints with in-process
    `async_refresh_lock` and cancellation-safe non-blocking `async_file_lock`
    (`LOCK_NB` polling across Hub and the selected account's `lark-cli`
    `locks/refresh_<app>_<open>.lock` without locking unrelated CLI profiles),
    compare against the captured pre-refresh generation/fingerprint, keep
    returned scopes authoritative without unioning stale CLI scopes, and write
    millisecond `expiresAt`/`refreshExpiresAt` back to `lark-cli`.
  - Reuse `FeishuBotClient`, `create_feishu_http_client`, and
    `FeishuBotRemoteError` for user-identity messages, replies, reactions, and
    paginated chat/thread history reads, and provide `preflight_scopes()` with
    actionable `lark-cli auth login --scope "im:message.send_as_user ..."`
    remediation.
- Add `FeishuAiCommandService` (`services/feishu_ai_command.py`,
  `services/feishu_ai_command_models.py`), `FeishuAiPoller`
  (`services/feishu_ai_poller.py`), and WebSocket event hook
  (`api/feishu_bot.py`):
  - Detect the owner's own `/ai <instruction>` messages (ignoring bots, other
    senders, and messages already bearing the AI reply footer) via both
    paginated active-chat polling (with durable pending-command queue, persisted
    `scan_cursors` past the 25-page per-tick cap, and evidence-backed recovery
    that resumes only final reply delivery for completed turns while preserving
    uncertain claims) and WebSocket events when a Hub Bot is present in the
    chat.
  - Reuse `FeishuMessageDedupStore` for at-most-once message claiming, fetch
    thread/chat context, extract Codebase MR (`group/project!1234`), commit SHA,
    and Feishu doc references, manage the two-stage user reaction lifecycle
    (`OnIt` -> delete -> `DONE`), post interim (`正在派 Subagent...`) and final
    replies as the user (`msg_type="post"`) with the `> 🤖 AI 代答，仅供参考`
    footer, and dispatch turns via `dispatch_tab_chat_and_wait`.
- Expose configurable default execution agent (`provider`, `model`,
  `reasoning_effort`, plus inline `/ai --provider ... --model ... --effort ...`
  overrides) with provider-specific effort validation and variant/suffix
  resolution across `/api/feishu/bot/ai-command`
  (`api/routes/feishu_bot/ai_command.py`),
  `claude-hub feishu ai-command status|configure|dry-run|auth-guide`
  (`cli/commands/feishu.py`), and the Personal `/ai` Assistant panel in
  `FeishuBotSettingsDialog.vue` (with hydration/retry guards, draft preservation
  on token import, and `browser-mocks` UI acceptance coverage).

### fix(agent-stream): keep chat turn text whole — a 128,000-char budget instead of the 4,000-char field cap

- Widen `services/agent_stream/redaction.py` into a per-field budget: the chat
  text fields of `text_delta`/`thinking_delta` (`text`), `turn_started`
  (`summary`) and `turn_completed` (`text`/`assistant_text`/`final_text`) get
  `MAX_CHAT_TEXT_CHARS = 128,000`; tool arguments/results, `status`/`error`
  text and every other payload field keep `MAX_FIELD_CHARS = 4,000`. The larger
  budget applies only to top-level payload keys, so nested metadata cannot ride
  along, and secret masking/provider-proxy diagnostics are unchanged.
- Root cause of the "…[truncated]" cut in Chat bubbles: redaction runs before
  persistence *and* before SSE fanout, and history serves the stored row
  verbatim, so a coarse provider delta of 10,091 chars was stored as 3,988
  chars plus a marker and the tail was unrecoverable Hub-side (a 10,583-char
  MASO reply lost its last 6,103 chars).
- Also fixes the same cut on `turn_completed.assistant_text`/`final_text`
  (Feishu delivery, journal, delivery-length backstop) and on
  `turn_started.summary` (fork seed and edit-resend prefill), where it now only
  applies past the chat budget.
- Tests: `test_agent_stream.py` replaces `test_redact_event_truncates_long_fields`
  with seven cases pinning the widened chat budget, the unchanged tool/status
  cap, nested-field bounding and masking inside long text;
  `test_agent_stream_attachments.py`, `test_edit_resend_recovery.py` and
  `test_agent_stream_agent_image.py` no longer encode the 4,000-char premise.

### feat(lifecycle): unified `Review` vs `Done` lifecycle, MR merge auto-closure, and 4-bucket Chat & Workspace views

- Repair post-SQLite migration `ReplyExcerpt` reads in `services/agent_stream/store.py`
  with a cached `read_stream_summary_sync` projection over `stream_events`, surfacing
  `last_activity_at` on `TerminalAgentStatus` so `ChatSidebarRow` displays newest turn/reply
  activity timestamps rather than `tab.created_at`.
- Add non-blocking `MRStatusCache` (`services/mr_status_cache.py`) backed by background
  `bytedcli --json codebase mr get` refreshes (concurrency-capped, TTL + error backoff,
  off-by-default in pytest):
  - Project open delivery MRs (`review_state="mr_open"` / `delivery_mr_state="open"`) onto
    idle initiator/managed sessions without polluting dispatcher chats (`Ted` / Dot).
  - Automatically transition idle tasks whose delivery MRs all confirm `merged` into `DONE`
    (`closed_reason="mr_merged"`), excluding reference-only MR URLs in titles/prompts.
- Settle active initiator-controlled Tasks to `DONE` (`closed_reason="chat_archived"`,
  persisting `TaskArchiveClosure` provenance) when the user archives the originating Chat
  instead of flagging `Session lost`, and lazily reopen (`DONE -> WORKING`) on restore
  only when a genuinely new main-thread turn starts or active task progress is reported.
- Align `Chats` sidebar (`Folders | Status` toggle, defaulting to `Folders`) and
  `Agent Workspace` Triage Pro rail onto unified `Needs you` / `Working` / `Review` / `Done`
  4-bucket grouping, with collapsible Triage headers and a bounded 5-item `DONE` preview
  (`Show more` / `Show less`).

### feat(patrol): demand digest, Feishu `merge_forward` triage, and default-off Dot proactive radar

- Expand Feishu `merge_forward` bundles on inbound WebSocket/HTTP dispatch with
  bounded untrusted evidence wrapping, child-message image downloads, and default
  read-only triage intent for bare P2P forwards.
- Add `DemandPatrolService` (`services/demand_patrol/`), `/api/patrol/{status,config,run}`,
  `/api/dot/patrol`, `claude-hub patrol`, and `claude-hub dot patrol`:
  - **Default-off Dot toggle** (`PatrolConfig.enabled = False`), controllable from
    Dot's `Edit -> Proactive radar` (master + Feishu/Daily sub-channel switches),
    the `Work` tab quick bar, or `claude-hub dot patrol --enable|--disable`.
  - **Channel A (work-hours Feishu triage)**: deterministic relevance & unanswered
    filtering (`p2p`, explicit `@user`, or participated threads with technical
    signals) followed by bounded read-only subagent diagnosis, idempotent InfoWall
    sync, and private reply-draft cards via `dot.notify`.
  - **Channel B (daily deterministic digest)**: zero-LLM reconciliation across
    InfoWall open demands (`32 MiB` bounded pipe reader), Codebase MR status/CI
    transitions (`bytedcli`), Hub attention tasks, and `pending` inbox summary.

### feat(pipeline): standardized Work pipeline recipes, auto-worktree isolation, and independent review routing

- Add `WorkspaceTaskRecipe` (`standard`, `triage_diagnose`, `spec_implement_review`,
  `eval_and_report`), InfoWall demand linking (`--demand-id`), fail-closed isolated
  Git feature worktree provisioning (`<repo>_worktree/<slug>` on `feat/<slug>`),
  post-`REVIEW_PASSED` protected-branch-guarded immutable-SHA `git push -u origin <sha>:refs/heads/<branch>`,
  and idempotent InfoWall progress writeback (`claude-hub-pipeline:<task_id>:<milestone>`).
- Upgrade `WorkspaceManager._select_or_create_reviewer` with `services/cross_reviewer.py`:
  reuse valid explicit or idle independent `REVIEWER` sessions on the matching
  checkout (preferring idle heterogeneous reviewers first while permitting
  same-model independent reviewers), prefer quota-available cross-model targets
  when spawning temporary Chat reviewers, fall back cleanly to independent
  same-model temporary reviewers, and auto-retire temporary reviewers on pass.
- Extend `claude-hub dot delegate` and `claude-hub task create` with `--recipe`,
  `--demand-id`, MASO/Antigravity model & preset flags, and recipe-scoped briefs
  that preserve `standard` Goal Packet behavior untouched.

### feat(goal): strict cross-review gate with quota-aware routing, situational diff context, and adaptive convergence

- Add optional Hub-managed `strict_review` gate on Chat Goals (`GoalSetupDialog` +
  `GoalStatusBar` + `services/goal_run/strict_review.py`): intercepts
  `<goal-status state="complete">` and runs a read-only independent reviewer
  subagent (`keep=False`), preferring quota-available heterogeneous models and
  retaining a clean-context same-model subagent fallback at the tail.
- Automatically collect bounded read-only situational context (`git status` /
  `git diff --stat` across target and referenced `*_worktree` directories, matched
  Workspace `Feedback Lessons`, and symlink-safe `REVIEW.md`), enforce causal
  `P0/P1` counterexample bars with evidence-backed rebuttal fairness, and adapt
  round budgets (`early impasse stop` on repeated blockers vs. monotonic
  convergence grace up to 5 rounds).

### feat(workspace): unified Linear Triage Pro surface with cross-workspace scope, initiator actions, and AI handoff brief

- Agent Workspace defaults to a unified two-pane `Triage View` (`NEEDS YOU` / `ACTIVE` /
  `RECENT` rail with a `Current ⇄ All Workspaces` scope switcher + structured Decision
  Gate, Summary & Key Takeaways, inline/modal previewable Deliverables, Verification &
  Caveats, and adaptive Key Milestones that fold long runs and completed histories),
  while retaining a persisted `Classic Board` toggle (`?ws_layout=board|triage`).
- Initiator-controlled tasks gain in-place `Reply inline…` (automatically restoring
  archived Chats before delivery) and one-click `Mark Done` for orphaned sessions;
  accepting a Workspace-controlled task automatically invokes
  `POST /api/workspaces/tasks/{id}/cleanup` for caller-owned ephemeral sessions.
- Add `GET /api/workspaces/board-overview`, `GET /api/workspaces/{ws}/tasks/{id}/brief`,
  `claude-hub task list --all-workspaces`, `claude-hub task brief`, `snapshot.md`
  initiator progress projection, and `Copy AI Brief` / `Continue in New Chat` (<2 KB
  handoff packet) in the detail header.

### fix(chat): eliminate Hub message status refresh stalls and Chat composer lockout

- Skip unconditional `_save_state()` writes in `_refresh_one_session_status()`
  when a terminal session's `status`, `runtime_status`, `current_task_id`, and
  `last_activity_at` are unchanged, use the indexed `turn_id` query in
  `inspect_chat_delivery()`, throttle repeated `reconcile()` checks on
  uncertain direct messages to 60 seconds, and read a lock-free snapshot in
  `ChatMessageInbox.list()` so status reads do not wait for the pump lock.
- Perform bounded automatic retry with exponential backoff on transient
  hydration/capability failures in `useAgentStream.start()`, trigger parent
  stream recovery when `ChatMessageInbox` retries or recovers while
  `connectionState === 'failed'`, pause `ChatMessageInbox` polling when
  deactivated in `<KeepAlive>`, suppress the error banner on a single transient
  poll failure when `receipts` is empty, and stop automatic 3s polling on HTTP
  401/403.
- Keep inbox-triggered recovery observation-only: coalesce pending hydration
  retries without replacing the provider, preserve readable same-Chat history
  even before capabilities succeed, and report active recovery as reconciling.
  Repeated malformed successful inbox responses now expose the error and retry
  control rather than resetting the failure count before validation.

### fix(ui): keep mobile Chat sidebar drawer above its backdrop

- Render `.chat-drawer-edge-band` and `.chat-drawer-backdrop` as siblings of
  `<aside class="chat-sidebar">` inside `.terminal-mode-shell` instead of
  teleporting only the backdrop to `<body>`. On mobile Chat panes,
  `.app[data-mode='terminal'][data-active-pane-chat='true']` uses
  `position: fixed`, which creates a root-level stacking context; a
  `<body>`-teleported backdrop (`z-index: 849`) painted over the `.app`-scoped
  drawer (`z-index: 850`), dimming the entire drawer and intercepting touch
  scrolling and taps.

### fix(workspace): preserve monitor cancellation on Python 3.11 and split Cursor ACP helpers

- Replace `asyncio.wait_for` in `_background_monitor_loop`'s `_guard_awaitable`
  with `asyncio.timeout` and re-raise `asyncio.CancelledError` whenever the
  monitor task's cancellation count exceeds its entry baseline. In Python 3.11,
  `asyncio.wait_for` swallows an external `task.cancel()` when its wrapped
  future has already completed (`if fut.done(): return fut.result()`), which
  caused `_guard_awaitable`'s `except Exception:` handler to absorb the monitor
  cancellation and spin `test_suppressed_count_flushes_after_window` (or
  `stop_background_monitor()`) until the 60s `faulthandler_timeout` aborted CI
  with exit code 139.
- Extract Cursor ACP model-spec parsing, store migration, and preload helpers
  into `providers/cursor_helpers.py` so `providers/cursor.py` stays within the
  1500-line AI metrics ratchet ceiling.

### feat(agent_stream): migrate Cursor native Chat to persistent `agent acp` transport

- Cursor native Chat now runs a persistent `agent acp` stdio JSON-RPC server per
  session instead of spawning a fresh `agent --print` CLI process on every turn,
  keeping Cursor's server configuration, skill catalog, and HTTP/2 connection
  pool warm across turns and eliminating the ~15–23s per-turn CLI cold start.
- Images travel directly as base64 `image` blocks in `session/prompt` without
  staging temp-file paths for a second `Read` tool round-trip; `AskQuestion` and
  permission prompts block in-turn via `cursor/ask_question` and
  `session/request_permission` JSON-RPC requests instead of failing closed and
  requiring a follow-up steer turn.
- Verified legacy `~/.cursor/chats/<cwd-hash>/<id>/store.db` stores migrate
  into `~/.cursor/acp-sessions/<id>/` on `session/load`, and restart
  continuation verifies ACP session stores alongside legacy CLI stores.
- Single-chunk assistant messages flushed with `timestamp_ms` (such as short
  post-`AskQuestion` acknowledgments) reconcile without false mismatch errors;
  upstream content-policy `ActionRequiredError` rejections append an explicit
  non-auth diagnostic hint; successful provider network route selections cache
  for 300s to avoid repeating 3s direct-probe timeouts between turns.

### fix(chat): recover cross-origin Markdown images under COEP

- Retry a failed external Markdown image once with anonymous CORS, allowing
  CORS-only CDN images to load without weakening cross-origin isolation or
  breaking successful CORP-only images.
- Retain the selected mode across streamed updates; show an explicit Retry when
  neither mode works. Manual recovery preserves signed URLs and authored CORS
  settings, and can recover a transient CORP-only failure.
- Clear recovery state and remount image content on scope/document changes.
  Verify browser policy enforcement against a real second HTTP origin, including
  streaming, recovery, same-source scope changes and explicit anonymous images.

### refactor(theme): retire Studio and Carbon

- Remove Studio and Carbon from the picker and delete their dedicated styles;
  retain Classic, Contrast, Mono, Zenless, Frontier and Los Santos.
- Saved retired selections recover to Classic through the existing preference
  reader without discarding System/Light/Dark or forcing a storage rewrite.
  Accepted compact and panoramic game artwork remains unchanged.

### feat(theme): add adaptive panoramic artwork for wide panes

- Add newly painted, native-resolution panoramic game scenes with wider settings
  and prominent characters rather than stretching the compact illustrations.
- Select the wide composition using each pane's allocated width and fit both
  axes without distorting or clipping it. Narrow panes, phones, sidebars and
  appearance previews retain the accepted compact artwork.
- Keep foreground reading surfaces, theme preferences and terminal behavior;
  verify wide coverage, short-pane fitting and old-cap/source-selection faults.

### fix(theme): show Fairy on the Zenless illustration's monitor

- Replace the generic shutter emblem with a reference-led Fairy eye drawn by
  Cursor Carbon, preserving the existing CRT glass and scanline treatment.
- Keep all decoded pixels outside the screen patch and every alpha value
  unchanged. Use a lossless PNG for this scene to avoid recompressing the
  accepted surrounding artwork; other themes and interface behavior are unchanged.

### style(theme): replace geometric game figures with painted scene artwork

- Replace the three hand-drawn SVG wallpapers with local, reference-conditioned
  generated illustrations: the classic GTA trio, Arthur's western poster scene,
  and Eous at an orange/black retro-electronic workbench.
- Keep character heads intact in responsive bust compositions. Bake subtle
  opacity and four-edge feathering into WebP assets so painted backgrounds fade
  into both modes without adding poster boxes or fading foreground controls.
- Reuse the existing scene consumers, theme state, icons and five neutral themes;
  no runtime image-generation service, hotlink, new preference or dependency.

### style(theme): refine game scenes from visual references

- Replace abstract wireframe-like subjects with richer original illustrations
  informed by viewed game references: rounded material volumes for Eous,
  red/black poster shading for Frontier, and differentiated classic-era GTA
  character anatomy, clothing and light/shadow planes.
- Keep the accepted borderless UI, orange/black Zenless, existing appearance
  state and neutral palettes. Reference images remain research inputs rather
  than bundled third-party wallpaper or runtime hotlinks.

### style(theme): soften game themes and make room for iconic imagery

- Remove stacked composer and transcript frames, hard offset shadows and the
  large turn backplates. Keep real input, selection and keyboard-focus cues.
- Replace generic genre props with original game-inspired character and landmark
  compositions. Attenuate the complete artwork and anchor Chat wallpaper to the
  timeline above the actual footer, including responsive phone framing.
- Preserve orange/black Zenless and the five non-game themes. Verify visible but
  subdued artwork, unobscured subjects and readable text on the actual composed
  background rather than requiring the previous opaque-box implementation.
- Keep secondary/live text readable over artwork and semantic alerts on their
  own canvas base. Scope empty-state wallpaper to the shell, not inline dialogs.

### feat(theme): add illustrated game skins and themed chrome icons

- Recast Zenless in orange and black, and give all three game themes original,
  locally bundled scene illustrations: analog urban electronics, a western
  wilderness print, and a Los Santos coastal skyline.
- Carry the visual identity into Chat, Workspace, empty states and picker
  previews, with theme-specific chrome icons and protected reading surfaces.
  Preserve the five non-game themes, palette IDs, semantic status/provider
  identities and existing appearance persistence. No remote artwork service or
  extra appearance-preference model is introduced.
- Verify rendered artwork and icon differences with browser-only negative
  controls, and protect sidebar/non-prose/pending text with opaque group/turn
  backplates. Use paired error ink and avoid double-dimming small live-work
  labels in light game themes.

### style(theme): distinguish the three game themes

- Give Zenless solid street-pop capsules, oblique display type and hard offset
  shadows; Frontier square letterpress bookplates, serif chapter rules and
  leather/vellum surfaces; Los Santos sharp navy/concrete HUD blocks and segmented
  radar-color accents. Apply the same visual grammar to navigation, Chat/Goal
  chrome, Workspace and picker previews instead of relying on colored outlines.
- Preserve all five non-game appearances, the eight palette IDs and existing
  preference/reader/terminal behavior. Keep body/code readable and use original
  CSS materials with local font fallbacks, not game artwork or remote assets.
- Check actual nested selection controls with translucent/gradient backgrounds,
  native hover/press and color-preserving geometry negatives. Exercise all three
  game palettes in the live terminal loop and restore the prior non-game theme.
- Keep styled split-pane focus indicators from changing inner viewport dimensions.
  Restore visible game-theme keyboard cues and readable inline tab rename fields;
  handle the loop-backed editor ref correctly so native rename actually focuses.

### feat(theme): add studio and game-inspired visual themes

- Keep Classic and Contrast; replace the rejected tinted palettes with Mono,
  Studio and Carbon, and add Zenless (Zenless Zone Zero), Frontier (Red Dead
  Redemption) and Los Santos (GTA V) inspired themes. All eight support light,
  dark and System; retired palette IDs recover to Classic without changing mode.
- Add scoped material, heading and chrome treatments, not just alternate hues:
  neutral layers, urban signal stripes, western serif/double rules and HUD edges.
  Body text/code remain readable; no game artwork or font assets are bundled.
- Pair primary fills with `on-accent` foregrounds, and message surfaces with their
  own text token, so white/yellow buttons and neutral bubbles work in both modes.
  Preserve semantic danger/success colors and the original accepted themes.
  Keep bright primary presses readable and selected panes distinct in split layouts.
- Expand real browser and terminal regression coverage to the new palette set;
  keep the user-requested IPv6 feature preview, without changing the main service.

### feat(theme): add curated palettes and responsive appearance controls

- Replace the fixed light/dark switch with Classic, Slate, Sand, Forest, Dusk and
  Contrast palettes, each with light/dark variants and optional system following.
  Preserve existing preferences and synchronize appearance across browser tabs
  and standalone readers, including terminal repaint and browser chrome color.
- Add real palette previews, keyboard-operable radio groups and a phone bottom
  sheet with safe-area spacing, scrollable content and 44px primary controls.
  Retain existing semantic status/code tokens and report blocked persistence.
  Keep filled approval hover text readable and Workspace Appearance reachable
  at the 768px layout boundary; verify live terminal repaint without reconnect.
- Design references, acceptance scope and evidence:
  [appearance themes](docs/working-logs/2026-11-11-appearance-themes.md).

### fix(ui): keep Safari Chat in view and open attachments on touch

- Active mobile Chat follows the visual viewport's position as well as height,
  keeping its header and composer visible when Safari pans for the keyboard.
  Pinch zoom keeps its native behavior; PTY grid sizing is unchanged.
- Add attachment survives Safari's null-destination blur before a touch click,
  so the native picker can open. Unavailable attachments show their reason in
  the menu, and programmatic menu focus avoids scrolling the page.
- WebKit acceptance uses actual menu taps and a file chooser, then checks
  preview, send payload, cancellation, dismissal, and viewport pan/rotation.
  Keyboard geometry is simulated; physical iPhone verification remains separate.

### fix(ui): prevent touch picker inputs from triggering Safari focus zoom

- Model search and custom-model inputs, plus the session creation fields and
  directory combobox, use readable 16px text on touch devices, including wide
  tablets and landscape phones. Desktop controls keep their compact styling;
  the viewport remains unrestricted for manual zoom.
- Browser acceptance checks touch search/edit/focus at phone, landscape and
  tablet widths, directory selection, and desktop styling. These checks verify
  the focus-zoom typography prerequisite; native iOS keyboard/zoom behavior
  still requires a physical Safari check.
- Follow-up iPhone WebKit review adds a touch text-size floor for related Chat
  editors, keeps the active Chat above the keyboard, and uses a scrollable
  top-layer model menu in very short keyboard viewports. Model updates restore
  focus only if the user has not moved elsewhere; cached panes close their menu.
  WebKit phone/rotation/keyboard/selection/dismissal checks and Chromium
  regression pass; this does not claim a native iOS keyboard test.

### fix(quota): name the MASO deployments Router pinned after this catalog

- Two MASO quota rows still read `Unlisted endpoint · ktzs4` / `· lmdcb`: Code
  Router moved `[redacted]` and `example-model-75c87952ca70` / `[redacted]` onto explicit
  in-house Ark deployments on 2026-11-12, while the catalog the running MASO
  serves was built before that pin, so it names those keys by their logical model
  and no catalog row carries the deployment id the quota ledger names. Router's
  own ledger and quota payload state no name at all.
- The Hub now seeds its endpoint-label map with those pinned deployments
  (`pinned_deployment_labels`), so the rows read `[redacted]` and
  `example-model-75c87952ca70 · [redacted]` — every selectable model one ceiling covers —
  while `scope` keeps the deployment and the tooltip still shows
  `[redacted] ([redacted])`. Catalog names win outright, so a
  reloaded MASO catalog retires the table by itself, and a deployment id absent
  from both keeps the honest `Unlisted endpoint · <code>` fallback instead of
  inheriting a stale name.

### fix(quota): name MASO quota rows after their model, not the endpoint id

- MASO's `/api/llm-quota` reports one row per upstream endpoint and names it
  with the endpoint id (`[redacted]`), so the quota panel read like
  a list of gateway keys. The Hub already derives model names from the same
  catalog it uses to build the model picker, so a quota row is now labelled with
  the model a person selects for that endpoint (`[redacted]`, `[redacted]`,
  `[redacted]`) while `scope` keeps the endpoint, which is what MASO
  enforces. Several selector keys share one endpoint (reasoning variants), so
  the catalog's `selector_primary_key` row names the group; a catalog row with
  no such marker still contributes its own label.
- The names come from the catalog discovery already fetched for this reading
  (`StreamModelOption.description` carries the endpoint, `label` the model), so
  the panel gains names without a second request. That map keeps one option per
  selector group, so when a quota row names an endpoint it does not cover the
  raw catalog is read once more before anything is called unlisted: a group
  whose rows disagree about their endpoint still gets both names. An endpoint MASO enforces
  quota for but does not list in its catalog has no name anywhere the Hub may
  read, so it is labelled for what it is (`Unlisted endpoint · b8c6q`) instead of
  posing as a model, and every row's label tooltip now carries the identifier the
  provider reported (`[redacted] ([redacted])`).

### fix(ui): a session blocked on a question stops reading as working

- A Chat whose provider holds its turn open on a question keeps
  `pending_question` in the status poll while the Chat body shows the card.
  The shared `useTabStatus` now presents that state as finished work that is
  waiting: the sidebar row, its `data-runtime-status` attribute and the TabBar
  indicator drop the working light and its pulse, and read
  `Session status: Waiting for your answer` in the sidebar (`aria-label` and
  tooltip) and `Waiting for your answer` on the TabBar indicator, instead of
  "Working". The light keeps the completed colour and gains a `?` in the same
  slot (`data-awaiting`, shared with the TabBar indicator), so a waiting
  session is not mistaken for a quiet idle one; an unread row drops its
  completion badge while the card waits, because answering — not reading —
  is the action. The flag outranks the provider's own turn flag
  (`working`/`idle`) but not a failed or dead provider: the backend decides
  `offline` (hard failure, native or transport error) before `turn_in_flight` and
  `attention` (a turn that exited non-zero) after it, so `pending_question` rides
  on both; a dead transport cannot answer a native card at all, and a follow-up
  answer is refused while the provider still owns the turn or once the turn
  ended unsuccessfully. Those states keep their own colour and label and only add
  `— a question is waiting`. The
  Needs-you inbox names the same two facts for that case. Known limit, out of
  scope here: while a follow-up turn is still in flight the body still renders
  the card and `Submit` answers with `409 question_busy`, so the row and the
  body agree on "waiting" a moment before the answer is deliverable.

### style(ui): rebuild the Goal setup dialog on the app's dialog language

- Shared overlay rules (`overlays.css`) already supplied the scrim, radius and
  elevation, but the Goal form itself had no structure: one flat block of
  controls, unscoped `h2`/`p`/`label`/`button` selectors styling every child
  below it, and three loose sentences of guidance. It now has the same
  structure as the rest of the Hub's dialogs: an eyebrow/title/subtitle header,
  labelled sections on the app's own surfaces, a scrolling body and a footer
  that owns the decision.
- The Objective field carries a live `n/4000` counter (amber near the limit)
  and a hint, so the bound is visible instead of silent. The Plan-first option
  is a state card (accent tint plus a `Review first`/`Off` badge) rather than a
  floating checkbox, and the guidance is two factual bullets instead of a
  paragraph block.
- Phones keep the sheet that `overlays.css` already gave this backdrop, now
  with a scrolling body and 44px actions; the shared sheet rule now bounds the
  generic backdrop dialogs' height by `--visual-viewport-height` instead of
  `100dvh` and lifts every phone sheet by the keyboard height the app already
  computes (`--keyboard-height`, zoom- and scroll-safe), so a keyboard moves the
  sheet and its footer instead of covering them; the two native `<dialog>` sheets
  (`restart-dialog`, `bot-pool`) are lifted the same way and their heights are
  bounded too, so a lifted full-height sheet cannot push its header and close
  button off the top; it also no longer adds a second safe-area pad under a
  footer that owns its own inset.
- Cross-review fixes: the attachment-row rule targets only the picker's
  trigger (a bare `button` selector also restyled the chip preview and its
  remove badge), the row is laid out as caption + trigger + chips instead of
  stacking at zero gap, and the field hint is linked to the textarea with
  `aria-describedby` so the auto-focused field describes itself.
- Behaviour is unchanged: same props, events, labels, focus trap,
  Escape/Cancel/return-focus and `plan_first` payload; the attachment picker
  and the recovery slot keep their own components.
- Validation: `browser_chat_goal_steer.py` now measures real computed
  contrast in both themes, alpha-compositing the translucent card tint (title,
  label, hint, note and tips ≥4.5 — the 12–13px copy is normal text, so AA
  applies), asserts the counter's near-limit state before the hard cap, pins the
  attachment chip and remove-badge geometry and the row's caption-above /
  chips-on-trigger-line layout, checks the field hint's `aria-describedby`, and
  asserts a phone sheet under a shrunk visual viewport whose actions end above
  the keyboard; `browser_service_restart.py` pins the same lift-and-bound for a
  native `<dialog>` sheet. The goal-steer, goal-mobile, native-goal and restart
  scenarios pass against the new surface, together with typecheck, lint and the
  frontend unit suite.

### fix(goal): Plan-first opens off so a Goal no longer parks for approval unasked

- A Goal that had no request for a plan review could open on `blocked` with an
  "Approve & start / Revise" card, because the setup dialog's Plan-first
  checkbox opened ticked and every created Goal therefore sent
  `plan_first: true`. The option now opens unchecked, the dialog says
  `The Goal starts working immediately`, and ticking it restores the gate
  (`Nothing starts until you approve.`) and sends the same additive
  `plan_first`.
- The remembered choice moves to `claude-hub.goal-plan-first.v2`, so a
  `true` written while the option was on by default cannot keep gating new
  Goals: that value records the old default, not a decision. An explicit
  opt-in is remembered under the new key.
- Backend contracts, the plan envelope, the `needs_input` park, the plan card,
  the provider-native refusal and callers that omit the field are unchanged.
- Validation: plan-preference unit tests (default off, round trip, legacy key
  ignored), whole frontend unit suite, typecheck, lint, and
  `browser_chat_goal_steer.py` re-run against the opt-in path.

### fix(chat): Resend rewrites history honestly, images paste where they were asked for, Ask aside removed

Design notes and the deliberately-open items are in
`docs/working-logs/2026-11-11-chat-resend-and-paste.md`.

- **Ask aside is gone.** It forked the whole Chat into a new tab so a side
  question left the running turn alone, but the aside model could not see that
  turn, received only the copied *text* of earlier turns, cost a second provider
  session and left a tab to close — a heavier "Fork from here" plus one message.
  The composer control, its gate module and its suite are removed; the per-turn
  fork action and the backend fork endpoint are untouched.
- **Resend can no longer be offered where it must fail.** The editor used to
  appear on any turn with a text summary and a turn id, including Goal
  continuations, restart continuations and workspace/schedule turns — whose
  provider text is a Hub-authored wrapper that differs from the summary on
  screen, so every Resend returned 409. Those turns now hide the control and the
  backend refuses them with "This turn was written by the Goal/Hub, not by you",
  before any truncation or snapshot.
- **Long and secret-bearing messages can be edited again.** `turn_started` is
  persisted already redacted (4000-character truncation, secret masking), and
  the transcript fork compared that summary with the full provider text, so any
  such message could never match. The turn now records
  `provider_text_sha256` (a digest of the provider-bound text, never the text
  itself) and the fork matches on it, falling back to content for historical
  turns. `stored_text_incomplete` records whether redaction changed the stored
  summary, and the editor warns that the prefill is partial instead of silently
  resending a truncated message. A shifted duplicate match is logged with the
  removed line count rather than passing silently.
- **A rewrite reports what it removed.** `POST /stream/edit-resend` returns
  `removed_turn_count` and the composer says how many later turns went with it,
  so a history deletion cannot read as a rendering bug. The local Stop optimism
  is retired with the resend instead of minting a phantom "Stopped" row.
- **One Stop rule instead of three.** The composer checked `isSending ||
  isCancelling` while the reconnect and failure banners offered Stop
  unconditionally, and `cancelActiveTurn` returned silently unless a send was
  idle — so a banner Stop looked armed and did nothing. Both surfaces now read
  one `canStop` gate that mirrors what the request can actually do, and an
  unavailable Stop is visibly unavailable. A send that is still in flight still
  blocks Stop on purpose: a direct-tab send holds the tab's goal-admission lock
  across provider delivery and `/stream/cancel` takes that same lock, so a
  mid-send Stop could only queue behind it. A hung send therefore remains
  un-interruptible; that needs a bounded send, tracked below.
- **Images paste where they were asked for.** The Resend editor accepts a pasted
  image, stages it through the composer's attachment pipeline (same validation,
  size caps and bounded preview), shows it as a removable chip and sends it as
  `attachments` on `POST /stream/edit-resend` in the same wire form the composer
  uses (a preview that *is* the original travels as `preview_is_original`
  instead of uploading the same base64 twice and counting it twice against the
  request cap); the backend re-sends the original turn's own images and persists
  only the added ones' previews, in one place (`send_message`'s reuse rule).
  Because edit-resend rolls the store back when the provider rejects the turn,
  it asks that one writer to delete the previews it persisted on that path, so a
  rolled-back edit leaves no orphaned cache entries. The Goal dialog forwards pastes to the same
  pipeline `startGoal` already serializes, so a pasted image rides the first
  Goal turn; while editing an existing Goal the paste is inert because that
  dialog has no image field.
- A question answer is no longer offered for editing either: the runtime answer
  path now records `origin: question_answer`, so the editor cannot offer to
  resend the `<<<HUB_QUESTION_RESPONSE_V1>>>` payload as if it were the reader's
  own message.
- Behavior change worth knowing: an original image whose cached preview was
  evicted is now dropped from the resent turn instead of keeping a
  "Preview expired" placeholder, because its bytes cannot be re-sent and an
  unaligned id would attach the wrong thumbnail to an added image.
- An independent cross-model review (a different model, given the diff and the
  repo rules) raised one blocking defect the author introduced — an edit-resend
  whose provider delivery fails would leak the previews it persisted once its
  store rollback erased them — plus a duplicated-base64 bug in the resend body,
  an over-eager Stop gate and three smaller items. All are fixed above, with
  tests that exercise the real `send_message` instead of a mock.
- Validation: backend format and types; the focused edit-resend, attachment,
  preview and managed-control suites (218 passed); the default backend scope
  excluding the machine-local `test_ci_health.py` failure (6558 passed, 9
  skipped, plus 30 browser-backed cases that pass with
  `PLAYWRIGHT_BROWSERS_PATH` set; the only remaining errors are the
  explicit-only `terminal_hmr_recovery_e2e` harness needing a corepack download);
  frontend
  lint, types, bundle and the whole unit suite (1462 passed), including new
  suites for the resend rules, the timeline metadata, the Stop gate and both
  paste surfaces; and the mocked browser scenarios (23/23 runners passed, none
  skipped) against the real build.

### feat(chat): unify Hub and native sub-agent preview window and fix switched Hub sub-agent interaction

- Unify Hub sub-agent (`claude-hub agent run`) and provider-native sub-agent presentation: clicking any sub-agent row in the `Agents` dock (`ChatSubagentRow.vue`) or clicking `View` on an inline `ChatHubSubagentLink.vue` now opens the shared `ChatNativeSubagentOverlay.vue` detail window. Hub sub-agents fetch their compacted persisted stream events (`GET /api/workspaces/tabs/{tabId}/stream/events?compact=true&persisted_only=true`, polling while `running`) and project them via `buildHubSubagentLookup` (`hubSubagentThread.ts`, stripping `<claude_hub_subagent>` preambles) into `ChatSubthreadBody.vue`, with an explicit `Open session` / `Restore & open` action (`data-testid="hub-subagent-open-session"`) to switch to the child Chat session.
- Fix auto-archived Hub sub-agents silently failing to open when `terminalStore.archivedTabs` has not been loaded yet: `toSubagentJumpChip` marks non-live `closed` sub-agents as `archived`, and `useParentSubagents.jump` falls back to `terminalStore.unarchiveTab` when a target `tabId` is absent from `terminalStore.tabs` after `fetchTabs()`.
- Fix `SessionKind.CHAT` Codex tabs triggering terminal-rollout attribution/quarantine (`_quarantine_codex_tab`) on unarchive or cold start (`manager/tabs.py`, `startup.py`, `attribution.py`, `retirement.py`), which previously wiped `agent_session_id` and prevented resumed interaction when switching to a Codex Hub sub-agent Chat.
- Centralize sub-agent tab detachment (`detach_subagent_tab` / `_detach_subagent_process` in `retirement.py`, startup healing in `state.py`, web-turn detachment in `dispatch.py`, and grace-window view check in `subagents.py`) so restored or user-adopted sub-agent tabs also clear display-only `workspace_id`/`workspace_name` and appear as normal top-level Chat sessions instead of vanishing from navigation lists.
- Keep `Needs you` -> `Waiting on you` (`New reply`) scoped to manual user-created Terminal/Chat sessions (`isManualSessionTab` in `inboxModel.ts`), preventing finished `claude-hub agent run` sub-agents and Workspace `orchestrator`/`reviewer` sessions from polluting `Waiting on you` or the `Chats` (`manual`) filter.

### fix(chat): surface native and MASO sub-agents on shallow conversation load and deduplicate cross-turn threads

- Keep sub-agent lifecycle statuses (`active`, `completed`, `failed`, `cancelled`) and sub-agent delegation/directive tool events (`Agent`, `Task`, `Fork`, `spawnAgent`, `sendInput`, `SendMessage`) visible in `view=conversation` (`history.py`), including for pre-existing SQLite rows recorded before this change, while keeping ordinary tool calls and child streaming deltas lazy behind `history_details`.
- Recognize MASO `Task` (single and fan-out batch), `Fork`, and `SendMessage` in `subagentTool.ts` and `reducer.ts`, binding spawned `<subagent_name>-<hex>` thread IDs to their per-task prompts and roles, preserving readable MASO thread IDs in `nativeSubagentRows.ts`, extracting child `SendMessage` reports in `subthreadHeadline`, and deduplicating/merging long-lived sub-agents across turns.
- Project turns with real sub-agent launch/lifecycle data into the Agents dock on initial load without eagerly fetching turn execution details, and hydrate lazy turn details on demand when a sub-agent window is opened (`ensureSubthreadDetailsLoaded`).
- Validation: `env -u FORCE_COLOR ./scripts/verify.sh all` (6,276 backend tests + 1,294 frontend tests; also replaced bare `asyncio.sleep(0)` in `test_cleanup_background_lifetime.py::wait_until` with `asyncio.sleep(0.002)` so coverage-traced `asyncio.to_thread` shutdown writes do not starve on the GIL) and `browser-mocks` (19/19 scenarios, including `browser_native_subagent_dock.py`).

### feat(chat): list provider-native sub-agents in the Agents dock and read one in a window

- The pane-chrome Agents pill now lists provider-native children (Claude
  `Agent`, Cursor `Task`, TraeX `spawnAgent`) beside Hub children
  (`claude-hub agent run`), using the same rail / popover / phone-sheet reveal,
  the same Active/earlier grouping and the same dot states. Rows are projected
  from each parent turn's `subagents` part (newest first, bounded at 30) with a
  per-turn memo keyed on the reducer's render revision, so a folded turn still
  lists its children and a stream batch only reprojects changed turns.
- A native child has no Chat tab, so its row offers `View` and opens a
  read-only window instead of jumping: a gutter panel on desktop and a bottom
  sheet on phones, with `aria-modal`, a Tab trap, Esc (from inside and from
  `<body>`), a backdrop tap, a body scroll lock and focus back on the pill.
  The window renders `ChatSubthreadBody`, the same rows the inline region shows,
  so the two cannot drift, and it offers `Show in transcript`, which widens the
  rendered tail window, loads a lazy turn's execution detail, expands the fold,
  opens every collapsed `<details>` on the way and scrolls to the child.
- Hub child behaviour is unchanged (jump, archive restore, workspace
  attribution). Backend, protocol and `/api/subagents` are untouched; a
  historical turn's children still appear only once that turn's execution detail
  has been requested, because the backend keeps child events behind it.
- Validation: typecheck, lint, bundle, the whole frontend unit suite, a new
  projection suite, a new mocked browser scenario
  (`browser_native_subagent_dock.py`) plus the existing inline-region and dock
  scenarios re-run against the same build.

### feat(antigravity): discover model catalog at runtime via `agyx models`

- Switch Antigravity's `model_catalog` from `static_curated` to `cli_list_models`,
  probing `agyx models` at runtime (`_probe_antigravity_models`) with a 10-minute
  positive cache TTL and human-readable display labels (such as
  `Gemini 4 Carbon (High)`).
- Parse both tab-delimited pipe rows and space-padded TTY rows in
  `parse_antigravity_models`, falling back to `_STATIC_MODELS["antigravity"]`
  (updated with `[redacted]-high/medium/low`) and a 60-second negative TTL
  when the CLI probe fails or times out.

### refactor(storage): consolidate local persistence in SQLite WAL

- Workspace boards, Task reports and Mailbox events, tabs/order, login sessions,
  Chat delivery inbox, Goals, subagents and Feishu state share one runtime SQLite
  database. Transactions update changed collection rows without rewriting JSON
  snapshots and rotating complete backups on every mutation.
- Structured streams use indexed, losslessly compressed events with per-stream
  dictionaries. History, lifecycle receipts, image/attachment authorization and
  feedback evidence read the same store; obsolete file indexes/caches are removed.
- Edit-resend cleans Hub SQLite snapshots through their owning store; provider
  transcript backups remain file-only and never create a Hub database.
- Existing JSON/JSONL imports automatically and transactionally on first use.
  Original sources remain recovery evidence, malformed stream rows are retained,
  non-destructive bulk pre-import and delta catch-up (`--pre-import` /
  `--sync-legacy`) can populate `storage.sqlite3` ahead of cutover, and offline
  verified gzip archival is available after import. No production cutover is
  performed by installing the branch alone.
- See [migration and benchmark evidence](docs/working-logs/2026-11-10-sqlite-storage.md)
  for measured costs, recovery, validation and rollout boundaries.

### fix(chat): retain persisted history when the live provider is unavailable

- Native Chat retains its structured view and exposes live-provider failures
  through `unavailable_reason`; persisted history reads no longer require a
  successful provider handshake, including exhausted history pages.
- Stream appends serialize across Store instances and cooperating processes,
  recover sequence allocation after another writer, complete short writes and
  roll back failed partial records before allowing the next append.

### feat(feishu): serving modes — one Chat per conversation

- A Bot now declares how it serves people. The default `single` mode is
  unchanged: one Chat, reached by a private pairing code or by binding one group.
  `per_channel` gives every conversation its own Chat — a DM from a new person
  provisions a Chat on first message, and binding a group creates a Chat named
  after the group. Up to 8 channels per Bot, one p2p channel per sender, and a
  5 s floor between auto-creations; refusals answer instead of failing silently.
- Pool state moves to version 4 with a `bindings` list (a v3 file migrates to a
  one-element list and `mode="single"`); `binding` remains the first-element
  projection for existing clients. `PATCH /bots/{id}` accepts `mode` under CAS and
  refuses while any channel is bound (409 `bot_has_active_bindings`).
- Several conversations already share one Chat today (group members, topics).
  They now stay isolated: channel identity includes the event's `chat_id` and
  `thread_id`, coalescing adds the sender so two people in a topic never merge,
  and interruption stays limited to the same channel so another room can neither
  stop nor inherit a running answer. The interrupted-text carryover is keyed the
  same way, so A1 → B1 → A2 neither leaks nor gets lost.
- Provider text gains `feishu-v3` with the event's `chat_type`, `thread_id` and
  `chat_name` (name only when the binding really is that room); v1/v2 output is
  untouched.
- Frontend: per-Bot serving-mode control with the disabled/409 explanations, a
  `Current channels N / 8` list in the binding panel where each channel has its
  own release action (a bulk disconnect would drop all of them), and a group bind
  that states it creates a new Chat (explaining the cap when it is reached).
- Hardening from the review: the binding/claim writers validate every persisted
  field before the write lands (an over-long group name is truncated and a
  rejected write is a 400, not a "damaged pool" 503); tab creation is bounded and
  rolled back on failure; `per_channel` keeps the legacy group→private fallback
  out of its routing; and the pool is the SQLite document store, not a JSON file.
- Concurrency model after the fix rounds: `revision` is **administrative CAS only**
  (concurrent edits still conflict), while delivery/batching/interruption/carryover
  are fenced by channel identity plus the authority watermark (`generation` for
  control-plane, `transport_revision` for credentials and callbacks), so a
  sibling channel's write cannot suppress another channel's answer and a
  credential epoch — even an A→B→A round-trip — cannot deliver an old answer.

### polish(ui): the needs-you panel does not repeat its own name, and the code palette is legible in both themes

- The panel title, its phone sheet and the entry all say `Needs you`, so the
  first group said it a second time. Groups now name the state of the rows
  inside them: `Waiting on you` / `Working` / `Recently done`.
- Four light-theme code tokens sat below 4.5:1 against the code block's own
  background (`comment`/`quote` at 4.02, `function` at 4.46, `keyword` at 4.72).
  They are darkened to 5.21–5.66:1, and `codeTokenContrast.test.mjs` now fails
  the suite if any token in either theme drops below 4.5:1 or if the two themes
  stop naming the same tokens.

### fix(ui): review round 4

- A gap repair now re-reads a range that is already loaded: the detail it held
  was fetched before the gap, so it cannot contain what arrived meanwhile. Join
  and repair keep separate budgets, and a read already in flight is not asked for
  twice.
- Counts no longer stall or double-count: per-turn high-water marks replace a
  global cursor, and the tally lives in a `shallowRef` so the footer actually sees
  it change.
- The tab-status sample is projected by the footer with its own one-second clock,
  so a stalled poll ages out instead of being presented as current forever.
- A block that grows wider after the reader reached its end shows the overflow
  fade again, and the fade blends into the code block's own surface.
- A language label reads the token that was named (`vue` → `Vue`, `svg` → `SVG`,
  `xml` → `XML`), and a runtime activity keeps its paths and flags: only its
  leading character is lowered.
- A diff over the size ceiling names the language without subscribing to the
  highlighter or loading its chunk.

### fix(ui): review round 3

- Counting a turn's opening marker made it look productive: `turn_started` is
  punctuation, not output, so a turn with nothing on screen reported "1 event
  so far" and the footer stopped saying it was waiting for a first response. Only
  content events are counted now.
- The footer's count is `max(descriptor, what this pane watched)`: a hydration
  descriptor counts a whole turn, and the pane's own tally keeps growing for a
  turn that began here.
- Sequences already counted are skipped, so a replay or a history-detail insertion
  cannot count the same event twice.
- Keeping a loaded detail across a grown descriptor was reverted: hydration pages
  are the only pages that carry descriptors and they strip process events, so
  preserving `loaded` left the suffix's steps fetchable by nobody.
- The backfill is asked again when the newest turn's own read state changes —
  descriptor arrived, retired, grew, or the turn completed — not only when the
  number of turns or descriptors changes.

### fix(ui): review round 2 follow-ups

- `useAgentStream` now keeps a loaded detail's status when a growing descriptor
  only appended to the range it covers (a rewritten range is still retired). A
  streaming turn no longer collapses back to its fold summary on the next batch.
- The mid-flight baseline is refreshed on activation, not fixed at construction,
  so a turn that started while the tab was hidden is backfilled on return.
- A backfill read is charged only once the range actually landed, and retried up
  to three times when a growing descriptor retires it.
- A turn that began in the open pane counts the events it watched arrive, so
  `N events so far` grows there too: hydration is the only place the backend
  describes history, and the long-poll's raw page carries no descriptor yet.

### fix(ui): keep a choice card an approval boundary, and backfill a pane's join

- Cross-model review round 2, `H-1`: cards were moved to the end of the turn
  *before* `presentThinkingParts` grouped the parts, which made the card the last
  part — so a live turn's trailing reasoning run flushed as `done` (a frozen
  spinner), and two reasoning phases either side of a card merged into one
  block. The reorder now runs over the grouped display parts.
- Cross-model review round 2, `H-2`: "nothing reduced yet" was too strict a test
  for "this pane joined mid-flight". A live turn almost always narrates once
  after the mount, so the parts existed while everything from before the mount
  did not — and the read never happened. A live turn that started before this
  pane was created now owes one read, still never more than one.

### feat(ui): put the needs-you entry before the phone's app menu

- On a phone the ⋯ sheet sat to the left of the needs-you entry, so the
  catch-all was the last thing in the bar. The order is now needs-you then ⋯:
  the catch-all keeps the conventional far-right slot, and the entry that
  changes without being looked for sits next to the code.

### feat(ui): the needs-you entry becomes an icon on a phone

- Every width now marks the entry with the same amber tray glyph: a bare dot
  read as a status light rather than a control, and the two widths no longer
  speak two visual languages.
- At phone width the label is dropped for that glyph and the count badge — 55px
  instead of 114px, which is a third of the top bar handed back to the tab
  strip. The name survives as `aria-label` ("Needs you, 2 waiting") and as a
  hover tip for a narrow window that does have a pointer.

### feat(ui): language-aware code display

- An edited-file diff card now highlights each row with the language of the file
  it came from — the card a reader opens to see a Python change reads as
  Python, with the `+`/`-` tint, sign column and line numbers intact. The header
  carries a small language chip when the bundled highlighter has that grammar
  and nothing at all for an unknown extension; rows are memoised per
  (language, text), a diff over 400 rows stays plain text, and only escaped
  text plus highlight.js spans is ever bound, so a tool argument cannot inject
  markup.
- A fenced code block's header now names the language a reader recognises
  (`py` → `Python`, no info string → `Code`) instead of echoing the fence, and a
  block whose lines overflow scrolls behind a themed right-edge fade that only
  appears when it really overflows and withdraws at the scroll end — a long line
  no longer looks like a short one that happens to stop.

### feat(ui): name the top bar's Needs-you list after what it holds

- The entry, its panel title and its mobile sheet say `Needs you` instead of
  `Inbox`. The list holds sessions blocked on the user — the copy inside it
  already said "Nothing needs you" — while `Inbox` names the composer's message
  tray (`ChatMessageInbox`), a different surface with a different mailbox. One
  word for two things was the confusion.

### feat(ui): repair a turn whose stream dropped while it was live

- A turn that was interrupted mid-stream now gets exactly one extra detail read
  once it stops moving, so its parts include whatever the backend accepted
  during the gap. Join-backfill and gap-repair are budgeted separately: each can
  happen once per turn, and neither repeats — a descriptor keeps changing while
  a turn streams, so an uncapped read would be a polling loop.

### feat(ui): backfill the newest turn's detail on activation

- A pane that joined a turn mid-flight never reduced that turn's earlier events,
  so the turn rendered as an empty fold with a footer that had no step to name.
  Activating the pane now reads the newest turn's detail once, which restores
  its parts, and leaves the fold closed: the reader gets content, not an
  expanded transcript. Turns the live stream is already reducing are left
  alone, and one read per turn keeps a growing descriptor from being re-fetched
  on every batch.

### fix(ui): put the volume of work back on the live footer

- A long working turn showed a stopwatch and nothing about how much had
  happened. The turn's event count now rides on the counts line as
  `N events so far` and grows with the stream, and a fold whose detail has not
  been read inventories itself as `Activity · N events` instead of a bare
  duration.
- A turn with events but no reduced parts reads `Working`, not `Waiting for the
  first response`: output behind an unopened fold is not a provider that has
  said nothing.

### feat(ui): the silent-start sentence reports what the tab is doing

- The live footer no longer repeats the composer's model label. While nothing
  has arrived it says what the Hub's own tab-status poll knows: the provider is
  running (and what it is running, when it reports an activity), idle while the
  turn is open, offline so nothing can arrive, or the event stream reconnecting
  — each with the next step when there is one. A polled sample older than a
  minute is discarded rather than presented as current, and `sampled_at` is
  read as UTC so a non-UTC client cannot keep an eight-hour-old sample alive.

### fix(ui): a choice card ends its turn instead of topping the answer

- An agent usually asks before it explains, so arrival order put the question
  card above the answer it belongs to. Cards now render last in every shape of
  the turn — live, folded, expanded, and while its activity detail is still
  unread — and a finished turn never hides them inside the fold: the answer is
  the reasoning, the card is the thing to act on.
- A folded header no longer counts "N approvals" for cards it leaves on screen.

### fix(ui): centre the live footer's light and name who it is waiting on

- The status light now sits on the label's centre line instead of its baseline
  (it read as a few pixels low at 12.5px), and its pulse ring is tighter.
- A turn that has not reported anything yet says who it is waiting on —
  `Waiting for the first response · MASO · [redacted] · High · 0:47` — and,
  once the silence passes half a minute or the stream is not live, adds one
  short sentence (provider still starting its session, or reconnecting), so a
  bare clock in an empty pane no longer reads like a stall.

### fix(ui): one live footer for every turn, and a quieter failure mark

- A turn that has just been sent no longer shows a bare three-dot "Waiting for
  response…" card with no clock: it gets the same footer as any live turn —
  `Waiting for the first response` beside the stopwatch, pulsing while the
  provider is still silent, with the counts line appearing as work arrives.
- The counts line is no longer repainted red because one call failed: the
  failure keeps its place in the line and takes the amber warning tone on its
  own phrase, so `2 edits · 2 commands · 2 reads · 1 failed` reads as a turn that
  mostly worked. The old placeholder card and its CSS are removed.

### fix(ui): close the cross-model review's blocking and high findings

A third review of the same batch, run on a different model, found a blocking
defect plus two high ones that the previous two rounds missed. All are fixed.

- The live work log no longer freezes on the first event of a streaming turn:
  the projection reads the newest turn from the timeline array instead of
  through a computed that returned the same in-place-mutated turn object, so a
  long turn keeps updating its step and counts instead of showing
  `Working · Thinking` forever. A streaming test and a harness case that appends
  events after mount both fail if the old projection returns.
- A `plan_first` Goal can no longer start work without approval: the pause is
  owned by the Hub rather than trusted from the model, so a planning turn that
  answers `continue`, and an objective edited mid-planning, both park (or re-plan)
  instead of dispatching an implementation turn, and approval is refused when no
  plan was parsed.
- The inbox resolves each tab's event stream from where it actually lives, so
  Workspace Chat agents in the `Agents` scope get their reply excerpt, reply
  time, activity clock and unread state; the managed snapshot carries
  `activity_since` like the tab one.
- Smaller: review-link chips honour the executor's own label, approval option
  note ids stay single valid tokens, `Ask aside` forks at the last completed
  turn, diff taps open one editor and Shift ranges stay ordered and re-anchor
  the note they edit, the review bar retires for a tall decision section, the
  mobile inbox refreshes on open and keeps keyboard focus on the panel, and the
  excerpt timestamp is UTC.

### fix(chat): one tap opens one editor, and a widened range edits its own note

- On a touch screen the gutter `+` button's click also bubbled to the row's tap
  handler, so a tap whose target was the button's inner glyph started the
  comment editor twice (re-focusing it and resetting the draft). The button now
  stops propagation and the row handler ignores taps inside any nested control.
- A Shift-click range now reports its span low-to-high: a removed row carries
  only an original-file number and an added row only a new-file number, so an
  earlier hunk that offsets the two sides could make the range read backwards
  (`file.ts:45-42`).
- A Shift-click that extends *over* an existing note edits that note (moved
  onto the new range, replacing any note already on its first row) instead of
  stacking a second overlapping comment; a first-row-only lookup missed every
  note that was not the range's first row.

### fix(inbox): every tab reads its own stream namespace; phone sheet opens focused

- A Workspace Chat keeps its structured stream under its managed session, but
  the inbox's reply excerpt and unread flag were reading the direct-Chat
  namespace for every tab. Against a real backend that silently emptied the
  whole Agents scope — no preview, no time, never unread, so it could never
  enter "Needs you". The namespace is now derived per tab from the process,
  and a live managed turn reports `activity_since` like the tab-status payload.
- The phone sheet refreshes as soon as it opens instead of waiting up to five
  seconds for the poll, and focus lands on the list container (not the Done
  button), so the ↑/↓/Enter/Esc contract works as soon as the sheet appears.
  A blocked row with no activity clock falls back to its reply time, and the
  reply stamp is aware UTC like the rest of the API.

### feat(ui): six-question UI upgrade batch — inbox, decision cards, evidence, diff comments, work log, plan-first

One batch, six independently reviewed features, fanned out in parallel
worktrees and merged through `feat/ui-upgrade-batch-20261109`. Design and the
review's open items are recorded in
`docs/working-logs/2026-11-09-ui-upgrade-batch.md`.

- The top bar's always-on `Status N` / `Agents N` counts became one `Inbox`
  control whose amber badge counts only what needs a human — a pending
  question, a failed or offline turn, work parked on the user — grouped
  Needs you / Working / Recently done with a workspace-aware All/Chats/Agents
  filter, peek, inline reply, keyboard cursor and a phone sheet. The tab
  status payload gained five optional fields (`pending_question`, `activity`,
  `activity_since`, `last_reply_excerpt`, `last_reply_at`) and its internal
  wording became "Responding" / "Ready" / "Last turn failed (reason)".
- Approval cards now read as decisions: the question as the title, one
  full-width row per option carrying the provider's tradeoff and a
  "Recommended" marker, number-key answers, a multi-question stepper and a
  collapsed "You chose: X · receipt". Claude's question normalizer stopped
  dropping option descriptions, and the shared question-protocol guidance tells
  agents to ask through the tool with 2–4 options instead of ending prose with
  an open yes/no.
- Workspace task detail opens with the outcome and the evidence (acceptance
  criteria and their verdicts, validation, changed files, artifacts, risks,
  review/CI chips) before the decision actions, with description and internal
  bookkeeping after it and empty sections removed; the board sorts failures
  first with a danger tint and collapses empty agent bands.
- Diff cards gained a line-number gutter, one header per file, inline per-line
  comments pinned under their row and a per-tab review tray that sends all
  comments as one message through the existing composer queue.
- A running turn shows the step it is on beside its stopwatch and counts the
  work done so far including failures; waiting never reads as activity; finished
  turns report `Activity · steps · failed · duration` instead of raw event
  counts. "Ask aside" forks the Chat so a side question leaves the running turn
  untouched.
- A Goal can now plan first: an additive optional `plan_first` makes the first
  turn plan scope and execution budget only and park on the existing
  `needs_input` pause, with a plan card (budget block, Approve & start,
  Revise) identified by the Goal snapshot rather than transcript text; callers
  that omit the field keep the previous prompt byte for byte.

### fix(ui): inbox keyboard, excerpt cost, reply time and phone sheet follow-ups

- The panel's container keydown no longer swallows what its own controls do:
  Enter on a filter segment, refresh, the Recently-done toggle, a row's expand
  or the inline reply field keeps its native activation instead of jumping to
  the cursor row (arrow keys stay inside a text field), and a reload never
  re-opens the phone sheet by itself. A new `Needs-you inbox` mocked browser
  scenario gates that, including the phone sheet, and it was shown to fail
  when the old Enter behaviour is put back.
- The reply excerpt no longer scans on the event loop and no longer runs for a
  streaming turn (it would only be the previous answer): the stat and bounded
  tail scan execute in a worker thread, and a run that ends before writing
  text keeps the previous answer's text without borrowing its write time, so
  a row cannot read "New reply · just now" for an old reply.

### fix(chat): say when a saved review comment's diff line is gone

- A review comment is anchored on the row it was written against, and a
  warm-cache history reload renumbers a turn's part and tool keys. The tray now
  checks the anchor against the live timeline when the entry is clicked: an
  unreachable row marks the entry `Line no longer in this turn` (the note, file
  and line stay readable and still go out with the review) instead of silently
  doing nothing, and the mark clears as soon as the row resolves again.
- The verdict is local to the current timeline: it is never persisted, a stored
  comment without a row identity is dropped on load, and a fresh note on the
  row resets it.

### feat(chat): decisions arrive as cards, and agents ask through the question tool

- A provider question now renders as a decision card: the question itself is
  the title, every option is a full-width row with its tradeoff line under the
  label, the provider's "(Recommended)" label suffix is peeled off into a
  marker, and a multi-question card walks `Question 1 of 3` with Back/Next
  instead of stacking every question at once. Options are 44px targets at
  mobile/coarse-pointer widths.
- The open decision in the conversation can be answered with the number keys
  (1–9 while it is the latest pending card, and never while a field has focus).
  Once answered it collapses to one quiet line — `You chose: X · receipt state`
  — instead of a dead form, and the card's product strings (plus the receipt
  and submit-error wording) are English.
- Claude's `AskUserQuestion` option descriptions now survive normalization, so
  the tradeoff line reaches the card (Codex and Cursor already carried them).
- Dot and native Chat agents are told to put decisions on the card: 2–4
  concrete options with a one-line tradeoff each, `(Recommended)` on the
  suggestion, instead of ending a report with an open prose question.

### feat(ui): needs-you Inbox replaces the permanent Status/Agents count pills

- The top bar shows one **Inbox** entry whose amber badge counts only sessions
  that actually need the user (a blocked provider question, an unread finished
  turn, attention, or an agent that went offline); at zero it shows no number
  at all, so a quiet Hub stops advertising "Status 36 / Agents 6". The panel
  groups rows into **Needs you / Working / Recently done** (done stays collapsed
  and drops out after 12 hours), keeps manual-versus-workspace as an
  all/chats/agents filter, shows the newest reply as a two-line preview that
  expands to the full text, and supports ↑/↓ move, Enter (open the session),
  → (expand), Esc (close) plus a full-height sheet on phones.
- `/api/tabs/status` gains additive `pending_question`, `activity`,
  `activity_since`, `last_reply_excerpt` and `last_reply_at` (all optional, so
  older producers and clients keep working) computed from state the tailer
  already holds plus a cached bounded tail scan of the session stream; the
  provider-jargon detail strings ("native provider turn is in flight",
  "native provider is ready/completed") become "Responding"/"Ready", and the
  running tool is named ("Running `pytest -q`"). Idle rows offer an inline
  reply that posts the normal `/stream/send` body with a stable
  `client_turn_id`, while a row blocked on a structured question links
  "Answer in chat →" instead.

### feat(chat): review comments on diff lines, sent as one message

- Diff rows now carry the file they belong to and, when the hunk header
  numbers them, their old/new line numbers: a quiet gutter plus one file
  header row per file. Claude `old_string`/`new_string` edits name their file
  and stay unnumbered, because the call states no line.
- A `+` in the gutter (hover on desktop, the row itself on touch, Shift-click
  for a range inside one file) opens a small inline editor and the note stays
  pinned under its row. Per Chat tab, comments collect in a tray above the
  composer ("N comments · Send to agent · Clear") where each entry jumps back
  to its line, or is edited or removed; the list survives a pane remount
  through sessionStorage until it is sent or cleared.
- Send composes ONE message (`Review comments (N):` plus
  `path:line — `code` — note` per item) and drops it into the existing
  composer draft queue, so a busy turn queues it exactly like typed input and
  the queue keeps owning delivery, retry identity and cancel.

### feat(ui): live work log for running turns and human activity for finished ones

- The footer of an in-flight turn now reads `Working · Reading 2 files · 21:16`
  with a quiet second line of what it has done so far
  (`12 edits · 4 commands · 1 failed · 3 sub-agents`), replacing the lone
  `Working 21:15` that sat under an otherwise empty screen. Counts cover the
  turn's own calls and its delegated child threads, plan-list rewrites are
  excluded, and failures keep a count of their own so folding can never hide
  them. A turn blocked on the user's answer or on a sub-agent drops the
  "Working" word and the pulse instead of pretending to make progress. The
  footer re-reads the turn on every streamed batch, so a long turn's label and
  counts keep up with it rather than freezing on the first one.
- Finished turns report `Activity · 18 steps · 1 failed · 21m` instead of the
  raw `Execution details · 12782 events`, which said nothing about what
  happened or whether anything broke. A turn whose detail has not been read yet
  falls back to `Activity` plus its duration, and lazy detail loading,
  pagination and retry are unchanged.
- The composer gains **Ask aside**: it forks the current Chat and posts the
  question into the fork as its first turn, so a running turn can be asked
  about without queueing or steering it. Text only, local Chats only, and the
  fork always cuts at the last **completed** turn — never inside the running
  one, whose tool and question cards its fresh session could never finish.
  Forking switches the pane to the new tab, so a follow-up
  send failure returns the reader to the source Chat with the draft intact and
  says so, instead of leaving them in an empty fork holding a question they can
  no longer see; if they have switched to another tab in the meantime that
  switch wins, and the message names the Chat whose composer still holds the
  question.

### feat(ui): let a Goal plan its scope and execution budget before it starts

- Goal setup offers a remembered **Plan first** option (on by default) that
  sends the additive, optional `plan_first` field. Callers that never send it
  keep the previous start-immediately behaviour and prompt byte for byte.
- With `plan_first`, the first Goal turn may only plan: steps, acceptance
  checks and an execution budget (helpers with provider/model, maximum
  parallelism, rough duration), taking no implementing actions, and it ends on
  the existing `needs_input` pause. Nothing is launched until the user's next
  message approves the plan; a request to revise produces a fresh plan.
- A planning turn renders as a plan card identified by the Goal snapshot's
  `plan_turn_id`, not by transcript text, with the highlighted budget block and
  **Approve & start** / **Revise** actions. A plan block is accepted only from
  the turn the Hub asked to plan or from a turn that parks for input, so an
  implementing turn echoing it cannot rewrite the scope or re-open approval, and
  the answered state says only that the Goal continued — once its turn settled —
  rather than that the user approved. The pause belongs to the Hub: a planning
  turn parks even if the model asks to continue, an objective edited
  mid-planning is planned again instead of implemented, a card with no
  reviewable plan refuses approval, and the trailing-envelope sanitizer hides a
  plan block as well. Provider-native Goals cannot inject a Hub turn, so the
  option is disabled there with the reason and is not remembered from that
  Chat, and the API refuses the field instead of starting unapproved work.

### feat(ui): make Workspace task detail and board evidence-first

- The task detail dialog now opens with what a reviewer needs to decide: a
  state pill, one-line outcome (latest progress summary or failure reason) and
  updated time, then an **Evidence** section with the Goal Packet acceptance
  criteria and the executor's per-criterion verdict, validation, changed files,
  artifacts (inline attachment thumbnails, Markdown previews) and risks, plus
  review/CI link chips detected from reported text. The existing decision
  actions move directly after the evidence and are highlighted while a task
  waits for review; description, Goal Packet and Assignment follow, and empty
  Goal Packet, Assignment and Markdown-output sections are dropped instead of
  rendering headers with nothing in them.
- Internal bookkeeping (source, execution control, epoch, progress revision,
  source Chat id, execution reference, runtime sampling) moves into a collapsed
  **Debug info** fold inside Execution control, which keeps progress reporting,
  handoff and reporter-credential actions reachable.
- **Behaviour change**: the dialog's sticky action footer is gone. Decision
  actions now scroll with the content as an inline section right after the
  evidence. While a task waits for review, a compact bar stays pinned at the
  panel edge and jumps to the decision (with focus moved there), then retires
  itself once the decision is on screen — the always-reachable decision the
  sticky footer used to provide is preserved where it matters, without
  duplicating the action controls.
- Evidence chips are no longer disabled buttons: only Markdown paths are
  buttons that open the preview, while other changed files and artifact
  references render as plain text chips (full path in the tooltip), so a
  keyboard user is never given an unfocusable control that explains nothing.
- Review/CI chips keep the executor's own Markdown label ("Release blocker MR")
  instead of flattening it to a derived "MR 42"; only generic labels ("here")
  fall back to the derived destination. The review bar now also retires for a
  Decision section taller than the scroll viewport, and the mobile Actions
  caret is decorative (aria-hidden) and points the way the drawer moves.
- The board no longer lets a failed task read as work in progress: failed tasks
  stay in the Working column (there is no Failed column) but sort first, carry a
  danger-tinted card and a sentence-case `Failed` pill, and show the failure
  reason as a clean two-line clamp. Cards clamp their description to two lines,
  empty columns say what is missing ("Nothing waiting for your review"), and the
  agents/reviewers/sub-agents band collapses to one line when all counts are
  zero.

### fix(chat): authorize out-of-cwd images only via completed image tools and add image retry

- A legitimate image produced by a recognized native image-view tool outside
  the session cwd and outside the temporary-file grant is now readable only
  when that exact path has a successfully **completed** tool call in the same
  session, run, turn and sub-thread. Today only the Claude image `Read`
  producer is enabled (its failure is reliably encoded as `is_error`); Codex
  transcript and MASO outputs that hard-code or imply `completed` without
  success evidence are not granted and need explicit adapter-level evidence
  before being added. Started-only/failed calls, user text, generic shell or
  another tool, a different run/turn (including a colliding call id),
  duplicated starts and other sessions grant nothing; symlink/traversal,
  size, magic-byte and owner-lifecycle checks are unchanged, and the existing
  cwd/temporary semantics, original-byte retention and invalid-replacement
  rules are preserved. Historical successful stream records work without a
  backfill job.
- Image retention additionally captures newly authorized images at
  successful tool completion (the existing start-event capture is
  retained for cwd/temp images), so an uncompleted Read cannot publish a
  completion-gated grant before it finishes; retained bytes for these
  out-of-cwd grants are revalidated against the live stream and served
  `no-store`, so truncation/clear revokes them and browser caching cannot
  bypass replacement.
- Failed native tool images, subthread images and generated Markdown images
  show an accessible user-controlled **Retry** that re-requests the same
  authorized URL (one stable identity with a single cache-busting nonce)
  without replaying any tool or retrying 404s automatically, including across
  same-paragraph streaming updates without Mermaid diagrams; recovered
  Markdown images keep their original click/keyboard preview button and
  lazy/async attributes; a still-running image tool renders a pending state
  only while its turn/thread is active and settles (never an endless
  spinner) when the turn is interrupted or completes without the tool event.

### feat(feishu): bind the Bot to a group and follow topics without re-mentioning

- A Bot can now be bound to a **group chat** from the Hub, not only to a private
  chat through a pairing code. Feishu is asked for the chat first (`GET
  /open-apis/im/v1/chats/{id}`), a private id is refused, and the binding then
  belongs to the group: an @mention from **any member** reaches the bound Chat.
  Existing private pairings keep their exact sender+chat rule.
- Topic replies: a reply inside a topic stays in that topic, and in a
  topic-mode group a root message is promoted into a new topic
  (`reply_in_thread`). Topic-mode detection reads `chat_mode`/`group_message_type`
  once per window; a private reply's request shape is unchanged.
- Topic follow-ups: after the Bot has answered, messages inside that topic no
  longer need a fresh @mention. Ownership comes from a bounded per-Bot registry
  of the message ids it sent and the topics it answered in.
- The Feishu panel offers "Private chat" / "Group chat" paths and shows
  `Target: Group · <name>` with a topic hint; provenance chips append
  `· group` / `· group topic`.
- Ported from MASO's Feishu bot (see `docs/working-logs/2026-11-08-feishu-group-topic.md`):
  group-wide conversations, topic-mode detection and owned-topic activation.
  Deliberately not ported: per-topic sessions, `/mode observe|ignore` policies,
  thread-history injection, relay/meeting/card infrastructure.

### style(chat): one Agents pill in the pane chrome, phones included

- The sub-agent control now lives in the top-right pane chrome at every width,
  beside the session-name and Feishu pills and sharing their geometry exactly
  (24px, raised surface, hairline border, muted 11px label). The separate
  "N sub-agents running" bar above the composer is gone.
- Only the reveal differs by width: the wide-pane gutter rail or the anchored
  popover on desktop, a bottom sheet on phones (dialog semantics, safe-area
  inset, grip, Done/Esc/backdrop dismissal, focus moved into the sheet, Tab
  kept inside the dialog, and the same body scroll lock the other phone
  overlays use). A breakpoint change dismisses the reveal rather than morphing
  it.
- Phones now also show history ("N done" when idle), so finished sub-agents
  finally have an entry point there. Removed `ChatSubagentMobileBar.vue`.

### fix(chat): never deliver a clean-EOF prefix as Dot's complete final reply

- After tool calls, a one-shot provider (Claude `--print --include-partial-messages`
  via the relay) can close stdout **mid final message** — only the opening
  `text_delta`s arrive, with no matching `message_stop` and no `result`, yet the
  process exits 0. The clean-EOF completion synthesis (the 602bf59d Feishu
  false-failure fix) certified that partial buffer as a complete answer, so Dot's
  final reply to Feishu and the journal was truncated to its first few characters
  (observed 2026-11-06 12:25 → 56 chars, 18:09 → 5 chars; the provider transcript
  held the full 583/373-char `end_turn` answers).
- The adapter now tracks an open assistant-message lifecycle per turn
  (`message_start` / `message_stop`, cleared on `result`). Clean-EOF synthesis is
  tri-state: a still-open final message after streamed post-tool text fails
  **retryable** (`turn_completed.status=failed`, `retryable=true`, no
  `assistant_text`/`final_text`) so the prefix is never delivered/journaled and the
  channel resends; a fully closed message missing only `result` still completes;
  turns with no message envelopes (final-only/backfill) keep prior behavior.
- Delivery-length backstop: a successful `result` carrying the authoritative answer
  materially longer than the streamed text (defaults: ≥80 chars, delivered ≤50%,
  gap ≥40; `CLAUDE_HUB_FINAL_TEXT_*` env) now logs `final_text_mismatch`, marks the
  completion structurally, and substitutes the authoritative text for both the
  bridge and the journal.
- Regression tests cover open/closed/no-scope clean EOF, authoritative-text
  substitution and its threshold boundary, and per-message lifecycle isolation.

### feat(chat): replace the bottom sub-agent list with an Agents dock

- Desktop Chat panes show a compact "Agents" pill in the top-right pane chrome
  ("N running" with a pulsing dot, or muted "N done"; hidden with none). It opens an
  anchored popover: Active first, collapsible Earlier (completed/failed/closed/
  archived), one-line cleaned summary, relative time, Open / Restore & open.
  When the centred chat column leaves a wide enough right gutter, the list rests
  there expanded (running first, latest history muted, "N more"); the pill then
  collapses/expands it and the choice persists. Narrow panes keep the popover.
- Mobile shows a slim "N sub-agents running" pill above the composer only while
  something runs, opening a bottom sheet with the same list.
- `claude-hub agent run` tool calls link to their live Hub sub-agent when the
  output names its id. TerminalPane owns the single poller and shares it.
- Removed the always-visible full-width `ChatSubagentJumpCard`.

### style(ui): unify overlay surfaces, backdrops, motion and mobile sheets

- Added overlay tokens (elevation scale, backdrop tint + blur, overlay/popover
  radii, motion durations/easing) and defined previously-missing tokens such as
  `--ch-shadow-md/lg` that components already referenced.
- New `overlays.css` gives every dialog, native `<dialog>`, popover/menu and the
  archive/Goal sheets one border, radius, shadow, backdrop and entrance
  animation; at <=640px dialogs become safe-area-aware bottom sheets.
  `prefers-reduced-motion` zeroes the durations.
- Error banner is now a tinted, accented strip instead of solid red.

### fix(workspace): consolidate delegated Task liveness and bounded recovery

- One Task liveness owner replaces terminal auto-continue, review delivery/reaping,
  owner-loss reconciliation, scheduled orphan recovery, SUBAGENT failure scans,
  prompt-submit recovery and Dot's independent stall alarm.
- Idle managed Chat workers and idle or blocked reviewers now receive bounded
  continuation or attention routing. Two persisted recovery actions share one
  budget across session replacement; active turns and ambiguous delivery remain
  fenced, and review/human acceptance requirements remain authoritative.
- Durable claims, cold-state migration and explicit notice outcomes preserve
  recovery evidence across restarts. Detached job completion and provider Stop
  hooks remain follow-up work.

### fix(chat): start each turn with fresh watchdog clocks

- Initialize the activity clock and clear the previous in-flight observation
  when either a Hub send or provider-initiated turn begins. Idle provider
  notifications can no longer make a new turn appear ten minutes silent and
  immediately cancel it.
- Keep the existing inactivity threshold and tool, approval and queue waiting
  rules. Add regression coverage for idle control records before/after normal
  completion, provider-initiated turns and genuine current-turn silence.


### feat(cli): agent create from inside a Hub agent defaults to a Chat session

- `claude-hub agent create` without `--session-kind` now sends `chat` when it
  runs inside a Hub agent (`$CLAUDE_HUB_TAB_ID` set), the target is local (no
  `--target remote`/remote profile/cwd/reconnect and the workspace itself is not
  remote) and the agent type supports managed Chat. Any doubt (unknown
  workspace, lookup error, terminal-only provider) keeps `terminal`; an
  explicit `--session-kind` (or `session_kind` in `--payload-json`) always
  wins. Server/API and UI defaults stay `terminal`.
- Reuse matches on session kind, so agent callers no longer reuse idle
  Terminal orchestrators by default; they reuse or create a Chat one.
- The CLI lifecycle recipe, Chat runtime guidance and Agent workflow doc state
  the new default.

### feat(subagent): inherit parent workspace and jump from a parent Chat tips card

- Hub sub-agents started with `claude-hub agent run` / `POST /api/subagents`
  now inherit the parent Chat's Agent Workspace as display-only grouping
  metadata when the child cwd stays inside that workspace repo (linked
  worktrees included); otherwise the child cwd is matched read-only against
  registered local workspaces, and a miss leaves the tab unattributed. The
  child remains a direct Chat: no workspace role, managed session or board
  entry is created.
- The board's orphan-tab reaper no longer deletes such role-less,
  workspace-attributed direct Chats; role-bearing managed orphans are still
  reaped. `GET /api/subagents` summaries gain a bounded `last_summary`
  preview of the last turn's answer.
- Attributed sub-agent Chats leave the manual Terminal surfaces and appear in
  the Workspace Agents panel under their workspace, marked `sub`; Agent
  Workspace mode gains a Subagents view for the active workspace. The parent
  Chat renders a compact Codex-style tips card with each sub-agent's name,
  short id, live status and answer summary, one-click jumping to the child
  tab (restoring it first when it was archived after a non-kept run).
- Cover the inheritance matrix, reaper guard and summary model with backend
  pytest, grouping/poll/jump logic with Node unit tests, and the card,
  workspace grouping and archived-restore jump with a mocked browser check.

### test(frontend): remove brittle snapshots and bound assertion diagnostics

- Retire the whole-Workspace template/CSS hashes and their eager recursive
  parsing, while preserving facade ownership, line/scoped-style budgets and
  actual-owner responsive-style compilation checks.
- Consolidate duplicate Feishu and terminal/sidebar wiring assertions into
  their behavior-owning suites; preserve the union of security checks and
  existing browser/lifecycle coverage. Make five unused helper exports private.
- Compare rendered-node, component and owner identity as booleans so failures
  do not expand cyclic Vue graphs into assertion diagnostics. Document and
  verify resource-bounded negative controls without changing production code.

### feat(terminal): remove working-directory entries from the New Session dropdown

- Each Working Directory row in the New Session modal offers a labeled remove
  button that drops the path from the persisted per-scope recent-directories
  list (`localStorage`) and additionally hides it while it is only contributed
  by an open tab, for the rest of the page session. Launching that path again
  (or picking it from the file browser) restores the entry immediately.
- Removing the currently selected value clears the input; removing any other
  row leaves custom typed text intact. The dropdown stays open, never selects
  the removed row, and Delete/Backspace on a highlighted option performs the
  same removal without editing the input; plain Backspace while typing is
  unaffected.
- Cover the composable's removal/dismissal/scope behavior with runtime unit
  tests, the row contract with wiring tests, and the clicks, keyboard path,
  persistence and re-add flow with a real-Chromium mocked scenario at 1280px
  and 390px.

### feat(workspace): delete workspaces from the New Agent workspace picker

- Replace the Workspace header's native `<select>` with a popover picker so each
  workspace row offers a direct delete action in the New Agent flow
  (InfoWall 16ef41f6). The single selection owner and board switching are
  unchanged.
- Deletion reuses the existing DELETE `/api/workspaces/{id}` flow and its backend
  stream-fencing and resource-retirement guarantees, plus the shared
  `workspace:delete` pending state. Confirmation keeps the established wording
  and additionally names the active workspace's open tasks and live sessions.
- After deletion the row disappears immediately; deleting the active workspace
  falls back to the first remaining workspace and its board, and the last
  deletion leaves an explicit empty state. Failed deletes keep the row and
  surface the existing error notification.
- Cover the picker behavior, confirmation wording, store state cleanup, and the
  real click/confirm/refresh sequence at desktop (1280px) and mobile (390px)
  with unit and mocked browser checks.

### fix(quota): refresh providers independently and tolerate slow Antigravity startup

- Let the quota panel query Codex, MASO and Antigravity independently, showing
  completed readings immediately with per-provider loading, error and retry
  controls. Keep previous readings visible during refresh and failed requests.
- Share per-provider caches and concurrent queries between the panel and the
  existing aggregate CLI/API. Move Codex file scanning off the async event loop;
  preserve MASO's force-refresh semantics without overlapping duplicate queries.
- Allow Antigravity's CLI initialization up to 30 seconds rather than killing
  successful queries after 10 seconds. Report timeout separately from other
  errors, reap query processes, retain explicitly stale last-known readings on
  failures, and leave enough time for the CLI client to receive the result.
- Cover delayed-provider rendering, retry identity, shared-query cancellation,
  stale values and desktop/narrow/mobile controls with regression checks.

### fix(chat): explain Goal and message-status recovery

- Add Goal read-error guidance, a read-only status retry and expandable original
  diagnostics. Explain that page refresh may retry provider startup, and advise
  saving unsent text and attachments first, including when a Goal already exists.
- Disable Goal submission while checking its status, without blocking Cancel.
  Preserve prior receipts when a successful HTTP response has an invalid schema.
- Distinguish message-inbox HTTP, authentication, timeout, network and unreadable
  response failures. Retain and label last-known receipts, keep automatic
  polling, and offer a read-only retry without resending messages.
- Verify recovery, preserved drafts and receipts, and non-mutating retries in
  mocked browser checks at desktop, narrow-pane and mobile widths.

### docs(antigravity): document region-restriction bypass and warm-pool proxy

- Add `docs/ANTIGRAVITY.md`: the official `agy` client rejects this account
  because `loadCodeAssist` returns an unrelated `free-tier` entry in
  `ineligibleTiers` while `currentTier=standard-tier` is allowed; the local TLS
  proxy removes only tiers other than the current one and passes auth, request
  bodies, model streams and other endpoints through unchanged.
- Record the operational contract for `agyx`: `setsid` lifecycle, CA/log paths,
  the five warm-pool hosts and targets, the 240 s pool prime, and the 10 s
  `keyringAuth` validation deadline that cold connections exceed.
- Include verification, safe restart steps, troubleshooting and the
  personal/local-use boundary; link the guide from `AGENTS.md`/`CLAUDE.md`, the
  Agent CLI installation guide and the task navigation table.

### fix(agent_stream): isolate sub-agent accumulators and trim coalesced snapshot replays

- Scope `AgentStreamAdapter._turn_state` by `(session_id, run_epoch, sub_thread_id)`
  and pass `parent_tool_use_id` into `NormalizeContext.sub_thread_id` in
  `ClaudeJsonlAdapter.normalize_line` so concurrent sub-agent `message.id`
  boundaries never reset the main thread's in-flight text/thinking accumulators
  (which previously caused final `assistant` snapshots to re-emit the entire
  streamed message or emit false-positive reconciliation errors).
- Emit sub-agent reconciliation and result errors as sub-thread `STATUS` events
  (`provider_status: "error"`) instead of parent-level `ERROR` / `TURN_COMPLETED`,
  and suppress `TURN_STARTED` on sub-agent `message_start` and `user` records.
- Teach the frontend timeline reducer (`trimSnapshotReplay`) to trim coalesced
  `T2 + T1 + T2` tail-plus-snapshot replays and `compact=true` compacted `S + S`
  replays across both `text_delta` and `thinking_delta`, repairing
  already-persisted historical streams on load while preserving legitimate
  single-delta repeats.

### feat: add Antigravity as a Dot execution backend

- Offer `antigravity` in Dot's Execution backend editor alongside Claude,
  Codex, Cursor, TraeX and MASO. Dot creates its Chat through the existing
  direct-Chat transport; the deployment's `agyx` wrapper owns sign-in, proxy
  and TLS, so the launch environment is normally empty.
- Accept `antigravity` in `PUT /api/dot/execution`, keep the backend list
  registry-driven, and label the provider correctly in the editor.
- Implement Dot conversation rotation for Antigravity: start or reuse a fresh
  `agyx` process, capture the provider-issued `init` conversation id (bounded
  at 120 s), keep it deferred until Dot adopts it, and restore the previous
  identity on discard so no invented id is ever passed to `--conversation`.
- Replace Antigravity's `A` monogram avatar with the official Google Gemini
  mark in Chat tabs and status surfaces.
- Update the provider spec matrix, API/UI checks and installation notes.
  Dot's own wake/tidy schedules follow its Chat.

### feat: enable Antigravity Goal mode, Chat schedule action, and managed Chat scheduled tasks

- Enable Hub-managed Goal mode (`Surface.DIRECT_CHAT` in `GoalSpec.surfaces`)
  for `antigravity` direct Chat tabs and short-circuit `resolve_goal_provider`
  when `GoalSpec.api == NativeGoals.NONE`.
- Expose the `Schedule message` action in the Chat composer `+` menu and the
  `ChatMessageInbox` banner for `antigravity` direct Chat tabs.
- Admit `antigravity` on local Workspace `MANAGED_CHAT` (`SessionKind.CHAT`)
  and teach scheduled `new_session`, `hub_task`, and orphaned `hub_task`
  redispatch to select `SessionKind.CHAT` automatically for Chat-only
  workspace providers (`antigravity`, `maso`).

### fix(agent_stream): complete ordinary turns on a clean EOF with a full answer

- A one-shot native provider (Claude/Cursor over relay) can stream a complete
  answer and then close stdout without writing a completion record, exiting
  cleanly. The EOF branch used to synthesize `turn_completed(status=failed)`
  unconditionally, so `dispatch_tab_chat_and_wait` raised even though the reply
  was already delivered — the Feishu bridge then sent a spurious
  "Claude Hub 处理消息失败" red banner.
- Add an ordinary-turn counterpart to the existing Goal clean-EOF synthesis:
  when the exit is clean, non-empty final/visible text is buffered, and no tool
  call, blocking approval, or capacity wait is outstanding on a non-fatal
  one-shot transport, emit exactly one `status=completed` turn_completed using
  the normal `assistant_text`/`final_text` fill. Nonzero exit, empty answer,
  pending external waits, fatal transports and Goal-protocol turns keep the
  prior failure behavior; a turn never gets two terminal events.
- A completed tool must be followed by a non-empty answer before clean EOF
  can count as success; pre-tool commentary or a whitespace-only final message
  remains a failed incomplete turn.

### feat: add Antigravity image attachments, provider quota, and modal quota dialog

- Enable `ImageTransport.PROMPT_FILE_REF` for `antigravity` Chat turns: stage
  validated image attachments to temporary files, inject `read_file` path
  guidance into the prompt payload, and clean up staged files on turn
  completion, cancellation, or session stop.
- Add Antigravity support to Provider Quota (`QuotaSource.CLI_USAGE_COMMAND`)
  via `agyx -p /usage --output-format json`, mapping Gemini and Claude/GPT
  weekly and 5-hour buckets into `QuotaLimit` records with deployment presence
  checks (`~/.gemini/antigravity-cli/antigravity-oauth-token` /
  `$ANTIGRAVITY_HOME`).
- Replace the inline `<details>` Provider Quota expansion in the extensions
  menu with a trigger button that closes the dropdown and opens a centered
  modal dialog displaying Codex, Maso, and Antigravity usage cards.

### docs(agents): add third-party Agent CLI installation guide

- Document separate installation, authentication and executable checks for
  Claude Code, Codex, Cursor Agent and Antigravity, with official source links.
- Link the guide from README requirements and deployment setup. Clarify the
  service-user/PATH requirement, Cursor's `agent` executable, per-provider proxy
  and certificate configuration, and Antigravity's deployment-owned `agyx`
  wrapper and supported Hub surfaces. Make proxy setup conditional on per-machine,
  per-provider checks during installation or migration; verified direct access
  needs no extra proxy, and another deployment's settings are not defaults.
- Documentation only; no provider installation, login, service restart or
  runtime behavior changes.

### fix: preserve Chat stream failure details and Antigravity recovery guidance

- Show the backend's string error detail alongside the stream-wait HTTP status,
  rendered as plain text. Invalid JSON and non-string details retain the status
  fallback; the existing retry policy is unchanged.
- Point Antigravity diagnostics at the deployed `agyx` network/sign-in wrapper,
  clarify that Retry does not resend a message, and keep long diagnostics and
  Retry reachable in narrow Chat panes.
- Cover response parsing and the rendered failure/Retry flow. The separate local
  proxy investigation is recorded in
  [the recovery log](docs/working-logs/2026-10-31-antigravity-auth-recovery.md);
  deployment-specific proxy files are not part of the Hub package.

### feat: Antigravity (agy) Chat and Terminal provider

- Register a new `antigravity` agent type backed by the locally installed
  Antigravity CLI via the `agyx` wrapper (Google account sign-in; the wrapper
  owns the local eligibility-bypass proxy, egress and TLS trust). Direct Chat
  turns keep one `agyx --input-format stream-json --output-format stream-json`
  process and write one NDJSON line per turn, avoiding repeated sign-in and
  model/workspace initialization. Capture the conversation id from `init` and
  resume with `--conversation` only after Stop or a model/mode/env change;
  terminal tabs launch the interactive TUI through tmux/ttyd.
- Add a stdout-only `AntigravityEventAdapter` mapping agy's `init` /
  `step_update` / `result` NDJSON records (streaming assistant fragments,
  tool timeline, usage, error/cancel) to the neutral agent-stream events, and
  a curated static model catalog. Solo maps to `--dangerously-skip-permissions`;
  plan mode maps to `--mode plan`; model selection uses `ANTIGRAVITY_MODEL`.
  Count per-turn step usage rather than the CLI's cumulative result counters,
  including cached input in the neutral input total without billing it twice.
- The provider is local-host and direct-use only: surfaces are direct Chat,
  `agent run` subagent and the terminal tab (no managed/resident/scheduled/Dot,
  no remote, no API-key/ADC billing). Frontend gains the Antigravity option,
  avatar, model channel and switch-policy entries.
- Verified with unit tests (command construction, event normalization, golden
  ProviderSpec matrix) and a live two-turn Chat over the real Google backend,
  including `--conversation` memory continuation.

### fix: reject malformed browser Origin and Host ports without server errors

- Catch deferred URL port-validation errors in both Origin and Host parsing.
  Invalid browser request authorities now follow the existing rejection path
  instead of raising HTTP/WebSocket handshake errors. Malformed optional
  allowlist entries cannot prevent later valid entries from matching.
- Cover non-numeric, out-of-range and negative ports through real uvicorn HTTP
  requests and WebSocket upgrades on IPv4 and IPv6, preserving normal relay,
  same-origin and exact HTTPS allowlist behavior.

### chore: integrate eight reviewed hardening branches

- Sequentially merge the reviewed CLI base-URL/redaction, SSH destination
  validation, provider process-group teardown, ProviderSpec registry, OAuth/auth
  log-cookie hardening, trusted-proxy/Origin/listen guard, durable-state
  quarantine and per-scope monitor isolation streams onto one candidate while
  preserving the newer native Feishu question functionality.
- Keep the auth/proxy superset (trusted-peer XFF/XFP and browser Origin policy
  together with session/query log redaction and the Secure-cookie decision),
  ensure ProviderSpec factories still spawn through the group-aware teardown,
  and keep state-quarantine and monitor-isolation abstractions coexisting on one
  workspace manager. Add composition regressions pinning those joins, including
  real-uvicorn IPv4/IPv6 HTTP and WebSocket Origin compatibility checks; see
  `docs/working-logs/2026-10-28-eight-branch-integration.md`. No deployment or
  shared-service behavior changes are performed here.

### feat: answer Chat questions from native Feishu cards (default off)

- Add shared exact-question admission, durable inbox v2 answer claims and native
  schema-2 cards with authenticated HTTPS callbacks and correlated text replies.
- Preserve ordinary/scheduled delivery and managed mailbox ownership; expose
  durable web status and question REST/CLI commands. Callback configuration is
  protected and default-off per bot; manual app/proxy setup is documented in
  `docs/FEISHU_QUESTION_CARDS.md`. No live deployment is performed.

### docs: design native Feishu question answers

- Document exact Chat question routing, signed card callbacks, durable answer
  claims and inbox reuse, with app setup and sandbox verification requirements.
- Design only; no live Feishu or Hub behavior changes. See
  `docs/working-logs/2026-10-28-feishu-interactive-choice-cards.md`.

### fix(cli): redact query secrets and userinfo from connection errors

- CLI transport errors rendered the full attempted request URL, so a failed
  `auth callback` call echoed the OAuth authorization `code` and CSRF
  `state` query values to the terminal, and a base URL containing userinfo
  leaked its embedded password. Connect errors now render a sanitized URL
  that keeps scheme, host, port and path (the diagnosis-relevant parts) while
  stripping the query string and URL username/password. The same-port IPv6
  loopback hint is unchanged. Regression tests cover callback query secrets,
  userinfo credentials and the existing connect-hint behavior.

### feat(cli): auto-detect loopback base URL over IPv4/IPv6 and derive from HOST/PORT

- Base URL resolution is now `--base-url` > `CLAUDE_HUB_URL` > config file
  `[default].base_url` > a URL derived from `CLAUDE_HUB_HOST`/`CLAUDE_HUB_PORT`
  (bare IPv6 literals are bracketed; `0.0.0.0`/`::` map to loopback) > an
  automatic `/health` probe of `127.0.0.1` then `[::1]` at the resolved port
  (0.5s timeout, never cached) > the IPv4 default. Explicit settings remain
  authoritative and skip the probe. This fixes the CLI on IPv6-only hosts where
  the Hub listens on `[::1]` only.
- The probe requires Hub identity: a 2xx response counts only when its JSON
  body reports `status == "healthy"`; a 2xx non-JSON body is treated as
  unhealthy so another service on the port is never mistaken for the Hub.
  Whitespace-only explicit URLs (flag, env, config) are treated as unset and
  fall through the precedence chain; surrounding whitespace on a valid URL is
  stripped.
- Connect errors name the URL actually tried and, when it was an IPv4 loopback
  address, suggest the IPv6 loopback at the same port (no hardcoded 8173);
  otherwise they point users at CLAUDE_HUB_URL. `fs` is a hidden alias of the
  `filesystem` command group.

### fix(security): validate SSH destinations and separate ssh argv

- `RemoteProfile` now validates `ssh_host` (hostname/SSH alias, IPv4 or
  bracketless IPv6; rejects option-looking and metacharacter-bearing values),
  bounds `port` to 1-65535 and restricts `user` to a conservative charset. A
  stored profile or `~/.ssh/config` alias that fails validation is skipped with
  a warning instead of taking down profile discovery, and a malformed
  `remote_profiles.json` whose top level is not a JSON list is logged and
  ignored instead of erroring every profile listing.
- Every ssh invocation (`api/remote.py`, `services/pty_exec.py`,
  `services/terminal_runtime/process/remote.py`, the PTY-gateway bridge) passes
  `--` before the destination so an option-looking host can never be parsed as
  an ssh option, even though argv is already separated. The bridge CLI exits
  cleanly on an invalid `--target`.

### fix(agent_stream): reap the whole provider process group on teardown and cancellation

- Provider teardown no longer declares success when only the direct child
  dies. SIGTERM/SIGKILL escalation used to key off `await proc.wait()`, which
  resolves as soon as the provider CLI exits — typically within milliseconds —
  while TERM-trapping descendants (shutting-down MCP servers, trapped bash,
  nohup-style children) survived reparented to init and were never SIGKILLed.
  Teardown now polls the process group with `killpg(pgid, 0)` under one shared
  five-second grace budget covering both leader exit and group drain; if the
  group is still present at the deadline the WHOLE group is SIGKILLed and the
  direct child is reaped.
- Cancelling teardown during grace no longer strands the tree: the group is
  SIGKILLed immediately (direct-child `kill()` when group signalling is
  unavailable), followed by a bounded `asyncio.shield`-protected final reap
  that survives further cancellation, before `CancelledError` propagates.
- `PermissionError` from `killpg` falls back to direct-child terminate/kill;
  `ProcessLookupError` means the group has already drained. Double `stop()` is
  a no-op, and `_spawn_subprocess` clears the recorded pgid before awaiting
  launch on every platform. Descendants that call `setsid`/`setpgid`
  themselves escape the group and remain unreachable; a hard backend
  SIGKILL likewise skips lifespan teardown.
- Teardown no longer busy-spins a core when the provider CLI exits promptly
  while a TERM-surviving descendant that dropped the inherited stdio pipes
  lingers in the group: the completed `proc.wait()` future used to be
  re-awaited back-to-back (~500k–1M `killpg(pgid, 0)` calls per grace
  window); liveness polling is now paced by the 0.1 s poll interval with no
  change to the shared deadline or SIGKILL escalation.

### feat(provider): ProviderSpec capability registry

- Add `backend/claude_hub/services/agent_stream/providers/spec.py`: one
  immutable Pydantic v2 registry of static per-provider facts for claude,
  codex, traex, cursor, maso and the terminal pseudo-provider — transport,
  image/system-instruction/approval channels, resume, model catalog, model
  and effort env keys, goals/completion tokens, quota/auth facts, solo
  behavior and the surfaces each provider may run on. Runtime-probed state
  (binary presence, login, reachability, catalogs, quota) is deliberately
  not in the spec.
- `get_spec()` returns the frozen record; unknown agent types get a
  capability-empty shell record matching the existing fail-closed
  `get_adapter(...) -> None -> structured=False` behavior. The per-surface
  approval mapping is a frozen sub-model (`ApprovalChannels`) with
  mapping-style mutation raising `TypeError`.
- Replace duplicated provider chains with spec derivations: native binary
  map/availability and session factory, `SessionCore` and transcript-adapter
  capability flag defaults (two hierarchies can no longer silently diverge;
  the cursor native approval override is retained with a comment),
  `agent run` model/effort env-key maps, tab hot-update env keys, Dot
  `PROVIDERS`, managed-executor capability lists/admission/model overrides,
  workspace traex admission, managed-Chat create admission, transcript-fork
  edit-resend predicate support and terminal probe-response filtering.
  Wire enums, env names, launch argv and error messages are unchanged.
- Add `tests/fixtures/provider_spec_matrix.json` (golden matrix, the
  reviewable artifact) and `tests/test_provider_spec_registry.py` with 56
  golden-matrix, deep-immutability, fail-closed and byte-for-byte
  equivalence tests pinning every migrated constant and admission outcome.
  Implements slice 1, all of slice 2, and the capability-hierarchy,
  binary/factory, fork and probe-set portions of slice 3 of the
  review-validated packet
  `docs/design/2026-10-27-provider-spec-capability-registry-proposal.md`.
  TUI launch-argv builders, the terminal conversation-id pin set and
  cursor-transport gating need additional spec fields and remain on
  literals; `/api/providers`, readiness unification and frontend migration
  remain later slices.

### fix(auth): harden OAuth state, session files, cookies and access logs

- The session store (`~/.claude_hub/sessions.json`) is written atomically
  (temp file + `os.replace`, fsync) with `0600` permissions, pre-existing loose
  files (e.g. `0664`) are tightened on load, and its directory is now created
  and normalized to `0700` so bearer session ids and Feishu tokens are
  owner-only at rest.
- The Feishu OAuth login issues a random single-use CSRF `state` in an
  `HttpOnly`, `SameSite=Lax`, path-scoped cookie, verified on callback with a
  constant-time compare. The state cookie is now expired on **every** failed
  callback (bad state, token-exchange failure, user-info failure, whitelist
  denial) as well as on success, so a rejected state cannot linger.
- Auth cookies gain `Secure` whenever the effective request scheme is HTTPS.
  The scheme now honors `X-Forwarded-Proto` only when the *direct* TCP peer is
  in `CLAUDE_HUB_TRUSTED_PROXIES` (default loopback), so a remote client cannot
  forge the header; a configured HTTPS `public_url`/`frontend_url` still implies
  Secure. The trust primitives are shared with the trusted-proxy branch.
- Uvicorn prints the full request target (including the query string) in two
  places, both now redacted for `code`, `state` and `session_id` values: the
  HTTP access record on the `uvicorn.access` logger (OAuth code/state) and the
  WebSocket handshake on `uvicorn.error` (the bearer `session_id` terminal and
  agent-stream sockets use in uvicorn 0.42, where the path is a different
  positional arg). Redaction is template-aware, so ordinary `uvicorn.error`
  startup/error records are untouched. This closes the leak of OAuth codes and
  WebSocket bearer session ids into `backend.log`. WebSocket auth log lines
  otherwise still emit only a 6-character session prefix.

### fix(security): trust forwarded headers only from trusted proxies; guard insecure listen and WS origins

- `X-Forwarded-For` is parsed only when the direct TCP peer is in the new
  `CLAUDE_HUB_TRUSTED_PROXIES` allowlist (comma-separated IPs/CIDRs, default
  `127.0.0.0/8,::1`). The client is selected by walking the chain right-to-left
  and stripping trusted hops; malformed entries are ignored. A direct client can
  no longer send `X-Forwarded-For: 127.0.0.1` to claim the loopback auth
  exemption. The same module exposes `scheme_from_request`, which honors the
  first `X-Forwarded-Proto` token only from a trusted direct peer, for cookie
  Secure decisions behind a terminating proxy.
- An unauthenticated server (Feishu credentials absent) refuses to bind a
  non-loopback, non-link-local host (`0.0.0.0`, `::`, concrete LAN/public IPs
  or hostnames) unless `CLAUDE_HUB_ALLOW_INSECURE_LISTEN=1` is set. The pure
  decision function treats loopback and link-local as local-only, consistent
  with the existing local-network auth exemption. Enforced both in the
  supervised launcher and in the app lifespan.
- Terminal WebSocket handshakes (`/api/terminal/ws/{tab_id}` and
  `/api/terminal/proxy/{tab_id}/ws`) and state-changing HTTP methods
  (`POST`/`PUT`/`PATCH`/`DELETE`) now reject a browser `Origin` whose
  host[:port] differs from `Host`: WS gets a pre-accept close (1008), HTTP a
  403 before routing. This closes both the cross-site WebSocket hijacking and
  "simple" cross-site form-write paths (CORS alone blocks reads, not writes).
  Safe methods, CORS preflight and requests without `Origin` (ttyd, websocat,
  curl, the CLI, server webhooks) are unaffected; extra origins can be allowed
  via `CLAUDE_HUB_ALLOWED_ORIGINS`. The Vite dev proxy rewrites `Origin` to
  the backend origin, so dev mode keeps working across ports.
- The guarded launch paths now fail closed without breaking local workflows:
  the pinned production entry (`start.sh`, wildcard default kept per the
  checkout-safety contract) exits with a clear message until Feishu auth is
  configured or `CLAUDE_HUB_ALLOW_INSECURE_LISTEN=1` is set; dev mode
  (`start.sh --dev`) and `start-temp-tunnel.sh` now bind the backend to
  loopback so they start warning-free, with LAN/phone access still going
  through the Vite server on `0.0.0.0`. The Docker image exports its real
  wildcard bind (`CLAUDE_HUB_BIND_HOST=0.0.0.0`) so the guard actually runs
  in-container; compose explicitly opts in, whitelists the separate frontend
  origin, and its healthcheck now hits the real `/health`.

### fix(workspace): quarantine corrupt durable state and rotate backups

- Durable JSON stores (`index.json`, per-workspace `state.json`,
  `scheduled_tasks.json`) now load fail-closed: invalid JSON, structural
  validation failure or read errors move the bad file aside as
  `<store>.corrupt-<UTC>` (never overwriting prior evidence), append a
  persistent `<store>.quarantined` event marker, and log an ERROR.
- Every durable save maintains one rotating `<store>.bak` of the previous
  complete payload (temp-file copy + replace, file fsync + directory fsync).
  A torn last write is transparently restored from the backup; a missing
  primary with an orphan backup is recovered the same way. A corrupt backup
  is quarantined separately and the store starts empty.
- A quarantined workspace keeps its index row but starts with empty
  tasks/sessions/reports and stays isolated; unrelated workspaces continue
  to load, and later saves never overwrite the quarantined evidence.
  Startup health warnings remain visible via `state_recovery_warnings()` and
  a `warnings` array on `/health` (status stays `healthy`).
- Structural validators cover index rows, workspace tasks/sessions/reports/
  TaskMailbox events (including legacy-payload migration) and scheduled
  task/run records. Unknown future fields quarantine the store instead of
  being silently dropped by an in-place rewrite.

### fix(workspace): per-scope monitor isolation and error-state pruning

- The background workspace monitor isolates every step with a per-scope
  timeout/exception guard and rate-limits identical failures (same step +
  scope + type) to one log per 60s, noting suppressed repeats; one failing or
  hung workspace/session/task no longer aborts the rest of a monitor round.
- Session status refresh, resident-agent ticks and scheduled-task ticks now
  apply the timeout budget per item (per session / per workspace / per
  scheduled task), mirroring the per-workspace dispatch loop. The shared
  batched status fetch and global scheduled-task sweep phases keep global
  guards; ordering, arguments and save points are unchanged.
- A guarded step that succeeds evicts its `(step, scope)` rate-limit bucket,
  so a later failure logs a fresh traceback instead of staying suppressed.
  Buckets whose failure stream has been inactive for eight error-log windows
  are pruned every round, so identifiers of sessions/workspaces/tasks that
  failed and then disappeared cannot accumulate in the map forever.

### fix(maso): retain final responses without streamed tokens

- Read authoritative text and reasoning from MASO's `post_llm_response` event.
  A completed run no longer loses its answer when token streaming is absent or
  incomplete. Existing streamed prefixes and duplicate snapshots are deduplicated.
- Preserve root-only completion, child attribution, initial replay exclusion,
  dropped-frame handling and content-bearing `turn_end` compatibility. Tests cover
  the HTTP transport, persisted Chat history and Hub-managed Goal protocol.

### feat(agent): one-call cross-provider subagents (`claude-hub agent run`)

- `claude-hub agent run --provider X --prompt-file -` starts a native Chat with
  another provider, waits for its turn and prints only the final answer
  (progress on stderr). Exit codes: 0 completed, 1 failed, 124 timeout,
  130 cancelled. There is no Task, board, Goal Packet, review or acceptance;
  Workspace Tasks remain the path for tracked, reviewed work.
- New `/api/subagents` API: create a subagent with its first turn, send
  follow-ups to a subagent created with `keep`, long-poll turn results, list,
  cancel and close. Turns run server-side and their results persist under the
  runtime home. A turn interrupted by a backend restart is reported as failed
  and never left pending. `call_id` makes retries idempotent.
- New companion commands: `agent result`, `agent send`, `agent subagents`,
  `agent cancel` and `agent close`. Ctrl-C while waiting cancels the turn.
  By default a subagent is archived after its turn completes.
- Tabs record `parent_tab_id`/`subagent_id`. Archiving or deleting the parent
  Chat cancels and archives its subagents through a new tab-retirement
  listener. Chat guidance teaches the one-line recipe.
- A subagent inherits the calling Chat's solo mode (solo without a parent);
  `--solo/--no-solo` overrides. A turn that stops for an approval fails with
  instructions to proceed. Nesting is limited to depth 2, counted from the
  calling Chat: a subagent cannot escape it with `--no-parent` or another
  `--parent-tab-id`, and its subagents always close with it. Subagent Chats'
  guidance omits the `agent run` recipe; duplicates and forks of a subagent
  Chat are ordinary Chats.
- Ctrl-C in `agent run`/`agent send` cancels only the turn it started, even
  during the start request; Ctrl-C in `agent result --wait` only stops
  watching. Non-kept subagents are archived after a short grace period.
- Unarchiving a subagent Chat detaches it into an ordinary Chat that is never
  re-archived. Stored answers are capped at 64k characters and the last 20
  turns, and state is written atomically off the event loop.
### refactor(task): remove dead dispatch and ChatWork CLI paths

- Removed the unreachable dispatcher-decision request from Task start. The
  `dispatch-decision` endpoint stays for previously pending Tasks.
- Removed the `claude-hub work` command group, whose backend no longer
  exists (every call returned 404).
- `docs/TASK_GRAPH.md` documents the Task lifecycle, and `ARCHITECTURE.md`
  names its owners.

### feat(task): resolve Tasks whose owner is gone

- A Task whose agent stopped, was archived or vanished now fails after
  5 minutes, with a reason naming `task continue`, which puts it back to
  work on an available agent. Previously it stayed `working` with nobody
  executing it.
- An initiator Task whose Chat was archived or deleted is handed to Dot
  right away. If nobody takes it over, it fails after 7 days, and
  `task handoff` can still revive it.

### refactor(task): write Task status through one checked transition table

- Every Task status change goes through `apply_task_update` with a named
  cause, and the allowed edges live in one table
  (`services/task_transitions.py`). Unexpected edges are logged, and they
  fail the test suite, which runs in strict mode. A structure test rejects
  new direct status writes.

### feat(task): hand Task lifecycle changes to Dot to judge

- The Hub records each Task lifecycle change once. It emits a `lifecycle`
  mailbox event for every change, including an agent disappearing without a
  report, so `task wait` long-polls wake on it.
- Tasks that need a person (a question, an acceptance request, an owner
  gone, a failure) and new worker plans are handed to Dot as `task_attention`
  and `task_plan` inbox events. Dot decides whether the user hears about
  them; the Hub never messages the user itself.
  - Hand-off is retried with backoff, and dedupe survives restarts.
  - Sampled-runtime flapping is held back.
  - Children of a working parent Task are not handed off.
- Dot:
  - briefs ask for a plan first and milestone reports;
  - Dot can steer running Tasks with `task followup`;
  - the stall alarm fires after 1 h and says what the Task is waiting on,
    including the Task it is queued behind.
- Board cards show why a Task is waiting, highlighting Tasks that need you.
  Queueing behind a busy agent is unchanged.

### feat(task): derive one explicit lifecycle phase per Task

- Board responses add `task_lifecycles`: per Task one phase (`draft`,
  `queued`, `running`, `reviewing`, `needs_user`, `awaiting_acceptance`,
  `orphaned`, `done`, `failed`), a reason code, the owner with liveness, an
  attention flag and the Task blocking a queued one. Initiator Tasks whose
  Chat is archived or deleted, and work queued behind an agent held by a
  Task waiting on the user, are now named instead of appearing as `working`
  or `queued`.
- `claude-hub task list/get/status` show phase, reason and blocker;
  `task list --attention` lists only Tasks that need a human, and `--phase`
  filters by phase.
- Read-only projection; Task status, dispatch and review behavior are
  unchanged. Layer plan:
  [Task lifecycle refactor](docs/working-logs/2026-10-24-task-lifecycle-refactor.md).
### fix(chat): phone Goal controls in one row and a bottom sheet

- On phones the Goal bar is one tappable row with a single quick action
  (Pause, Resume or Retry stop); the sideways-scrolling strip of small buttons
  is gone.
- Tapping it opens a bottom sheet: the objective and checkpoint scroll, while
  every action stays pinned below in 44px buttons, however long the Goal is.
  Tap outside, the close button or Escape closes it; on phones it is modal
  (Tab stays in it, the page behind does not scroll), an action closes it
  first, and a failed Goal request turns the quick action into a reload.
  Wider screens keep the inline row.
- A mocked browser scenario checks the row, the sheet and its tap targets.

### feat(dot): a newer Feishu message stops Dot's answer in progress

- On the Dot Chat, a Feishu message that arrives while Dot answers the previous
  one stops that answer (no failure reply); the next turn answers both. Other
  Chats keep queueing it as a follow-up.

### fix(verify): reclaim owned runtime data and retain diagnostic evidence

- Separate temporary HOME/XDG/Hub/browser data from verification logs and reports.
  Reclaim the current run's runtime after owned processes exit on success,
  failure or handled interruption; `CLAUDE_HUB_VERIFY_KEEP_RUNTIME=1` opts into
  retaining raw state for debugging.
- Preserve provenance, test/log exit codes, emitted JUnit/coverage data and browser
  evidence. INT/TERM allow bounded cooperative finalization before terminating
  residual owned processes; logging or cleanup failures do not overwrite an
  existing test failure.
- Pin directory descriptors for recursive cleanup and evidence publication so
  a replaced pathname cannot redirect deletion or overwrite historical reports.
  Retain the process leader until group cleanup completes and adopt detached Linux
  descendants, including children that deny process-environment inspection.
- Keep HMR backend/Vite logs with retained evidence and allow CI 90 seconds before
  hard kill, covering cooperative shutdown, residual cleanup and final reporting.
- Record cleanup in `runtime.json`; do not sweep historical runs, retained
  evidence, shared services or dependency installations.

### feat(session): archive and restore managed Chat sessions

- Archive idle managed Chat agents and reviewers through workspace session
  controls, releasing the runtime while retaining Hub history, attachments and
  the provider conversation identity. Restore makes the session available again
  and attempts to reopen its runtime.
- Archived sessions are hidden from ordinary lists and excluded from dispatch,
  agent reuse and reviewer selection. CLI adds `session archive`,
  `session unarchive` and `session list --include-archived`; permanent deletion
  remains available, including after a backend restart with retained delivery
  evidence. Terminal sessions continue to use tab archive controls.

### fix(goal): follow native provider state and continuation ownership

- Native-capable providers own Goal state and continuation. Hub reads their
  current Goal, routes controls with explicit user origin, and never injects
  its checkpoint prompt or runs a second continuation scheduler there.
- Pause and Goal-owned Stop pause native continuation before interrupting;
  Clear confirms both actions. Retry stop preserves a completed native Goal.
  Rejected or unconfirmed requests cannot become successful cached retries.
- Native automatic turns clear stale cancelled/waiting state. Goal notifications
  refresh the status bar, including usage and budget limits. Ordinary turns
  under an inactive Goal do not change its limits or count as Goal work.
- Limit Hub checkpoint/status formatting instructions to their own response.
  One-shot runtime guidance on a fresh/resumed transport also expires historical
  formatting instructions; assistant output remains unchanged and visible.
- Native Stop claims provider-initiated starts before the stream consumer can
  yield. Failed or unconfirmed interrupts remain retryable; completion/clear
  races return a bounded result without cancelling newer work.
- A start notification followed by a lost or rejected start response preserves
  the live turn and its images as uncertain until completion or confirmed Stop.
- Remove historical-Goal and text-shape filters from ordinary output. Rendering,
  copy and sharing preserve Goal-like text; only a genuine Hub continuation's
  trusted turn metadata enables backend protocol processing.
- Providers without native Goal support retain Hub management. Temporary errors
  do not trigger fallback, and native absence does not rewrite terminal history.

### fix(chat): show history before runtime preparation and reuse capability metadata

- Read durable Chat history and execution details without starting a provider;
  model/network preparation no longer blocks the existing transcript, including
  when capabilities fail. Input remains gated on valid observation readiness.
- Reuse successful capability metadata for up to 30 minutes, with bounded
  browser retention, configuration-aware invalidation, and explicit refresh on
  retry or settings updates. Dynamic model/mode state and action validation stay
  current; MASO's combined service-readiness check is not cached.
- Ignore superseded capability responses and retain a clear error with readable
  history when a live capability handshake becomes unavailable. Pending or failed
  Retry keeps the same-source transcript visible, and queued observers use the
  same configuration identity as the active Chat pane.
- Keep incomplete model discovery out of long-lived capability caches. Managed
  persisted-history reads do not wait behind runtime preparation, while stale
  session incarnations are still rejected.

### fix(workspace): recover undelivered review verdicts

- Prefer the Hub-specific bind port over inherited provider PORT when generating
  report commands; advertise the launcher-selected port to the backend.
- Remind an idle reviewer once per open review dispatch, then surface a durable
  attention event without closing the round or bypassing human acceptance.
- Clarify canonical report submission, HTTP receipts and the supported operator
  resubmission command; retain wrong-path 404 behavior.

### fix(terminal): recognize busy Codex with persistent prompt footer

- Give Codex's explicit live Working indicator precedence over the persistent
  shortcuts footer, so managed agent and tab badges remain Working mid-turn.
- Preserve selection/shell precedence, frozen-frame alerts and other provider
  paths; replay real ANSI busy/idle captures and rapid frames in regression tests.
- Recognize narrow Codex status ellipses with an elapsed-time/bullet header and
  interrupt-hint prefix; actual private-TUI width/height captures cover resize.
- Verify native Chat and reviewer roles through stream/tool lifecycle, status
  APIs/CLI, real reviewer-screen replay and Agents/Reviewers panel badges.

### refactor(chat): share inbox delivery between timers and direct messages

- Route scheduled Chat turns through the same durable FIFO, native submission fence and recovery pump as direct tab messages. Keep schedule superseding/cancellation policy, legacy run history, stale-turn recovery and Dot provenance; let one-shot Chat schedules fire once even after their timer disables itself.
- Keep scheduled recovery pending when transcript evidence cannot be read; retry startup recovery through the coordinator without releasing its FIFO slot or losing the occurrence.

### feat(chat): add a durable tab message inbox

- Add a durable native Chat tab message inbox, enqueue/status/cancel CLI, and Hub message provenance with pending receipt UI. Ambiguous delivery never auto-replays; no scheduler records are created.

### fix(chat): render Codex inline directives instead of leaking markers

- Codex writes rich-content requests inline as private-use-delimited
  directives (e.g. the visualize skill's `visualize {"path": …}`). They no
  longer show as tofu glyphs and raw JSON: a directive with a local path
  becomes an "Open visualization" card that opens the in-page HTML preview,
  others are dropped, and a directive still streaming in stays hidden.
- Only absolute paths with a previewable type become cards; the skill's
  `title` labels the card, each path segment is percent-encoded so `#`/`?`
  survive, directives quoted in fenced code stay as readable code, and an
  unclosed marker hides text only while the turn is still streaming.
- Copied turns carry the directive as its plain file path.

### feat(chat): Codex-style transcript with readable tool activity

- Render assistant prose as unboxed, full-width document text; drop the
  per-part avatars so tool, thinking, approval and sub-agent rows share one
  reading column.
- Summarize each tool call as one activity line (`Ran pnpm test`,
  `Edited src/app.ts`, `Ran 2 commands, read 3 files`) across Claude, Codex,
  Cursor and MCP names. Expanded commands render as a terminal block and edits
  as a colored diff, with raw input still available.
- Quiet status glyphs replace pills except for failures; running work, active
  thinking and the waiting state use a reduced-motion-aware shimmer.
- Sub-agent threads reuse the same tool and thinking cards. A running group
  keeps a visible failed count, and the turn in flight ends with a live
  `Working · m:ss` footer that ticks without re-rendering the turn.
- Activity parsing is cached per tool row and handles Codex argv payloads,
  `patch` keys, path-keyed change maps, multi-file patch headers and explicit
  diff truncation.
- Mobile: expand chevrons stay visible and tool, thinking and process rows
  grow to 40px targets on touch screens; phones get denser tool blocks and
  15px prose; the Goal bar stays on one row; fork/plan actions wait until the
  live turn ends while Copy stays available.

### feat(dot): secretary-style Feishu replies, notice cards and tracked handoffs

- Feishu replies from the Dot Chat carry the turn's last answer (text after
  its last tool call); progress notes stay in the web Chat. Claude Task
  sub-agent records are attributed to their thread, not the parent's answer.
- `dot notify --title --tone` sends a Feishu card with a coloured header, and
  falls back to a post when the card is refused.
- `dot delegate --session` runs a task in a chosen agent session; Hub Tasks
  started from the Dot Chat are watched automatically, so their results wake Dot.
- Hub-kept turn rules and the wake message ask Dot to reply fast, delegate,
  and report results on Feishu briefly: conclusion first, a few bullets.

### fix(chat): preserve HTML fragment identifiers without weakening isolation

- Retain plain element IDs such as `target` after HTML sanitization so local
  fragments, entry hashes and ID-based styles address the same retained nodes.
- Keep normal sanitizer checks and isolate the ID capture hook from Markdown.
  Use native browser prototypes for navigation and Escape handling so named
  images cannot replace the document methods used by the trusted bridge.
- Add browser regressions for identifier preservation, authored styles, initial
  fragment/reload/click behavior, history and named-property interference.

### feat(chat): render isolated HTML attachment pages

- Render static HTML/HTM documents in the shared attachment viewer, preserving
  authored styling and embedded raster images with an exact-source toggle.
- Remove authored scripts, forms and active embeds; use an opaque sandbox and
  restrictive CSP. A nonce-only bridge handles fragments and Escape without
  adding iframe entries to Chat history. Truncated HTML stays source-only.
- Resolve exact registered initiator Task HTML artifacts outside Chat cwd through
  an authenticated JSON reader, with canonical local-owner and post-read checks.
  Never grant a containing directory or execute server-side HTML.
- Recognize same-origin HTML file links and redirect old missing HTML web paths
  to the registered reader while preserving ordinary static/API behavior.
- Keep same-epoch artifact references when execution is released without new
  references; other progress updates and handoffs retain replacement semantics.

### fix(chat): preserve navigation and readability in attachment previews

- Distinguish preview-owned history transitions from real Chat navigation, so
  closing a preview does not reactivate an old entry link and genuine tab
  Back/Forward navigation still works.
- Bound the preview header on short screens, clamp long titles, and retain a
  keyboard-scrollable complete path and readable source area.
- Apply the shared 44px action size and focus styling to standalone-reader slots.
- Add browser regressions for stale deep links, deactivation cleanup, real
  history navigation, long filenames and standalone return controls.

### feat(chat): unify in-page attachment previews

- Open Chat file links and images in one native dialog; use a full-screen layout
  on phones, preserve Chat state, and support Close, Escape and browser Back.
- Add bounded, authenticated code/data/text previews (including Python, JSON,
  logs and source-only HTML/notebooks), with syntax highlighting, line wrapping,
  exact text copy, nested previews and explicit unsupported-file states.
- Keep standalone Markdown URLs and their reader compatible; separate opening
  is now optional rather than the default Chat interaction.
- Reuse the existing directory containment, exact temporary-file references,
  no-follow opens, 512 KiB limit, UTF-8 validation and session-incarnation checks.

### feat(dot): configure and switch the execution backend

- Add a separate execution editor for Claude, Codex, Cursor, TraeX and MASO,
  with provider-specific environment drafts, MASO readiness checks and explicit retry.
- Create a fresh Dot Chat when execution settings change; archive the previous
  Chat and retain its history, Dot memory, focus, watched work and standing schedules.
  Never reuse another provider's conversation id or implicitly inherit its env.
- Share Dot context preparation and delivery acknowledgement across native providers,
  with provider-owned conversation rotation and the available instruction channels.
- Reject unsafe switches during active/unfinished turns, pending delivery, Goals,
  Feishu bindings or other enabled schedules. Preserve schedule settings and recover
  interrupted replacements before accepting more input.
- Serialize Dot-affecting tab mutations with replacement, route provider,
  credential and endpoint edits through Dot's execution API, and retain the
  current backend's model/reasoning picker. Restore schedule ownership even if
  the prior tab was deleted; detect unfinished turns independently of journal progress.
- Settle provider submission through caller cancellation without downgrading
  confirmed acceptance or moving failure observers outside their lock-owning task.
- Keep identity editing and execution updates mutually exclusive, and preserve
  newer Chat or empty-pane selections while the replacement list refreshes.

### fix(feishu): tolerate small clock skew and distinguish pre-dispatch rejection

- Allow a configurable future-message clock offset (5 seconds by default) without
  relaxing exact binding activation, authorization or malformed-time checks.
- Explain clock failures to authorized, still-bound users and retain bounded
  diagnostic reasons without logging message bodies. Keep stale/malformed messages
  and revoked owners silent.
- Permit one same-ID redelivery within ten minutes only for an explicitly
  future-skew-rejected, never-dispatched message with the same binding and payload.
  Keep legacy failures, dispatched/uncertain turns and failed replies non-rerunnable.
- Recheck every coalesced message under one admission gate before native handoff.
  Reject the entire unsent batch if any member fails, retaining each message's
  original binding and payload for the bounded redelivery check.
- Do not replay historical records, create a durable inbox, or change Dot's
  independent notification policy in this patch.

### feat(chat): refine Markdown reading layout and loading

- Give standalone documents a centered reading width, larger type and headings,
  clearer action hierarchy, roomier error states and reader-sized images without
  changing Chat or Workspace Markdown typography.
- Load the reader independently of the full Hub UI and keep parsed document DOM
  mounted when switching between rendered content and source.
- Reject temporary-file grants from inert select content and safely rewrite SVG
  anchors with attributes rather than readonly DOM properties.
- Add dedicated dark/light, desktop/mobile, keyboard, overflow and retained-DOM
  browser acceptance alongside the existing Chat-link coverage.

### feat(chat): open local Markdown links in a standalone reader

- Open Chat Markdown file links in a separate page with rendered content, source
  view, refresh, heading anchors, document-relative links, and recoverable errors.
- Preserve external web links and reuse the sanitized rich Markdown renderer.
- Scope reads to the owning local Chat directory or an exact assistant-linked
  temporary file; reject symlinks, remote-host paths and non-text files, and bound
  previews to 512 KiB without caching document content in the browser.

### refactor(dot): keep assistant guidance concise and advisory

- Shorten default role, turn, tool, task-brief, wake, tidy and contextual guidance.
  Delegate long or many-step work to Hub Tasks; prefer task events while allowing
  targeted checks and quiet turns. Keep secret handling, tool contracts and human
  acceptance explicit.
- Label tracked tasks and newly generated result cards as delegated or watched,
  without changing review ownership. Clarify that long test runs are delegated
  and document the existing cron-form wake timing migration accurately.
- Refresh only exact known old wake/tidy schedule defaults; preserve custom text,
  existing `DOT.md` files and the current provider-session prompt snapshot.

### fix(dot): announce final review passes separately from worker progress

- Wake Dot when a tracked task's current independent review passes and awaits
  human acceptance, even if its earlier worker-result event was already consumed.
  Include the final verdict and reviewed worker evidence, not late progress echoes.
- Deduplicate the notification per review cycle across polls and restarts, and
  recover a failed work-marker write from an already-delivered inbox event.
- Guide Dot to report the verdict or pending acceptance decision when useful,
  allowing `[quiet]` when there is nothing new worth reporting. Preserve watched-task
  ownership and human authorization for acceptance; suggest `dot notify` only when
  an update should reach the user now and Feishu is bound.

### fix(chat): invalidate stale detail ranges and edited history caches

- Tie detail reads to their exact history range so older responses cannot mark
  a newer range complete or overwrite its request state.
- Keep process content folded while a refreshed summary invalidates cached detail,
  without hiding replies, approvals, errors or current status.
- Clear the active history snapshot on explicit edit/reset so truncated and
  renumbered history is read from the beginning, not an obsolete cached cursor.
- Cover deferred detail responses, cached range growth and warm-cache edit/resend.

### feat(chat): load conversation history before execution details

- Load historical questions, replies, attachments and essential state without
  downloading thinking, tool payloads or complete sub-agent transcripts up front.
- Fetch complete per-turn execution details on expansion, with fixed-cursor
  pagination, visible retry, request cancellation and cache reuse across Chat switches.
- Preserve raw event API defaults, live-stream cursor ownership, replay identity
  filtering, approvals, errors, edit/fork history and the original durable log.
- Add an incremental store-owned history index and focused storage/API/UI regression
  coverage; document the loading path and correct the shared Chat history API hint.

### fix(restart): capture interrupted Chats before draining Feishu routes

- Stop new Feishu intake before recording eligible Chat continuations, stopping
  native streams, and releasing ttyd listeners. Cancel remaining Feishu routes
  after those cleanup steps without an additional 30-second grace period.
- Continue restart capture if the workspace monitor reports a shutdown error,
  and report frontend/dependency preparation separately from backend stop time.
- Preserve Feishu/Bot message ownership and at-most-once delivery: Feishu-origin
  Dot turns remain outside general automatic Chat continuation.

### fix(services): restore call-time legacy facade overrides

- Restore `feedback_lessons._now`, `dot.service.WAKE_INTERVAL_SECONDS` and
  `feishu_bot_pool.MAX_BOTS` overrides for both new and existing service instances.
- Reuse typed facade methods without adding dependency registries, import cycles,
  constructor snapshots, or additional state/lock owners.
- Cover override restoration, feedback persistence and explicit timestamps, Dot
  timing preservation, Bot capacity boundaries, and public consumer class identity.

### fix(governance): restore agreed source line ceilings

- Restore hard limits to 1500 lines for backend Python and 2500 lines for all
  covered frontend source formats; retain 800 lines as advisory refactoring guidance.
- Align scoped structural tests with those ceilings and cover the inclusive
  boundaries, including files above 800 that remain within the hard limit.
- Retain the feature decomposition, empty legacy exemptions, acyclic import
  requirement, strict schemas and Vue template type-coverage checks.

### refactor(architecture): bound legacy sources and organize feature ownership

- Apply the 800-line production-source limit to existing and new code, including
  extracted frontend templates/styles; remove all legacy size and import-cycle exemptions.
- Organize terminal, provider, stream, Workspace, API, model/CLI and UI behavior
  into named feature directories instead of growing general helper directories.
- Replace WorkspaceManager package back-references with explicit typed runtime
  dependencies and remove module-initialization import cycles without new lazy-loading workarounds.
- Preserve single state/lock/cache owners, public compatibility entrypoints,
  protocol and command behavior; add static schema-reexport checks and real
  component/KeepAlive/Workspace-detail browser coverage.
- Keep Vue templates inline and type-checked, with feature-local setup composables;
  reject external SFC templates that silently bypass the installed `vue-tsc`.

### refactor(core): extract pure helpers from large runtime and UI owners

- Separate terminal catalog/snapshot parsing, provider protocol/model formatting
  and Goal stream sanitization from their process and session lifecycle owners.
- Give stream API callers explicit read-only readiness observations while keeping
  transport, send locks and tailer registries under their existing owners.
- Move Workspace and Chat display projections into focused, behavior-tested
  utilities without changing templates, scoped styles or component lifetimes.
- Preserve historical Python helper imports and dependency lookup behavior;
  reduce exact file-size ceilings without expanding the existing import cycle.

### refactor(repo): enforce AI-native maintenance boundaries

- Add an executable AI-maintainability gate for entry-document size, source-file
  growth, import-cycle growth, strict task-state schemas and WorkspaceManager
  type-check settings; make cleaned Pydantic, FastAPI and HTTPX warning families
  fail tests while filtering two pinned upstream websocket deprecations.
- Replace WorkspaceManager's cross-mixin mypy exemptions with an explicit,
  runtime-complete abstract host contract and typed scheduled-Chat callbacks.
- Remove fake terminal-startup polling from broad workspace tests while keeping
  the readiness state machine in focused tests.
- Split the terminal proxy's embedded CSS and JavaScript across bounded owner
  modules, preserving rendered bytes and adding focused injection contracts.

### fix(ui): align the mobile Dot toolbar and omit status summaries

- Keep the compact Dot launcher on the same 30px row as the adjacent controls,
  with consistent vertical centering across the mobile toolbar.
- Omit Status/Agents summary markup on phones while preserving shared status
  polling, per-tab status, both Dot actions and the desktop summaries. No new
  listeners or timers.
- Cover phone widths, the desktop breakpoint and ordinary Dot clicks in the
  existing isolated browser gate.

### feat(chat): enable Hub-managed Goals for MASO

- Advertise direct MASO Chats as Hub-managed Goal capable without enabling or
  calling MASO Auto.
- Send Goal continuations through the existing MASO HTTP session and preserve
  the shared checkpoint, pause, steer, cancellation and restart contracts.
- Wait for the root MASO `agent_end` before completing a Goal step, so model-call
  endings, child agents and provider finalizers cannot release the next turn.
- Retain fail-closed handling for uncertain message acceptance and interrupted
  SSE streams without automatically repeating a Goal step.

### feat(chat): refine tool cards and render details only when expanded

- Mount tool input/output only while its native details card is open; preserve
  expansion through streamed updates and historical process remounts.
- Bound grouped-tool summaries to three names, use static readable status marks,
  and keep hover/chevron transitions brief with reduced-motion support.
- Make plain-text tool payloads keyboard-scrollable and keep nested cards within
  narrow panes. No new timers, parsers, highlighting libraries, or dependencies.

### feat(chat): compact reasoning status and animate active thinking cards

- Combine adjacent reasoning-only updates into one compact indicator; keep
  interruptions and tool, answer, error, turn and child-thread boundaries visible.
- Show active thinking inside the plaintext card instead of a duplicate status
  row, preserve expanded cards across snapshots, and respect reduced motion.
- Preserve reasoning status metadata and cache unchanged child-thread projections
  so sibling activity does not repeatedly rebuild their displayed thinking.
- Stop hidden child-thinking CSS animations when a thread or its region is folded,
  restoring the indicator only while its summary is visible.

### ci: make reliability guidance executable for agents

- Add a focused CI reliability contract with check selection, cost comparison,
  failure diagnosis and compact handoff evidence, linked from agent/contributor guides.
- Reject payload-sized pytest IDs with bounded, actionable diagnostics; preserve
  test data, cover partial collections after early errors, and report slow
  phases without adding a timing gate.
- Make managed stream/control regressions independent of installed provider and
  terminal binaries; wait for owned cleanup completion without busy-polling
  under coverage.

### feat(chat): continue active Goals after a planned restart

- Include eligible running Goals in the existing opt-in restart recovery, keeping
  the same Goal, provider conversation and checkpoint with one guarded resume.
- Finish an interrupted ordinary turn before releasing an already-deferred Goal;
  cancelled or failed ordinary turns leave that Goal paused instead.
- Preserve user controls, waiting/uncertain states and claim-based no-replay
  behavior. Revoke pending recovery on new Goal controls or archive, including
  archive actions before the capture list is persisted.
- Preserve interruption evidence through private proxy diagnostic redaction and
  include effective deployment proxy defaults in restart configuration checks.
- Finish failed deferred recovery before admitting queued objective edits.

### fix(proxy): preserve login profiles and private diagnostic boundaries

- Reassert configured provider proxies after login initialization while keeping
  session HOME, SHELL and profile-based provider discovery intact.
- Clear stale Claude launch settings when session overrides are removed, and
  atomically create private launch files with restrictive permissions.
- Mask proxy usernames and bypass hosts in error/status diagnostics; require
  provider-specific network tests and private configuration during deployment.

### feat(proxy): configure private deployment defaults per provider

- Read separate Claude, Codex, Cursor and TraeX proxy/bypass defaults from
  backend/.env, shared by native launches and Cursor catalog discovery.
- Preserve session overrides and unconfigured deployments; keep private values
  out of tab data, serialized settings and other providers' inherited variables.
- Configure the Cursor catalog deadline per deployment and reject forced
  additions of private root/backend .env files in commit-safety checks.

### feat(chat): control queued messages and edit image-aware Goals

- Expand queued messages, edit text, cancel inputs, and preview/remove images;
  Cmd/Ctrl+Enter steers the first queued item when the composer is empty.
- Keep automatic queue sends from overwriting composer drafts, retain queued
  edits through bounded Chat eviction, and reconcile uncertain deliveries safely.
- Edit Goal objectives for the next turn and attach original images at creation
  or steering, with explicit recovery when image dispatch is interrupted.

### fix(ci): keep large test payloads out of verbose test names

- Give oversized image and deeply nested registry cases short, descriptive pytest
  IDs, so verbose CI output does not include megabytes of fixture data.
- Preserve the original payloads, assertions and CI execution settings.

### fix(chat): bound formula parsing and preserve literal code

- Avoid repeated suffix scans and token-array copies on long, incomplete math
  delimiters; retain ordinary Markdown traversal and lazy-renderer detection.
- Keep shell substitutions, quoted variables, prices beside negative formulas,
  and raw HTML code/keyboard text literal. Preserve valid derivatives and norms.

### feat(chat): render formulas and improve rich Markdown reading

- Render inline and display LaTeX formulas, including matrices, with local,
  on-demand KaTeX assets. Preserve literal code, prices and readable source
  for partial or unsupported formulas; retain sanitized HTML and MathML.
- Add language labels and exact-text copy controls to code blocks, keyboard
  scrolling for wide tables/formulas, and improved narrow-pane containment.
- Load syntax highlighting only for messages containing code blocks.

### fix(proxy): preserve proxy bypass rules in agent subprocesses

- Fill missing proxy environment case aliases for inherited Chat processes and
  Cursor model discovery, including `no_proxy` / `NO_PROXY`.
- Carry the current proxy environment through protected local terminal wrappers
  even when tmux predates the backend, preserving explicit session overrides.
- Keep inherited settings out of saved tabs, Claude settings and remote launches;
  preserve explicit empty values and provider network route selection.

### fix(chat): persist direct-tab cleanup obligations across failures and restart

- Atomically retire a tab with a pending cleanup record, preserving retry after
  partial file deletion, cancellation, or acknowledgment persistence failure.
- Retry the same record on DELETE, startup and existing monitor ticks; reserve
  pending identifiers and refuse cleanup of a replacement owner's artifacts.
- Read legacy tab lists and save a versioned state envelope. Keep uncertain or
  invalid state from losing cleanup evidence, and document the deployment backup
  and old-binary downgrade boundary.

### fix(chat): serialize question answers and finish cleanup before session reuse

- Bind each managed question to one durable answer call so concurrent answers,
  provider-handoff failures and retries cannot enqueue contradictory follow-ups.
- Skip a paused previous reviewer when dispatching the next review, preserving
  explicit Stop while selecting an available or newly created reviewer.
- Stop direct Chat streams while their tab owner remains discoverable, and retain
  failed runtime stops for retry across delete, retry, edit and archive paths.
- Finish outstanding event-log I/O before cleanup or identifier reuse, including
  cancellation, so old writes cannot enter a replacement session's history.

### fix(chat): fence image cache ownership and retry proven-unsent restart input

- Prevent deleted or cancelled Chat image reads from restoring retired cache
  entries, including background writes and reused managed session IDs. Disable
  browser caching of managed image responses.
- Keep shutdown admission rejection retryable only when provider input was not
  submitted, including lazy manager creation and rejection after a recorded start.
  Preserve the same mailbox call ID and retain ambiguous delivery evidence.
- Finalize test-owned terminal resources on failures and preserve planned-restart
  continuation behavior when integrating managed Workspace Chat.

### fix(workspace): preserve managed Chat ownership across controls and failures

- Bind question answers to the active turn and exact provider request instead of
  treating them as arbitrary steering or a new Task message.
- Keep managed model changes, durable queued messages and retries on the actual
  ManagedSession; distinguish stale Stop from an already completed turn.
- Reject direct-tab lifecycle/history mutations for managed Chat, serve generated
  images through its own stream, and reconcile panes after Agent deletion.
- Fence failed initialization and deletion before releasing identities; retain
  delivery evidence until durable removal prevents replay after a failed save.
- Apply the same provider/surface rules to Task creation and start overrides, and
  keep managed execution modes under Task control.
- Keep ordinary Chat descriptors tied to persisted tab creation, and preserve
  reviewer escalation when automatic recovery limits are reached.

### feat(workspace): run managed agents and reviewers through Chat

- Add an explicit Terminal/Chat execution choice for local Workspace agents,
  including execution agents and independent reviewers. Existing configurations
  retain Terminal behavior; MASO is available through local HTTP Chat only.
- Keep managed Chat tabs as navigation records without starting ttyd, tmux or a
  terminal shell. Reuse the managed-session stream for messages, tools, image
  previews, approvals and persistent history.
- Route Chat assignments and followups through the durable Workspace mailbox.
  Separate provider handoff evidence from Task reports, preserve ambiguous
  deliveries without automatic replay, and make Stop pause queued delivery until
  an explicit continuation.
- Reset native provider context for unrelated reviews while retaining display
  history, inherit the execution agent's Chat configuration for auto-created
  reviewers, and preserve existing review and human-acceptance requirements.

### fix(chat): keep Claude background results from completing a user request

- Correlate Claude result messages with the submitted input UUID, so a resumed
  background-task notification cannot end the user's turn and discard its reply.
- Preserve local-command completions, owned errors and older CLI results without
  correlation metadata; retain the existing cancellation and stale-stream fences.

### fix(chat): recheck restart continuation after provider preparation

- Honor Stop, conversation/configuration changes and shutdown during asynchronous
  provider preparation, before sending a continuation through stdin, RPC or HTTP.
- Terminate an empty one-shot process if continuation is revoked while it starts,
  and preserve manual follow-up after a rejected automatic attempt.
- Skip a pending continuation if Retry replaces its original runtime.

### feat(chat): continue working Chats after a planned service restart

- Offer automatic continuation in the restart dialog, enabled by default. Send
  `Please continue.` once in each eligible interrupted Chat's original provider
  conversation, regardless of the task's language.
- Preserve waiting Chats and managed recovery controls. Recheck conversation,
  configuration, Stop and newer input before sending; uncertain attempts require
  manual attention rather than automatic replay.
- Reconnect Chat observation across a longer restart, preserving unsent drafts,
  and report service recovery separately from Chat continuation results.

### chore: remove unrelated presentation draft assets

- Remove the unused root draft folder and its fifteen presentation assets.

### fix(chat): retain streamed images and release inactive image viewers

- Capture completed image references while assistant text streams, including
  split links in long replies whose final summary is truncated.
- Close an image viewer when its Chat becomes inactive and release its keyboard
  focus trap without moving focus back into the hidden Chat.
- Preserve fragment/query navigation, including HTML entities, when promoting
  local image links; recapture expired source entries through normal cache eviction.

### feat(chat): preview assistant images and retain original output in the shared LRU

- Render local image links directly in Chat and open them in the image viewer,
  with fit-to-window, actual-size and original-image controls.
- Allow a tab's recorded image-view tools to display their exact temporary
  screenshot, matching the frontend's existing Read/view_image recognition.
- Save agent output as original bytes in the existing attachment cache and
  shared quotas/LRU. Capture live image output before fanout, deduplicate
  repeated reads, and keep retained images available after source cleanup.
- Serialize updates to the same image and invalidate superseded versions so
  concurrent reads or an uncacheable replacement cannot revive an older image.

### feat(quota): color remaining balances by available share

- Show remaining quota in green above 50%, amber at 50% or less, orange at
  20% or less, and red at 10% or less. Match the percentage, progress bar and
  row accent while preserving provider warnings and neutral missing readings.
- Improve numeric alignment and remove insignificant decimal zeroes from
  prepaid credit without rounding its value.

### docs: hold the change log in one Released section

- Merge three same-named `Unreleased` headings into one section, keeping all
  408 entries and their order: a conflict resolved by keeping both sides'
  headings had hidden 194 entries below a block readers never scrolled past.
- Name the section `Released`, because reaching `main` is what releases a
  change here, and point `CONTRIBUTING.md` and `docs/TASK_GRAPH.md` at it.
- Fail `verify.sh docs` on a duplicate or renamed heading, so the next
  conflict resolution cannot silently split the log again.

### fix(chat): explain a MASO failure instead of printing its provider frame

- Read MASO's `agent_error` as a provider failure frame: recover the description
  it carries, and state plainly that there is none when it carries none, rather
  than showing the frame itself as the error text.
- Keep the frame verbatim as JSON evidence beside the message, surface
  `stop_reason` when it says something the sentence does not, and stop leaking a
  Python repr when the field is not a string.
- Render the provider payload as a de-emphasized second line under the error
  banner, so the readable statement is what the reader sees first.

### feat(quota): report remaining Codex and MASO quota

- Add `GET /api/quota`, a `claude-hub quota` command and a Hub menu panel that
  report how much of each provider's allowance is still available, as a share
  per limit window with its reset time.
- Read Codex from the newest `token_count` record in its local rollout files,
  ordered by modification time because resuming a session appends current
  records to a file filed under its original date.
- Withhold a Codex share once its rolling window has elapsed, rather than
  presenting a reading that describes a window which no longer exists.
- Ask MASO for its own per-model accounting over the discovered local endpoint
  and present its states unchanged; report each provider separately so one
  unavailable provider still leaves the other readable.
- Separate a provider that is absent from the deployment from one that is
  configured but unreachable, so a Hub without MASO states the fact quietly
  instead of raising a permanent alert nobody can act on.
- Carry the age of every reading, because Codex only refreshes its figures when
  a turn completes and a stale reading is otherwise indistinguishable.
- Say so when a manual refresh returns the same reading, and mark an ageing
  reading as a last known value: an allowance can also be reset out of band,
  which the reset time in an older reading cannot predict.

### fix(feishu): build Feishu HTTP clients without HTTPX parsing NO_PROXY

- Resolve the proxy for each Feishu endpoint before constructing the client, so
  IPv6 CIDR entries such as `fe80::/10` no longer raise `httpx.InvalidURL` while
  the Bot API, WebSocket discovery and OAuth sign-in clients are created.
- Move the `NO_PROXY` decision into one shared rule set used by both the native
  provider selector and Feishu, replacing a weaker duplicate that ignored `*`,
  per-entry ports and bracketed IPv6 addresses.
- Report the upstream Feishu code and support id when credential validation is
  rejected, and name access-control policy 21001 in the Bot pool UI instead of
  suggesting the operator retype a correct secret.

### ci: initialize browser paths after runner assignment

- Fix workflow rejection by setting browser installation and evidence paths
  through `GITHUB_ENV` in each browser job's first step, using `RUNNER_TEMP`.
- Preserve the existing runner-local paths, browser gates and artifact retention.

### fix(chat): avoid blocking provider requests on inconclusive probe timeouts

- In automatic network mode, preserve the existing subprocess environment when
  the effective route's short HEAD probe times out, allowing the real provider
  request to proceed without replaying the prompt.
- Warn with redacted probe results and use the short failure-cache TTL so route
  selection recovers promptly. Explicit routes and invalid configurations still
  fail as before.
- Preserve explicitly empty lowercase proxy settings when generating Claude
  launch settings, so an inherited uppercase proxy cannot be restored by mistake.

### feat(chat): accept image input in MASO conversations

- Enable image attachments, including image-only turns and queued drafts, through
  the existing Chat composer and durable preview history.
- Send original PNG, JPEG, GIF and WebP bytes through MASO's session-scoped HTTP
  chunk upload, then submit text and image references as one multimodal message.
- Reject unsupported or oversized images before remote work; allow safe retry
  after upload failure and fence transport cancellation before a delayed upload
  can deliver a turn.

### feat(dot): add Dot, a persistent personal agent

- Dot is a Claude Chat tab with git-backed memory: user, work, knowledge and
  concept cards, a focus list (max 7), work tracking, a daily journal and
  stored files, searched with an FTS5 index (CJK aware).
- Each turn gets a small, stable memory pack; sessions rotate by turn count,
  age, nightly tidy or request, so Dot starts fresh without forgetting.
- Dot delegates work as Hub Tasks with a precise brief; a watcher turns task
  results into result cards and inbox events and wakes Dot. A nightly tidy
  turn compresses the journal into cards and concepts.
- Header Dot button and panel (focus, work, memory, health), `/api/dot/*` and
  `claude-hub dot` CLI. Setup passes the provider env; failed turns are not
  journaled as answers. Voice is planned for later.
- Dot can watch Hub Tasks it did not start (`dot watch` / Work tab), checks
  every 60 s and alarms once when a task is stuck (default 2 h, `--stall-hours`).
- Dot's name and avatar (emoji or picture) can be changed from the panel or
  `claude-hub dot identity`. Phone layout: tab-bar launcher and full-screen panel.
- Dot wakes only on task events (no daily wake-up). Wake and tidy turns where
  nothing needs the user reply `[quiet]` and are hidden from the chat and
  journal.
- Brief, review, lesson loop: `done_when` is a checklist the worker answers
  item by item; a brief check holds vague briefs (`--confirm` overrides);
  `dot review` judges each returned task, and brief misses become fading
  lesson rules shown in later sessions. The Lessons tab shows them with the
  first-pass rate.
- Lessons never block a brief; the strongest 8 are in every session, so Dot
  sees them before sending. Votes and merges count old strength at its faded
  value, and a dropped lesson cannot be voted back. A `change` review cause
  stays out of the rate; a redo not blamed on the brief needs a note; `skip`
  clears a result Dot cannot judge. An ok later turned into a redo is not a
  first pass. Returned tasks that come back again, restart or re-run ask for
  a new verdict, and pending reviews always fit in the turn pack.

### fix(config): load the MASO service URL from backend startup settings

- Add `MASO_BASE_URL` to the existing Settings / `backend/.env` configuration,
  shared by startup diagnostics, preflight and new Chat admission.
- Preserve process and Chat URL overrides, explicit-target failures and saved
  Chat endpoints; document the actual service configuration file location.

### fix(chat): discover the actual local MASO endpoint

- Honor explicit `MASO_BASE_URL` and `MASO_PORT`; otherwise validate local
  instance registrations and the legacy endpoint, requiring one ready service.
- Report the actual URL at startup and recheck before creating a MASO Chat;
  preserve existing Chat endpoints and refuse ambiguous local instances.
- Add a read-only JSON probe for deployment/skill checks, bounded without
  scanning ports, starting services or invoking models.

### feat(chat): check MASO service availability before creation

- Probe MASO from the Hub host when selected; show an explicit warning and
  disable creation while checking or unavailable, with retry and preset recovery.
- Recheck the service before allocating a Chat and explain service loss in an
  existing Chat. Read-only checks have a bounded timeout and invoke no model.
- Preserve drafts and ignore stale readiness results after service changes or
  dialog closure; validate desktop/mobile behavior and failure recovery.

### fix(chat): fence MASO cancellation and persisted session identity

- Await MASO session exit and live resume before reuse, so a deferred aborted
  run cannot complete the next Hub turn; bound cancelled stream accumulators.
- Freeze the service endpoint across restart/model changes and reject working
  directory changes and unsupported Plan execution before remote work.
- Persist confirmation retirement on Stop and crash recovery, and reject stale
  answers instead of sending their JSON as a new prompt.
- Independently cross-review the HTTP contract and validate the real browser,
  isolated Hub backend and installed MASO chain.

### feat(chat): connect MASO models through the session HTTP API

- Add a MASO Chat provider with runtime model discovery and thinking variants,
  HTTP message delivery, SSE text/tool output, confirmations and session resume.
- Preserve Hub display history when MASO condenses its model context; complete
  turns only when the main agent ends, with offset-based stream deduplication.
- Fence cancelled streams, remove owned pending messages before abort, and retain
  uncertain HTTP delivery identity across restarts without retrying a prompt.
- Keep MASO on the local Chat surface and document its configuration and initial
  capability boundaries in [MASO HTTP Chat](docs/MASO.md).

### test(task): cover attachment creation recovery after the boundary extraction

- Exercise image paste, decoded previews and title-only Task creation through the
  real dialog; assert the saved attachment payload and request identity survive
  an uncertain response, close/reopen and an explicit retry without duplicate Tasks.
- Remove unused creation-only styles from the parent and unrelated copied
  selectors from the dialog, retaining shared rules and active responsive styles.
- Integrate main's local tool-version warning policy without relaxing Stage 3
  environment provenance, and record the fixed merge decisions.

### test(quality): verify environment provenance and review merge decisions

- Probe the actual backend interpreter, local editable source and tool-module
  provenance before verification; run Python tools through the checked module
  entry and refuse backend `.env` files without modifying them.
- Add explicit index checks before commit and committed-tree checks in local
  validation and CI, protecting machine-local pnpm settings and the portable
  production host default. No Git hook or configuration is installed.
- Add a fixed-object merge-decision record check. It identifies native conflicts
  and differences from Git's reconstructed tree; recorded reasons do not prove
  semantic correctness, and later commits require separate review.
- Expand the existing development workflow with ownership, small-change and
  maintainable-test guidance, backed by a focused best-practice research record.
- Make the HMR single-owner test count capture owners, wait for the second
  correlation to be consumed, and exercise a legitimate snapshot retry. HTTP
  fetch count alone could reject a correct single-owner recovery.

### fix(ui): preserve the extracted Task dialog's hover theme

- Apply main's contrast-safe primary-button hover fill to the extracted Task
  creation dialog. Extend the theme-role regression across discovered Vue sources
  so moving this control does not silently remove its hover checks.

### refactor(quality): make Task persistence scope and creation flow explicit

- Commit Task, report and Mailbox transactions through an explicit single-workspace
  entry; remove the hidden context variable that selected persistence scope. The
  full-state entry still writes the index and every workspace.
- Give TaskMailbox its own snapshot, restore, read-only call lookup and consumer
  wake. Snapshots keep missing entries distinct from empty ones, preserve internal
  event references, and stay detached from later changes.
- Keep the Task creation form, frozen requests and credential recovery in a
  parent-owned composable, with presentation and responsive styles in a dedicated
  dialog, preserving uncertain requests across closing and workspace switching.
- Share draft attachment handling, add mobile layout acceptance for the dialog and
  align the browser harness with the application's global styles.
- Record the current Task state/UI boundaries in the architecture guide. See the
  [stage-three record](docs/working-logs/2026-10-09-task-boundaries.md).
### feat(session): make working directories easy to pick and Codex history opt-in

- Show recent and open working directories in a scrollable list when the Create
  Session path field is opened, even when it contains a different prefilled path.
  Typed text filters by substring; local and remote server choices stay scoped.
- Start the Codex Session section collapsed. Fetch local Codex sessions only
  when opened, and reuse the loaded list when the section is reopened.
- Cover mouse, keyboard, lazy loading and mobile reachability in the Chat
  browser scenario. See the [session creation UI notes](docs/working-logs/2026-10-13-session-create-choices.md).

### fix(chat): ignore unowned provider status after a completed turn

- Keep text-bearing TraeX/Codex status notices without a turn ID out of the
  Chat timeline. An idle warning previously created an unfinished phantom turn,
  changing Send to Queue while Stop had no real turn to cancel.
- Preserve statuses attached to an active turn and legacy null-turn behavior for
  one-shot providers. Cover the completed-turn warning in reducer and Chat
  composer browser checks.
- See the [unowned warning incident notes](docs/working-logs/2026-10-13-chat-unowned-warning.md).

### style(chat): clarify unread completed sessions

- Replace the subtle sheen inside an idle light with a legible 8px completion
  badge in the Chat sidebar. Its solid success fill and compact checkmark retain
  the normal status-light footprint, while a larger pulse makes unread results
  noticeable without enlarging the badge itself.
- Keep a static checkmark and outline when reduced motion is requested, and
  expose the state as `Completed, unread` to assistive technology and tooltips.
- See the [unread completion indicator notes](docs/working-logs/2026-10-13-unread-completion-indicator.md).

### fix(verify): allow local checks with a noncanonical toolchain

- Warn and continue on local uv, Python, Node or pnpm version drift so standard
  checks can still provide feedback; CI, explicit strict mode and browser-mocks
  keep exact pins.
- Continue to fail for missing tools or dependencies and for check failures.

### fix(feishu): route mentioned group topics to the paired Chat

- Accept group and topic message events only when the event's mention identity
  exactly matches the receiving Bot, while keeping the existing private-chat
  pairing as the authorization source. Group messages cannot create or replace
  a binding and unmatched Bot events stay silent.
- Preserve topic identity through dispatch, keep messages from different topics
  out of the same coalesced batch and follow-up context, strip only the
  receiving Bot's complete mention token from plain and rich input, and reply
  inside the originating topic.
- Bound each continuously active tab queue to its 64 most recently dispatched
  Feishu contexts, preventing topic history from growing indefinitely while
  preserving follow-up classification for recently active private chats and
  topics.
- Persist each Bot's Feishu `open_id` from the official profile endpoint so
  older Bot records can refresh identity lazily before their first group event.
- See the [Feishu topic mention notes](docs/working-logs/2026-10-13-feishu-topic-mentions.md).

### style(feishu): redraw connection controls with the Feishu bird silhouette

- Replace the separate chain and stacked-chevron glyphs with one local,
  monochrome outline SVG traced from the current Feishu bird silhouette.
- Reuse the same component in the pane entry and connection-panel heading so
  their geometry cannot drift while status dots and Bot avatars keep their
  existing behavior.

### fix(feishu): load Bot avatars under production COEP

- Request trusted HTTPS Bot avatars with anonymous CORS mode so Feishu CDN
  images remain loadable while the Chat page enforces `COEP: require-corp`.
- Cover the CORS image contract in both the Bot-card and message-provenance
  browser scenarios.

### style(feishu): separate the connection, brand and Bot identity icons

- Restore the pane's original link glyph as the Feishu connection entry, and
  replace the blurry embedded fallback bitmap with a theme-aware outline SVG
  in the connection panel and unbound message provenance.
- Show the matched Bot's current Feishu avatar on a bound connection card and
  on Feishu message provenance. Historical messages match by exact App ID,
  refresh when the Bot pool arrives, and fall back to the outline mark without
  borrowing an unrelated Chat's Bot identity.
- Scope failed avatar loads to the full message or Chat/Bot identity, so a bad
  URL cannot hide another Bot's retry.
- See the [Feishu icon identity notes](docs/working-logs/2026-10-12-feishu-icon-identity.md).

### fix(tabs): stop archived sessions from exhausting the tab limit

- The `max_total_tabs` backstop (default 200) now counts only live sessions.
  Archived sessions have already released their ttyd port, process and tmux
  session, but they used to count, so 170 archived plus 30 live Chats blocked
  every new Chat, duplicate and fork.
- Unarchiving checks the same limit before restoring, so live sessions still
  never exceed it; a rejected unarchive leaves the session archived.
- Duplicate returns 429 with the reason instead of a bare 500, unarchive
  returns 429 at the limit, and the create, duplicate, fork and unarchive
  toasts show the server's reason rather than only "Failed to duplicate tab".

### test(ui): enforce the three unrun scenarios and guide new gates

- Convert `browser_chat_queue_activation.py`, `browser_chat_goal_steer.py`
  and `browser_chat_image_quality.py` to the shared `run_browser_main`
  lifecycle and register them. Each drove its own browser and produced no
  lifecycle evidence, so the gate owner could not run them; all three had
  sat unexecuted, and one failed the first time it was ever run. The gate
  now covers nine scenarios.
- Make registry drift a startup failure: the owner compares the discovered
  scenario files against `RUNNERS` and refuses to start when they disagree,
  naming the files. A scenario added and forgotten can no longer go unrun.
- Document when user-visible work warrants a browser gate and when it does
  not, how to write an assertion that survives refactoring, and why a gate
  must be seen to fail once before it is trusted. Linked from the entry
  guide and the agent workflow.

### test(chat): gate the Chat composer and align merged acceptance checks

- Add a sixth browser scenario covering the Chat composer: send and clear,
  local queueing while a turn is live, Stop draining the queue, a failed send
  keeping the user's text, retry under a new client turn id, and mobile
  reachability of both controls.
- Probe the browser the tests actually use when deciding whether to skip the
  terminal HMR module. Probing Playwright's default cache skipped the whole
  module where an explicitly selected browser was available, which the
  no-skip `terminal-hmr` target then failed.
- Discover browser scenarios for the format target instead of listing them,
  so a newly added scenario can no longer escape the formatter.
- Drop the Chat-only `right: 56px` offset: the name pill and the Feishu
  control now share one flex row, which prevents the overlap structurally.
- Restore the full secret request-body assertion and update the provenance
  mock to the WebSocket contract (`connection_status`).
### feat(scheduling): env preset for session-creating scheduled tasks

- `new_session` / `hub_task` schedules accept an `env_preset` (built-in or
  saved custom preset id/name) used to launch the worker session, instead of
  always inheriting the agent type's built-in default launch environment.
- Presets are resolved at create/update time, so an unknown or malformed
  preset fails the request immediately rather than breaking every fire.
- `claude-hub schedule create/update --env-preset` exposes the option and the
  Scheduled Tasks panel gains an Env preset picker for the two session kinds.
- Fixes recurring `hub_task` schedules (e.g. the QFO4ALL 512890 daily push)
  that could only ever spawn workers on the expired Volcengine Coding Plan
  default endpoint and failed every run with provider 400 errors.

### fix(feishu): preserve rich inbound messages and Bot identity

- Fetch each Bot's Feishu-managed name and HTTPS avatar during credential
  validation, persist them with the pool, and stamp them into immutable turn
  provenance so Chat history shows the Bot identity that received the message.
- Accept Feishu rich-text `post` events alongside plain text, convert supported
  text, links, mentions, code blocks and separators to bounded Markdown, and
  deliver embedded images to image-capable Chat providers as native attachments.
- Keep mixed messages responsive when one image cannot be downloaded or a
  coalesced burst exceeds the shared attachment budget: retain the text and
  image placeholders instead of dropping the whole turn.
- Persist Feishu image originals as timeline previews only when they fit the
  existing 8 MiB and 8192px cache boundary, so safe images render in Web Chat
  while oversized images still reach the model without being cached.
- Show the Feishu brand mark before pairing and the Feishu-managed Bot avatar
  after pairing, with the same brand fallback on historical source badges. A
  failed avatar is scoped to that Chat, Bot and URL, so switching Chats retries
  another Bot even when Feishu serves both profiles from the same URL.
- Let Feishu dispatches follow the real Chat turn to completion instead of
  cancelling a still-running turn after 300 seconds and replying with a false
  processing failure. Explicit finite bridge deadlines remain available to
  bounded internal callers and tests. If durable terminal persistence fails,
  a process-local completion signal now releases the Feishu FIFO with a real
  error instead of waiting forever. A model request that needs a structured
  Web Chat approval or answer is stopped with an explicit Feishu reply rather
  than permanently holding that FIFO. That reply is sent only after the exact
  provider turn confirms teardown; blocking approvals cannot be dropped from
  a saturated completion queue, failed terminal writes do not notify durable
  observers, and failed/cancelled subscriber startup rolls back its queue. The
  approval teardown also keeps waiting through the provider's interrupt grace
  so Codex/TraeX can finish their kill/restart fallback before the FIFO is
  released; only bounded process shutdown retains the outer cancellation cap.
- See the [Feishu rich ingress notes](docs/working-logs/2026-10-12-feishu-rich-ingress.md).
- See the [Feishu preview and long-turn notes](docs/working-logs/2026-10-12-feishu-preview-identity-and-long-turns.md).

### fix(chat): keep sent images at full quality in a 1 GiB LRU and show Cursor sub-agent reports

- A sent image is now shown from its original when it fits 8 MiB and an
  8192px edge, instead of a 1024px JPEG squeezed into 512 KiB. Larger images
  are scaled to fit and re-encoded as PNG, or high-quality WebP/JPEG when PNG
  is too big. The provider still receives the original, and the request
  carries it once. The local cache now holds these originals.
- The Chat image cache evicts least recently used images first (reads refresh
  recency at most hourly) within one 1 GiB pool by default, instead of
  creation-order FIFO in 64 MiB per Chat and 512 MiB overall.
- Cursor `Task` cards show the sub-agent type again (Cursor now sends it as
  `{explore: {}}`) and the child's report from its completion record. The
  Cursor CLI does not stream a sub-agent's own steps, so those still do not
  appear live.
- See the [image quality and Cursor sub-agent notes](docs/working-logs/2026-10-12-chat-image-quality-and-cursor-subagent.md).

### fix(task): calm create recovery and keep reporter keys findable

- **Add Task** no longer shows the recovery message during a normal create.
  An unconfirmed request gets a titled notice, **Retry saved request**, and a
  separate **Discard and start over** button.
- `task register` and initiator `task handoff` store the reporter key at
  `~/.claude_hub/reporter-keys/<task-id>.key` when no key file is given;
  `task progress` finds it by Task ID and `task context` shows the path, so a
  later thread can still report completion. A retry that reuses a key keeps it
  even when the Hub rejects the retry, because an earlier attempt may have
  bound it.

### fix(goal): steer running Goals and resume after question answers

- ⌘/Ctrl+Enter (or **Steer**) during an active Goal becomes the next Goal turn:
  the running Goal turn is replaced and the agent addresses the message first
  while keeping the objective. Enter queues the draft until the Goal stops.
- Claude/Cursor question answers and replies to a blocked Goal continue the
  Goal instead of pausing it; answered cards close immediately.
- Resume while an ordinary Chat turn runs no longer fails with 409; the Goal
  resumes when that turn finishes.
- Ordinary replies in a Chat that had a Goal no longer show the trailing
  checkpoint JSON and status block; protocol examples elsewhere in a reply
  stay intact.

### perf(mobile): hold working-session light while the drawer is shut or dragged

- The working-row beam and stars animate on the main thread every frame, and a
  closed mobile drawer is only `visibility: hidden`, so they kept running
  behind every page. They now pause, frozen on their current frame, until the
  drawer is open and at rest, and pause again while a drag follows the finger.
- Measured at 4x CPU throttle with four working Chats: a closed drawer now
  costs 1ms of main thread per second instead of 148ms, and each drag move
  6.6ms instead of 20.3ms (4.5ms with no light at all). Desktop is unchanged.
- See the [mobile drawer polish notes](docs/working-logs/2026-10-12-mobile-drawer-polish.md).

### fix(chat): keep Stop and Queue on one composer line on phones

- The composer tools no longer take part in the toolbar's wrap decision, so
  Stop and Send/Queue stay side by side; on narrow screens the model label
  truncates (the full name stays in its menu) instead of pushing Queue onto
  another line. Verified at 320, 360, and 440px wide; desktop is unchanged.
- Stop now matches the Send/Queue button's 34px height and corner radius.

### fix(sidebar): fold the Pinned section and stop it covering the mobile drawer

- Tapping the Pinned header now folds or unfolds the pinned Chats, with the
  same chevron, count, and active-row retention as workspace headers; a search
  still shows every matching pin.
- In the mobile drawer the Pinned section scrolls with the list. On a
  phone-height screen its sticky 40vh block covered the workspace header and
  the active Chat scrolled beneath it. Desktop keeps the sticky section.

### feat(mobile): open the Chat drawer with a swipe anywhere on the main view

- A clearly rightward single-finger swipe anywhere on the mobile main column
  now follows the finger and opens the Chat drawer with the existing commit
  rules. It needs 12px of travel and a 1.5:1 horizontal bias, so taps,
  vertical scrolling, diagonal drags and leftward swipes stay with the content.
- Editable fields, horizontal scrollers that can still scroll back, the
  terminal key bar, and TabBar dialogs keep their own gestures. Terminal panes
  run inside an iframe, so they keep opening the drawer from the left edge band.

### style(theme): raise text contrast and Chat reading size

- Brighten the Dark text ladder to Maso's reading level: body text moves from
  `#c7c7cc` to `#ececef` (10.5:1 to 15.1:1 on the main plane), with the muted,
  soft, and subtle roles raised in the same order.
- Lift the faintest text role in both themes above WCAG AA (4.5:1) on the main,
  sidebar, and surface planes; Light body text was already at 14.8:1.
- Render Chat user and assistant messages at 14px with a 1.65 line height,
  measured against Maso's body text, while dense Workspace panels keep 12px
  compact Markdown.
- Follow Maso's sidebar hierarchy: workspace headers use body text, unselected
  sessions use the muted role (7.6:1 in Dark) and brighten on hover, and the
  selected session keeps its selected text color with a semibold name.

### style(chat): refine session actions and Maso-inspired themes

- Add a destructive **Delete** action to the shared session menu with a focused
  confirmation dialog, failure-safe state, and cleanup of stale pinned ids.
- Remove **Move up** / **Move down** and their keyboard shortcut from the Chat
  sidebar while preserving its direct pointer-drag reordering interaction.
- Rebuild Dark around Maso's carbon surface ladder and current main-branch blue,
  pair Light with a muted clay-orange accent, and keep selected, focus, and
  primary-action roles separate with accessible contrast.
- Theme user-message bubbles alongside the surrounding Dark and Light chrome
  instead of retaining a hard-coded blue fill in Light mode.
- Match Maso's sidebar/main surface split (`#1c1c1c` / `#181818` in Dark and
  `#f5f5f5` / white in Light) without repainting unrelated application surfaces.
- Replace the blue completion ripple around idle session dots with a restrained
  sheen contained inside the existing status light.
- Mark only genuinely working Chat sessions with a Maso-style light pulse that
  orbits the row border and fades smoothly at both ends, while dim stars inside
  the row brighten as it passes; working rows no longer gain a lit outline.
- Give Chat rows and workspace groups more breathing room, allow dragging a
  workspace header to persist the whole directory block without reordering
  pinned Chats, and keep Terminal Status workspace groups in the same order as
  the Chat sidebar.
- Persist Chat pins in the Hub runtime instead of per-origin browser storage,
  using per-user atomic updates so browsers and devices share one state without
  lost updates. Valid legacy local pins migrate once and are then removed.
- See the [Chat session menu and theme notes](docs/working-logs/2026-10-10-chat-menu-codex-theme.md).

### fix(chat): activate queued conversations before sending

- Keep only Chats with an actionable local queue observing their hidden turn,
  so the queue receives the authoritative completion edge without leaving every
  cached Chat stream connected.
- When that turn finishes, restore the queue's owning pane and Chat, wait for
  its structured stream to become active and live, then send the next message
  exactly once instead of leaving it on `Waiting for response…`.
- Serialize simultaneous hidden-Chat completions and protect queued component
  instances from cache eviction or pane-layout removal until their foreground
  send attempt retires; migrate queue ownership when a cached Chat moves panes,
  including while its automatic send is awaiting acknowledgement, without
  allowing an old send to retire a same-Chat request recreated after archive.
- Keep the full Chat `KeepAlive` cache bounded by storing only queued drafts in
  Pinia and using a minimal hidden completion observer, and retire invalid
  activation owners when a Chat is removed or cannot send without dropping a
  ready observer request when its full cached pane is evicted.
- Bound automatic queued POSTs so an unacknowledged request enters the existing
  delivery-uncertain recovery path instead of monopolizing the activation FIFO.
- Release hidden streams for empty or delivery-uncertain queues, preserving the
  existing explicit-resend recovery boundary. See the
  [queued Chat activation notes](docs/working-logs/2026-10-11-chat-queue-activation.md).

### fix(chat): match Claude model options to each tab environment

- Build the Claude Chat model picker from the selected tab's
  `ANTHROPIC_MODEL` and default Opus, Sonnet, and Haiku model variables,
  preserving first-seen order and removing duplicate ids.
- Keep the curated Claude catalog only when the tab does not configure any
  model ids, so custom gateways no longer show stale, incompatible choices.
- Refresh capabilities in place after a model change, without restarting the
  timeline stream, so the open picker immediately reflects the updated env.
- See the [Claude model picker notes](docs/working-logs/2026-10-10-claude-model-picker-env.md).

### fix(logging): bound backend log retention

- Rotate `~/.claude_hub/logs/backend.log` at 10 MiB with five backups by
  default, with environment overrides for deployments that need a different
  retention budget.
- Stop writing complete tab ID and name collections at INFO level for every
  `list_tabs` poll. On a local Hub with about 200 saved tabs, those two messages
  accounted for 98.8% of a recent 10,000-line sample and drove roughly 29 KB/s
  of log writes.
- See the [backend log growth notes](docs/working-logs/2026-10-10-backend-log-growth.md).

### fix(test): stop the backend suite idling through agent-prompt waits

- Bootstrap waits up to 25s for a real agent TUI prompt. Fake terminals never
  print one, so every agent creation spent the full budget idling: a single
  test creating two agents cost 50s, and ~20 such tests dominated the suite.
  Shorten the budget for tests only; the wait loop, its readiness check and
  its fail-closed handling of the Codex update dialog are unchanged.
- The default backend scope now finishes in about 5 minutes instead of 24.
- Put the isolated HMR backend inside its cleanup scope as soon as it starts,
  so a failing Vite startup can no longer leave it running and holding a port.
- Skip the HMR suite when Playwright cannot launch a browser instead of
  failing collection. The backend CI job installs tmux and ttyd but no
  browsers, so this one test turned an otherwise green run red.
- Scale the two fixed 10s restart deadlines by the E2E timeout factor and
  print the measured time, so a loaded runner no longer fails them outright.

### feat(feishu): make Bot conversations responsive and richly formatted

- Prewarm the Feishu SDK once per backend process, time connection stages without
  exposing credentials, and keep the Bot settings view refreshed while a connection
  is starting or retrying.
- Coalesce same-Chat messages received within a one-second quiet window (with a
  five-second maximum wait) into one ordered model request. Messages arriving
  after a turn starts become one follow-up batch instead of interrupting the
  active turn; bounded backpressure and per-message deduplication remain intact.
- Show a best-effort received reaction while a message is being coalesced or
  queued, then a typing reaction when its batch starts, without letting reaction
  network latency delay native model dispatch; repeated shutdown cancellation
  still waits for the bounded reaction cleanup it owns.
- Anchor a combined response to the newest message in its batch, and only label
  later input as a follow-up after an earlier Feishu turn passed Chat admission.
- Deliver assistant Markdown as Feishu rich-text posts with code-block support and
  versioned provider guidance, while preserving historical `feishu-v1` turns and
  preventing model-authored mention tags from notifying users implicitly.
- Bound backend file logs with rotation and stop INFO-level tab-list dumps from
  obscuring connection diagnostics. See the
  [Feishu interaction v2 notes](docs/working-logs/2026-10-10-feishu-interaction-v2.md).

### feat(runtime): rebuild frontend during supervised restart

- Make the production menu restart run the committed frontend build after
  backend dependency synchronization and before interrupting the current
  backend.
- Build into a launcher-owned staging directory and promote only a complete
  asset tree, keeping the current backend and SPA available when preparation
  fails or times out.
- Rename the action to **Build and restart** and explain its preparation and
  interruption phases in the confirmation dialog. See the
  [frontend-aware restart notes](docs/working-logs/2026-10-09-frontend-aware-restart.md).

### fix(test): make the terminal replay E2E suite pass deterministically

- Pin the tmux pane and the browser terminal to the same width before
  producing or reading history. ttyd resizes the pane to each client, and
  tmux re-wraps existing lines on resize, so a capture taken at 80 columns
  could never match a buffer rendered at 156 — a mismatch no timeout could
  resolve.
- Stop requesting `/bin/zsh` for the four agent-TUI tabs. It is installed
  neither on CI runners nor on a stock developer machine, so those tests
  failed before reaching their assertions.
- Add an explicit `terminal-replay` verification target so the suite can be
  run locally; it was previously excluded from every local entrypoint and
  could only fail in CI.
- The suite now passes at `CLAUDE_HUB_E2E_TIMEOUT_SCALE=1`, so the CI job
  gates `main` again instead of being permanently non-blocking.

### feat(feishu): receive Bot events over WebSocket long connections

- Fix connection reconciliation so pairing and other business-state revisions
  no longer invalidate unchanged transports, and bound/drain accepted message
  routes during final backend shutdown with retry-safe dedup release that
  preserves claims for completed, superseded, or unknown Chat turns.
- Replace public HTTP event callbacks with one supervised Feishu WebSocket
  connection per enabled Bot, with bounded endpoint discovery and reconciliation
  on startup and after pool changes.
- Reduce Bot credentials and management forms to name, App ID, and App Secret;
  expose connected, connecting, failed, and stopped states in the existing UI.
- Remove callback URLs, Verification Token, Encrypt Key, and the callback-only
  public URL resolver. Read version 2 pool files safely, then rewrite them as
  version 3 without retired callback secrets on the next mutation.
- Preserve pairing, admission checks, deduplication, Chat routing, and outbound
  replies. See the [WebSocket migration notes](docs/working-logs/2026-10-09-feishu-websocket.md).

### style(feishu): align Chat header controls

- Place the Chat-scoped Feishu status action in the existing pane chrome beside
  the session-name pill instead of positioning both controls over the same
  top-right coordinates.
- Give the name and Feishu controls one 24 px geometry and the same raised pill
  surface, border, radius, shadow, spacing, and vertical alignment. Preserve the
  accessible connection state and the existing pairing popover.
- Pin the parallel layout with real-component desktop/mobile geometry checks.
  See the [header control validation notes](docs/working-logs/2026-10-09-feishu-header-controls.md).

### test(ui): add isolated behavioral acceptance and fix Chat control overlap

- Run five real Vue/Pinia browser scenarios through a shared local/CI entrypoint,
  with mocked APIs, explicit browser selection and recorded resource cleanup.
- Check Task retry/credential recovery, native child lifecycle display, current
  Bot-pool contracts and message provenance after binding changes.
- Give isolated terminal HMR its own blocking target/CI job; require actual
  nonempty, zero-skip JUnit results. Record default/focused scope and explicit
  E2E timing scale, and pin recovery stand-ins to the test interpreter.
- Keep subagent controls consistently English. Separate the Chat name from its
  Feishu button and keep long mobile first-message text clear of both controls.
- Define [UI acceptance](docs/UI_ACCEPTANCE.md), including language, interaction,
  layout and evidence requirements. See the [stage-two record](docs/working-logs/2026-10-09-ui-acceptance.md).

### fix(quality): make validation reproducible and preserve Task attachments

- Share local and CI checks through `scripts/verify.sh`, with declared tool
  versions, independent typing/test/build results, and mypy checks that include
  backend tests.
- Use the Pydantic type plugin and correct test fixtures without excluding tests
  or relaxing constructor checks. Keep test runtimes separate from user state.
- Validate Task edits before changing files; preserve records and existing images
  on failed commits, and keep both file sets when the commit result is unknown.
  Run external actions and old-image cleanup only after confirmed commit.
- Serialize terminal deletion, archiving and runtime recovery per tab. Recheck
  the current record after waiting so late requests cannot restart a deleted or
  archived terminal; keep failed teardown records available for retry.
- Correct worktree, validation, cleanup and native Chat guidance. See the
  [staged quality program](docs/working-logs/2026-10-09-quality-program.md).

### fix(runtime): synchronize backend dependencies before supervised restart

- Run the committed backend lockfile sync while the current backend remains
  healthy, then replace the child only after synchronization succeeds.
- Keep the existing backend online and surface an actionable failed operation
  when dependency synchronization fails or exceeds its bounded timeout.
- Use locked, inexact synchronization so a menu restart cannot rewrite the
  lockfile or remove unrelated tools from the environment. See the
  [dependency-safe restart notes](docs/working-logs/2026-10-09-restart-dependency-sync.md).

### style(feishu): align Bot controls with the Hub interface

- Replace the persistent Chat-side Feishu status block with a compact
  top-right icon and state dot; keep pairing controls in a focused popover.
- Rework Feishu Bot management into a responsive sidebar/detail dialog using
  the shared Hub controls, tokens, status chips, empty states, and danger zone.
- Extend real-component browser coverage for desktop/mobile geometry, including
  the top-right entry and bounded horizontal Bot navigation. See the
  [UI polish validation notes](docs/working-logs/2026-10-09-feishu-ui-polish.md).

### refactor(chat): use descriptive runtime instruction markers

- Send Hub guidance inside `<claude_hub_instructions>` tags with a plain-language
  introduction instead of exposing the internal `HUB_RUNTIME_V1` label.
- Continue reading old markers in provider history, using the shared stripping
  path for timeline normalization and edit/fork matching. Keep unmatched blocks
  untouched and remove only the earliest supported block per call.
- See the [compatibility and verification notes](docs/working-logs/2026-10-08-runtime-instruction-markers.md).

### refactor(agents): condense guidance and clarify optional progress tracking

- Condense the combined Chat runtime guidance without changing transport
  injection, Task permissions, dispatch, or scheduling.
- Suggest a progress-tracking subagent for complex, long-running work when its
  coordination benefit warrants the overhead. Keep one Task and an explicit
  reporting role; the owner remains responsible for decisions and delivery.
- Require explicit reporting access, preserve completion/release boundaries,
  and discourage repeated model wakeups or reports without new evidence.
- See the [guidance and validation notes](docs/working-logs/2026-10-08-concise-runtime-guidance.md).

### refactor(tasks): remove the unpublished ChatWork layer

- Remove ChatWork routes, Chat cards, polling/notifications, dedicated models,
  capability flags, and scheduler/report/cleanup hooks rather than shipping a
  read-only compatibility layer for an unpublished feature.
- Keep unified WorkspaceTask execution ownership and all ordinary ScheduledTask
  modes, including scheduled Chat recovery and independent feedback automation.
- Remove the old ChatWork-only live harness and its unused process guard; retain
  production provider-network and terminal isolation tests.
- See the [cleanup scope and verification](docs/working-logs/2026-10-08-remove-chatwork.md).

### feat(workspace): integrate unified Task ownership and recovery controls

- Show one Task record with separate source and execution responsibility. Keep
  Workspace-managed controls off initiator-managed records and retain explicit,
  same-ID progress and handoff operations.
- Persist modern create/progress/handoff requests before sending. Separate
  confirmed writes from refresh or local credential-save failures; stale views
  cannot clear another Task's pending request or reporter credential.
- Distinguish capability loading/errors from an explicitly unsupported server.
  Never silently drop request idempotency during a slow capability read.
- Add real-component browser and Pinia regression coverage for unified Tasks.

### feat(tasks): separate Task registration from execution responsibility

- Keep one WorkspaceTask record for initiator-managed and Workspace-managed
  work. Registration, sparse progress reports, and explicit handoff do not start
  workers, reviewers, or cleanup implicitly.
- Add scoped reporter credentials, execution epochs, revision checks, and
  idempotent operations. Handoff preserves the Task ID and history; initiators
  must explicitly release execution before Workspace control can take over.
- Record matching runtime activity without treating a completed turn or plan as
  completion of the whole Task. Expose read-only Chat context and concise,
  capability-aware CLI guidance.
- Use unified Task registration and reporting instead of a separate ChatWork
  lifecycle. The unpublished compatibility layer has been removed.
- Add offline ownership, recovery, CLI, and managed-execution compatibility
  regressions. See the [Task/CLI validation](docs/working-logs/2026-10-07-agent-workflow-v2.md)
  and [integrated UI/Bot notes](docs/working-logs/2026-10-07-bot-pool-and-task-ui.md).

### feat(chat): group native subagents within each parent turn

- Replace repeated native spawn/thread cards with one collapsible region per
  parent turn, using full provider thread IDs to keep distinct children apart.
- Separate dispatch outcomes, observed child lifecycle, and child errors. Keep
  failed regions visible when historical process details are folded.
- Reject late child events without an active parent turn and ignore unsupported
  empty events without creating phantom regions or changing the parent lifecycle.
- Preserve original child prompts, tool results, and reports on expansion, with
  desktop/mobile mocked browser coverage. See the
  [implementation and validation notes](docs/working-logs/2026-10-07-native-subagent-region.md).

### feat(feishu): replace single-Bot settings with a shared Bot pool

- Manage instance-shared Bots under existing Hub access control, without a
  separate Bot-administrator role. Bind one Bot to one Chat through explicit
  two-step pairing; never silently take over an occupied Bot or Chat.
- Keep credentials write-only, environment credentials read-only, and App IDs
  immutable. Use draft revisions, binding generations, and tombstones for safe
  changes and migration; retire the old configuration/binding routes with 410.
- Recheck callback admission after asynchronous waits. Reject first-delivered
  messages created before the current binding, and never replay an old message
  into a new Chat. Keep bounded per-Bot reply gates and persistent deduplication.
- Fix UI races between shared pool reads, pairing polling, credential edits,
  clipboard results, and closed components. Preserve per-message source history.
- Document migration, API contracts, validation, and live-acceptance boundaries
  in the [Bot pool and Task UI guide](docs/working-logs/2026-10-07-bot-pool-and-task-ui.md).

### feat(feishu): preserve per-message source in shared Chat sessions

- Record server-authored Web or Feishu origins on accepted Chat turns. Feishu
  source badges survive history replay and binding changes; ordinary Web and
  unknown legacy messages retain their existing appearance.
- Keep provider-visible source context separate from the displayed message and
  preserve edit-resend compatibility with an immutable Feishu text format.
- Reply to the original Feishu message, rechecking binding authorization before
  delivery. Busy or pending-question input is rejected without claiming the
  binding expired; shared input queuing remains a separate stage.
- Keep HTTP error bodies compatible while adding stable busy/source reason
  headers. Unknown Chat conflicts no longer advise unnecessary rebinding, and
  failed subscriptions are handled before dispatch.
- Add regression and fully mocked desktop/mobile browser coverage. Real Bot
  authorization and end-to-end provider validation remain outside this evidence.

### fix(runtime): speed up supervised restart and drain long-lived connections

- Bound Uvicorn connection draining to three seconds so open Chat streams do
  not consume the launcher's 30-second fallback and bypass application cleanup.
- Stop scheduled dispatch before draining providers, flush independent stream
  owners concurrently, and release ttyd children in parallel while preserving
  tmux sessions. Add launcher shutdown/readiness timing logs.
- Reuse one fresh Codex history snapshot for startup backfill; skip cold-launch
  scans and repeated tmux environment refreshes during hot reattachment.

### fix(chat): render local Markdown images through the tab image reader

- Route local Markdown image paths through the authenticated tab-scoped image
  endpoint, including screenshots under the OS temporary directory explicitly
  quoted by that tab's assistant. Preserve cwd, image-type, and size limits;
  prompts, tool output, and other tabs cannot grant access to temporary files.
- Keep images within the chat width on mobile and show a restrained alt-text
  placeholder for missing local/provider images instead of a broken-image icon.

### feat(ui): consolidate extensions and add supervised service restart

- Add matching clock, globe, and restart icons to the expanded desktop and
  mobile extension menus, with aligned labels and consistent spacing.
- Desktop now groups Scheduled tasks, network access, and Restart service in
  one three-dot menu. Mobile reuses the existing Terminal and Workspace menus.
  Header controls share the same height and center line.
- Production `start.sh` now keeps an independent launcher alive across backend
  restarts. The UI confirms interruption of active work, waits through the
  outage, and checks the new backend identity before reporting recovery.
- Requests are serialized and idempotent. Unsupervised/dev servers disable
  restart; failed or unconfirmed restarts are never automatically resubmitted.

### fix(chat): keep native subagent completion from ending the parent turn

- Codex/TraeX child turn starts and completions no longer open or finish the
  parent Chat turn. Child failures remain visible within their own timeline;
  child usage and Goal notifications cannot overwrite parent control state.
- Parent final answers and Goal checkpoints exclude child text. A child's
  completion only finalizes its own reasoning and does not delete the
  parent's in-flight image files.
- Fixes long multi-agent tasks appearing to stop early while the parent keeps
  running and its remaining tools, text and final answer are discarded.

### feat(chat): harden Codex reliability and select provider routes per subprocess

- Native provider startup now preserves terminal proxy isolation, selects a
  direct or configured-proxy route without mutating the Hub environment, and
  emits one credential-free structured route record for deployment checks.
- Codex interruption, late-event handling, tab startup rollback, CLI failure
  semantics, and Chat send/queue/recovery behavior now fail safely across
  cancellation, disconnect, and retry boundaries.

### feat(chat): share execution guidance and bounded feedback

- Share a small execution policy between Chat and Task prompts: direct work,
  available native subagents, and Hub delegation are separate from whether
  work needs a durable Task. Existing review modes remain available.
- Reload schedules after acquiring the dispatch lock and skip records deleted
  during cleanup, so Pause/Stop/deletion cannot launch stale work or restore
  deleted tasks.
- Accept explicit server-authored Web and Feishu origins as human correction
  evidence without coupling feedback capture to provider text-format metadata.
  Machine and malformed origins remain excluded. Use the persisted sanitized
  summary for evidence; the redactor's always-set flag no longer excludes every
  production message.
- Automatically consider fresh feedback in quiet windows with a persistent
  cursor, bounded reads/context, cooldown and user controls. Reuse existing
  staged summarization, exclude internal tasks, and record explicit Chat
  corrections only against exact persisted user-message evidence. Empty or
  unrelated lesson queries now return no injected lesson index.

### chore(worktrees): add a conservative read-only inventory

- `scripts/worktree_inventory.py --repo <path>` reports registered worktrees
  under the canonical root, preserving dirty, untracked, ignored, unmerged,
  occupied, locked, prunable, outside-root and unknown cases. JSON and compact
  output include reasons, timestamps and time budgets; only matched process IDs
  are exposed. The tool never removes files, branches, sessions or registrations.

### feat(workspace): explicit task prerequisites and recoverable state snapshots

- Persist and validate independent task dependency edges; gate starts, resumes,
  queued dispatch and crash recovery on prerequisite completion, and protect
  referenced tasks from deletion. Async worker preparation and recovery preserve
  concurrent task edits so they cannot erase a prerequisite before dispatch.
  CLI supports repeatable `--depends-on` and
  explicit dependency clearing.
- Derive bounded recovery snapshots from committed state bytes, with source
  hashes, goal/progress/evidence excerpts, blockers and recovery guidance.
  Cache write failures cannot undo a committed update; cold startup repairs
  stale or missing snapshots. See `docs/TASK_GRAPH.md`.

### fix(agents): align bounded delegation, context recovery and review evidence

- Map the existing system into intent/context/execution/verification/governance;
  keep root instructions short and link detailed workflow and task navigation.
- Let simple autonomous work execute directly while preserving the independent
  Hub evaluator; scope delegation by dependencies, ownership and evidence rather
  than fixed agent counts or model tiers.
- Preserve the chosen strategy on recovery, read back persisted reports before
  retrying, and require reproducible reviewer/subagent handoff evidence.
- Fix extra closing braces in generated worker/subagent/reviewer report JSON examples.
- Isolate prompt measurement before backend imports and verify checkout provenance.

### fix(workspace): bind reviews to the worker checkout and retain feedback evidence

- Local reviewers are reused only in the worker's execution directory, including
  equivalent symlink paths; sharing a repository no longer permits reviewing a
  different worktree. Remote placement and legacy root-directory sessions retain
  their existing semantics.
- Feedback summaries retain bounded failed-report excerpts with source report IDs.
  Automatic lesson creation verifies every cited task record in the workspace
  before granting multi-task confidence. Manual confirmation and old digest loading
  remain supported; lesson guidance distinguishes iteration counts from causal evidence.

### feat(feishu): bind one Bot conversation to an existing Hub Chat tab

- Added strict real-session APIs for generating single-use binding codes,
  reading the caller's binding, and unbinding it. The server validates the
  existing local direct Chat tab and optional Workspace association; callback
  senders cannot choose a cwd, shell, session, or target.
- Added official encrypted callback handling with raw-body signature validation,
  AES-256-CBC decryption through `cryptography`, PKCS7 validation, request/event
  replay windows, and persistent `message_id` deduplication. Plaintext mode is
  supported only when no Encrypt Key is configured and is explicitly unsigned;
  oversized streamed bodies fail before buffering beyond the limit.
- Binding authorization is rechecked against the current OAuth allowlist when a
  code is consumed, before dispatch, and before the completed response is sent.
  Unbinding also invalidates pending codes, changed bindings suppress in-flight
  replies, and code generation has a small persistent rate limit.
- Feishu messages now use the existing direct Chat `TailerManager` and provider
  session, wait for the matching persisted completion, and return its assistant
  text to the same authorized p2p conversation. Bot HTTP calls are injectable
  for isolated tests; credentials come only from explicit environment values.
- Added the shared `get_public_base_url()` contract with strict origin
  validation and public-env, provider-env, then local-port precedence.
- Added a Chat-scoped Feishu connection panel with authenticated status loading,
  one-time code generation and copy, pending-code polling, explicit cross-Chat
  state, confirmed disconnect, and a real OAuth login link for 401 responses.
  The panel sends only the concrete Chat tab id; it cannot select a cwd, shell,
  provider session, or managed Workspace target.
- Design, security boundaries, fixed-source references, and live-verification
  limits are recorded in
  `docs/working-logs/2026-10-04-feishu-bot-binding-v1.md`.

### fix(chat): surface a truthful "Thinking…" status for Codex turns (reasoning content is provider-encrypted)

- Codex turns reported `usage.reasoning` tokens (e.g. 390) but the structured
  Chat timeline showed **zero** `thinking_delta` events — the user saw no
  process indication while the agent ran.
- Root cause: the current app-server emits `item/started` + `item/completed`
  for reasoning items but **no** `item/reasoning/textDelta`. The reasoning
  `content`/`summary` are empty and the actual reasoning is encrypted
  server-side (Fernet `gAAAAAB…` in the rollout); only token counts are
  exposed via `thread/tokenUsage/updated`. The adapter's
  `_normalize_tool_item` dropped reasoning items (its `else` branch assumed
  "reasoning items already arrive as deltas").
- Fix: when a reasoning item has no displayable text, emit a truthful
  in-flight `STATUS` — "Thinking…" on `item/started`, "Done thinking" on
  `item/completed` — with a stable `message_id` + `snapshot` so the frontend
  replaces the indicator in place. No reasoning content is fabricated or
  exposed.
- Review follow-up (two defects fixed):
  - **Subthread routing**: the reasoning branch previously returned before
    `_resolve_sub_thread`, so a child's `STATUS` got no `subagent_thread`
    and appeared on the main stream. It now routes to the owning child
    thread, and the frontend `applySubthreadEvent` handles child `STATUS`
    with stable in-place snapshot replacement.
  - **Stale status finalization**: a cancelled/interrupted turn (or any
    terminal without `item/completed` for an in-flight reasoning item) left
    a stale "Thinking…" indicator. The `turn/completed` handler now
    finalizes each in-flight reasoning status in place ("Thinking
    interrupted" for cancelled/failed, "Done thinking" otherwise), so
    completed turns never show an in-flight status.

### fix(chat): render agent-quoted bare-token images (Lark `img_v3_`, extensible) instead of "image unavailable"

- Inbound Lark IM images are downloaded by lark-cli to
  `~/.claude/oncall/.tmp_img/<sender>/lark-im-resources/img_v3_<key>.<ext>`,
  but agents quote them in markdown with only the bare stem
  `![Image](img_v3_<key>)`. The browser resolved that stem as a relative URL →
  404 → broken image. The existing `agent-image` reader could not serve them:
  it only handles explicit paths inside the tab cwd, and these files live
  outside the cwd.
- New **provider-neutral resolver layer**
  (`backend/claude_hub/services/agent_stream/quoted_images.py`): a resolver
  registry dispatches a bare token by shape — first match wins — behind one
  endpoint `GET /api/workspaces/tabs/{tab_id}/stream/quoted-image?key=…`.
  `LarkImgV3Resolver` is the first registered provider (fixed-shape glob
  `<root>/*/lark-im-resources/<key>.<ext>` over PNG/JPEG/GIF/WebP). All
  resolvers share one security base (`LocalFileResolver`): anchored key
  charset (no separators/glob chars/controls, ≤256), root confinement after
  full symlink resolution, magic-byte image sniff, 10 MiB read cap,
  `get_current_user` + tab ownership, uniform opaque 404 with
  `X-Content-Type-Options: nosniff`. Results are typed
  `LocalImage`/`DataImage`/`RedirectImage` so a future Slack/DingTalk/CDN or
  skill-local provider — including one that returns a remote URL (route
  already supports a 307) — is one new resolver, with no route or frontend
  contract change.
- Frontend mirrors the design in `utils/quotedImage.ts`: a matcher list
  (first matcher = `img_v3_`), `isBareQuotedImageKey` /
  `resolveQuotedImageUrl` / `rewriteQuotedImageSrcs`. `MarkdownBlockCache`
  (used by every chat-pane `MarkdownContent`) rewrites a recognized bare
  token to the tab-scoped endpoint and tags it `data-quoted-img`;
  http(s)/data/blob/attachment URLs, cwd-absolute paths, and **unregistered
  bare tokens** pass through untouched. A failed load degrades to a
  restrained inline "[image unavailable]" placeholder instead of a
  broken-image frame.

### fix(chat): silence watchdog no longer reaps a just-started turn before its first record drains

- A stop-restart/relaunch turn intermittently produced no usable lifecycle
  after the nested sub-agent-thread merge: the inactivity (and hard-liveness)
  watchdog evaluates at the **top** of each poll tick, *before* that tick's
  next provider record is read. On a freshly started turn the first
  `item/started` / `item/completed` records can already be buffered in the
  transport's stdout queue while the watchdog still sees an activity stamp of
  age ≈ 0 and an empty active-tool set. With the zero/near-zero timeouts used
  in fast tests (and any sub-tick configuration), that microsecond-old turn was
  reaped before the suppressing `item/started` registered, discarding the
  buffered completion and wedging the stop-restart-relaunch first turn.
- Added a small minimum-silence debounce (`_MIN_TURN_SILENCE_S`, 0.25s) to both
  `_stream_inactive` and `_turn_hard_liveness_expired` — long enough to drain
  the start handoff, far below the real 600s/7200s timeouts — and stopped the
  first-observation tick from clobbering an already-set (or deliberately
  back-dated) `_last_event_at`. Sends remain serialized through `_send_lock`,
  so production never observes the restart's stop→resume gap; the affected
  wedge test now waits on the resumed thread like the explicit-Stop test.

### fix(chat): manual Stop resets any wedged/reconnecting turn (idempotent cancel + late-completion lock)

- Even after the capacity-queue fix, two wedges remained: a repeat Stop after
  the backend had **already** persisted `cancelled` returned
  `{cancelled:false}`, and the frontend gated its local reset on that boolean —
  so while the browser was stuck on the provider's "Reconnecting…" banner the
  composer never unlocked and the durable edge was trapped behind a wedged
  long-poll. Separately, a turn that kept emitting activity but never closed
  (exempt from every auto-watchdog, as a real long task should be) had no
  reliable manual escape hatch.
- **Manual Stop is now unconditional recovery.** The Hub cancelled edge is
  persisted and the active-turn guard released *first*; the bounded provider
  interrupt / kill+relaunch+resume runs in a background task serialized through
  `_send_lock`. All five auto-watchdogs disarm while that teardown is pending
  (re-checked in-lock), so a turn is never double-reaped; a fast resend waits on
  a teardown barrier and always reaches the fresh app-server.
- **Idempotent cancel / no-active-turn reset:** a second Stop during teardown
  folds into the first (one terminal edge); with no live turn a durable orphan
  is terminalized once and its completion observers notified (drains scheduled /
  Goal FIFOs), and a repeat is a clean no-op. `expected_turn_id` fences a stale
  stop from cancelling a newer turn.
- **One terminal edge per turn:** a provider `turn_completed` arriving *late*
  (after Stop) or for an older turn is dropped under the send lock; the
  process-exited failure path takes the same lock with an identity re-check.
- **Frontend resets on any successful (200) Stop**, regardless of the
  `cancelled` boolean: it applies an optimistic `cancelled` edge immediately
  (unlocks composer, marks the round "Stopped") and `nudge()`s the in-flight
  `/wait` to reconcile the real edge in one RTT (abort not counted as a
  transport failure). Stop is mounted on one gate in the composer, the
  reconnecting banner, and the failed banner (Retry still offered). Pure helpers
  live in `agentStreamStopReset.ts`.
- Tests: 7 new backend event-replay tests (`test_stop_resets_wedged_turn.py`)
  and 9 new frontend assertions (`agentStreamStopReset.test.mjs`).

### fix(chat): provider capacity-queue no longer locks the turn or hides Stop

- When a model provider throttled a Chat turn it pushed a `queue/status`
  snapshot ("Too many current requests. Your queue position is N.") roughly
  every second while generation had not started. Hub treated those heartbeats
  as proof the turn was still streaming: they refreshed the hard-liveness
  clock (`tailer.py`) and the waiting flag suppressed the inactivity timeout,
  so a turn queued for **hours** never tripped any watchdog and the composer
  stayed locked ("a turn is already in flight").
- The provider's own recoverable **"Reconnecting… 1/5"** notice arrived on the
  `error` channel and the frontend treats any `error` as turn-terminal
  (`chatTurnLifecycle.isChatModeLocked`): `turnInFlight` flipped false, the
  **Stop button unmounted**, `cancelActiveTurn` early-returned, and a single
  dropped long-poll failed the observation plane (`useAgentStream`) — so the UI
  could neither Stop nor send, while a manual `POST /stream/cancel` worked.
- **Stop is now one-shot**: the cancelled terminal edge is persisted and the
  Hub active-turn guard is released *before* awaiting the bounded provider
  interrupt/kill+relaunch, so it never holds the lock during teardown. The
  Stop button stays armed even while the observation plane is reconnecting.
- **Queue semantics**: a queue heartbeat is no longer liveness. Two new,
  env-configurable bounds — `CLAUDE_HUB_QUEUED_TURN_MAX_WAIT_S` (default
  1800s: a *live* queue that never gets capacity is **cancelled**, never
  restarted — resending re-queues; 0 disables) and
  `CLAUDE_HUB_QUEUE_HEARTBEAT_STALL_S` (default 90s: a declared queue whose
  heartbeats go silent is a dead runtime → kill + relaunch + resume). Real
  thinking/text/tool output clears the wait, so a genuinely long turn or a
  transient single `queue/status` is never cancelled, and queue → ready →
  generation completes normally.
- Identical per-second queue snapshots are suppressed server-side (they share
  one stable message id and the UI replaces them in place; only position
  changes persist), and recoverable provider reconnect/retry notices are
  mapped to one coalesced **status**, not a terminal **error**. The
  authoritative long-poll tolerates transient blips with capped backoff while
  staying live instead of failing on one dropped poll.

### fix(chat): nested sub-agent content grouped by thread (multi-spawn)

- TraeX/Codex collab turns (`spawnAgent` / `sendInput`) no longer flatten a
  child worker's thinking, prose, and tools into the main assistant bubble.
  The backend adapter stamps every child record with `payload.subagent_thread`
  (thread-scoped `message_id`); the structured Chat mounts one expandable
  **sub-thread card per receiver thread**. `spawnAgent` keeps its standalone
  sub-agent launch card; only follow-up `sendInput` directives are filed as
  in-card instructions, so the delegated prompt renders exactly once.
- **Multi-spawn attribution**: a turn that spawns several parallel code-mode
  workers (real tab 4ed6b70c: one F6 + three `01a0e38b…` spawns) previously
  dumped every `code-mode-nested:29:…` tool into one synthetic `code-mode-29`
  bucket, because the registry only attributed when exactly one thread had
  been spawned. The adapter now learns the `host call token → child thread`
  mapping from any record of that host carrying an explicit owner id
  (`params.threadId` / item-level `threadId`/`senderThreadId`/`agentThreadId`)
  and places the host's later thread-less started/completed records on the
  same child; genuinely unattributable hosts still nest off-main in a stable
  synthetic group rather than polluting the main stream.
- Fixed a Vue `:key` bug in the sub-thread block: the per-part loop keyed on
  `sub.kind`, which repeats across dozens of text/thinking/tool rows and made
  Vue reuse wrong vnodes (dropped rows). It now keys on the reducer's unique
  `sub.key`.

### feat(mobile): left-edge swipe session drawer with pinned sessions

- On phones (≤768px) the chat session list is no longer `display:none`. The
  existing **ChatSidebar becomes a left-edge overlay drawer**
  (`min(82vw, 320px)`, slide + fade transitions, iPhone notch/home-indicator
  safe-area padding, `--ch-*` dark/light tokens) — reusing the same groups,
  **Pinned section**, search, per-row actions menu (incl. Pin/Unpin), and
  Archived entry as desktop. The previous duplicate `MobileSessionDrawer`
  list was removed.
- **Edge gesture**: a horizontal drag starting in a 20px invisible left-edge
  band follows the finger and snaps open past 1/3 width or on a fast fling,
  otherwise springs back; when open, a leftward drag on the header/backdrop
  or a backdrop tap closes; selecting a session auto-closes. Geometry
  (edge-band, horizontal-vs-vertical slop, translate, fling velocity,
  commit/revert) is pure/testable in `utils/edgeSwipe.ts`, DOM wiring in
  `composables/useEdgeSwipeDrawer.ts`. The band sits above the ttyd
  **iframe** (whose touches never reach the parent document), hands vertical
  scrolls back untouched, and re-dispatches plain taps to the surface below;
  the same gesture works over the structured Chat surface.
- The TabBar's ⋯ → Chats item remains an explicit non-gesture entry; the
  terminal store gains `open/close/toggleMobileDrawer` and `selectMobileTab`
  (switch + dismiss). Node:test covers gesture branches, drawer state,
  mobile pinned grouping, and SFC wiring; Playwright verified edge open,
  vertical/non-edge passthrough, backdrop/header close, menu entry, pinned
  render + Pin/Unpin toggle, and desktop layout on a 390px iPhone viewport.

### feat: manual reconnect button on Terminal panes

- Added a tiny icon-only reconnect control next to the floating session name
  in each Terminal pane's top-right corner (Terminal surface only; Chat panes
  are unchanged). It re-attaches the pane's existing ttyd/tmux stream via the
  existing iframe reload / connecting-retry path — ttyd runs
  `tmux new-session -A` locally (and `attach-session` over pty_gateway
  remotely), so it reconnects the SAME session: no new terminal, no scrollback
  loss, and a running foreground process keeps running.
- The terminal store now owns per-tab reconnect state (`idle`/`connecting`/
  `success`/`error`) with monotonic request nonces and in-flight coalescing, so
  repeated clicks can't trigger concurrent reconnects and multi-pane layouts
  are isolated per tab. The button shows a spinner while connecting, a brief
  green check on success, a red warning + toast on failure, and is disabled
  while a reconnect is in flight.
### fix(chat): render agent-produced local images (view_image) instead of a raw path

- Structured Chat previously showed an agent-generated screenshot (a Codex/
  TraeX `view_image` tool call) as a generic tool card containing only the
  file path. The transcript normalizer already emits `view_image` with
  `args.path` (`services/agent_stream/codex_jsonl.py` imageView mapping); the
  frontend simply had no image branch.
- New **restricted** read endpoint
  `GET /api/workspaces/tabs/{tab_id}/stream/agent-image?path=…`
  (`api/agent_stream.py`). It is scoped like the existing stream-attachment
  routes (tab/session ownership) and is deliberately not an arbitrary file
  read: the resolved real path must stay inside the tab's own working
  directory (absolute escapes, `..` traversal and symlink escapes are denied
  after full `Path.resolve(strict=True)`), only regular files whose magic
  bytes sniff as a whitelisted image (PNG/JPEG/GIF/WebP) are served, reads
  are size-capped (10 MiB), remote sessions expose no local root, and every
  denial returns the same opaque 404 with `X-Content-Type-Options: nosniff`.
- Frontend: a provider-independent matcher (`utils/agentImage.ts`) recognizes
  Codex/TraeX `view_image` (`args.path`) and a Claude `Read` of an image
  (`args.file_path` with an image suffix; other Reads stay on the generic tool
  card). The timeline reducer splits such calls into a dedicated
  `agent_image` part that StructuredPane renders as a thumbnail which opens
  the existing image lightbox, with a small file-name subtitle. It folds with
  other working steps, is excluded from copy (no binary, no path spam) and
  fork seeding, and a deleted/moved/non-image file degrades to a stable
  "image unavailable" placeholder. References live in the persisted
  transcript, so history/refresh keeps working as long as the file is on disk.
- Tests: 16 backend cases (traversal/absolute/symlink escape, non-image,
  cross-tab scope, remote denial, valid cwd image 200 + correct content-type,
  missing/empty/unknown-tab 404) and 13 frontend cases (provider mapping,
  image-part + encoded src, ordinary-tool fallback, fold step count).
### fix: TraeX/native chat turn wedge — Stop now recovers, orphan replays no longer lock the composer

- A TraeX session could wedge permanently after a turn that ended abnormally:
  no new messages were accepted and Stop did nothing. Root cause was NOT the
  backend turn guard (it was released normally): after the turn's
  `turn/completed`, TraeX later re-emitted a duplicate nested code-mode
  `item/completed` (hours later, during background/goal execution) carrying
  **no turn id**, followed by `thread/goal/updated` (`turnId: null`). The
  frontend timeline reducer opened a fresh null-id legacy turn for that
  orphan record which never terminalized, so `isChatModeLocked()` stayed
  true forever (Send disabled / Stop-queue state). Stop found no in-flight
  provider turn and no durable orphan, so it returned `cancelled:false` and
  cleared nothing.
- Frontend: `agentStreamTimeline` now drops a null-turn tool/approval record
  whose call identity was already attributed to a real turn (provider
  replay), so it cannot mint an immortal legacy turn. `thread/goal/updated`
  with `turnId=null` remains an ignored control-plane status as before.
  Verifiable against the real production jsonl.
- Backend defense in depth: the native push consumer drops unreferenceable
  turn-interior records from persistent app-servers (Codex/TraeX) when no
  Hub turn is active and a turn has already completed; one-shot providers
  (Claude/Cursor) are unaffected.
- Recoverable Stop: when a Codex `turn/cancel` / TraeX `turn/interrupt`
  cannot be confirmed (frozen/dead app-server), the app-server is killed and
  relaunched and the same conversation is resumed (`thread/resume`) instead
  of failing the session closed on EOF ("Retry" with a dead tab). The
  expected-EOF is marked (`_client_requested_stop`) so the push consumer
  keeps the tab live; the next message sends normally.
- New outer liveness bound `ACTIVE_TURN_HARD_LIVENESS_TIMEOUT_S` (default
  7200s, env-tunable): an active turn emitting NOTHING for that long — even
  with an outstanding tool — is terminalized and restarted/resumed. It is
  refreshed by every provider record (so long but live work is untouched)
  and suppressed by an open approval card (human wait). The existing 600s
  streaming-inactivity reap (model-silence while not tool/approval-bound)
  now also resumes in place instead of tearing the consumer down.
### fix: Codex/TraeX Chat sandbox blocks loopback (Errno 1)

- Stock Codex Chat sent no `sandboxPolicy`/`approvalPolicy`, so its macOS
  seatbelt sandbox denied **all** outbound TCP — including loopback — and the
  agent could not reach the local Hub (`claude-hub schedule`, session reads,
  `127.0.0.1` calls) with `OSError: [Errno 1] Operation not permitted`, solo
  included. Codex Chat now emits the same plan/solo/default policy TraeX does:
  `readOnly` / `dangerFullAccess` / `workspaceWrite` with matching
  `approvalPolicy` on both thread/start and turn/start. Solo Chat (the managed
  default) therefore gets full access via `dangerFullAccess`, matching solo's
  existing trust on Claude/TraeX.
- Verified against codex app-server 0.156.1: `sandboxPolicy.networkAccess` is
  a strict **boolean with no loopback-only tier** (`enabled`/`restricted`/
  `loopback`/`local` are rejected; `true` grants full outbound). Non-solo
  Chat therefore stays network-off by default; full egress is an explicit
  opt-in via `HUB_CHAT_ALLOW_NETWORK=1` (session/env-preset), attached only to
  `workspaceWrite`. Plan (`readOnly`) never executes shell commands and never
  carries network. TraeX turn policy shares the same helper.

### feat: pty_gateway transport for merlin_dev-style PTY-gateway hosts

- New explicit remote transport model (`normal` | `pty_gateway`) plus an
  `interactive` capability on `RemoteProfile`. Jump/gateway sshds (merlin_dev,
  merlin-ssh-proxy, seedjob/ssh-candy) that swallow the ssh argv and non-tty
  stdin but expose a real interactive PTY are now **interactive**: they can host
  remote Terminal tabs and remote workspace agents/reviewers instead of being
  hard-rejected as "listing only". Only an explicit `interactive: false` stays
  browse-only. Detection is signature/config/env based (`CLAUDE_HUB_PTY_GATEWAY_HOSTS`).
- New `services/pty_exec.py` PTY-exec primitive: drives an argv-less
  `ssh -tt` over a held local PTY, waits for the genuine `user@host:…$` prompt
  past the connect `init $` flash (two-prompt round-trip), and runs sentinel/
  base64-framed one-shot commands with guarded JSON stdout. Writes are paced to
  survive a full PTY input queue.
- New `services/pty_gateway_bridge.py` transparent reconnecting proxy used as
  the tab launcher: types the remote tmux bootstrap (decoded to a temp file so
  `tmux attach` keeps the tty) after the prompt handshake, keeps the `-R`
  report reverse-forward, then passes raw bytes (TUI/alt-screen/scrollback)
  untouched and re-handshakes on every reconnect.
- Directory listing, tmux history and cursor one-shots on a gateway route
  through PTY-exec; normal hosts keep the existing argv ssh path. Frontend
  (TabBar, AgentWorkspaceView) gates on the interactive capability instead of
  the old binary `stdin_shell` flag. The typed bootstrap temp file (which
  carries exported agent secrets) is created owner-only (`umask 077` +
  `chmod 600`), named from a hex-only token, and self-deletes after the
  detached tmux pane is created and before `exec tmux attach` (EXIT/HUP trap as
  backstop) so it is never world-readable or left on the shared container.
  Hermetic unit tests (no network) for
  resolver tri-state, prompt/sentinel parsing, bootstrap FSM, launcher/-R
  params, routing, and normal-host regression. Real-machine PoC against
  merlin_dev (terminal + top + kill/re-attach, agent report over `-R`,
  reviewer placement, directory browse) documented in
  `docs/working-logs/2026-09-23-remote-pty-gateway.md`.

### fix: scheduled hub_tasks bind a worker session and converge when the worker dies

- A scheduled `hub_task` (the Hub-native "execute on a schedule" action) had
  never actually completed since the feature shipped. Its fire path claimed the
  worker **session** for the task but never persisted the reverse
  `task.session_id` binding, unlike the normal `start_task` entrypoint. The
  worker's first report was therefore rejected by report intake
  ("Task has no assigned worker session"), so the task could never reach
  COMPLETED — the promised auto-DONE and ephemeral-session cleanup were
  unreachable, and abort/release could not find the worker. Dispatch now writes
  `task.session_id` in the same crash-idempotent pre-send transaction that sets
  `session.task_id` (a no-op for the normal queued path, which already sets it).
- Added orphan convergence for a reviewed/system scheduled task whose bound
  worker stops, goes offline, or vanishes before reporting. Past a grace window
  the scheduler either binds a fresh caller-owned ephemeral worker and
  redispatches (bounded to 3 worker sessions; a brand-new `dispatch:` call_id so
  the fail-closed uncertain-delivery contract on the dead session is never
  violated) or marks the task `FAILED` and cleans up the dead ephemeral session.
  Healthy long tasks, ordinary reviewed tasks, native `chat_turn` cold-wake, and
  the subagent reaper are unaffected.
### feat: hover-copy an entire Chat turn as plain text

- Structured Chat turns now show a copy icon in the per-turn action row
  beside "Fork from here" when the turn is hovered (and always on touch
  devices). Clicking copies the whole conversation segment — the user
  question plus every assistant text block in arrival order, assembled by the
  new pure helper `frontend/src/utils/chatTurnCopy.ts` — to the clipboard via
  the existing `writeClipboard` helper.
- The copied text keeps markdown as authored; thinking, tool call
  input/result JSON, approvals, status lines and internal events are
  excluded. A transient "Copied" / "Copy failed" label (aria-live,
  danger-colored on error) gives visible feedback when the clipboard API is
  unavailable.
### fix: auto-created reviewer inherits the worker's env preset

- For reviewed/autonomous tasks, the auto-created temporary reviewer was
  launched without the worker's `env_preset`, so a worker started on a preset
  that supplies the provider credentials (e.g. a custom
  `ANTHROPIC_BASE_URL`/API key) got a reviewer on the default env. That
  reviewer failed at 401 ("API key format is incorrect / Please run /login")
  and could never file a review, stranding the task.
- `ManagedSession` now records the non-secret `env_preset` name/id it was
  launched with (the merged KEY=VALUE pairs still live in redacted `env`).
  `_select_or_create_reviewer` passes the bound worker session's
  `env_preset` into `EnsureWorkspaceAgentRequest` on the auto-create path.
- None-safe: a worker with no preset keeps the reviewer on `None` (default
  env); reusing an existing idle reviewer and remote placement
  (target/profile/cwd) are unchanged.

### fix: forked Chat tab seeds its truncated history into the new provider session

- "Fork from here" copied the structured UI history up to the chosen turn but
  started a brand-new, **zero-history** native provider conversation. The pane
  showed the forked Q/A while the model's context was empty, so it could not
  resolve references to earlier messages. Fork ordinal truncation was already
  correct; the missing piece was seeding that prefix into the provider.
- `fork_tab` now renders the copied prefix's user text (`turn_started`
  summaries) and assistant markdown (`text_delta`) and writes it to a pending
  `.fork-seed.json` sidecar next to the forked tab's event store. When the
  forked tab's tailer builds its native transport it loads the sidecar and
  prepends the transcript to the provider's **first** user turn once, wrapped
  in a new `FORK_SEED_HISTORY_V1` sentinel block. The block is committed only
  after the provider accepts the turn (a failed first turn retries with the
  seed) and the sidecar is then deleted (at-most-once, survives restart).
- Works for every native Chat transport (Claude/Codex/TraeX/Cursor) since each
  accepts ordinary prompt text; provider-native resume cannot truncate to a
  turn and is therefore unsuitable. All transcript normalizers
  (Claude/Codex/Cursor) and the edit-resend matcher strip the sentinel, so the
  seeded history never enters the persisted timeline or the UI.
- Text-only seed: tool calls/results and images are not seeded (best-effort).
  A text-less prefix (image/tool-only) writes no seed and behaves as before.
  When a forked tab's own first turn is image-only (empty text + attachment),
  the seed is committed only once a turn actually carries text, so an image
  opener no longer silently drops the forked context. Fork ordinal/cap/
  launch-copy semantics and Terminal (non-Chat) fork are unchanged.
### feat: Codex-style sub-agent cards in structured Chat (frontend MVP)

- Tool calls that spawn a sub-agent now render as their own card instead of a
  generic collapsed Bash/Read tool block. Identification is centralized in
  `frontend/src/utils/subagentTool.ts` (`isSubagentTool`/`parseSubagent`),
  built only from real persisted stream-event signatures: Claude Code `Agent`
  (args `description`/`prompt`/`subagent_type`), Cursor `Task`
  (`subagentType`/`agentId`), TraeX `spawnAgent` (`receiverThreadIds`). Codex
  has no sub-agent tool in captured history.
- Matching requires the exact tool name **plus** that provider's argument
  signature; a name alone never matches, so unknown/future shapes fail closed
  back to the normal tool card and ordinary tools are never mislabelled.
- The card shows provider identity, sub-agent type (or TraeX thread target),
  the task description, a running/completed/failed/cancelled status badge, and
  an expandable prompt + result body with nested indentation. Multiple
  sub-agents in one turn each get an independent card and split surrounding
  ordinary tool groups. Pure frontend; the backend stream protocol is
  unchanged and internal sub-agent activity is not streamed (future work).

### fix: keep sidebar launcher enabled during background tab refresh

- `GET /api/tabs/status` now excludes archived tabs, matching `GET /api/tabs`.
  Previously every archived session showed up in the 5-second status poll as
  an "unknown new tab", forcing a full `GET /api/tabs` refresh every cycle and
  needlessly re-sampling dozens of runtimes on the backend. The Feishu
  `tab_status` card likewise lists live sessions only.
- `terminalStore.fetchTabs()` no longer drives the global `isLoading` flag —
  that flag is reserved for real mutations (create/close/archive). Poll- and
  mount-driven background refreshes made the sidebar's `+` launcher briefly
  flip into a disabled `...` every few seconds.
- Concurrent `fetchTabs()` calls (both status panels mount at once, or a poll
  overlaps a manual refresh) coalesce into one shared in-flight request.

### fix: scheduled chat_turn reliably wakes a cold/native-idle Chat

- A `chat_turn` automation firing against a Chat that had been idle past the
  provider/subprocess lifetime produced no reply and ended red with "Turn
  interrupted because its backend runtime was no longer available" (run
  `cancelled`). The tailer for a headless scheduled turn is restarted without
  a UI subscriber after an idle reap; its stale idle clock made the fresh
  consumer reap itself, and an idle-reaper time-of-check/time-of-use race
  (the turn guard was read outside the send lock and acted on under it)
  stopped the one-shot provider the cold turn had just spawned, before it
  emitted anything. `SessionTailer.start()` now resets the idle clock, and
  the idle reaper re-checks `turn_in_flight`/active-turn under the send lock
  (mirroring the stream-inactivity reaper), so a viewer-less scheduled turn
  is never killed by idle reaping.
- Scheduled delivery now ensures the target Chat's native runtime is up
  before sending. A new readiness probe (`ensure_started` + started/handshake
  check) spawns a cold provider and parks the run `waiting` ("waiting for the
  Chat runtime to start") with a bounded, de-duplicated per-tab redrain
  (5 s × 12) instead of delivering into a runtime that does not exist; a
  runtime that never becomes ready fails the run rather than retrying
  forever. Busy-Chat / active-Goal / archived guards, per-tab FIFO locking,
  cooldown double-fire protection, and the 100-run backlog cap are unchanged.
- Tests: cold spawn-then-deliver completes and lands in the transcript; a
  not-yet-ready runtime parks with bounded retries (never `cancelled`);
  readiness failure after the cap fails the run; the self-scheduled redrain
  delivers without a manual tick; an active Goal is never interrupted; and a
  headless tailer restart after idle no longer reaps the cold turn. See
  `docs/working-logs/2026-09-22-scheduled-chat-cold-wake.md`.

### feat: inject concise Hub self-scheduling guidance into Chat agents

- Native Chat agents have the `claude-hub` CLI on PATH and
  `schedule create --kind chat_turn` can enqueue a turn for the current
  conversation, but nothing told the agent any of this, so it either never
  self-scheduled or wrongly used the Terminal-only `--kind tab_message` (which
  types into a terminal pane).
- The transport now prepends a concise sentinel-wrapped "Hub runtime" block to
  the **first** user turn of each native Chat session (once per session, not
  every turn), pointing the agent at the literal `$CLAUDE_HUB_TAB_ID` env var
  and the Chat-native `chat_turn` schedule command, and telling it not to
  schedule without an explicit user request. The backend never substitutes the
  concrete tab id.
- Fix: `CLAUDE_HUB_TAB_ID` is now overlaid in `ProviderSession._build_env()`
  for every native Chat subprocess (Claude / Cursor / Codex / TraeX). It
  previously reached only the tmux-shell path (`TTYDProcess._child_env`); a
  native Chat transport spawns the provider directly from
  `os.environ + session.env`, neither of which carried the tab id, so the
  guidance's `$CLAUDE_HUB_TAB_ID` expanded empty for Cursor / Codex / TraeX
  (only Claude happened to receive it via its per-tab `--settings` file) and a
  self-scheduled command failed with a `--tab-id` validation error. The
  overlay uses `setdefault` (an explicit env value stays authoritative) and is
  process-env only — never written back to the persisted tab env.
- The block is stripped by every provider transcript normalizer (Claude /
  Cursor / Codex) before persistence and echo, and by the edit-resend
  transcript fork before content matching, so it reaches neither the
  persisted timeline, the Chat UI, nor the fork match. Terminal (non-Chat)
  sessions never construct a native transport and are unaffected.
- Design and pitfalls: `docs/working-logs/2026-09-22-chat-agent-self-guidance.md`.

### fix: scheduled Chat runs no longer wedge after a dead turn; backlog stays bounded

- A scheduled `chat_turn` whose provider runtime was lost ("Turn interrupted
  because its backend runtime was no longer available") stayed `running`
  forever: the orphan-turn terminalization persisted the terminal
  `error`/`turn_completed` edges but never invoked the post-persist observers,
  so the scheduled-run FIFO never drained and every later occurrence piled up
  as `queued`. The orphan recovery path now notifies observers like every
  other terminalization path.
- Add a live-process stale-run reaper: a run stuck dispatching/running past 10
  minutes is reconciled against the durable transcript (completed / failed /
  cancelled) and, with no terminal edge, against the live provider turn guard
  via a new liveness probe (active long turns — tools, approvals — are never
  touched; dead idle turns become `uncertain`/requeued and the queue drains).
  Cold-restart reconciliation already existed; this covers runtime loss while
  the backend stays up.
- Blocked occurrences are now superseded (auditable `skipped`,
  "superseded by a newer occurrence") instead of accumulating one FIFO record
  per interval that would replay as a burst of identical stale prompts when
  the Chat frees up. Disabling an automation, or the drain discovering a
  disabled/deleted/changed target, cancels its queued occurrences instead of
  firing them later.
- A cancelled/interrupted turn maps the run to `cancelled` (not `failed`).
- New recovery controls: `POST /api/scheduled-tasks/runs/{id}/cancel` (cancel
  one wedged/queued run) and `POST /api/scheduled-tasks/{id}/runs/clear`
  (clear the queued backlog); CLI `schedule runs`, `schedule cancel-run`,
  `schedule clear-runs`. Task list responses carry live `in_flight_run_*` /
  `queued_run_count` fields; the panel shows an in-flight indicator (with
  elapsed duration — long runs are normal, not an alert) and queued count,
  with inline cancel/clear.
- Liveness probe is strictly conservative: a raised provider guard is "busy"
  even when a newer unrelated turn (e.g. a manual composer message) owns it,
  so a stale run is never reaped while any turn is live; a different open
  durable orphan yields "unknown" instead of redelivering into it.

### fix: close remote Chat/agent/reviewer placement holes

- Reject Chat + Remote at the create-tab API, ttyd manager, and new-session
  UI. Structured Chat owns a local native provider; the SSH launcher is
  Terminal-only. Selecting both previously persisted `target=remote` while
  still running the model on the Hub host.
- Parse `#` as an SSH-config comment on `Host` lines so inline notes such as
  `# 自定义，必须为 ASCII 字符` no longer become fake remote profiles.
- Auto-spawned reviewers follow the worker's execution target/profile/cwd
  instead of `workspace.target`, and idle-reviewer reuse must match that
  placement. Add-Agent defaults Run On to the workspace target.
- Wait for the agent TUI prompt before pasting workspace bootstrap. A Codex
  "Update available" dialog is skipped (Down + Enter) instead of treating
  bootstrap Enter as `npm install -g`. If the dialog is still up when the
  wait expires, create fails closed and rolls back.
- Remote directory listing now uses non-interactive SSH (`-T`, BatchMode)
  and parses the last JSON object in stdout so MOTD/banners do not 502 the
  picker. Merlin/ssh-candy stdin-shell aliases send a single-line
  base64-wrapped listing command on stdin instead of the OpenSSH command
  channel. Reject Terminal/agent create on those aliases (`ssh -tt` hangs
  on the Trial TTY); the profile API marks them `stdin_shell` so the UI
  labels them listing-only. Remote Claude launchers omit Hub-local
  `--settings` paths.
- Remote reverse-forward listen ports start at `settings.port + 10000`
  (live Hub 8173 → 18173; isolated 18273 → 28273) so preview backends do
  not collide with live Hub on the same SSH host.

### fix: stop cancelling active long-running Chat turns

- Remove the one-hour absolute cap on a native Chat turn. That wall-clock
  limit could terminate a healthy review or test run that was still emitting
  model and tool events; duration alone is not evidence of a hang.
- Keep the 10-minute silence watchdog, but suppress it while the provider is
  legitimately blocked on an outstanding tool call, a blocking approval
  question, or model-capacity queueing (read from the raw `queue/status`
  record, so the visible STATUS payload is unchanged). Normal streaming
  activity re-engages the watchdog.
- Goal turns whose model already emitted a complete trailing `goal-status`
  envelope but whose one-shot CLI (Cursor/Claude) never sent its result record
  are no longer reaped as silent. After a short grace — or a clean early EOF —
  the tailer synthesizes a completed turn with the raw protocol text and
  terminates the lingering one-shot process, letting the Goal controller parse
  the checkpoint and continue/pause/complete instead of force-pausing. This
  never applies to the persistent Codex/TraeX app-server, whose own
  `turn/completed` stays authoritative.
- Answering a Codex/TraeX blocking question re-arms the silence watchdog (the
  synthetic question tool no longer leaves it suppressed for the rest of the
  turn), and the Goal envelope detection window matches the controller's.
- Add regressions covering an actively streaming two-hour turn, a long-running
  tool whose completion arrives after the streaming timeout, raw queue/status
  suppression, blocking-question resolution, persistent-transport exclusion,
  early-EOF and no-envelope Goal fallback, and a Goal turn completed without a
  provider result record.

### feat: rename a Chat from the sidebar by double-clicking

- Double-clicking a Chat row in the left sidebar now starts inline rename,
  matching the tab bar. The row's tooltip notes the shortcut, and drag-to-
  reorder is unaffected because a stationary double-click never crosses the
  drag threshold.

### feat: group Terminal Status list by working directory

- Order the manual Terminal Status panel the same way as the Chat sidebar:
  group sessions by working directory, showing the directory name (full path
  on hover) and reusing the persisted within- and cross-directory order. All
  manual sessions, including raw terminal tabs, remain listed; only directory
  headers were added and no row styling changed.

### fix: keep expanded Chat Goal details dismissible

- Anchor expanded Goal details above the status bar and add a visible close
  control, so the popover cannot cover the summary used to collapse it.

### fix: show newly created sessions first

- Put newly created, duplicated, and forked sessions at the top of Chat and
  agent status lists while preserving the manual order of existing sessions.

### fix: submit workspace agent bootstrap reliably

- Send tmux's semantic `Enter` key for pasted workspace-agent prompts, including
  receipt recovery and stuck-prompt retries. This keeps submission working when
  tmux extended keys encode `C-m` as Ctrl-M instead of the TUI's Enter action.
- Roll back the new managed session and terminal tab when its bootstrap cannot
  be delivered, log the underlying failure, and return a diagnostic 502 instead
  of leaving an unusable idle session after a generic 500.

### feat: schedule durable turns in existing Chat conversations

- Add `Create scheduled task` to the Chat composer `+` menu. It opens the
  scheduler with the current Chat preselected; native Chat delivery is the
  default, while terminal, new-session, and Hub-task actions remain advanced
  options.
- Queue scheduled messages into the original Claude, Codex, Cursor, or TraeX
  conversation, so both prompt and reply stay in that Chat. Busy conversations,
  active Goals, and archived Chats wait without interrupting the current turn.
- Persist per-occurrence run state across backend restarts, recover from the
  durable Agent Stream, serialize runs per Chat, and disable schedules whose
  target was deleted or changed to another backend. Preserve every occurrence
  while bounding each Chat's active backlog at 100; overflow is recorded as a
  visible skipped run instead of growing memory and state files indefinitely.
- Expose queued, waiting, running, completed, failed, skipped, and uncertain
  states through the scheduler API and UI.

### fix: keep silent provider control notifications out of Chat turns

- Ignore metadata-only provider status events such as TraeX
  `thread/goal/cleared` when building the visible Chat timeline. Previously a
  notification arriving after `turn_completed` created a blank unfinished turn,
  left the composer showing `Stop`, and made Stop appear ineffective even though
  the provider runtime was already idle. Existing persisted conversations repair
  themselves when their history is rebuilt.

### feat: simplify Chat Goal setup and remove execution limits

- Replace the standalone Goal and attachment buttons with a compact plus menu:
  Add attachment / Set a Goal, with keyboard navigation and mobile touch targets.
- Goal setup now asks only for the outcome and shows short usage tips. Remove
  token budgets, the default 20-turn limit, and the 100-turn ceiling from both
  the UI and scheduler; pause, completion, input requests, and error guards remain.
- Migrate older budget-limited Goals to explicitly resumable paused state,
  preserve create retries, and bound recent turn IDs without limiting execution.

### fix: make Chat reordering reliable and compact long-history hydration

- Replace browser-native drag-and-drop in the Chat sidebar with pointer-driven
  row reordering. The pinned drop hint no longer shifts rows after a drag
  starts, and the final visible insertion marker is used when the pointer is
  released. Full-row navigation and Alt+Up/Down remain available alongside
  pointer dragging.
- Compact adjacent historical text and thinking deltas only for Chat hydration,
  while retaining raw durable cursors and unmodified live delivery. This cuts
  response object counts substantially for delta-heavy long conversations and
  preserves full-snapshot replay deduplication through chunk-count metadata.

### feat: improve Chat navigation, long-history loading, and provider prompts

- Chat sessions keep the server-defined order, can be dragged or moved with
  the keyboard, and support browser-local pinning. Directory groups show six
  ordinary sessions initially with explicit Show more / Show less controls;
  filtering still searches every session and keeps the active session visible.
  The complete row is clickable, and the sidebar can be resized from 200–480px
  with its width remembered locally (double-click the handle to reset).
- Long conversations open at the latest turn with visible hydration feedback,
  render a bounded 40-turn window, and load older turns in place without moving
  the reader's anchor. Switching back to a Chat now returns to its latest
  content instead of preserving a stale scroll position.
- Cursor's current top-level AskQuestion protocol and Codex/TraeX free-text
  requestUserInput payloads now reach the shared question card, including
  option descriptions and secret inputs. Failed answers remain retryable.
- TraeX queue, waiting, ready, model fallback, and loop-recovery notifications
  are normalized into visible timeline status rows instead of being discarded.
- Plan turns retain their originating mode, consume authoritative plan
  snapshots, and expose an explicit Implement plan action after successful
  completion. Progress snapshots no longer replace or masquerade as delivery.

### fix: close Goal lifecycle and question-answering gaps

- Claim each continuation once and wait only for its provider acceptance before
  cancellation. Replaying an old pause cannot cancel a resumed turn.
- Keep uncertain stops visible and block replacement Goals until reconciled;
  clearing the latest Goal no longer resurrects an older completed Goal.
- Answer native blocking questions in-place. Claude/Cursor question follow-ups
  pause the Goal before delivery, and rejected answers keep their cards open.
- Preserve original create inputs for retries, refresh snapshot timestamps on
  automatic progress, and account for a running turn after a budget reduction.
- Add budget editing and retry-stop controls, reconcile lost mutation responses,
  and keep similar-looking ordinary text visible when filtering control blocks.
- Pause Goals recovered between turns after a restart; never cancel an unrelated
  Chat turn when a recovered Goal has no known turn identity.

### fix: isolate terminal recovery tests and prioritize live input

- Keep real ttyd and HMR recovery tests on a unique tmux socket even when the
  suite runs from a linked worktree, preventing reruns from reattaching stale
  sessions or pruning another test's panes.
- Release plain-terminal replay buffering immediately on user input, preserve
  write callbacks, and reconcile history again after input becomes quiet.
- Preserve production SPA root serving while returning explicit 404 responses
  for the removed resident mailbox endpoints.
- Start the E2E backend on an isolated random port/runtime by default so tests do
  not silently reuse or mutate a developer's live Claude Hub service.

### feat: add persistent Goal mode to structured Chat

- Add one persistent Goal per direct Chat with pause, resume, complete, clear,
  optional token budget, bounded turn count, atomic recovery state, and a
  capability-driven UI shared by Claude, Cursor, Codex, and TraeX.
- Continue Hub-managed Goals only after a persisted turn completes and emits a
  trailing structured status. Codex Goal RPCs and provider-started continuation
  turns are normalized without allowing two schedulers to own one Goal.
- Preserve a lightweight, validated checkpoint of verified progress, decisions,
  remaining work, blocker, and next step. The immutable objective and latest
  valid checkpoint are re-injected on every continuation; malformed checkpoint
  updates retain the prior value.
- Serialize Goal admission with manual sends and Plan-mode changes per Chat tab,
  and reconcile uncertain restart state before an explicit resume dispatches.
- Preserve dispatch identity across fast completion and cancellation races; wait
  for pending provider acceptance before terminal mutations cancel, and keep
  failed cancellations uncertain and safely retriable.
- Hide continuation prompts and checkpoint/status control blocks from the public
  transcript while retaining raw protocol only for the in-process Goal observer.
- Lock manual composer actions during active Goals, reconcile status with bounded
  version-aware refreshes, and improve status disclosure keyboard, screen-reader,
  and touch accessibility.
- See `docs/working-logs/2026-09-17-chat-goal-mode.md` for architecture, provider
  ownership, safety boundaries, and validation scope.

### fix: hung turns are reaped even while a session is being watched

- **Why now.** A TraeX chat session hung mid-turn (the model API stopped
  responding) and stayed stuck for ~3 hours with the Stop button doing
  nothing. The hang checks were nested inside the zero-subscriber idle-reap
  gate, so a session the user was actively viewing was never protected — the
  tailer blocked on `read_line` forever, and after a backend restart the
  in-flight turn was gone, leaving Stop as a no-op.
- **The change.** Two layers, both independent of subscriber presence:
  - **Stream inactivity timeout (primary).** The model API is streaming, so
    a healthy turn emits events continuously. If no event arrives for
    `STREAM_INACTIVITY_TIMEOUT_S` (10 min), the stream is dead — the turn is
    terminalized (cancelled) and its subprocess reaped. This catches a stuck
    turn fast.
  - **Total-duration cap (backstop).** A turn still in flight past
    `MAX_TURN_DURATION_S` (1 hr) is reaped, covering edge cases the
    inactivity check might miss.
  The idle-reap behavior for healthy in-flight turns is unchanged — they
  complete on their own.
- **Tests.** New regression tests keep a subscriber present and assert (a) a
  silent turn past the inactivity timeout and (b) a turn past the duration
  cap are cancelled, the transport stopped, and the terminal
  `TURN_COMPLETED (cancelled)` + `ERROR` events persisted. The full
  agent-stream suite (191 tests) and black/isort/mypy stay green.

### fix: sidebar status-light styling, shared session actions, and launcher UX

- **Status light.** The sidebar's working light used the blue accent (with a
  pulse) and attention used amber, diverging from the TabBar indicator. Colors
  now match the TabBar: working is warning yellow with a glow, idle green,
  attention red with a glow, offline dim. The unread "ping" ripple is smaller
  and paired with a persistent accent halo so the unread state stays legible
  between animation frames. The ripple ring was also rendering down-right of
  the dot: the global `* { box-sizing: border-box }` reset does not reach
  pseudo-elements, so the 1.5px border added onto the 8px ring (content-box);
  the `::after` now sets `box-sizing: border-box` and stays concentric through
  the whole animation.
- **Session actions in the sidebar.** Rename / Duplicate / Archive / Copy Link
  / Switch Env / Model used to exist only in the TabBar's ⋯ menu. They move
  into a new shared `TabActionsMenu.vue` mounted by both the TabBar and every
  sidebar row (hover-revealed, keyboard reachable, with inline row rename). The
  Switch Env modal and its preset manager move with it and additionally covers
  TraeX chat sessions (terminal-kind TraeX stays hidden — the backend rejects
  it). Sidebar rows use a container + inner primary button so the menu sits as
  a valid sibling control; the popover re-measures on open and on
  scroll/resize, opens mutually exclusively, and a failed create no longer
  records the directory or dismisses the dialog.
- **Launcher history and solo default.** The Create Session dialog remembers
  recently used working directories per target (local, or per remote server)
  in `localStorage` and offers them through a native dropdown on the Working
  Directory field, prefilled with the most recent one. New sessions now
  default to Solo Mode (still auto-off for Cursor/Terminal).
- **Tests.** Structural tests pin the shared menu on both surfaces, the
  aligned status colors, the cwd-history wiring, and solo default-on; lint,
  type-check, and the full frontend unit suite (401) pass.

### fix: harden the unified model and thinking-effort picker

- Cursor only groups effort-suffixed IDs when the live catalog provides family
  evidence, preserving standalone models whose real name ends in `medium` or
  `high`; labels are normalized when the effort word precedes `Thinking`.
- Codex and TraeX model discovery now follows pagination and retries after a
  transient failure. Unsupported legacy TraeX effort values are not forwarded.
- The picker reports the current mode's effective default effort, keeps its
  detail pane within filtered search results, and uses dialog/listbox semantics
  appropriate for its searchable two-level interaction.

### fix: the status light moves from the composer to the session sidebar

- **Why now.** The status light was added next to the Send button, but the
  place it is actually useful is the session sidebar: there, a light next to
  each session shows its status at a glance — which sessions are working,
  idle, need attention, or are offline — without clicking into any of them.
  The composer light was redundant (the Send/Stop buttons already convey the
  sending state) and just cluttered the input row.
- **The change.** Remove the composer status light (and its `chatStatus`
  computed). Each sidebar row gains a status light driven by the same
  backend-reported `agentStatuses` the TabBar uses: working (pulsing accent),
  idle (green), attention (amber), offline (dim). The status label (including
  any `status_text` detail) is exposed as the light's tooltip and accessible
  name. The tab-status logic (status map, fallback, label) is extracted into a
  shared `useTabStatus` composable used by both the TabBar and the sidebar, so
  it lives in one place and cannot drift between the two.
- **Tests.** The structural tests pin the sidebar status light (and its
  per-state colors) and the shared `useTabStatus` composable, instead of the
  removed composer light; lint, type-check, and the full unit suite stay green.

### feat: the TabBar joins the top bar (desktop), and a status light sits by Send

- **Why now.** On desktop the app had two stacked rows — the app-mode-bar
  (mode switch + tools) and, below it, the TabBar (tabs + new-tab). Merging
  them reclaims a row of vertical space for the conversation. Separately,
  once the per-pane header was gone there was no at-a-glance way to see
  whether a chat was running, idle, or failed.
- **The change.** On desktop the TabBar now renders inside the app-mode-bar —
  one unified row: mode switch, tabs (scrollable, taking the middle space),
  new-tab, and tools. The TabBar stays terminal-mode only (it is not shown in
  workspace mode, where it would have no effect). Mobile is unchanged: the
  app-mode-bar stays hidden and the TabBar remains the top row with its ⋯ menu.
  A small status light next to the Send button shows working (pulsing), idle
  (green), or error (red).
- **Restoring a minimal session label.** The previous change removed the
  per-pane header entirely, which left no session name in the content area —
  hard to distinguish panes at a glance. A minimal session-name pill now sits
  in the top-right corner of each pane (terminal and chat), so a pane can be
  identified without the cost of a full header row. The pill has a solid
  background so content does not show through.
- **Plumbing.** A shared `useViewport` composable backs the desktop/mobile
  switch; the TabBar is restyled via `.app-mode-bar .tab-bar` rather than a
  new prop.
- **Tests.** New structural tests pin the merged TabBar, the status light, and
  the session-name pill; lint, type-check, and the full unit suite stay green.
### feat: unify model and thinking-effort selection

- Replace the flat model picker and separate TraeX control with one compact
  `Model · Effort` trigger. Its two-column menu selects a model first and then
  one of that model's supported thinking levels; mobile uses a stacked layout.
- Discover model-specific effort metadata from the shared Codex/TraeX
  app-server `model/list` API. Persist the selected effort and inject it into
  `collaborationMode.settings.reasoning_effort` on the next turn.
- Normalize Cursor's parameterized model IDs into the same model/effort shape
  while preserving the exact provider model ID selected by the user. This
  removes the long flat list of near-duplicate Cursor models.
- Keep custom model IDs and static provider catalogs as fail-safe fallbacks.

### fix: complete TraeX Chat protocol handling

- Stop uses `turn/interrupt` with provider thread/turn IDs and waits for
  confirmation; a failed interrupt stops the app-server. Retired output cannot
  spill into a new turn.
- Apply the selected model and Solo permissions at thread creation/resume and
  on subsequent turns. Plan mode uses read-only access. Command/file permission
  requests render as Chat approval cards with matching JSON-RPC responses.
- Render command, file and other tool results plus provider errors in the
  shared Codex/TraeX timeline. Interrupted turns display as cancelled.
- Share Terminal launch wrappers and simplify transcript capability gating.
  Use the TraeX label consistently and honor all excluded provider types.
- Validation: 486 focused backend tests; frontend lint, type check, build and
  390 tests; live TraeX 0.205.1 model/permission and interrupt checks. See
  `docs/working-logs/2026-09-17-traex-agent-review.md` for the review scope.

### feat: add TraeX (`traex`) agent — terminal TUI and structured Chat

- **Why now.** TraeX CLI is the internal Codex fork (its `app-server`
  identifies as `Codex Desktop` and shares the `codex_core`/`codex_rollout`
  engine). It was installed locally but Hub could not launch or chat with it;
  its migrated default model (`GLM-5.1`) was also stale and crashed the TUI.
- **The change.** A new `traex` agent type joins `claude`/`codex`/`cursor`/
  `terminal`. Terminal tabs launch the `traex` TUI under tmux/ttyd (solo adds
  the Codex-style `--ask-for-approval never --sandbox danger-full-access`),
  wrapped so the pane falls back to a shell on exit. Structured Chat reuses the
  Codex JSON-RPC framing via `TraexNativeSession(CodexNativeSession)`,
  with explicit TraeX turn contracts and the bare `traex app-server` command
  (traex rejects Codex's `--stdio` flag; `stdio://` is its default listener).
  Live notification normalization reuses the Codex normalizer via a
  `TraexJsonlAdapter` subclass. The frontend gains a Trae option/avatar/solo
  hint, a model picker (20 slugs plus custom IDs), and shares
  the Codex working-indicator status classifier. Protocol equivalence
  (initialize/thread start, text/reasoning deltas, turn completed, Plan/Default
  modes) was verified live against traex 0.205.1.
- **Trade-off / scope.** Terminal tabs always start a fresh TUI — no rollout
  session-discovery/resume (Chat persistence is handled by the app-server's
  `thread/resume`); on-disk sessions live under `~/.trae`, not `~/.codex`, so a
  terminal TraeX tab fails closed to the raw terminal (it is never matched to a
  Codex rollout), and Chat edit-resend is hidden for traex. TraeX is **not** an
  autonomous workspace worker this wave: the workspace/resident/scheduled
  launchers do not offer it and the backend rejects `agent_type=traex` for
  workspace agents (open it as a standalone tab instead).
- **Tests.** `tests/test_traex_agent.py` (18 cases) pins the binary map, native
  factory/command (no `--stdio`), the transcript-discover fail-closed boundary,
  chat-kind never launching a TUI in tmux, chat-only `switch_env`, the
  solo/non-solo/fresh/reattach terminal launches, and the working-status
  classifier. A separate live transport smoke (manual) exchanged a real turn and
  normalized `turn_started → thinking_delta → text_delta("OK") →
  turn_completed`.

### refactor: drop the per-pane info header, tab icon becomes the agent avatar

- **Why now.** Every pane showed a small header ("C ch fix / Claude Chat ·
  native structured") that just repeated what the TabBar already shows — the
  active tab's name and kind. On mobile that redundant header cost a row of
  scarce space; on desktop it was visual noise.
- **The change.** The per-pane header is removed on all surfaces (the TabBar
  identifies the active tab). The tab's kind marker, formerly a text letter
  ("C" / ">_"), is now the `AgentAvatar` — the agent type's actual icon with
  its brand colors (Claude, Codex, Cursor, Terminal) — so the tab reads at a
  glance which agent it runs.
- **Trade-off.** The header's "Refresh terminal history" button goes with it.
  Terminal history still loads on mount; the manual refresh can be re-added
  (e.g. in the tab ⋯ menu) if it is missed.
- **Tests.** The structural test no longer expects a pane-header (and pins its
  absence); the tab-kind styling is reduced to spacing now that the avatar
  owns the visuals.

### fix: make the model picker scrollable and searchable

- **Why now.** With the model list now synced from the CLI, the catalog grew to
  ~160 entries, but the dropdown had no max-height/scroll and no search — it
  rendered the whole list and the user could not find a specific model.
- **The fix.** The menu is now a flex column with a bounded max-height
  (`min(420px, 65vh)`): a search input at the top filters the list by id or
  label (case-insensitive), the list scrolls independently, and the
  custom-model-id input stays pinned at the bottom. The search is focused when
  the menu opens and reset when it closes.

### feat: Cursor model list syncs from the CLI at runtime

- **Why now.** The Chat model picker's dropdown was a hardcoded list in the
  frontend, so when Cursor shipped new models (e.g. the Opus 5 family) they
  never appeared until someone manually edited the code.
- **The fix.** The backend is now the single source of truth. Cursor's model
  catalog is discovered at runtime via `agent --list-models` (parsed, cached
  with a 10-minute TTL — 1 minute on probe failure so recovery is quick) and
  surfaced on the existing session capabilities; claude/codex, whose CLIs have
  no list-models flag, fall back to a curated static list. The frontend's
  hardcoded `MODEL_OPTIONS` is deleted; the picker reads `available_models`
  from capabilities and shows each model's label. The custom-model text input
  is unchanged.
- **Also.** `CodexNativeSession.prepare_capabilities` overrode the base hook
  without calling `super()`, which would have skipped model discovery for
  Codex — the override now calls `super()` first.
- **Tests.** New tests in `test_agent_stream_native.py` cover the parser (ANSI
  / marker stripping, malformed-line skipping), capabilities population, the
  static fallback on probe error, process kill on probe timeout, single probe
  under caching, and the static path for claude/codex.

### fix: Chat edit-resend works again (and shows its errors)

- **Why now.** In a Chat tab, editing a previously sent message opened the
  edit box, but clicking "Resend" always failed with "could not locate
  provider transcript file" (409). The edit-resend flow locates the provider
  transcript via `discover_source` → `resolve_cwd` → `_claude_project_dir_for_cwd`.
- **Root cause.** A direct Chat tab created with a cwd that goes through a
  symlink (macOS `/tmp` → `/private/tmp`) stored the *unresolved* cwd. The
  Claude project dir is derived from the *real* path, so the unresolved path
  encoded to a non-existent project dir and discovery failed. The normal
  Chat tailer never hit this because it drives the native transport directly
  (it does not use `discover_source`); only edit-resend locates the transcript
  this way.
- **The fix.** `resolve_cwd` now symlink-resolves the cwd before it is used
  to derive a project dir, so edit-resend finds the transcript. Separately,
  the edit form's `v-memo` dependencies did not include `editError` /
  `isEditSending`, so a failed resend's error was set but never rendered —
  the failure was invisible. The memo now tracks both while a turn is being
  edited, so the error (and the "Sending…" state) actually show.
- **Tests.** New `test_edit_resend_discovery.py` pins `resolve_cwd` symlink
  resolution (and the empty/plain-path edge cases) and verifies
  `discover_source` finds a transcript through a symlinked cwd.

### fix: a finished Chat turn folds as soon as a newer turn starts

- **Why now.** The fold rule kept the newest *completed* turn open, so once a
  second turn was in flight the first turn stayed expanded for the whole time
  the second turn ran — scrolling back to review history showed the full
  process instead of the folded conclusion, which read as folding having
  stopped working.
- **The fix.** The turn that stays open is now the newest turn (running or
  completed), not the newest completed turn. A finished turn therefore folds
  the instant a newer turn starts, while the turn being read still stays open
  until the user moves on.
- **Tests.** A new behavior test pins the transition — with a finished turn and
  a newer running turn, the first is foldable and folds to its header plus
  answer; the wiring test now checks `latestTurnKey`.

### feat: copy link teaches an agent how to read the conversation

- **Why now.** "Copy Link" produced a bare `?tab=<id>` URL. A human opening it
  in a browser is fine, but the link's other audience is an AI agent in
  another session — and handed just the URL, an agent has no obvious way to
  resolve it to the conversation. The transcript endpoint already existed
  (`GET /api/tabs/{id}/stream/events`, paged JSON); the gap was discoverability.
- **Hint in the copied text.** Copy Link now writes the clean URL on the first
  line (so it stays clickable and paste-able into a browser) followed by a
  short hint pointing an agent at the `stream/events` endpoint and its paging
  convention. The hint travels with the link, covers every agent type, and
  costs nothing until a link is actually copied.
- **Review fixes.** The same change ships the two MAJORs the multi-agent review
  found: `ensure_tab_running` now refuses to restart an archived tab (terminal
  WebSocket / proxy iframe / reconnect can no longer silently undo an archive
  and leave a hidden live process), and `unarchiveTab` returns a boolean so the
  deep-link handler only shows "Restored archived session" on real success —
  a failed restore no longer toasts a contradictory confirmation.
- **Tests.** New `buildTabShareText` tests cover the first-line URL, the events
  endpoint hint, and tab-id encoding; a backend test pins the archived-tab
  guard in `ensure_tab_running`; and a structural test guards the
  `unarchiveTab` boolean contract and the `if (restored)` toast gate.

### feat: mobile gets a slide-out session drawer

- **Why now.** On mobile the desktop sidebar is hidden, which left phone
  users with no session navigation and no way to open the archive browser —
  the archive itself and deep links already worked, they just had no entry
  point. This mirrors the Paseo/Codex mobile pattern of a slide-out session
  list.
- **Drawer.** A "Chats" item in the mobile app menu (⋯) opens a left
  slide-out drawer that lists chat sessions grouped by working directory —
  reusing the same `chatTabsByCwd` grouping as the desktop sidebar — with
  text search and per-group collapse. Selecting a session loads it into the
  active pane and closes the drawer; the backdrop and Esc also close it.
- **Archive entry.** The drawer's "Archived (N)" footer opens the existing
  archive panel above the drawer, closing the navigation gap. The archived
  count is now fetched on mount so it is accurate from first paint.
- **Tests.** A new `mobileDrawer` test guards the specific bugs caught in
  review: the backdrop uses `@click.self` so panel interactions don't close
  it, the empty state is gated on having no groups, the backdrop and panel
  are siblings so the slide leave animation fires, and the filter resets on
  each open.

### feat: chat sessions get a sidebar, an archive, and a deep link

- **Why now.** The Chat UI had nearly reached Codex on the conversation
  itself, but three gaps kept sessions from being first-class objects:
  navigation was a flat top tab bar with chat and terminal mixed together,
  history had only hard delete with no way to browse what was set aside, and
  there was no way to point another conversation at a session. All three are
  the same problem — making a chat session *addressable* — so they ship
  together.
- **Sidebar.** A collapsible left sidebar lists chat sessions grouped by
  working directory, with text search, per-group collapse, and a hover
  shortcut to archive. Clicking a session loads it into the active pane. The
  collapse state persists across reloads; terminal tabs never appear, and the
  sidebar hides on mobile where width is scarce.
- **Archive.** Archiving soft-deletes a session: it releases the ttyd, tmux
  and agent resources (the expensive part) but keeps the JSONL history (the
  cheap part) — the inverse of a terminal tab's cost structure. A dedicated
  drawer, opened from the "Archived (N)" button at the sidebar's foot (the
  entry point that was missing), lists archived sessions and offers Restore
  plus a two-step permanent delete. Restoring cold-starts the session back
  into a pane.
- **Deep link.** "Copy Link" in the tab menu copies a `?tab=<id>` URL.
  Opening it loads that session, auto-restoring it from the archive if
  needed; a link to a session that no longer exists toasts and cleans the
  URL. Browser back and forward re-resolve the link, while switching tabs
  inside the app does not touch history.
- **Tests.** New unit tests cover `groupChatsByCwd` and `cwdLabel`,
  `buildTabLink`/`parseTabDeepLink`, and `writeClipboard` (both the
  `navigator.clipboard` path and the `execCommand` fallback). The
  `forkFromTurn` test, which transpiles the real store, now resolves the
  store's new `chatGroups` import the same way it resolves `pinia` and `vue`.

### fix: an answered question card stays answered

- **Problem.** `approval_resolved` was never persisted in any real session —
  every session on this machine had `approval_required` events and not one
  resolved. Answering a card therefore left it looking unanswered after a
  reload, and it could be submitted again as raw JSON. The cause is order of
  events, not a race: Claude and Cursor have no blocking-question channel, so
  the tool returns a placeholder, the turn **completes**, and only then does the
  user answer. The tailer dropped its pending-card tracking at turn completion
  ("a completed turn can no longer answer a pending card"), so the answer found
  an empty set. In a live session the card and the turn end are three seconds
  apart, so the window is missed every time.
- **Fix.** Pending cards survive the turn that owns them. Each entry already
  carries the card's own `turn_id`/`run_epoch`, so a late answer is stamped with
  the turn that owns the card rather than whatever is running now — which is
  what the resolved event needs to land on the right card. The claim that a
  completed turn cannot answer a pending card is true for Codex, whose turn
  blocks on the question; it is false for Claude and Cursor, and the tracking
  now serves both.
- **Tests.** New `test_native_claude_answer_after_turn_end_emits_approval_resolved`
  follows the production order (card → turn completes → answer). The existing
  resolution tests sent the answer with no `turn_completed` in between, which is
  why they passed while no session ever recorded a resolution; the new test
  fails on the old code with `timed out waiting for persisted APPROVAL_RESOLVED`.
- **Not covered:** a backend restart between the card and the answer still loses
  the in-memory tracking, so that answer would persist nothing. Recovering the
  card from the durable stream needs the answer payload to identify which card
  it answers, which it does not carry today.

### fix: an approval card no longer blocks folding its turn

- **Problem.** A turn holding an approval card was left entirely whole, on the
  reasoning that folding would hide a control the user must click. In practice
  that kept approval-heavy sessions unreadable: one card among hundreds of
  steps blocked the fold, so three turns of a live session rendered 114, 81 and
  19 process blocks respectively with no way to collapse them.
- **Fix.** Approval cards fold with the rest of the record, and only an error
  stays pinned — folding it would bury the reason a turn failed. Errors being
  pinned rather than disqualifying is the point: `splitTurnProcess` now reports
  `before` (the region in arrival order), `pinned` (what must stay visible) and
  `delivery`, and refuses only a turn that is still running, never spoke, or
  kept working past its last words.
- **Why unanswered cards fold too.** Pinning unresolved cards was the first
  attempt and it did not survive how cards are actually answered: the agent
  asks, the tool returns the placeholder, and the user replies in the **next
  message** rather than through the card. That reply is ordinary text, so
  `approval_resolved` is never emitted and `resolved` stays false forever —
  making "pin the unanswered card" mean "never fold this turn", which is the bug
  being fixed here. A card that may still be waiting is not pinned — it can only
  be folded once it is history, and the header names it so it does not disappear
  silently.
- **The header counts what it hides.** A card folded in with the process is
  named in the fold header (`过程 · 12 个工具调用 · 1 张审批卡 · 2m`), because the
  header is the only thing left on screen — a question the user may never have
  answered must not vanish without a trace.
- **Verified on the session that reported it:** its foldable turns render
  `过程 · 73/50/11/16/15 个工具调用` (the session kept growing while this was
  written, so the count moves) with zero thinking and tool cards, where three of
  them previously showed 114, 81 and 19 uncollapsible blocks.
### feat: type your own answer into an approval card

- **Problem.** The listed options are the agent's guess at the answer, not the
  whole space of them. When none fitted there was no way to say so: the card
  offered only the options it was given, and the submit button stayed disabled
  until one of them was picked.
- **Fix.** Every question now carries a free-text field under its options
  (`其他（自己输入）`, or `其他（可多选，自己输入）` for a multi-select). The
  text is held apart from the ticked options and merged with them only on
  submit, so the two can never be confused for one another; the merged result
  satisfies the completion check, travels in the same `ask_question_response`
  payload, and is what the agent reads. On a single-select question typing
  clears any ticked option, and ticking an option clears the text — one answer,
  not two. On a multi-select the text joins whatever is ticked. Blank input
  selects nothing, so an emptied box leaves the question unanswered and the
  button disabled rather than submitting whitespace. Styled dashed so it reads
  as one more choice in the set.

### fix: message actions become a Codex-style row under the message

- **Problem.** Three defects in the same area, reported together. The hover
  actions were a cluster pinned over the turn (`position: absolute`), which
  **sat behind the user bubble** — the bubble is itself positioned and later in
  the DOM — so the edit button could not be clicked at all; a browser reports
  the bubble intercepting the click. The row was also cramped (6px) with no
  time, and inline editing forced `min-width: 320px` and drew a bordered dark
  box inside the blue bubble, so a two-character message opened a wide bubble
  holding an empty-looking form.
- **Fix.** The actions are now a hover-revealed row **under** the message, in
  normal flow: the message's own row carries ✎ 编辑 and the message's clock
  time, and the turn closes with a second row carrying Fork from here and the
  turn's clock time. Spacing is 14px with a 20px minimum height, so the row has
  room for the buttons and the time and does not shift the thread when it
  appears. The time label uses the muted token rather than the subtle one at
  75% opacity, which measured 2.47:1 in dark and 2.05:1 in light — both under
  the 3:1 floor — and the inline editor's focus ring is 2px at 65% where the
  first pass drew a 1px ring at 45% (2.43:1). Inline editing drops the forced width, and the textarea renders as
  the message itself — no border, no fill, one focus outline — so the bubble
  sizes to its content (measured: 344px → 264px on a short message).
- **Tests.** `structuredPaneEditGuard.test.mjs` now asserts the contract rather
  than the old placement: the row is not absolutely positioned, it reserves gap
  and height, the message row carries the edit action, the turn row carries
  fork and the answer's clock time, and inline editing neither forces a wide
  bubble nor draws a box.

### feat: per-message timestamps in the Chat transcript

- Text parts now record when the message they render **began** (`at`), taken
  from the creating delta's `created_at`. Extending a message keeps that
  original time: a transcript reports when a message started, not when it grew
  last.
- Each action row reports its own message's time: the row under a user message
  reports when it was sent, and the row closing a turn reports the last thing
  the turn said. Measured live, the two now differ (23:02 for the question,
  23:10 for the answer) instead of both reporting the turn. A turn that has not
  spoken yet renders no label rather than an empty one.
- Only text parts carry a timestamp: they are what the transcript presents
  per-message, while thinking and tool parts fold into a process line that
  already reports the turn's elapsed time.
- **Known limitation.** These labels trust `created_at`, which is the
  normalize-time wall clock. A turn streamed live carries the real time; a turn
  whose history was imported from a provider transcript has every event stamped
  with the import time, so all its messages would read as "now". The elapsed
  label beside a folded process already refuses such spans (`turnElapsedMs`
  floors at one second); the clock labels have no equivalent guard, because
  there is no span to measure on a single message. Fixing it properly means
  mapping provider timestamps at backfill time. No session on this machine
  currently exhibits the shape — all were streamed live.

### fix: edit action moved off the message, and a disabled button that says so

- **Problem.** Two defects in the turn hover actions, reported together.
  The ✎ edit button was `position: absolute` on the user bubble
  (`top: -10px; right: -8px`), so on a short message it sat over the tail of
  the text. And because the fork button was anchored separately to the turn's
  top-right, the two landed on top of each other — measured at 14 px of
  horizontal overlap. Separately, the edit button is `:disabled` whenever any
  turn is running (most of the time in an active chat), and it had **no
  disabled styling at all**: full opacity, `cursor: pointer`, no feedback —
  it looked clickable and silently swallowed clicks.
- **Fix.** Both actions now live in the one hover cluster as flex siblings, so
  they lay out side by side and the edit button inherits show/hide from the
  cluster instead of being pinned over the message. The disabled state gets an
  explicit rule (dimmed, `cursor: not-allowed`), so the reason for the tooltip
  is visible before you click. Wired-but-unstyled is the failure mode here: the
  guard that disables the button already existed and was already tested.
- **Tests.** `structuredPaneEditGuard.test.mjs` gains four assertions: the edit
  button is inside the cluster, is not absolutely positioned, the cluster lays
  out rather than stacks, and a `:disabled` rule exists that dims and does not
  claim clickability. `structuredPaneImageMessage.test.mjs` no longer ends its
  match on the hover button — that anchor assumed the button lived in the
  bubble; it now runs to the status row after the user row.

### feat: fold the working process of finished Chat turns

- **Problem.** Every finished turn rendered its whole working history inline —
  thinking blocks, tool cards, and the narration between them, interleaved with
  the answer — so scrolling back through a conversation meant re-reading every
  step the agent took. Separately, a long thinking or tool card could only be
  collapsed from the summary at its top, so once expanded past the viewport the
  only way to close it was to scroll back up.
- **Fix.** A completed turn is split at its **last** text part: everything
  before it is the working process, the last text part is the delivered answer.
  The split only applies when the turn actually stopped there — a turn cancelled
  mid-tool, or one that ran out of room, has narration where an answer would be,
  and folding it would leave tools and thinking on screen beneath a header
  claiming to have hidden them.
  Historical turns render the process as one line — `过程 · 19 个工具调用 · 50s`
  — that doubles as the toggle for the detail beneath it. The header keeps its
  place in both states and only the detail below it grows, so expanding never
  shifts the control out from under the pointer and collapsing is the same
  click in the same spot; open, the header pins to the top of the timeline so a
  process taller than the viewport can still be closed. The newest completed
  turn stays open so the turn being read never collapses mid-glance, and a
  process holding an approval card or an error is never folded: that would hide
  a control the user still has to click, or the reason the turn failed.
- **Escape hatch.** Thinking and tool cards gain a footer `收起` button, and
  their summaries are now `position: sticky` so the toggle stays reachable at
  any scroll depth. `.tool-card`'s `overflow: hidden` becomes `overflow: clip`,
  because `hidden` would make the card its own scroll container and silently
  disable sticky.
- **Providers.** Codex streams its plan through the same `text_delta` the answer
  uses, so a plan update arriving last would be taken as the delivered answer —
  and the real answer would be folded away with the process. Plan deltas now
  carry a `plan` flag the fold reads; they render exactly as before. Cursor
  needed no change: its event shape already folds correctly, verified against
  live sessions.
- **Reuse.** `parseTimestampMs` / `formatElapsedDuration` move out of
  `AgentWorkspaceView.vue` into `utils/duration.ts` so both timelines format
  elapsed time the same way instead of drifting apart.
- **Tests.** New `chatProcessFold.test.mjs` covers the split rules (running
  turn, no delivered text, approval or error in the process), elapsed-time
  flooring, the folded/expanded part lists, and the component wiring: the
  `v-memo` deps, the newest-turn exclusion, and the `overflow: clip`
  prerequisite for sticky.

### fix: a cancelled Chat reader no longer looks like a provider failure

- **Problem.** `ProviderSession.stop()` cancelled an in-flight one-shot stdout
  reader without retiring its generation, so the EOF sentinel the reader's
  `finally` publishes — which reports *our* cancellation, not the provider's end
  of stream — arrived carrying the **live** generation, and `read_line` returned
  it as a genuine EOF. The tailer then synthesized `provider exited without a
  completion record` for a turn that had already rendered its complete answer:
  the final delta and the provider's `result` record were both lost, the turn
  was marked failed, and because the provider had in fact exited cleanly the
  message was the fallback rather than an exit code. That branch logged nothing,
  so the incident left no trace in `backend.log` and was reconstructed only by
  diffing the persisted event stream against the provider's own transcript.
- **Fix.** Reader retirement now has a single owner: `_terminate_process`
  invalidates the stdout generation before it cancels the reader, so every
  caller — shutdown (`stop`), cancellation (`cancel_active_turn`), and turn
  rollover (`_spawn_oneshot`) — retires the reader it is about to kill and none
  can forget to. The explicit advances in `cancel_active_turn` and
  `_spawn_oneshot` are removed; the advance per spawn stays exactly one, which
  is what Cursor's staged-image bookkeeping relies on. The fallback branch now
  logs the exit error, so a genuine missing-completion failure is visible in
  `backend.log`.
- **Tests.** New regression asserts that a `stop()` during an in-flight turn
  leaves the reader's sentinel tagged with a retired generation (red before the
  fix: `assert 1 < 1`). It pins the invariant on state instead of waiting on
  `read_line`, so it is deterministic and adds no wall-clock budget.

### feat: Chat tab keep-alive — switching tabs preserves pane state

- **Problem.** Switching between Chat tabs lost pane state: the scroll
  position was force-pinned to the tail, `<details>` expand/collapse state,
  draft text, attachments, and queued messages were all wiped. Two paths
  caused this: a Chat→Chat prop change ran a `tabId` watcher that reset the
  composer, and a Chat→Terminal switch destroyed the component via `v-if`.
  The history LRU beneath it held only 3 entries, so the 4th chat tab was
  evicted and triggered a full network reload.
- **Fix.** `StructuredPane` is now keyed by `tabId` inside a bounded
  `<KeepAlive :max="8">` (`TerminalPane.vue`), so each chat tab owns a cached
  instance — switching tabs deactivates instead of destroys, preserving DOM,
  scroll, draft, attachments, and expand state. The stream is owned by the
  active pane: `onDeactivated` stops it (caching history) so cached panes
  don't hold open SSE/long-poll connections; `onActivated` resumes from the
  cached snapshot (`reconciling`, no full reload). The activation gate skips
  its force-pin when the timeline was already revealed, so a user's reading
  position (including a scrolled-up, detached view) survives the switch. The
  dead `tabId` watchers are removed. The global history LRU
  (`agentStreamHistoryCache`) is expanded from 3 to 12 as the safety net for
  panes evicted from KeepAlive.
- **Tests.** New `tests/tabKeepAlive.test.mjs` locks the KeepAlive structure,
  the activate/deactivate lifecycle, and the reactivation guard. Three
  existing source-text tests updated to encode per-instance isolation instead
  of the removed `tabId` watcher.

### feat: Fork a new chat tab from a specific turn

- **What.** Each turn in a Chat tab's structured pane now has a hover-revealed
  "Fork from here" action. It creates a new tab that deep-copies the source
  tab's structured history up to and including that turn (0-based ordinal) and
  starts a fresh provider conversation with the same launch configuration.
- **How.** `POST /tabs/{tab_id}/fork` (body `{ordinal}`) reads the source
  tab's stream events, groups them into turns via
  `_group_event_turn_end_indices` (mirrors the frontend's `resolveTurn`
  grouping), truncates at the ordinal, creates the forked tab, and rewrites the
  copied events to the new tab's identity. Returns 404 for a missing source tab
  and 400 for an out-of-range ordinal.
- **Provenance.** The forked tab records `forked_from_tab_id` and
  `forked_from_ordinal` for traceability.
- **Trade-off.** The forked tab shows the copied history but the provider
  (Claude/Cursor) starts without conversation memory — provider session forking
  is only natively supported by Codex, so this keeps the feature uniform across
  providers.

### fix: Fork no longer overrides the user's tab switch, and times out instead of hanging

- **Race.** `forkTab` read `activeTabId`/`activePaneId` only after the `await`,
  so clicking Fork on tab A and switching to tab B before the backend responded
  assigned the fork to the pane the user was now looking at — silently
  displacing tab B. The fork now captures the source tab before the request and,
  on resolve, auto-switches only if the active pane still shows the source tab.
  If the user switched away, the fork is created in the background and a
  non-intrusive "Fork created: <name>" toast is shown instead.
- **Timeout.** The fork `fetch` had no timeout, so a hung connection left
  `forkingOrdinal` set and the fork buttons stuck forever. It now uses an
  `AbortController` with a 30s timeout; on abort the request is canceled,
  `forkingOrdinal` resets, and a "Fork timed out — please try again" error is
  shown.

### feat: block edit-resend while a turn is running

Adds a guard so edit-and-resend cannot interrupt an in-flight turn:

- **Backend (authoritative).** Before stopping the current tailer, the
  edit-resend path checks the native transport's `turn_in_flight` under the
  tailer's `_send_lock`. If a turn is running, it raises
  `EditResendTurnInFlightError`, which the API maps to **409 Conflict**; the
  tailer is restored to the manager (not orphaned) and the turn is left
  untouched. The check and the stop both run under `_send_lock`, closing the
  race where a `send_message` could start a turn after the check but before
  the stop. A documented micro-window remains only if a send creates a brand
  new tailer in the instant between the pop and the restore.
- **Frontend (UX).** The hover edit button is now `disabled` while
  `turnInFlight` is true, with a tooltip ("A turn is currently running")
  explaining why. `startEdit` also bails early as a second layer. The backend
  409 remains the authoritative fallback.

### fix: edit-resend data-loss — snapshot/restore, per-session lock, content-based turn mapping

Hardens the edit-and-resend path against permanent conversation loss:

- **Snapshot/restore (CRITICAL).** Before truncating either the Hub event
  store or the provider transcript, both files are copied to `.edit-bak`
  sidecars. The truncate→fork→send sequence is wrapped in a try/except; on
  any exception both files are restored from the snapshots (byte-identical
  to before the edit), the sidecars are cleaned up, and the original error
  is re-raised. On success the sidecars are discarded. Invariant: after a
  failed edit-resend the conversation is byte-identical to before the edit.
- **Per-session lock (HIGH).** An `asyncio.Lock` keyed by session id is held
  across the entire edit-resend. Concurrent edits wait (not fail fast) so
  they never interleave; the second edit proceeds once the first releases
  the lock.
- **Content-based turn mapping (HIGH).** The previous code assumed the Hub
  `turn_started` count equals the provider user-message count, which breaks
  when a turn's provider delivery failed (Hub has the turn, the transcript
  does not), shifting the fork onto the wrong message. The edited turn is
  now matched to a provider user message by *content* (the turn's summary
  text), disambiguated by ordinal. If no provider message matches, the
  edit fails fast with a 409 before any truncation rather than guessing.

### feat: edit-and-resend user messages + code block syntax highlighting

Two features for the structured Chat UI:

- **Edit resend.** Users can edit one of their already-sent user messages
  and rerun the conversation from that point. Hovering a user bubble reveals
  an edit button; clicking it swaps the bubble for an inline textarea with
  Resend / Cancel. On resend, the backend truncates the event store at the
  target turn, forks the provider's transcript file (preserving records
  before the edited user message), restarts the transport with a fresh
  session, and sends the edited text — the conversation reruns from the
  edited point. Provider-specific user-message predicates handle Claude
  (JSONL), Codex (rollout JSONL), and Cursor (JSONL) transcript formats.
  API: `POST /sessions/{id}/stream/edit-resend` and
  `POST /tabs/{id}/stream/edit-resend`.
- **Syntax highlighting.** Markdown code blocks now render with highlight.js.
  The highlighter is lazy-loaded via a dynamic `import()` so it never
  contributes to the first-load bundle (the first-load JS grew by only
  ~1.6 kB gzip; the ~55 kB gzip highlighter chunk loads on demand). When
  the chunk finishes loading, a version counter bumps and the per-block
  render cache invalidates, re-rendering code blocks with real highlighting.
  The `common` bundle ships ~40 languages (JavaScript, TypeScript, Python,
  Bash, JSON, YAML, CSS, XML, SQL, Go, Rust, Java, C/C++, Dockerfile,
  Diff, …). Language aliases (js, ts, py, sh, yml, html, md, etc.) are
  normalized to canonical highlight.js names. Highlighted markup is
  DOMPurify-compatible (hljs spans survive sanitization). Token colors
  are mapped to CSS variables for dark/light theme support.

### fix: Chat tab env overridden by user-level settings.json (relay 403)

- **Root cause.** Chat sessions spawn a per-turn one-shot
  (`claude --print --input-format stream-json ...`) whose tab env (provider
  base URL + token) only arrived via the **process environment** — the
  lowest-precedence env source in Claude Code. Any env block in user-level
  `~/.claude/settings.json` (e.g. a global internal-relay override) silently
  overrode the tab's provider settings, so a tab configured for a custom
  endpoint (e.g. DeepSeek) actually called the relay with that endpoint's
  model name → `403 Access denied for model`. Terminal tabs were unaffected
  because their launch command passes `--settings <tab>.settings.json`, a
  CLI-precedence settings source that beats user-level settings.
- **Fix.** Chat one-shot commands now append the **same** per-tab settings
  file (`--settings <runtime_home>/launch_env/<tab_id>.settings.json`) when it
  exists (`ClaudeNativeSession._build_command`). The file is written on every
  env mutation path — tab creation, restore from `tabs.json`, `switch_env`
  (including the no-respawn Chat branch), and `update_tab` — via a shared
  `TTYDProcess._write_launch_settings_file` helper (chmod 600, guarded to
  local Claude tabs with env). Existing tabs are self-healing: the next
  `switch_env` or backend restart (restore path) regenerates the file.
- **Tests.** Native command building includes/skips `--settings` by file
  presence; Chat `switch_env` refreshes the file; Chat tab creation writes it;
  remote and non-Claude tabs never write it.

### fix: AskUserQuestion option chips unclickable (v-memo skipped selection re-render)

- **Root cause.** `StructuredPane.vue` memoized each timeline turn with
  `v-memo="[turn.renderRevision, erroredAttachments.size]"`. The approval
  card's selected/resolved/disabled state lives in component refs
  (`questionAnswers`, `resolvedApprovalKeys`, `isSending`) that were **not** in
  the deps array. Clicking an option updated the reactive state (and triggered
  a re-render), but `v-memo` saw unchanged deps and skipped re-rendering the
  turn subtree — so the chip's `:class` selected state and the submit button's
  `:disabled` binding never re-evaluated. The card looked frozen.
- **Fix.** Extracted the per-approval selection logic into a new
  `useQuestionAnswers` composable and added a pure `approvalStateSignature`
  helper. The turn's `v-memo` deps now include `turnApprovalSignature(turn)`,
  which folds each approval's answers + resolved flag (and the `isSending`
  gate) into the memo key. Turns without approvals short-circuit to `''`, so
  the long-history memoization perf optimization is preserved.
- **Tests.** New `useQuestionAnswers.test.mjs` (single/multi-select toggle,
  selected-state reflection, submit gating, resolved states, reset, signature
  reactivity) and `structuredPaneApprovalMemo.test.mjs` (source-level guard
  that the `v-memo` deps include the approval signature).

### feat: scheduled tasks (cron / interval / one-off)

A durable scheduled-task mechanism, modeled on Codex's scheduled executions
but extended with a Hub-native task variant. A `ScheduledTask` fires an action
when its next-run time arrives, on a cron / interval / one-off basis, and is
persisted to `STATE_ROOT/scheduled_tasks.json` (atomic write) and driven by the
5-second background monitor loop. Three kinds:

- **`tab_message`** — type a message into an existing terminal tab's pane and
  submit it. This is the agent self-scheduling primitive: an agent calls the
  `claude-hub schedule` CLI (which hits the scheduling API) to register a
  schedule that re-messages its own tab on a cron / interval basis. The agent
  learns its own tab id from the `CLAUDE_HUB_TAB_ID` environment variable,
  which the Hub injects into every tab's environment. The UI's target picker
  lists plain terminal tabs (a working directory, no belonging workspace).
- **`new_session`** — create a new session in a workspace and send it a message
  (manual one-off execution, like Codex's "create a new session to execute").
  One-shot only.
- **`hub_task`** — publish a Hub-native system-internal task on a caller-owned
  ephemeral orchestrator. The task runs the normal reviewed flow; on worker
  completion it is auto-DONE (skipping human review) and the ephemeral session
  is auto-deleted — no agent / reviewer resources held.

Hardening from a sub-agent review:

- Per-task fire lock with an in-lock eligibility re-check prevents the 5s tick
  and a manual run-now from double-firing the same task.
- `new_session` / `hub_task` best-effort delete their ephemeral session on a
  send/dispatch failure so a failed fire doesn't strand it; `hub_task` also
  marks the internal task `FAILED`.
- `new_session` restricted to one-shot (a recurring `new_session` would leak a
  session per fire); recurring execution uses `hub_task`, which auto-cleans.
- A failed fire now returns 500 and the CLI exits non-zero (was 200 / exit 0);
  a disabled task returns 400.
- The cron next-run search window is extended to ~4 years so Feb-29-only
  schedules (e.g. `0 0 29 2 *`) aren't killed by a 366-day window.
- Whitespace-only names are rejected on create and update.
- Frontend: `runTask` re-fetches authoritative state after fire (the run result
  omits `enabled` / `next_run_at`, which change on fire); list-action errors
  render in a shared dismissible banner (were only rendered in the edit view);
  the enable toggle gets an `aria-label`.
- The `tab_message` kind (formerly `session_message`) targets a terminal tab by
  `tab_id` rather than a managed session; the fire path types into the tab's
  tmux pane. `CLAUDE_HUB_TAB_ID` is overlaid at the env-render boundary (not
  stored on the persisted `env`) so it survives `switch_env` and never leaks
  into user config or reuse matching.
- See `docs/working-logs/2026-09-08-scheduled-tasks.md`.

### fix: mobile floating ball hidden in chat UI

- The `MobileControls` floating keyboard ball (bottom-right) was still rendered
  over the chat UI (`StructuredPane`). It is now hidden there; it only shows
  over the plain terminal view.

### fix: Cursor image temp-file lifecycle across turns

Three hardening fixes for the Cursor image-attachment temp files, found by
code review and covered by a new multi-turn regression test:

- **Cross-turn clobber leaked/deleted the wrong turn's files.** In-flight
  image paths were held in a single shared `_inflight_images` slot. When turn
  N's one-shot process lingered past `TURN_COMPLETED` and turn N+1 spawned,
  turn N+1 overwrote the slot *before* `_spawn_oneshot` cancelled turn N's
  lingering drain — so that drain's cleanup deleted turn N+1's files (and
  leaked turn N's). In-flight files are now keyed by stdout generation
  (`_inflight_images_by_gen`); each drain pops and deletes only its own
  generation in its `finally`, and `stop` sweeps any generations still
  registered.
- **Buffered-write error was swallowed.** `_stage_images` wrote the bytes
  without flushing, so a write failure (e.g. ENOSPC) only surfaced at
  `close()`, whose `OSError` the `finally` swallowed — silently staging a
  truncated file the model would then read. An explicit `f.flush()` makes the
  error surface at the write, triggering the unlink + re-raise path.
- **Cancellation leaked in-flight files.** `_send_text`'s spawn-failure
  cleanup caught only `Exception`, but `asyncio.CancelledError` is a
  `BaseException`; a cancellation between registering the in-flight files and
  creating the reader task skipped the cleanup. It now catches
  `(Exception, asyncio.CancelledError)`.

### feat: Cursor Chat supports image attachments

- The Cursor Chat composer now accepts pasted/attached images. Cursor was the
  only provider with `supports_images = False`; flipping it to `True` opens the
  existing pipeline (the frontend attach control and paste handler are already
  gated on `caps.supports_images`, so no API/UI change was needed).
- Cursor's native CLI has no structured image-input flag, so images are staged
  to 0600 temp files under an app-owned 0700 `runtime_home/tmp/cursor-images/`
  directory and referenced by absolute path in a sentinel-wrapped prompt block
  (`<<<HUB_IMAGE_ATTACHMENT_V1>>>`); the model reads them with its multimodal
  Read tool. Validated empirically against the real CLI for images both inside
  and outside the workspace.
- Temp files are deleted when the one-shot process exits (a `_drain_oneshot_stdout`
  override clears the in-flight set after the base drain awaits process exit)
  and on `stop`; a startup `cleanup_cursor_temp_dir()` removes orphans from a
  crashed process under the `BackendInstanceLock` single-ownership guarantee.
- The injected image block is stripped on transcript read (mirroring the
  question-protocol block) so the file paths never reach the persisted timeline
  or the UI; the two strips compose in either order.
- See `docs/working-logs/2026-09-07-cursor-chat-images.md`.

### feat: production deployment mode — FastAPI serves the built SPA

- `start.sh` now defaults to **production mode**: it builds the frontend
  (`pnpm build`) and runs a single uvicorn process (no `--reload`) that serves
  both the API and the built SPA on `:8173`. `./start.sh --dev` keeps the old
  vite-dev (`:5173`, HMR) + uvicorn `--reload` (`:8173`) behavior for active
  development.
- The backend serves the SPA via a `StaticFiles` mount gated on a new
  `serve_frontend` setting (default off; `start.sh` exports
  `SERVE_FRONTEND=true`). When the flag is off or `frontend/dist` is absent
  (dev/CI), `/` falls back to the JSON API info so the backend tests that
  assert on it stay green. The app has no vue-router, so `html=True` serves
  `index.html` at `/` and 404s unknown paths; API/health/docs routes are
  registered first and win route-ordering. COOP/COEP headers are applied to
  static assets too.
- This eliminates the vite dev HMR WebSocket, whose drop in background tabs
  triggered a full `location.reload()` — the reported "switch back to the tab
  and the page reloads" bug. It also stops spurious backend restarts on code
  merge (no `--reload`). Single worker only: the Hub is stateful (tmux
  sessions, ttyd/WebSocket connections, in-memory state), so multiple workers
  would break state sharing.
- `docs/DEPLOYMENT.md` updated: tunnel/reverse-proxy examples now target
  `:8173` (single origin) and the 启动服务 section is production-first.

### fix: chat question cards wait indefinitely instead of auto-timing-out

- Interactive question cards (Claude `AskUserQuestion`, Cursor `AskQuestion`)
  no longer auto-time-out in the Chat UI. In one-shot `--print` mode the CLI
  reads stdin to EOF and immediately auto-declines the question with a
  placeholder tool result, which the agent interpreted as "user declined" and
  ended the turn — the perceived timeout. A shared "interactive question
  protocol" guidance now teaches the agent to treat that placeholder as "still
  pending in the UI": end the turn with one short neutral waiting line and
  stop, so the card stays interactive until the user clicks it.
- Claude injects the guidance via `--append-system-prompt` (clean, not part of
  the user message, persists on every `--resume` turn). Cursor's CLI has no
  system-prompt flag, so the guidance is prepended to the prompt wrapped in a
  unique sentinel block; `CursorCliTranscriptAdapter` strips that block on
  user-message normalization so it never reaches the persisted transcript or
  the UI. Codex already blocks indefinitely on `requestUserInput` and is
  unchanged.

### fix: persist approval_resolved so answered question cards stay resolved

- Answering a Codex `requestUserInput` or Claude `AskUserQuestion` card now
  emits and persists an `approval_resolved` event carrying the card's identity
  (`str(itemId)` for Codex, the tool_use id for Claude) and the blocked turn's
  id. Previously no resolved event was recorded, so on reload the card rendered
  as still-open inside a completed turn and re-submitting a stale card sent the
  raw answer JSON as a genuine new turn. The tailer tracks pending cards and
  emits one resolved event per answered card through the durable persistence
  path (stored even with zero live subscribers), stamped with the card's own
  turn so the frontend routes it correctly even when a Claude steer cancels the
  blocked turn.
- A `requestUserInput` request whose questions are all skipped by the adapter
  (e.g. all empty/invalid `options`) now auto-answers with the dismissal
  payload `{"answers":{}}` instead of leaving the turn blocked forever. The
  skip logic is shared (`codex_normalize_questions` in `native.py`) between the
  transport stash and the adapter so the two can never drift.

### feat: interactive approval cards for Claude AskUserQuestion

- Claude structured Chat turns that call `AskUserQuestion` now render an
  interactive approval card (options as toggle buttons) instead of a raw tool
  call, matching the existing Cursor `AskQuestion` experience. The Claude
  adapter normalizes Claude's `{question, header, multiSelect, options}` schema
  to the shared approval-card shape and emits `approval_required` from both the
  streaming and final-snapshot paths (deduplicated to one card).
- The submitted answer is routed back as a steer (turn in flight) or normal
  follow-up message — Claude runs one-shot `--print` subprocesses, so the
  answer cannot be a blocking tool result on stdin. Option ids default to the
  option label so the answer JSON is self-describing for the next turn.
- `ClaudeJsonlAdapter.supports_approval_ui` flips to `True`. The raw
  `AskUserQuestion` tool row is hidden from the compact tool-group summary,
  leaving the card as the only surface; a dismissed prompt still maps to
  `cancelled` (not `failed`).

### fix: stop false "runtime no longer available" Chat interruptions

- No longer cancel a healthy in-flight native Chat turn when its tailer loses
  all subscribers. Mobile backgrounding kills the SSE connection and the
  long-poll self-expires, so after the idle TTL the tailer used to reap the
  turn and surface "Turn interrupted because its backend runtime was no longer
  available." even though the runtime was healthy. The tailer now keeps
  consuming while a turn is in flight (records are still persisted with zero
  subscribers) and reaps only once the turn completes on its own.
- Add a hard safety cap (`MAX_TURN_DURATION_S`) on a single turn's wall-clock
  duration, firing only in the zero-subscriber idle path. A genuinely hung
  turn is terminalized with a distinct "Turn stopped after exceeding the
  maximum allowed duration." message instead of keeping the tailer alive
  forever; the cap is duration-based, so it can never fire on a healthy turn
  that was merely backgrounded.
- Preserve a healthy, actively-running tailer on manual Retry instead of
  replacing it. Replacing the tailer stopped the in-flight turn and emitted a
  false runtime-interruption; only hard-failed, stopped, or idle tailers are
  now replaced.

### fix: mobile Chat composer Enter and hints

- Hide the desktop key-binding hint line ("Enter queue ⌘/Ctrl+Enter steer
  Shift+Enter newline") on mobile viewports, where those keys do not exist.
- On mobile, Enter always inserts a newline; sending is only possible via the
  Send button. IME composition still takes precedence so CJK input is not
  interrupted, and desktop behavior is unchanged.

### feat: Codex requestUserInput question cards

- Native Codex (app-server 0.153.x) blocks the in-flight turn on a
  server→client `item/tool/requestUserInput` JSON-RPC request (legacy alias
  `tool/requestUserInput`). These now render as the same interactive approval
  card used for Cursor `AskQuestion`, and the user's selection is routed back
  as the blocking JSON-RPC response — unblocking the turn instead of
  cancelling it. Dismissal answers with `{"answers":{}}`.
- Fix a latent `_drain_stdout` dispatch bug that would have silently dropped
  every server→client request: dispatch was `id` → response, but a request has
  both `id` and `method`, so it was misclassified, found no pending future, and
  was discarded (hanging the app-server). Dispatch is now three-way:
  `id`+`method` → server request, `id`+no `method` → response, no `id` →
  notification.
- The composer's structured answer is intercepted in `send_message` before the
  busy-check/steer guard (which would `turn/cancel` the blocked turn) and
  delivered on the same stdin as the tool result. Providers without a
  blocking-question channel (Claude, Cursor) return `False` and fall through to
  normal delivery.
- Answering a Codex question no longer pins an optimistic pending turn: an
  answer is not a new turn (no `turn_started` is published for it), so the
  bubble would never reconcile against an authoritative `turnId` and would hold
  `turnInFlight` (composer lock) until remount. The approval card is marked
  resolved as the visual ack instead.
- `answer_pending_question` snapshots and clears the pending map before
  awaiting, so two concurrent answer calls cannot double-answer a stale
  request id; `cancel_active_turn` drops pending questions so a stopped turn's
  dead request is not answered by the next turn's answer.
- See `docs/working-logs/2026-09-06-codex-question-approval.md`.

### fix: correct tool-call rendering in structured Chat

- Stop the multi-tool group header label (e.g. "72 tools") from collapsing to
  one character per line. The header name no longer flex-shrinks or wraps, so
  long tool-name strings truncate with an ellipsis instead of squeezing the
  label vertical.
- Map a dismissed `AskUserQuestion` to a neutral `cancelled` status instead of
  a red `failed` badge. The provider reports `is_error` when the user dismisses
  the prompt, which is a cancellation, not a tool failure. A genuinely failed
  tool still renders as `failed`.
- Ellipsize an ultra-long single tool name (and each expanded group row) so it
  can no longer clip the status badge out of the card. Document why a
  `completed` event orphaned without its `started` event (a corrupted
  transcript) still renders as a generic failed tool — the name is
  unrecoverable there, and history always hydrates contiguously from sequence
  zero, so this only affects already-corrupt state.

### docs: standardize linked worktree placement

- Require every Claude Hub linked worktree, including review and temporary
  test checkouts, to live under `~/claude_hub_worktree/`; document safe
  relocation and cleanup checks for dirty or process-owned worktrees.

### fix: recover Chat turns interrupted by backend reloads

- Terminalize active native Chat turns before graceful tailer shutdown and
  stop both Workspace and top-level Chat tailer managers during application
  shutdown. Backend reloads no longer leave an open turn in durable history.
- Make Stop repair the latest unfinished durable turn when the current backend
  process has no matching provider runtime, covering turns orphaned by an
  earlier crash or reload. The recovery is durable and idempotent, so the
  composer leaves Stop/Queue state and remains fixed after another reload.
- Persist a visible error before terminalizing turns interrupted by backend
  runtime loss. A new backend repairs the orphan on first history access, so
  recovered histories explain why output stopped without requiring another
  Stop click.

### perf: resume and index long structured Chat history

- Cache the three most recently viewed structured Chat histories in the
  browser. Returning to a Chat renders its cached timeline immediately, keeps
  the composer disabled while reconciling, and requests only events newer than
  the cached contiguous cursor.
- Reuse each active tailer's event store and maintain a sparse in-memory
  sequence-to-file-offset index. Consecutive history pages now resume near the
  requested cursor instead of reparsing the JSONL prefix for every page.
- Increase the bounded hydration page size from 200 to 5000 events, reducing
  serial HTTP round trips for delta-heavy histories. Clear and snapshot
  replacement paths invalidate cached file offsets.

### fix: isolate one-shot provider output across Chat turns

- Tag Claude/Cursor stdout records and EOF sentinels with their one-shot
  process generation. Records from a cancelled or already-completed process
  are discarded instead of being attributed to the replacement turn.
- Fix rapid cancel/steer or completion-followed-by-send flows that could show
  "provider exited without a completion record" while the new provider was
  still running, then persist its real output with no `turn_id`.
- Add regressions for both cancellation and a completed process whose stdout
  remains open while the next turn starts.

### fix: Codex Chat model selection now actually takes effect

- The composer's Codex model picker wrote `CODEX_MODEL` into the session env,
  but the selection never reached the model: the codex app-server is a
  persistent process (spawned once, model fixed at thread start) and the CLI
  does not read `CODEX_MODEL` from the environment. Unlike Claude/Cursor,
  which rebuild their command every turn, there was no per-turn channel
  carrying the selected model — so every turn silently used the config
  default regardless of what the picker showed.
- `CodexNativeSession` now injects the selected `CODEX_MODEL` into the
  per-turn `turn/start` request via `collaborationMode.settings.model`, the
  app-server's live model-override channel. This takes effect on the next
  turn without restarting the persistent app-server (preserving the
  conversation), in both Default and Plan modes, and even when
  `collaborationMode/list` returned no default preset. Verified end-to-end
  against a live codex app-server: the server's `thread/settings/updated`
  notification reports the selected model.

### fix: promote Cursor Chat tabs to native transport regardless of cwd

- A Cursor Chat tab could stay on the raw `terminal` transport and fail closed
  in the adapter registry ("no structured adapter for agent_type=CURSOR") via
  two paths: `create_tab` required a truthy cwd to promote `terminal` →
  `native` (a leftover from the retired `terminal_transcript` mode; the native
  `ProviderSession` spawns with `cwd=None` and does not need one), and the
  state-restore path read `cursor_transport` directly from `tabs.json` without
  re-running the promotion.
- Extracted `_promote_cursor_chat_transport()` and applied it at all three
  transport-assignment boundaries: `create_tab` (dropping the stale cwd
  guard), the restore path (heals already-persisted bad rows on next reload),
  and `update_tab` (re-promotes after agent_type switches). The fail-closed
  contract is preserved — only a local Cursor CHAT tab on the raw `terminal`
  transport is promoted; `terminal_transcript` and TERMINAL-kind tabs are
  untouched.

### fix: correct Codex model picker list to real model slugs

- The Codex model picker listed stale placeholders (`gpt-5`, `gpt-4o`, `o3`,
  `o4-mini`). It now lists the actual Codex model slugs matching the real
  Codex app picker: `example-model-419255f2bb4c`, `example-model-deda3dc02a1d`, `example-model-e33230db3dd7`,
  `gpt-5.5`, `gpt-5.4`, `gpt-5.4-mini`, `gpt-5.3-codex-spark`. "Default"
  remains the empty-value state shown by the trigger.

### refactor: Codex-style composer layout (textarea above controls)

- The Structured Chat composer previously packed the attach button, mode
  picker, model picker, textarea, and Send button into a single crowded row.
  It now uses a Codex/ChatGPT-style layout: the textarea spans the full width
  on top, and the controls (attach, mode, model) sit in a bottom toolbar row
  with Send/Stop right-aligned. The composer card also shows an accent border
  on focus.

### feat: model switching in Chat composer and Cursor model support

- Add a model picker button to the Structured Chat composer for Claude, Codex,
  and Cursor tabs. Each agent type maps to its own env var (`ANTHROPIC_MODEL`,
  `CODEX_MODEL`, `CURSOR_MODEL`); selecting a model calls `switch-env` which
  updates the persisted env and pushes it to the live native transport.
- Cursor native sessions now forward `CURSOR_MODEL` as the `--model` CLI flag
  (the Cursor agent CLI does not read `CURSOR_MODEL` from the environment).
- `switch_env` for native Chat sessions updates the provider env directly
  without a tmux respawn, since the one-shot subprocess reads env per turn.

### feat: timeline tool call grouping

- Consecutive tool calls within a turn are now grouped into a single
  expandable `tool_group` part, matching Codex/Paseo UX. The group header
  shows a summary ("3 tools: Read, Edit, Bash") and an aggregate status;
  expanding reveals per-tool args and results.

### fix: release native turn guard at TURN_COMPLETED, not subprocess EOF

- For one-shot providers (Claude, Cursor), the turn guard (`_turn_in_flight`)
  was released only when the subprocess's stdout closed (EOF). If a turn's
  final tool call spawned a long-running process (e.g. `pnpm dev`), the
  `claude --print` subprocess stayed alive after the turn had logically
  completed, so the guard never released and every subsequent send returned
  HTTP 409 "a turn is already in flight".
- Every adapter emits `TURN_COMPLETED` as its final record (Claude's top-level
  `result`, Cursor's `turn_ended`, Codex's `turn/completed`), so there are no
  trailing records after it. The tailer now releases the active turn id and
  the turn guard at `TURN_COMPLETED` for all providers. The EOF handler still
  synthesizes a failed completion if the process exits without ever emitting
  `TURN_COMPLETED`.

### fix: handle >64 KiB stdout lines in native agent transports

- `ProviderSession._drain_stdout` (Claude/Cursor) and `CodexNativeSession._drain_stdout`
  previously used `asyncio.StreamReader.readline()`, which enforces a 64 KiB
  line-length limit. A single JSON record larger than that (e.g. a tool result
  carrying a large file's contents) raised `LimitOverrunError`, crashed the
  stdout drain, and made the tailer emit the misleading fallback
  "provider exited without a completion record".
- Replaced `readline()` with `read(65536)` + manual newline splitting so
  arbitrarily long stdout lines are parsed correctly.

### feat: structured Chat composer controls and Cursor AskQuestion cards

- Add `POST /stream/cancel` and `delivery=steer|normal` on `POST /stream/send` so
  Structured Chat can stop an in-flight turn or interrupt-and-send (Codex-style
  steer) without falling back to tmux.
- Composer UX: Stop button, in-memory queue on Enter while a turn is active,
  Cmd/Ctrl+Enter steer, Shift+Enter newline, IME-safe Enter handling, and JS
  textarea autoresize up to 240px.
- Cursor native/stream-json now normalizes assistant `tool_use` blocks; `AskQuestion`
  emits `approval_required` and Structured Chat renders selectable option cards
  with JSON answer submission back through the composer.
- Fix StructuredPane TDZ: declare composer refs before the immediate pending-turn
  watcher and drain the draft queue from a separate watcher after `flushDraftQueue`
  is defined (avoids ReferenceError that left Structured Chat as an empty shell).

### fix: isolate `test_ttyd_manager` from live Hub tab persistence

- Redirect `STATE_FILE`, `ORDER_FILE`, `LAUNCH_ENV_DIR`, and `_RUNTIME_HOME`
  to per-test temp paths so `TTYDManager.__new__` cases cannot overwrite live
  `~/.claude_hub/tabs.json` or `tab_order.json` when pytest runs on the primary
  checkout.
- Add a regression guard asserting unit tests never target live tab state files.

### feat: add provider-aware Chat Plan mode and native activity status

- Chat creation remains a top-level Terminal-area action. Agent Workspace
  orchestrator/reviewer/worker sessions remain Terminal control-plane runners
  and never mount the Chat `StructuredPane`.
- Added per-Chat Default / Plan mode discovery, persistence, and switching.
  Claude and Cursor are gated by their installed CLI capabilities; Codex uses
  `collaborationMode/list` and sends the provider preset's own mode with the
  next `turn/start`. A mode change while a turn is active fails with HTTP 409.
- Chat tab indicators now use native `idle | working | attention | offline`
  runtime state, while Terminal tabs retain the existing tmux status path.
  Desktop indicators expose `data-status`, `aria-label`, and title text.
- The structured composer renders only backend-advertised modes in a compact
  upward-opening picker beside the attachment control, preserves the previous
  selection on failed updates, aborts stale updates on source switch, disables
  mode changes throughout a working turn, and restores them in the same sample
  that authoritative completion returns the tab to idle. The user-facing
  default mode label is `Agent`, while its wire and persistence id remains
  `default`. Compact layouts use 44px mode controls; a 390x844 viewport has no
  horizontal overflow.
- Verified local Claude, Codex, and Cursor capabilities all advertise Default
  and Plan; a live Claude Plan turn transitioned working to idle and left the
  workspace unchanged. Claude Code may still write its internal plan artifact
  under `~/.claude/plans`, which is outside the workspace.
- Mode survives a cold restart for top-level Chat tabs.
  Final merge gate passed: 1,223 backend tests (20 environment-gated skips) and
  253/253 frontend unit tests, frontend lint and production build, plus Black,
  isort, mypy, and the repository-doc parity check.
- Chat activity remains working through both the initial wait and streamed
  output, then becomes idle at authoritative turn terminalization. A one-shot
  provider process reaching EOF is transport input to that lifecycle; EOF by
  itself is not the UI completion authority.
- Paseo-style Implement / Reject Plan approval cards are not implemented in
  this iteration. Error-attention and missing-provider live paths, provider
  failure rollback, per-mode isolation across multiple Chats, inactive-pane
  SSE disconnect, and three-provider Default image turns remain outside the
  recorded live acceptance evidence.

### feat: bounded structured image-message history

- **Bounded preview persistence**: Structured/Paseo sends keep original image
  bytes out of durable history and persist only browser-generated previews
  (1024px maximum edge, 512 KiB maximum each). FIFO limits default to 200
  previews / 64 MiB per session and 2000 previews / 512 MiB globally. Evicted
  previews leave the user message intact and render an explicit expired
  placeholder.
- **Immediate composer and conversation thumbnails**: the composer clears as
  soon as Send is pressed, the optimistic user turn shows its image, and the
  authoritative history resolves the same scoped preview after refresh.
- **Compact click-to-expand previews**: conversation images now render as
  compact 4:3 thumbnails (72–88px wide) instead of expanding the user
  bubble to the image width.
  Clicking a thumbnail opens a viewport-contained lightbox that closes from
  the backdrop, close button, or Escape and restores keyboard focus.
- **TTL live enforcement in `save`** (`attachments.py`): `attachment_max_age_seconds`
  was previously enforced only during startup `gc`, so a long-lived process
  would never age out previews between saves. `save` now runs `_evict_aged`
  before session/global quota eviction. When `max_age_seconds` is `None`
  (the default), `_evict_aged` returns immediately without scanning the
  index, so an under-quota save still incurs exactly one manifest write.
  `gc`'s inline age-eviction was refactored to call the same `_evict_aged`
  helper.
- **Tab deletion forgets the tailer before clearing state** (`ttyd_manager.py`):
  `delete_tab` previously called `AgentStreamAttachmentStore.clear()`
  directly, leaving the in-process terminal-tab stream tailer running. An
  in-flight send could then rewrite previews/events after the clear,
  resurrecting deleted state. `delete_tab` now delegates to
  `discard_session_stream("terminal-tabs", f"terminal-tab-{tab_id}")`,
  which stops the tailer first, then clears the event log and preview
  cache.
- **Codex inflight image cleanup on server death** (`native.py`): if the
  Codex app-server dies mid-turn (EOF on stdout before `turn/completed`),
  the in-flight image temp files were leaked until `stop()`. The
  `_drain_stdout` `finally` block now cleans both `_inflight_images` and
  `_staged_images` before signalling EOF to consumers.
- **Failure and path hardening**: atomic 0600 writes, 0700 cache/temp
  directories, startup orphan GC, symlink-safe cleanup, rollback on
  publication/eviction failures, request count/size/MIME validation, and
  session-scoped preview GET endpoints prevent unbounded or cross-session
  history growth in normal operation.

### fix: structured timeline scroll replay during history hydration

- **Activation gate** (`timelineActivation.ts`): the structured timeline is
  not revealed until authoritative history has been hydrated. While hidden
  (`phase: 'hidden' | 'pinning'`), live updates and resize events do not
  drive scroll behaviour. When the stream goes `live`, the tail is pinned
  synchronously (after Vue's DOM commit, before the browser paints) and only
  then is the timeline revealed — the first painted frame is already at the
  tail, eliminating the visible "history replays from top to bottom" effect.
- **Synchronous tail pinning**: `requestLatestAnchor` now applies
  `scrollTop = scrollHeight` directly inside `nextTick` (no intervening
  `requestAnimationFrame`). A single verification rAF re-sticks if Markdown /
  image / font layout changed the scroll height.
- **Detached viewport preserved**: `detachFromTail` (user scrolls up) sets
  `followOutput = false`; live updates and `ResizeObserver` only re-stick
  while `followOutput` is true, so a deliberately detached viewport is never
  hijacked. `jumpToLatest` / tab switch explicitly `rearmFollow`.
- **`connectionState` watch is `immediate`**: covers the cached-stream case
  where the composable is already `live` when the pane mounts (quick tab
  switch-back), so the pin-and-reveal sequence still runs.

### fix: permanent "Loading structured view" when switching to Codex tab

- **Generation-owned connection state**: `StreamConnectionStateMachine`
  guards `hydrating → live | failed` transitions by generation id. A stale
  `start()` (superseded by a newer one) can no longer flip the current
  generation's `hydrating` state to `live`, nor can its events advance the
  shared sequence cursor and cause the current generation's events to be
  skipped.
- **Bounded hydration abort**: `fetchCapabilities` and `fetchEvents` now take
  an `AbortSignal` owned by the current generation. `stop()` / a newer
  `start()` aborts stale in-flight requests. A 15s hard timeout on each
  hydration fetch fails the stream closed (`failed`) instead of hanging on
  `hydrating` indefinitely.
- **`applyPage` generation guard**: stale pages from a superseded generation
  are dropped before they can pollute the sequence buffer cursor.

### perf: optimize Paseo stream rendering under long Thinking bursts

- **Backend coalescer**: Added `agent_stream/coalescer.py` — a leading-edge
  immediate flush + trailing 60ms timer coalescer that merges same-stream text
  deltas and forces flush on terminal/barrier events. Serialized drain via
  `asyncio.Lock` prevents interleaved writes and guarantees ordered delivery.
  Subscriber queue drops (previously seen under long Thinking bursts) are
  eliminated by reducing event fanout volume.
- **Frontend per-block markdown cache**: `markdownBlocks.ts` splits the source
  into top-level block tokens via `marked.lexer` and caches each completed
  block's rendered HTML. Only the live tail (the still-growing last block) is
  re-parsed on each delta. Cache size is bounded to the number of completed
  blocks, not deltas, so a 5000-delta growing tail keeps the cache at O(1).
  `gfm:true, breaks:true` options are preserved.
- **Thinking rendered as plain text**: Thinking parts use `<pre>{{ part.text }}</pre>`
  with zero `marked.parse` / `DOMPurify.sanitize` calls. This removes the
  dominant rendering cost during multi-kilobyte reasoning streams.
- **Event micro-batching**: `agentStreamBatcher.ts` accumulates delta events
  and flushes on rAF (with a 48ms `setTimeout` fallback for background tabs).
  Barrier events (`turn_completed`, `tool_call_completed`, `approval_required`,
  `approval_resolved`, `error`, `status`) flush immediately with all preceding
  pending deltas in order.
- **Incremental timeline reducer**: `IncrementalTimelineReducer` in
  `agentStreamTimeline.ts` keeps the reducer state alive across calls and only
  processes the unseen suffix. The original `groupEventsIntoTurns` re-scanned
  the entire event list on every batch (O(n) per delta), which dominated the
  long-task budget under ~13.5k historical events. The reducer detects
  non-prefix replacements (session switch, reconnect, reset) via a
  `session_id + tab_id + stream_sequence` key on the last processed event and
  rebuilds from scratch when the prefix diverges. Returns a fresh array
  reference for Vue reactivity.
- **Keyed block DOM promotion**: `MarkdownContent` renders each block as its
  own `<div :key="block:${index}" v-html="block.html" />`. Completed blocks
  have stable index keys so Vue reuses their DOM; only the live-tail block's
  `innerHTML` updates. Cache identity includes the `linkMarkdownPaths` mode.
- **AST list-item splitting for long streamed lists**: A contiguous list is
  one marked token; without splitting, the whole list's `innerHTML` was
  replaced every delta (O(n²) DOM work). `markdownBlocks.ts` now splits the
  list token into its marked-parsed `items` and emits a `RenderedListBlock`
  with one stable `<ul>`/`<ol>` and keyed `<li>` children. Every completed
  item's `<li>` inner HTML is cached (keyed by `item.raw` + the list-wide
  `loose` flag so a tight→loose transition re-renders cached items); only
  the final (still-growing) item is re-rendered per delta. Item-boundary
  deltas cost 2 parser calls (freeze previous + render new final); in-item
  growth costs 1. `joinBlocks` output matches `marked.parse` exactly for
  ordered `start`, nested, loose, task, and emphasis/link fixtures.
- **Removed second-stage text reveal**: The `textReveal` character-by-character
  interpolation in `StructuredPane` was magnifying 98 `text_delta` events into
  375 distinct assistant text DOM states (~3.8×). It has been deleted;
  assistant text now streams directly from the batched event stream (backend
  60ms coalescer + frontend rAF/48ms batcher), one visible update per
  committed batch. `turn_completed` flips `MarkdownContent`'s `complete` prop
  to cache the final block and expose the exact final text synchronously.
- **Per-turn render revision + `v-memo`**: Added `renderRevision` to
  `TimelineTurn`, incremented only when an applied event visibly mutates the
  turn (text/thinking/tool/status/error/completion/user summary). No-op events
  (empty text, exact multi-chunk replay, duplicate tool, unchanged tool
  completion) leave the revision unchanged. `StructuredPane` puts
  `v-memo="[turn.renderRevision]"` on each `.structured-turn`, so Vue skips
  re-rendering completed historical turns whose revision has not changed; only
  the active turn rebuilds. This prevents unchanged historical turn VNode
  reconstruction and is intended to address the 7 long tasks (53–102ms)
  observed after the textReveal removal; the post-`v-memo` E2E measurement is
  pending.
- **Bounded long-poll queue drain (no per-tick `read_since`)**:
  `_wait_stream_events_for` previously called `store.read_since` (a full JSONL
  scan from byte 0, O(rows)) on every loop iteration — both on 1s health-poll
  timeouts and on every queue wake. For a session with ~15.7k rows this cost
  60–76ms per call and could amplify live-stream latency. The waiter now calls
  `read_since` exactly once after subscribe (initial catch-up), then consumes
  live events directly from the subscriber queue. Since `_publish` persists
  before fanout, every queued event is already durable. Contiguous events
  (`seq == since+1`) are drained from the queue in one batch up to the 200
  limit; a gap (`seq > since+1`, e.g. subscriber-queue overflow) triggers a
  single `read_since` reconciliation. Health-poll timeouts only check
  existence/hard-failure/deadline and never re-scan the JSONL. When the drain
  fills the 200-event batch and the queue still holds events, `has_more` is
  set to `True` so consumers know more events are immediately available.
  Stale or duplicate sequences (`seq <= next_seq`) are skipped mid-drain
  rather than treated as a gap.
- **Root-cause note (sustained idle CPU)**: The 40–65% backend CPU observed
  during the post-`v-memo` E2E run was traced to a stale Python E2E polling
  probe (PID 88343) from this worktree that repeatedly requested the legacy
  cursor `?after=999&limit=1000`, which the backend ignored and answered with
  the first 1000 rows every tick. After SIGTERM of the probe, the live backend
  (PID 46248) dropped to 0–0.7% idle. The product long-poll full-scan is a
  **separate, measured per-wake inefficiency** (60–76ms `read_since` on
  15,672 rows) that the bounded queue-drain change above addresses; it was not
  the cause of the sustained idle load. Neither is claimed as the final UI
  long-task root cause until a fresh E2E run after cleanup.
- **Validation**: 193 frontend tests pass (including deterministic
  `renderRevision` tests: active turn revision increments on visible
  mutations, completed historical turn revision stays stable while a later
  turn mutates, empty text and exact multi-chunk replay do not advance
  revision, duplicate tool start and unchanged tool completion do not advance
  revision; plus the one-update-per-batch test: 4 text batches produce exactly
  4 distinct assistant text values), lint clean, build succeeds. Authoritative
  E2E (turn `c01df02c`, real day1 Claude) on the pre-removal build recorded 6
  long tasks of 58/60/50/76/64/90ms; post-removal and post-`v-memo` E2E
  pending re-run.

### fix: recover native agent streams and smooth Cursor structured output

- **Codex recovery**: Restarting an idle-reaped Codex app-server now creates a
  fresh notification queue, so the new process cannot consume the previous
  process generation's EOF sentinel and falsely report `structured observation
  unavailable`. The structured error banner's Retry action now performs an
  explicit backend transport rebuild while preserving the provider thread.
- **Cursor reconciliation**: Timestamped final-message replays are recognized
  from their exact multi-chunk boundaries and no longer appended as fresh
  deltas. The timeline applies the same conservative rule while hydrating, so
  conversations whose duplicate snapshot was already persisted are repaired
  without rewriting the append-only event log. Legitimate repeated
  single-token deltas and multiple assistant messages in one turn remain
  supported.
- **Waiting feedback**: A submitted turn renders an animated agent-side waiting
  card before the first thinking, text, tool, status, or error event arrives;
  normal paced reveal takes over as soon as text begins streaming.
- **Validation**: Real preview sessions recovered the existing Codex thread and
  emitted four native deltas through completion. Cursor emitted 21 deltas for a
  four-marker response, with every marker present exactly once.

### fix: scope native stream reconciliation to provider message id and render ordered parts

- **Root cause**: A Claude tool turn emits two assistant messages in one native
  turn (thinking+tool_use, then, after the tool result, thinking+text). The
  stream accumulator was turn-scoped, so the second message's final thinking
  snapshot failed `startswith(accumulated)` against the first message's
  thinking, producing the `assistant final thinking does not match streamed
  deltas` error. Separately, the frontend flattened thinking, text, and tools
  into fixed buckets and rendered text before tools, discarding the provider's
  correct interleaved event order.
- **Backend**: The text/thinking accumulator is now scoped to the provider
  `message.id`. `message_start` and final-only assistant rows call
  `_begin_provider_message`, which resets per-message buffers only when the id
  changes; consecutive rows sharing an id keep accumulating. Streaming tool
  args are assembled from `content_block_start`/`input_json_delta`/
  `content_block_stop` and `TOOL_CALL_STARTED` is emitted at block stop with
  parsed args when needed. Claude 2.1.x may deliver the authoritative
  assistant tool snapshot either before or after block stop, so both paths
  record and check the same tool id; whichever arrives second is suppressed.
  Malformed streamed args defer to the authoritative final snapshot instead
  of displaying a partial payload.
  `emitted_tool_call_ids` remains turn-scoped. Genuine text/thinking
  mismatches still fail closed.
- **Frontend**: `TimelineTurn` now carries an ordered `parts[]` list
  (`thinking`, `text`, `tool`, `error`, `status`) as the authoritative render
  order; the flat `thinkingText`/`assistantText`/`tools` aggregates are kept
  as derived views for existing callers. `StructuredPane` renders parts in
  order, with paced reveal keyed per text part (not per turn), and protocol
  errors/status appear inline rather than deferred to the turn end.
- **Validation**: Focused agent-stream tests (53 passed) cover streamed tool
  args with real block index, two-assistant-message turns scoped by message
  id, both snapshot/block-stop orderings, malformed-argument fallback, same-id
  consecutive-row accumulation, and genuine mismatch still erroring.
  Frontend timeline tests (19) and full unit suite (140) pass;
  ESLint, vue-tsc, and production build pass; Black, isort, and mypy pass.
  A real day1 Claude/WebSearch browser turn on the isolated 5275/18173 preview
  showed the waiting state and rendered `thinking → tool → thinking → text`;
  the persisted stream contained one tool start, one completion, no error,
  one final marker, and a completed turn.

### feat: separate Paseo Chat sessions from native Terminal sessions

- **What**: The new-session flow now asks for a fixed `Chat` or `Terminal`
  session type. Chat sessions open directly in the Paseo structured timeline
  with text/image composer; Terminal sessions open directly in the native PTY
  UI. There is no per-pane `Terminal | Paseo` switch.
- **Why**: Paseo models chats and terminals as different sessions. Treating
  structured output as a second view of every terminal made the creation
  contract ambiguous, exposed unsupported combinations, and encouraged users
  to expect raw-terminal and structured rendering to be identical in real
  time.
- **How**: A persisted `session_kind` (`chat` or `terminal`) now controls the
  renderer independently of the Claude/Codex/Cursor/runtime profile. Explicit
  user Chat sessions use a provider-native structured transport; Terminal and
  internal managed-task runners retain their native TUI. No hidden raw terminal
  is mounted behind a Chat surface. The retired persisted `agent` value is
  migrated to `chat` only at state-load boundaries. See
  `docs/working-logs/2026-09-01-paseo-agent-terminal-session-separation.md`.
- **Connection lifecycle**: Only visible Chat panes hydrate history and keep
  an SSE accelerator plus the authoritative long poll. Switching away closes
  those browser connections. The backend shares one tailer per Chat and keeps
  it warm for five minutes after the final subscriber leaves; returning later
  rehydrates the append-only event log and resumes the persisted provider
  conversation/thread id.
- **Provider runtime**: Claude and Cursor run one streaming subprocess per
  submitted turn, with no provider process left idle between turns. Codex keeps
  a persistent `codex app-server --stdio` process while its tailer is warm.
- **Current lifecycle limit**: The zero-subscriber reaper currently checks only
  subscriber count and elapsed time. If a provider turn is still running five
  minutes after every pane leaves, that transport can be stopped; an in-flight
  guard remains follow-up work.
- **Streaming**: Claude stream-json, Codex app-server, and Cursor stream-json
  feed stable turn/message IDs into an append-only event stream. SSE accelerates
  long-poll reconciliation; out-of-order events remain buffered until every
  sequence gap is filled. The renderer uses Paseo-style ~60 Hz paced reveal
  with a 150 ms backlog horizon and flushes authoritative text on completion.
- **Codex lifecycle**: Persistent app-server startup is single-flight, so a
  first composer send racing the stream subscriber cannot spawn two readers
  against one overwritten process and break incremental delivery.
- **Images**: Claude and Codex Chat composers accept PNG/JPEG/GIF/WebP. The
  installed Cursor CLI has no image-input contract, so its attachment control
  is explicitly disabled instead of pretending to send an image.
- **Startup gate fix**: A Claude Chat launched in Solo Mode now carries the
  user's explicit bypass acknowledgement as a secret-free command-line
  settings source, so the provider-native transport cannot stall on Claude's
  first-run safety dialog. The Hub also refreshes stable HOME/PATH/shell values
  on its named tmux server before creating panes and clears stale pytest
  markers. This prevents a long-lived worktree tmux server first created by an
  integration test from retaining that test's temporary environment.

### fix: harden image attachment validation and SSE session-deletion handling

- **What**: Image attachments now validate content signatures (magic bytes)
  against the declared MIME type before persisting, and `image/bmp` is now a
  supported attachment type. A live SSE agent-stream connection emits an error
  and terminates promptly when its session is deleted, instead of heartbeating
  forever.
- **Why**: The frontend composer offers BMP, but the backend allowlist omitted
  it. Without signature checks, a client could declare one MIME type while
  uploading bytes of another (or arbitrary non-image data). On the stream side,
  `hard_failed` returns `False` once a deleted session's tailer is forgotten,
  so the SSE loop had no signal to stop.
- **How**: `IMAGE_ATTACHMENT_SIGNATURES` in `_constants.py` plus
  `_validate_image_signature` in `_attachments.py` (WebP checks both the `RIFF`
  prefix and `WEBP` at offset 8). The SSE `event_stream` loop and the long-poll
  `wait` loop now check `workspace_manager.sessions.get(session.id)` and emit a
  `session was deleted` error when the session is gone.

### fix: release idle sessions after a failed subagent run

- **What**: A `failed` task is now terminal for agent-session reuse and
  deletion. Its idle agent can be removed without first forcing the task
  through an invalid abort transition.
- **Why**: Timed-out subagents enter `failed`, while manual abort accepts only
  queued/working/review tasks. Treating `failed` as active in the cleanup
  guard left an otherwise idle agent session permanently consuming a seat.
- **How**: Session binding checks now recognize both `done` and `failed` as
  terminal outcomes; regression coverage exercises direct session deletion.

### feat: Cursor same-pane transcript bridge for Paseo Structured

> Historical implementation stage, superseded by the fixed Chat / Terminal
> session boundary above: this bridge no longer means Agent Workspace runners
> expose a Structured view. Those managed sessions remain Terminal-only.

- **What**: Local Cursor CLI sessions on the verified
  `2026.08.25-3e8eec8` release can now power the same Structured timeline as
  Claude and Codex while retaining the authoritative Raw terminal pane.
  Cursor sessions pin their CLI version, data root, schema, conversation ID,
  canonical cwd-derived transcript path, and child `CURSOR_DATA_DIR`; any
  mismatch remains Raw-only. Snapshot reconciliation appends monotonic stream
  events, supports Cursor's observed replacement of a trailing `turn_ended`
  marker by the next user turn, and otherwise fails closed rather than
  rewriting a connected timeline. Deleting a managed session also purges its
  stream log/cursor, preventing a reused friendly session ID from exposing a
  prior conversation. Image attachment instructions now explicitly require
  native image inspection before an image-dependent answer.
- **Why**: Cursor had the same two-view product contract but no trustworthy
  structured source. A guessed transcript path, non-monotonic replay, or
  attachment path treated as metadata would make Structured misleading.
- **How**: `cursor_cli_transcript.py`, snapshot-aware `SessionTailer`, Cursor
  launch provenance in `ttyd_manager.py` and managed-session creation,
  sequence-zero hydration, and stream cleanup on session delete. See
  `docs/working-logs/2026-08-31-paseo-v2-cursor-transcript-bridge.md`.

### feat: Paseo v2 structured Chat UI + image composer (frontend)

> Historical implementation stage, superseded by the fixed Chat / Terminal
> session boundary above. `StructuredPane` is now owned only by top-level Chat
> tabs; Agent Workspace managed sessions remain Terminal control-plane runners.

- **What**: Structured Chat surface backed by the provider transport. It
  renders a turn-grouped timeline
  (user, assistant text, collapsible thinking, tool calls with status, errors,
  status events) from the backend agent-stream plane, with SSE + long-poll
  reconciliation and a retryable fail-closed Chat surface on stream failure.
  Composer supports text + image attachments (file picker, drag-drop, paste)
  with PNG/JPEG/GIF/WebP + 8 MB validation, preview/remove, image-only
  send, and message/attachment retention on send error. No file paths or
  secrets are rendered in the UI.
- **Why**: First-release product contract for the Paseo v2 structured
  observation layer without altering raw terminal semantics.
- **How**: `StructuredPane.vue`, `agentStreamTimeline.ts`,
  `agentStreamAttachments.ts`, `useAgentStream.ts`; `TerminalPane.vue` selects
  the fixed surface from `session_kind` and keeps the provider transport hidden.
  The initial `sessionForTab` managed-session mapping was removed when Agent
  Workspace became Terminal-only. Stable `client_turn_id` reconciliation keeps
  identical prompts distinct.

### feat: Paseo v2 backend structured observation foundation (Layer B)

- **What**: Provider-neutral structured agent event stream for the Paseo v2
  UI. Adds append-only per-session JSONL event stores with monotonic
  `stream_sequence`, server-side redaction (env value stripping, token
  masking, 4000-char field truncation), and a tailer lifecycle that tails
  Claude JSONL and Codex rollout transcripts into normalized events. Exposes
  REST/SSE/long-poll stream routes under
  `/api/workspaces/sessions/{id}/stream/*` plus a read-only
  `GET /api/workspaces/sessions` tab-to-managed-session mapping. Cursor
  fail-closes (no adapter) until a future ACP/transcript bridge lands.
- **Why**: The raw terminal plane cannot drive a structured agent UI
  (turns, tool calls, thinking). A normalized event log lets the frontend
  render a Paseo-style observation layer without coupling to any single
  provider's transcript format.
- **How**: `services/agent_stream/` (base, redaction, store, registry,
  claude_jsonl, codex_jsonl, tailer) + `api/agent_stream.py`;
  `ManagedSession` gains `stream_capabilities`, `agent_session_id`,
  `cursor_transport`. Lifespan stops tailers on shutdown. Cursor's verified
  transcript bridge is documented in the following Unreleased entry.

### fix: isolate worktree runtime and fail-closed session seat before /clear

- **What**: Linked-worktree backends default to an isolated runtime home and
  tmux socket, and refuse the live `~/.claude_hub` / default tmux server.
  Instance lock and backend logs follow the same isolated home so a
  worktree preview does not collide with the live 8173 process.
  `send_session_message` checks that `tmux_session == claude-hub-{tab_id[:8]}`
  and that no other live tab claims the name. A missing pane fails closed
  instead of `ensure_tab_tmux_session` recreating the same name and sending
  into it. Same reviewer + same task no longer re-sends `/clear` on reaper
  redispath even when `clear_context` is set.
- **Why**: A worktree verification run rewrote live state / renamed tmux, then
  a reviewer `/clear` landed in the main agent seat.
- **How**: `runtime_isolation.py` + `session_seat.py`; tmux argv goes through
  `tmux_command()`; reviewer clear uses `should_clear_reviewer_context`.

### feat: subagent task mode + failed state for agent-to-agent delegation

- **What**: New `subagent` task mode for agent-to-agent delegation (no Goal
  Packet, no bilingual, no AI review — the caller judges results). New
  `failed` task status auto-triggered by worker report, session death, or
  timeout. New `task run` CLI one-step command (ensure agent → create → start)
  defaulting to `--agent-type claude --task-mode subagent`. Per-agent-type
  default env presets via `[default_env_presets]` in config.toml.
- **Why**: External agents delegating via Claude Hub CLI found the reviewed
  flow (Goal Packet, bilingual, AI review) heavy; they judge results
  themselves. Failures (dead session, timeout) previously left tasks stuck
  `working` with no recovery path.
- **How**: `WorkspaceTaskMode.SUBAGENT` + minimal assignment prompt;
  `WorkspaceTaskStatus.FAILED` + `timeout_seconds`/`failure_reason`/`failed_at`
  fields; monitor loop detects session death (`STOPPED`) and timeout
  (`now - updated_at > timeout_seconds`, only when set); session death /
  timeout apply to `subagent` only; `timeout_seconds` defaults to `None` so
  existing WORKING tasks are not auto-failed; frontend keeps `failed` in the
  Working column (no new column); Claude CLI default env preset is `day1`;
  `continue_task` accepts FAILED (reuses alive session or reassigns via
  `start_task`); `task accept` accepts FAILED; `task run --timeout-seconds`
  (default 1800).

### fix: paginate only Done column on Agent Workspace board

- **What**: Board `tasks_limit` now returns all non-Done tasks plus the most recent
  Done window; pagination cursor/remaining counts and Show older apply to Done
  only. Todo/Queued/Working/Review columns always render in full.
- **Why**: The initial recent-15 pagination hid active non-Done tasks when Done
  history was large.
- **How**: Done-only slice in `board_pagination`; frontend remaining/summary
  math uses loaded Done count; E2E fixture with mixed open + 18 Done tasks.

### fix: preserve terminal history across HMR remount and backend reload

- **What**: Initial mount, HMR remount, iframe reload/retry, and backend/ttyd
  restart now restore visible pane content from tmux scrollback before
  `contentReady`, using request/generation-correlated history refresh with
  working-agent TUI deferral unchanged.
- **Why**: Shared-type HMR and uvicorn `--reload` rebuilt TerminalView/iframes
  while tmux sessions persisted, leaving panes blank despite live sessions.
- **How**: `schedulePaneHistoryRecovery` in `TerminalView.vue` +
  `decidePaneRecoveryReplay` policy + per-document recovery correlation in
  `terminalPaneRecovery.ts`; frontend source tests; isolated Playwright E2E
  with real TerminalView harness on Vite at `test/harness/` (no backend test
  route; `test_terminal_hmr_recovery_e2e.py`).

### feat: paginate Agent Workspace board task history (recent-15 lazy load)

- **What**: `GET /api/workspaces/{id}/board` accepts optional `tasks_limit` and
  `tasks_cursor` for stable recent-activity pagination; the UI loads 15 tasks on
  first paint and fetches older history on demand. Unpaginated board responses
  remain the CLI/default full-history contract.
- **Why**: Large workspaces shipped hundreds of tasks in every board poll,
  bloating payload size and slowing first render.
- **How**: `board_pagination` service + `BoardTasksPagination` schema; frontend
  `workspaceStore.fetchBoard({ reset })` / `loadMoreBoardTasks()` with stale
  fetch cancellation; workspace list sorted by latest activity.

### feat: CLI workspace/agent reuse lifecycle and env-preset support

- **What**: `workspace ensure` reuses Hub Workspaces by Git `common-dir` identity;
  `workspace create` fails closed on duplicate identity unless
  `--allow-duplicate`; `agent create` defaults to best-effort compatible idle
  reuse with tri-state `--reuse-existing` / `--no-reuse-existing` and
  task-scoped `--ephemeral`. Reuse is advisory rather than an idempotency key:
  overlapping creates may each produce an Agent for intentional parallelism,
  while CLI/agent-entry help tells callers to inspect status and avoid
  unnecessary sessions. `task cleanup` safely deletes caller-owned ephemeral
  sessions; `--env-preset NAME_OR_ID` resolves any built-in or saved custom
  preset (with `day1` merely an example) and explicit `--env` overrides it.
- **Why**: CLI agents were creating duplicate Hub Workspaces per Git worktree,
  reusing the first orchestrator unconditionally, and launching Claude without
  user env presets (401 bootstrap failures).
- **How**: `workspace_identity` + `env_preset_resolver` services; API
  `POST /workspaces/ensure` and `POST /tasks/{id}/cleanup`; `caller_owned_ephemeral`
  on `ManagedSession`; lifecycle recipe in CLI help and `AGENTS.md`/`CLAUDE.md`.

### feat: optional workspace task agent_tag metadata

- **What**: workspace tasks accept an optional bounded `agent_tag` string on
  create/update, exposed as `claude-hub task create --agent-tag TEXT` and a
  restrained badge on task cards when present.
- **Why**: operators and automation need a stable, human-readable label for
  which agent role owns a task without overloading `agent_type` or building a
  generic tagging system.
- **How**: optional field on `WorkspaceTask` / create / update schemas with
  trim, single-line (no control characters), and max-length validation;
  persistence omits null keys for legacy compatibility; board/tree/API
  round-trip; frontend badge gated on truthy `agent_tag`; pytest/CLI/frontend/E2E
  coverage.

### fix: restore saturated status colors and fix terminal tab-switch history loss / typing lag

- **What**: semantic status colors (success/warning/attention/danger) are
  restored to a saturated, readable palette in both light and dark themes.
  Terminal tab switches no longer reload the iframe (which wiped buffer and
  scroll state), and typing latency after a switch matches the idle baseline.
- **Why**: the previous palette was desaturated (saturation ~0.35–0.55) and
  hard to read. The iframe cache used a single list as both LRU order and
  v-for render order, so switching tabs reordered `<iframe>` DOM nodes;
  Chromium rebuilt the browsing context, reloading xterm and losing history
  and scroll position. Post-switch refreshes also used a blind 200 ms timer
  for resize instead of correlating to the history-refresh completion.
- **How**: split the cache into `cachedTabIds` (stable insertion-order render
  list, never reordered) and `tabRecency` (LRU for eviction only), extracted
  into the pure `computeCacheUpdate` function. History refreshes now carry a
  `requestId` and the done event echoes it, so the post-switch resize fires
  exactly when the snapshot settles. Non-manual refreshes honor
  `preserveUserScroll` so a scrolled-up reader is not yanked to the bottom.
  Agent TUI tabs (claude/codex/cursor) defer history replay while `working`
  to avoid corrupting the live screen.

### fix: filter subagent sessions and cache codex session listing

- **What**: the Codex session picker now shows only user-initiated sessions
  (`thread_source == "user"` or legacy rollouts without the field), hiding
  subagent and automation sessions that cannot receive direct user input.
  The listing is also cached in-memory keyed on the session index and rollout
  directory mtimes, so repeat calls return in <5 ms instead of re-scanning
  all rollout files.
- **Why**: subagent sessions cluttered the picker and selecting one produced
  a "cannot receive input" error. The full scan of ~1100 rollout files took
  ~3-4 s on every call.
- **How**: `_parse_session_meta` now extracts `thread_source`; `ScanEntry`
  carries it; `list_codex_sessions` skips `subagent`/`automation` entries.
  A module-level cache stores the last result; `_codex_sessions_cache_key()`
  stats `session_index.jsonl` and the date directories under `sessions/` and
  `archived_sessions/` to detect changes and invalidate.

### fix: use Codex app conversation titles in session picker

- **What**: the Codex session selector now shows the same conversation titles
  as the Codex app / IDE extension (the `thread_name` stored in
  `~/.codex/session_index.jsonl`), instead of the raw first user message.
- **Why**: previously the picker extracted the title from the first user
  message in the rollout file, which for workspace-managed sessions was the
  task-delivery prompt text — not the short, human-readable title the user
  sees in the Codex app. It also required scanning every rollout file
  (~12 GB total), making the endpoint take ~34 s.
- **How**: `list_codex_sessions()` loads `session_index.jsonl` once and uses
  `thread_name` as the primary title for the ~44% of sessions that have one.
  For sessions absent from the index it falls back to the existing
  first-user-message extractor, capped at the first 100 lines. The scan and
  fallback title extraction are combined into a single file open per session,
  and the rollout body is only read for sessions that lack a `thread_name`.
- **Verified**: 14/14 codex-session tests pass; endpoint response time drops
  from ~34 s to ~4 s on a corpus of 1145 sessions; titles match the Codex
  app's conversation list.

### fix: show meaningful titles in Codex session resume picker

- **What**: the Codex session selector now displays task titles (e.g.
  "codex session选择") or role labels (e.g. "Reviewer (Claude Hub)") instead
  of boilerplate first lines like "New workspace task assigned." or
  "Review workspace task."
- **Why**: workspace-managed Codex sessions receive a system-injected task or
  bootstrap prompt as their first user message; the title extractor only
  filtered Codex's own environment/permission preamble, so the picker showed
  the first line of system prompt text rather than anything a human would
  recognize.
- **How**: `_codex_session_title()` now classifies workspace-injected messages
  — task assignment, review, continue, dispatch-decision, hard-recovery, and
  revision-resume prompts yield their embedded `Task title:` field; idle
  role-bootstrap prompts (agent / reviewer / dispatcher / resident) produce a
  workspace-qualified role label as a fallback that is overridden if a later
  task message exists.
- **Verified**: 11 new unit tests cover each workspace prompt variant,
  bootstrap-to-task override, inline `Task: id (title)` resume format,
  long-title truncation, and codex-boilerplate-plus-task ordering; all
  14 codex-session tests pass.
### fix: per-event AgentReport resolution in Task Graph strict E2E

- Add ``scripts/task-graph-e2e/report_resolution.py`` to resolve seq1/2/3
  TaskEvent ``report_id`` values against the task reports API with matching
  ``task_id``, ``session_id``, and ``state``; emit
  ``target_event_report_resolution`` evidence before and after first cold reload.
- Add ``backend/tests/test_task_graph_e2e_report_resolution.py``.

### fix: Task Graph E2E harness native git provenance for exact-artifact gates

- Add ``scripts/task-graph-e2e/git_provenance.py``: read real
  branch/HEAD/dirty from delivery repo, forbid env spoofing, require clean
  worktree at harness start, assert pre/post SHA unchanged before writing
  ``evidence.json``.
- Wire provenance into ``run_e2e.py`` finally block; export
  ``CLAUDE_HUB_E2E_SOURCE_ROOT`` from ``run.sh``.
- Add ``backend/tests/test_task_graph_e2e_git_provenance.py`` contract tests.

### fix: seal review rounds on cold load and harden Task Graph blockers

- **P1-1:** Leaf-only Task delete with **409** when descendants exist; atomic
  cleanup of TaskMailbox events, call index, compat runs, reports, and session
  bindings with save rollback.
- **P1-2:** Runtime isolation for legacy `resident_root` — skip in
  `recover_pending_runs`; delivery-uncertain events write TaskMailbox only for
  Task-bound sessions (no workspace root AgentRun fallback).
- **P1-3:** Repair persisted `reviewed_cycle=0` when `review_completed_at` is
  set during task normalization so cold reload does not re-trigger the fallback
  reaper (seq4 extras). Regression:
  `tests/test_task_graph_cold_restart_review.py`.
- **P2-1:** Clarify Resident agent contract in `docs/AGENT_TREE.md` — not
  bindable to Tasks via `target_session_id`.
- **P2-2:** Add `claude-hub task create --parent-task-id` (explicit flag wins
  over `--payload-json`).

### feat: unify Agent Tree into Workspace Task Graph

- Make **Task Graph / TaskMailbox** the canonical coordination plane per
  workspace: `parent_task_id` / `root_task_id` / `path`, append-only Task events,
  `task_call_index`, per-Task `consumer_ack_sequence`. TaskMailbox consumers are
  `task:<task_id>` only.
- Add Task-first REST and `claude-hub task` (`tree`, `events`, `wait`, `ack`,
  `followup`, `abort`). These routes do not write AgentRun lifecycle state.
- Keep `/api/agent-tree/*` as a **compat projection** for legacy linked run ids
  (`Task.agent_run_id`). Ordinary Tasks project to `task.id`; runtime resolution
  uses canonical `Task.agent_run_id` only. Legacy run blobs are load-only;
  public APIs fail closed.
- Worker and reviewer are ordinary Agents assigned on Tasks (`session_id`,
  `review_session_id`, `target_session_id` on start). The optional Resident agent
  is an independent long-running Agent — not a Task root, mailbox consumer, or
  Agent Tree supervisor.
- Fail-closed session assignment on report intake; unassigned Tasks cannot be
  claimed by the first report.
- Cold-load migration (`migrate_pre_unification_graph`) for missing parent edges
  and per-Task ACK cursors. Deprecated `workspace:{workspace_id}:resident`
  consumer keys are migration-only and rejected at runtime.
- **Rollback:** restore pre-migration workspace `state.json` + `index.json`
  backups before running an older binary — otherwise TaskMailbox events, cursors,
  and graph fields are dropped on first save.
- UI: board `related_task_id` remains session-affinity/context reuse (not
  `parent_task_id`). Cancelled legacy plan `487c630c` (Resident Root UI) is not
  an active follow-up.
- Docs: rewrite `docs/AGENT_TREE.md` mental model (Workspace → Task Graph →
  session assignment); `claude-hub task` primary, `agent-tree` compat only.

### feat: add agent-friendly Agent Tree CLI

- Add `claude-hub agent-tree` over the existing `/api/agent-tree` REST
  contract (`roots`, `runs`, `events`, `spawn`, `send`, `followup`, `wait`,
  `ack`, `interrupt`). No new server endpoints.
- `--call-id` is accepted only on spawn/send/followup/interrupt (`POST /ack`
  has no `call_id`). Omitted ids are new UUIDs echoed to stderr before HTTP.
- `wait --ack` renders and flushes the event list, then ACKs `max(sequence)`.
  JSON stdout stays one event array; `--json` then writes
  `{"acked_sequence": N}` to stderr. Human mode prints `acked sequence N`
  after the table.
- Wait HTTP timeout is attached on `build_request` (`request.extensions`);
  httpx 0.28 `Client.send` has no `timeout` kwarg, and the client default
  stays 30s.

### docs: make Agent Tree discoverable for agents

- Add `docs/AGENT_TREE.md` as the canonical backend-only agent guide (mental
  model, 422 stubs, copy-paste REST, `executor_config`, `call_id` / 400 / 409 /
  422 / uncertain recovery, migration/rollback).
- Link it from root `README.md`, `backend/README.md`, and the agent entry
  guides. Expand the Resident injected Agent Tree block with the same
  contract. Label stale working-log claims that simulator stubs are public.
  Cursor MUST omit `executor_config.model` (`ManagedTaskAdapter` rejects it).
  Pinned-session spawn omits `executor_config` (Hub derives) or must match
  the selected session; adapter-rejected managed config is HTTP 400, and
  HTTP 422 is only unavailable executors.

### feat: make Agent Tree a reliable multi-CLI subagent control plane

- Make report intake and mailbox ACK advancement one workspace-scoped atomic
  commit: report/session/task state and Agent Tree run/event/cursor state roll
  back together on a pre-commit failure, while wakeups and other side effects
  run only after the durable `state.json` replace succeeds.
- Authorize and replay arbitrary-depth owned subtrees. A root can wait on and
  interrupt grandchildren, `subtree=true` includes descendant-authored events,
  and active subtree waiters are awakened without polling.
- Persist managed executor selection on each run: Claude, Codex, and Cursor
  children carry their concrete CLI, optional model, target, and capability
  contract across restart. Explicit sessions are validated against that
  contract; Codex/Claude models reach the real CLI environment/arguments.
- Expose native-subagent and external-job capability metadata as unavailable
  until a real runtime exists; public spawn rejects those simulator-only
  executors with HTTP 422 instead of advertising a fake successful dispatch.
- Use cycle- and purpose-scoped report call IDs for worker, reviewer,
  recovery, reminder, and Goal Packet prompts so retries stay idempotent
  without colliding across review cycles. Monitor soft reminders now emit
  `monitor-reminder` IDs with durable `attempts+1` before increment;
  reviewer fallback/recovery uses verdict-specific recovery IDs.
- Atomic report intake now leaves the `report:<id>` bridge event durable on
  the first commit, so a post-commit side-effect failure still has exactly
  one report and one bridged event.
- Report-intake rollback snapshots the workspace only after the tab-rename
  await, so a concurrent Agent Tree persist during rename is kept when the
  report rolls back
  (`test_report_rollback_preserves_concurrent_agent_tree_write`).
- Report intake and Agent Tree spawn/send/followup/interrupt/ack share one
  per-workspace mutation lock, so a public tree write cannot persist
  between report snapshot and rollback restore
  (`test_report_rollback_serializes_agent_tree_spawn`).
- Resolve existing or conflicting report call_ids before any tab rename so
  a late retry cannot restore a reused session's assignment
  (`test_reused_session_known_call_id_has_zero_side_effects`).
- Canonicalize leading/trailing `call_id` whitespace before preflight and
  persistence so a padded retry cannot rename a reused session
  (`test_padded_call_id_retry_has_zero_side_effects_after_reassignment`).
- Bound-session matching-call replay runs under the same snapshot/restore
  as new reports (`test_bound_replay_save_failure_rolls_back_ack_and_cold_retry_converges`).
- Replay commit tokens always use the canonical call_id so predecessor
  padded keys cannot restore memory after a durable save
  (`test_predecessor_padded_call_id_post_save_failure_converges`).
- Isolated E2E keeps Claude launch credentials in the backend process
  environment; ttyd writes mode-0600 launch scripts and unlinks them on
  every exit (`remaining_credential_artifacts=[]`).
- **Validation**: listed suites 547 passed in 834.25s
  (`test_agent_tree.py`, `test_workspaces.py`, resident/session,
  report-atomicity including
  `test_reused_session_known_call_id_has_zero_side_effects`,
  `test_padded_call_id_retry_has_zero_side_effects_after_reassignment`,
  `test_bound_replay_save_failure_rolls_back_ack_and_cold_retry_converges`,
  and `test_predecessor_padded_call_id_post_save_failure_converges`, subtree
  reliability, executor selection, `test_ttyd_manager.py`, hard-recovery,
  orchestrator-contract); `mypy claude_hub` checked 67 source files with
  no issues; Black, isort, compileall, and `git diff --check` clean.
  Isolated real-CLI E2E observes only: managed Claude POSTed
  `E2E_CHILD_REPORT` (`0b77c71f-...`, `POST /reports` 201, bridge seq=3);
  wait/ACK/reload kept `ack_sequence=3`. Overlay never written; launch_env
  files were mode 0600 then unlinked; `remaining_credential_artifacts=[]`.
  Round 4 harness injection is stale.
- **Migration/rollback**: new fields are additive on forward load. Before
  rollback, back up workspace `state.json` and drain writers: the first
  old-version save drops Agent Tree and report fingerprint metadata it does
  not know, so tree replay and retry deduplication cannot be recovered without
  the backup.
- **Files**: `models/agent_tree.py`, `services/agent_tree.py`,
  `services/agent_tree_adapters.py`, `services/ttyd_manager.py`,
  `services/workspace_manager/`, `api/agent_tree.py`, Agent Tree/report
  reliability tests, and the Agent Tree working log.

### fix: report/result intake idempotency (call_id + payload fingerprint) — no duplicate report/task-transition/bridged-event on error-after-commit retry

- **What**: `create_report` now requires a stable non-empty `call_id` on every
  report (legacy clients that omit it get a deterministic adapter call_id
  derived from the payload fingerprint). The Hub stores a
  `call_id → report_id` mapping and canonical fingerprint mapping on the
  session (`ManagedSession.report_call_ids` and
  `ManagedSession.report_call_fingerprints`). A retry with the **same** `call_id`
  and an identical payload fingerprint returns the previously-persisted
  report (re-running the idempotent post-commit side effects
  `_after_report_recorded` and `_bridge_report_to_agent_event` against the
  existing report). A retry with the **same** `call_id` but a **different**
  payload raises `ReportCallIdConflict` (a `ValueError` subclass) which the
  API surfaces as **HTTP 409 Conflict**. Concurrent requests with the same
  `call_id` are serialized via a per-`(session_id, call_id)` asyncio lock so
  only one report is created. The canonical fingerprint now includes
  `goal_packet`, so a Goal Packet revision submitted with the same call_id
  is correctly treated as a different payload (409) rather than silently
  dropped as an idempotent retry. This makes report/result intake safe under
  error-after-commit retries: if the Hub durably persists the report (and
  the ACKed call_id's processing→delivered transition) via `_save_state`
  but then raises in `_after_report_recorded` or the agent-tree bridge, the
  client's retry with the same `call_id` is a no-op that returns the
  existing report, task transition, and bridged event — exactly one of each.
- **Why**: `create_report` persists the report via `_save_state` **before**
  running post-commit side effects. If those side effects fail, the report
  is durably committed but the client receives an error; a naive retry
  creates a second report, a second task transition, and a second bridged
  agent-tree event. Without a required `call_id`, production prompts
  emitted no idempotency key, so retries always duplicated. Without
  `goal_packet` in the fingerprint, a GP revision with the same call_id
  was wrongly dropped. Without a lock, two concurrent same-call_id requests
  both passed the existence check and created two reports. The fix mirrors
  the existing message-delivery idempotency pattern
  (`call_payload_fingerprints`).
- **How**:
  - `schemas.py`: `call_id: Optional[str]` on `AgentReportCreate` /
    `AgentReport`; `report_call_ids: Dict[str, str]` and
    `report_call_fingerprints: Dict[str, str]` on `ManagedSession`.
  - `_reports.py`:
    - `_compute_report_fingerprint` now includes `goal_packet` in the
      canonical content fields.
    - `create_report` requires a non-empty `call_id`; if the client omits
      it, a deterministic `legacy:<fingerprint[:32]>` call_id is generated
      (compatibility adapter).
    - A per-`(session_id, call_id)` `asyncio.Lock` (`_report_call_locks`)
      serializes the claim so concurrent same-call_id requests create at
      most one report.
    - On call_id reuse with a different fingerprint, raise
      `ReportCallIdConflict(ValueError)` → HTTP 409.
    - On call_id reuse with a matching fingerprint, return the existing
      report and re-run the idempotent post-commit side effects.
  - `api/workspaces.py`: catch `ReportCallIdConflict` → HTTP 409.
  - `_prompts.py`: every report curl example (worker, reviewer, resident,
    continue, recovery) includes a `call_id` field and instructs the agent
    to reuse the same call_id on retry.
- **Migration/rollback**: `report_call_ids` and
  `report_call_fingerprints` default to `{}` on existing sessions; no forward
  migration is needed. Older code ignores them on load but removes them on its
  next state rewrite, so back up state and drain writers before rollback.
  Legacy clients without `call_id` still work via the deterministic adapter.

### fix: fail-closed durable mailbox (persist-intent-first → processing → ACK → delivered; ambiguous → uncertain) + tmux receipt at-most-once + Resident wait/ack + followup:delivered

- **What**: the mailbox uses a Hub-owned **receiver pump** with
  **persist-intent-before-side-effect** semantics. For each pending call_id
  the pump: (1) persists the intent to deliver by moving the call_id from
  `pending_call_ids` to `processing_call_ids`; (2) sends the message to
  tmux. On a **pre-side-effect** failure (tmux write not attempted) the
  call_id rolls back to `pending_call_ids` for retry. On an **ambiguous**
  failure (tmux write may have succeeded) the call_id moves to
  `uncertain_call_ids` — fail-closed: we do NOT auto-resend (could
  duplicate) and do NOT silently mark delivered (could lose). On success
  the call_id stays in `processing_call_ids` until the worker ACKs it via
  `acked_call_ids`; only the worker's ACK moves it to `delivered_call_ids`
  (the **receiver-verifiable durable receipt**). A tmux-server-side
  **receipt** (`@receipt_<sha256(call_id)[:16]>` session option, set
  atomically with the paste) gives cold recovery a way to distinguish
  "paste definitely happened" (receipt present → keep processing, no
  repaste) from "paste definitely did not happen" (receipt absent on a
  live session → move back to pending for one re-delivery) from "cannot
  tell" (session gone → uncertain). On cold restart, call_ids stranded in
  `processing_call_ids` for **STOPPED** sessions (tmux inbox gone) are
  moved to `uncertain_call_ids`; **LIVE** sessions keep their processing
  call_ids so the monitor's receipt reconciliation can decide.
  `send_session_message` raises `DeliveryUncertain` (a `RuntimeError`)
  when a call_id is in `uncertain_call_ids` — fail-closed, no silent
  auto-resume. The operator retries via the explicit
  `retry_uncertain_delivery` endpoint, which queries the tmux receipt:
  receipt present → move back to `processing` (no repaste, nudge Enter);
  receipt absent on a live session → move back to `pending` for one
  re-delivery; session gone → stays `uncertain`. The API surfaces HTTP
  400 on `DeliveryUncertain` so the caller knows an explicit retry is
  required. The
  Resident loop uses `wait`/`ack` (directed cursor), and a
  `followup:delivered` event is emitted when the worker ACKs a followup
  call_id. REVIEWED tasks no longer emit a terminal COMPLETED event on
  the worker's COMPLETED report — only REVIEW_PASSED does.
- **Why**: tmux stdin is NOT a verifiable durable receiver — bytes written
  to tmux may be consumed by the agent and then lost if the agent crashes,
  and the Hub cannot read back what the model actually processed. The
  previous send-first + pane-marker dedup approach relied on tmux pane
  history to detect already-sent messages, but pane history is bounded and
  the `[call_id:<id>]` marker can roll out of the scroll buffer, so cold
  recovery would not see it and would re-send (duplicate delivery). The
  fail-closed design instead treats any in-flight call_id whose outcome is
  unknown as `uncertain`: the operator must explicitly retry, which
  prevents both silent loss and silent duplication. The worker's ACK is
  the only proof of receipt, so `delivered` must be gated on it.
- **How**:
  - `_messaging.py::send_session_message`: for call_id-scoped messages,
    persist the body in `session.pending_messages[call_id]`, append to
    `pending_call_ids`, then kick `_pump_session_messages`. Sender skips
    call_ids already in `processing_call_ids`, `uncertain_call_ids`, or
    `delivered_call_ids`. If the call_id is in `uncertain_call_ids`
    (explicit retry), move it back to `pending_call_ids` on both session
    and task, save, re-pump, and raise `DeliveryUncertain` if it is still
    uncertain. After the pump, if the call_id is in `uncertain_call_ids`,
    raise `DeliveryUncertain` so the caller surfaces the failure.
  - `_messaging.py::_pump_session_messages`: acquires a per-session lock,
    then for each pending call_id: (1) **persist intent**: move call_id
    from `pending` to `processing` and save BEFORE the tmux write; (2)
    **send**: write the message (with `[call_id:<id>]` marker) to tmux;
    (3) **pre-side-effect failure** (exception before `_send_tmux_message`):
    roll back to `pending`; (4) **ambiguous failure** (exception inside
    `_send_tmux_message`): move to `uncertain_call_ids` (fail-closed, no
    auto-retry); (5) **success**: stay in `processing` until worker ACK.
    The message body stays in `pending_messages` until ACK.
  - `_messaging.py::_expire_processing_leases`: for sessions whose tmux
    inbox is gone (`STOPPED`), move `processing_call_ids` to
    `uncertain_call_ids` (fail-closed). For live sessions, processing
    call_ids stay in-flight (the message may already be in the tmux input
    buffer; re-delivering would risk a duplicate turn).
  - `_messaging.py::_mark_processing_as_uncertain`: moves call_ids from
    `processing` to `uncertain` on both session and task, clears
    `processing_call_ids_at`, and emits a `delivery:uncertain` event.
    Used on ambiguous tmux send failure and cold recovery.
  - `_messaging.py::_rollback_processing_to_pending`: moves call_ids from
    `processing` back to `pending` on both session and task, clearing
    `processing_call_ids_at`. Used only for proven pre-side-effect
    failures (tmux write not attempted).
  - `_state.py::_recover_uncertain_deliveries`: on cold start, moves
    `processing_call_ids` to `uncertain_call_ids` **only for STOPPED
    sessions** (tmux inbox gone, receipt unqueryable — fail-closed). LIVE
    (`WORKING`) sessions keep their processing call_ids so the monitor's
    `_recover_processing_via_receipt` can reconcile against the
    tmux-server receipt (present → keep processing; absent → pending;
    session gone → uncertain).
  - `_constants.py::DeliveryUncertain`: `RuntimeError` subclass raised by
    `send_session_message` when a call_id lands in `uncertain_call_ids`.
    Caught by API endpoints (`/tasks/{id}/start`,
    `/sessions/{id}/send`, `/lessons/summarize`) which return HTTP 400.
  - `_reports.py::_ack_call_ids`: commit only — moves call_ids from
    `pending`/`processing`/`uncertain` to `delivered`, removes the message
    body from `pending_messages`. Unknown call_ids are ignored (future-ID
    poisoning protection). The dispatch call_id
    (`dispatch:{task_id}:{dispatch_attempt}`) is implicitly ACKed on any
    report for that task; the legacy no-suffix form (`dispatch:{task_id}`)
    is also accepted for backward compatibility. For each ACKed followup
    call_id, emits a `followup:delivered` event with `delivered: true`.
  - `_reports.py::_emit_followup_delivered_if_followup`: looks up the
    call_id in `agent_tree._call_record`; if `action == "followup"`, emits
    a `followup:delivered` event correlated to the original followup
    call_id. This flips the followup outcome from `delivered: false`
    (published at followup time) to `delivered: true` (worker ACK proof).
  - `agent_tree.py::load_from_dict`: migrates persisted events with
    `recipient=None` to self-address (`recipient = author`) so the directed
    mailbox filter (`e.recipient == run_id`) still delivers them.
  - `_reports.py::_bridge_report_to_agent_event`: for REVIEWED tasks,
    `COMPLETED` → `PROGRESS`; `REVIEW_PASSED` → `COMPLETED`;
    `REVIEW_FAILED` → `PROGRESS`. `agent_tree.py::emit_event` reconciles
    run status: `ready_for_review`/`review_started`/`completed` →
    `WAITING`; `review_failed` → `RUNNING`.
  - `agent_tree.py::_events_for`: recipient-directed reads — a run only
    sees events where `recipient == run_id`. `wait`/`get_events` use
    `effective_since = max(since_sequence, run.ack_sequence)` so ACKed
    events are never re-delivered.
  - `_workspaces.py::_run_resident_agent`: the Resident cycle now uses
    `agent_tree.wait(WaitRequest(...))` (timeout_seconds=1.0) to fetch
    directed events since the cursor, then calls
    `agent_tree.ack(workspace.id, root_run.id, max_seq)` to advance the
    cursor to the highest delivered sequence. This makes `wait`/`ack`
    used in production, not just tests.
- **Honesty note**: this guarantees **at-most-once paste per call_id per
  live tmux session lifetime** (via the tmux-server receipt) plus
  Hub-side durable envelope/ACK (`pending_messages` +
  `call_payload_fingerprints` + `delivered_call_ids`). It does NOT
  guarantee exactly-once across a destroyed-and-recreated receiver tmux
  session: if the session is killed and a new one starts with the same
  name, the receipt is gone. Cold recovery then sees a LIVE session with
  the receipt absent and moves the call_id back to `pending` for **one**
  re-delivery (the paste definitely did not run in the new session).
  Only if the session is gone / unqueryable / STOPPED does cold recovery
  move the call_id to `uncertain` (fail-closed, operator retry). The
  worker's ACK (`acked_call_ids` → `delivered_call_ids`) is the only
  proof the model actually processed the message; the tmux receipt only
  proves the bytes reached the tmux input buffer. It also does NOT
  guarantee exactly-once of arbitrary external tool side effects the
  model invokes — those require the call_id to be propagated as an
  idempotency key by the model itself.

### fix: delivery state-machine correctness (followup non-terminal on uncertain, persist-fail re-raise, ACK-before-delivered ordering, reconcile resumes non-failed terminals)

- **What**: five correctness fixes to the fail-closed delivery state machine
  so that ambiguous/partial failures never leave the lifecycle in a
  terminal or silently-lost state:
  1. `followup` raising `DeliveryUncertain` no longer marks the run
     `FAILED` or emits a `FAILED` event. The `MESSAGE` intent was already
     persisted before the tmux send, so the run stays non-terminal
     (`RUNNING`) and the operator retries via `retry_uncertain_delivery`.
  2. `emit_event`'s duplicate-`call_id` branch now re-raises `_persist`
     failures (never returns success on a failed durable commit) and only
     calls `_wake_for_run` after the durable commit succeeds.
  3. ACK-vs-retry race: `_emit_followup_delivered_if_followup` runs
     `reconcile_followup_outcome` (which appends the
     `followup:outcome` event) **before** appending the
     `followup:delivered` event, and does not swallow persistence
     exceptions. After the pump, a `call_id` already present in
     `delivered_call_ids` is never downgraded back to `uncertain`.
  4. Transaction ordering in `_ack_call_ids`: lifecycle reconciliation
     (outcome event + delivered event + resident ack) runs **before** the
     session/task `delivered` mutation. Because `agent_tree._persist`
     saves the full workspace state, reconciling first guarantees that a
     persist failure leaves disk at `processing` with the payload intact.
  5. `reconcile_followup_outcome` no longer guards on
     `run.status not in _TERMINAL_STATUSES`. It always calls
     `_update_run_status(RUNNING, persist=False)` and delegates to the
     existing transition validator, which allows `COMPLETED`/`INTERRUPTED`
     → `RUNNING` (resume) and refuses `FAILED` → `RUNNING` (truly
     terminal). A `DeliveryUncertain` on a completed/interrupted run can
     therefore be recovered by operator retry.
- **Why**: the first pass had four state-machine holes: (a) `followup`
  treated an ambiguous tmux send as a terminal failure even though the
  intent was durable; (b) the duplicate-event path could return success
  after a failed persist; (c) the ACK path could commit `delivered`
  before the lifecycle events were durable, so a crash left a delivered
  call_id with no outcome/delivered event; (d) `reconcile` refused to
  resume completed/interrupted runs even though `_update_run_status`
  explicitly allows it.
- **How**: see `docs/working-logs/2026-08-16-agent-tree-durable-mailbox.md`
  "Review Round 33 Fixes" for the per-file diff and regression tests.
- **Regression tests added** (10, in `tests/test_agent_tree.py`):
  `test_followup_delivery_uncertain_keeps_run_non_terminal`,
  `test_reconcile_resumes_non_failed_terminal_runs` (parametrized:
  WAITING/COMPLETED/INTERRUPTED→RUNNING, FAILED stays FAILED),
  `test_reconcile_persist_fail_in_memory_retained_then_durable`,
  `test_retry_uncertain_reconcile_fail_compensates_then_succeeds`,
  `test_emit_event_duplicate_persist_fail_reraises_no_wake`,
  `test_ack_delivered_event_persist_fail_reload_keeps_processing_and_payload`,
  `test_ack_vs_retry_race_delivered_not_downgraded`, plus three supporting
  cases.
- **Validation**: `tests/test_agent_tree.py` 156 passed (rc=0),
  `tests/test_workspaces.py` 133 passed (rc=0),
  `tests/test_tmux_receipt_integration.py` 4 passed (rc=0),
  `tests/test_workspace_resident_agent.py` 60 passed (rc=0). mypy clean
  on `claude_hub/`; black/isort clean on touched files.

### feat: unified Agent Tree + Durable Mailbox coordination layer

- **What**: a single persistent coordination layer that converges the Resident
  Agent and managed-task dispatch into one parent/child delegation tree with an
  append-only event stream (durable mailbox). Exposes `spawn`, `send`,
  `followup`, `wait`, `interrupt`, and `list_runs` actions, plus cursor-based
  event replay.
- **Why**: Resident previously scanned global reports to find work; managed
  tasks had no first-class parent/child or supervisor relationship. Agents
  couldn't address messages to a specific run or wait on directed subtree
  events. There was no durable event log for restart replay.
- **How**:
  - `models/agent_tree.py`: `AgentRun` (id, path, parent, supervisor,
    executor_kind, status, context_ref, last_task_message, ack_sequence) and
    `AgentEvent` (monotonic sequence, call_id, correlation_id, type, author,
    recipient, action, target, fingerprint, payload). `ExecutorKind` covers
    `managed_task`, `native_subagent`, `external_job`. `SpawnRequest` carries
    an optional `session_id` for routing managed tasks to a specific worker.
  - `services/agent_tree.py`: `AgentTreeManager` owns the run tree, per-workspace
    append-only event log, call_id idempotency index, and per-run asyncio.Event
    waiters. `_wake_ancestors` notifies the supervisor chain so a root can
    `wait()` on its whole subtree.
    - **Full request fingerprints**: every action computes a SHA-256 hash of
      the canonicalized (action + all request fields) and persists it on the
      resulting `AgentEvent`. A call_id reused with a different payload is
      rejected even after a process restart.
    - **Outbox / crash recovery**: a run and its `DISPATCHED` event are
      persisted *before* the adapter spawn is invoked. On startup,
      `recover_pending_runs()` retries any `PENDING` run whose `context_ref`
      is `None` (spawn lost mid-flight); the managed-task adapter reuses the
      existing task tagged with `agent_run_id`. For interrupt, the
      `INTERRUPTED` intent event is persisted *before* the adapter call so a
      crash mid-interrupt leaves a durable record; recovery retries
      `adapter.interrupt` for any run that has an `INTERRUPTED` event but is
      not yet in `INTERRUPTED` status.
    - **Intent / delivery / outcome protocol**: every mutating action
      (`spawn`, `followup`, `interrupt`, `send`, `emit_event`) mutates
      in-memory state with `persist=False` during the intent phase, calls the
      executor adapter (delivery), then applies the outcome and calls
      `_persist()` exactly once. An adapter failure marks the run `FAILED`
      and persists that single outcome. A late outcome-phase persist failure
      keeps the in-memory state that matches the executor's actual state;
      the next successful persist (or restart reconciliation) catches up.
      `_append_event`, `_update_run_status`, and `_set_last_message` accept
      `persist: bool = True` to support batching.
    - **Recovery replays all unmatched followups in sequence**:
      `recover_pending_runs` finds every followup `MESSAGE` event that lacks
      a matching `:outcome` event and replays them in sequence order (not
      just the latest). Each followup is replayed with its *own* payload
      message (not the run's `last_task_message`). The managed-task adapter
      persists the `delivered_call_ids` receipt atomically with delivery, so
      a crash between delivery and outcome-event persist does not cause
      re-delivery on restart. After replaying followups, recovery still
      reconciles the run's status via the adapter's `get_status()`.
    - **Subtree messaging boundary**: `_validate_messaging_boundary` restricts
      `send`/`followup` so an author may message only its supervisor, a run in
      its own subtree, or itself. Cross-subtree (sibling) messaging is
      rejected with `400`.
    - **Outbound mixing fix**: a run's subtree mailbox excludes events authored
      by the run itself (unless addressed to itself), so a supervisor does not
      re-read its own sent messages.
    - **Terminal status guard**: `FAILED` is truly terminal — no transitions
      out. `INTERRUPTED` and `COMPLETED` may transition back to `RUNNING` via
      `followup` (resume). `interrupt` is a no-op on `FAILED` runs.
    - **ACK cursor bounds**: `ack_sequence` only moves forward and may not
      exceed the workspace's current max sequence.
    - **Resident root before bootstrap**: `_ensure_resident_root_run` is called
      before `ensure_workspace_agent` so the root run exists when the
      bootstrap prompt is built. The root run's `context_ref` is linked to the
      resident session id after the session is created.
    - **ack_sequence consumption**: the resident bootstrap prompt includes the
      root run's persisted `ack_sequence` as the starting `since_sequence` for
      `wait`, and event injection into the prompt uses
      `since_sequence=root_run.ack_sequence` so only unprocessed events are
      surfaced.
    - **Quota**: `MAX_CONCURRENT_CHILDREN = 32` active (non-terminal) children
      per parent; the 33rd spawn raises `RuntimeError`.
  - `services/agent_tree_adapters.py`: `ManagedTaskAdapter` wraps the existing
    task/session/report flow (spawn→create+start, followup→continue/start or
    re-create if deleted, interrupt→abort). `ResidentRootAdapter` is a no-op
    for spawn/send/followup (the resident picks up mailbox messages on its
    next cycle), aborts the resident session on interrupt, and returns
    `RUNNING` while the session exists. `NativeSubagentAdapter` and
    `ExternalJobAdapter` are in-memory stubs that satisfy the contract.
  - `api/agent_tree.py`: REST endpoints under `/api/agent-tree`. Every
    mutating action (`spawn`, `send`, `followup`, `interrupt`) enforces
    authority: the caller's session must own the `author_id` run
    (`run.context_ref == session_id`). Local network requests (auth
    disabled) skip the check.
  - **Resident master mode migration**: the resident prompt now delegates work
    via the agent tree API (`spawn` with `session_id`, `wait`, `ack`,
    `followup`, `interrupt`) instead of scanning the task board directly.
    `PATCH /tasks/{id} status=done` is retained for task acceptance.
  - Persistence: runs and events are serialized into each workspace's
    `state.json`; `load_from_dict` rebuilds the call_id index (using persisted
    fingerprints) and next sequence counter so idempotency and monotonic
    ordering survive restart.
- **Verified**: 88 agent-tree tests (root run, spawn, call_id idempotency,
  send, followup, wait immediate/blocking/timeout, interrupt, subtree scoping,
  emit_event status update, emit_event idempotency, report→event bridge,
  save/load round-trip with sequence continuity, concurrent spawns, concurrent
  waits, crash recovery via `recover_pending_runs` for spawn-lost,
  interrupt-lost, and followup-lost runs, multiple unmatched followups
  replayed in sequence with each event's own payload message,
  `delivered_call_ids` receipt persisted atomically so re-delivery is skipped,
  status reconciliation runs after followup replay, late-persist-failure keeps
  in-memory state, duplicate delivery does not re-trigger adapter,
  `ResidentRootAdapter` behaviour, followup resume `INTERRUPTED`/`COMPLETED`→`RUNNING`
  and `FAILED` cannot resume, API authority non-owner 403 / owner 200,
  `ManagedTaskAdapter.followup` starts TODO task and recreates deleted task,
  quota enforcement, terminal status guards, ACK cursor forward-only +
  max-sequence bounds, subtree messaging boundary rejection, outbound-mixing
  exclusion of self-authored events, legacy `followup`→`continue_task`, API
  endpoint smoke test, non-local no-cookie requests fail closed with 403,
  ManagedSession reads scoped to own workspace and owned subtree,
  cross-workspace reads rejected). Resident (60), workspace (133),
  sessions/state-policy/orchestrator-contract (238 combined) tests pass.
  black, isort, mypy clean.

### fix: persist custom env presets to backend so they survive cross-origin access

- **What**: user-defined Launch Environment presets (the named KEY=VALUE sets in
  "Manage Environment Presets") are now persisted to `~/.claude_hub/env_presets.json`
  and synced via new `GET/POST/PUT/PATCH/DELETE /api/env-presets` endpoints.
  Hidden built-in preset visibility is also persisted.
- **Why**: previously presets lived only in `localStorage` under key
  `claude-hub.launch-env-presets`, which is scoped to a single browser origin.
  Accessing the UI via LAN IP (e.g. `http://192.168.x.x:8173`) instead of
  `http://127.0.0.1:8173` silently hid every previously saved preset because the
  two origins have isolated localStorage.
- **How**: frontend `useLaunchEnvPresets` composable now loads from backend on
  first use (with localStorage as an optimistic cache and offline fallback),
  performs a one-time bulk-import merge when backend is empty but localStorage
  has data, and syncs every save/delete/hide mutation to the backend. Built-in
  presets remain hardcoded; their hidden state is now cross-origin. Backend
  never logs preset text values (which may contain API tokens).
- **Verified**: 39 new backend unit + API tests (service CRUD, persistence,
  corrupt-file handling, bulk-import merge, REST endpoints); frontend
  `pnpm lint`, `pnpm vue-tsc --noEmit`, `pnpm build` all pass; Playwright
  cross-origin verification sets a preset on localhost and reads it back via
  a different origin.

### fix: prevent orphan ttyd listeners from blocking new tabs

- **What**: new terminal tabs skip ports that already have a live listener,
  and a tab creation cancelled by backend reload now stops its unpersisted
  `ttyd` process and tmux session.
- **Why**: a reload could interrupt `create_tab()` after `ttyd` bound its port
  but before the tab reached `tabs.json`. The orphan listener survived with
  no owning tab, so later Codex tab creation repeatedly failed with
  `EADDRINUSE` and the UI only reported `Failed to duplicate tab`.
- **How**: `_get_next_port()` bind-probes each candidate without connecting to
  unrelated services, and startup retries if another process wins the bind
  race. Rollback tracks tmux ownership and completes despite repeated task
  cancellation before re-raising the original error.
- **Verified**: both regression tests failed before the implementation and
  pass after it; a live duplicate of the affected QFO Codex tab succeeded on
  port `10394` after three stale listeners were identified and stopped.

### fix: make Feedback Reaper summary tasks visible, idempotent, and retryable

- **What**: `/lessons/summarize` now exposes its managed Feedback Reaper task on
  the workspace board, in snapshots, and on the assigned agent instead of
  showing an apparently idle `no task` agent that could not be deleted.
  `system_internal` still owns the automatic review-skip/completion semantics;
  it no longer implies that lifecycle state must be hidden. The board receives
  a short system-task description rather than the up-to-100K prompt payload.
- **Idempotency**: summary triggers are serialized per workspace. Concurrent or
  repeated calls return the existing active `FeedbackSummaryRun` and task,
  rather than creating duplicate tasks or agent assignments. A missing persisted
  assignment is reset to a visible retryable Todo before redispatch.
- **Failure recovery**: the post-budget record selection is persisted as a
  bounded `*.pending.json` commit package. Records enter the processed index
  only after the Feedback Reaper posts a successful completion report.
  Prompt preparation failures retain a visible provisional task/run; dispatch
  errors, completion-persistence errors, and `blocked`/`needs_input` reports
  release the agent while preserving input for same-task retry. Manual abort
  and task deletion terminate the run, discard the pending package, and leave
  records available for a fresh summary task.
- **Cleanup**: removed legacy task
  `45e5e7eb-7551-4388-ab01-0f2c67fd5848` and its five active reports from the
  Claude Hub workspace state. Its former agent `cb-agent-2-8b1de3` was already
  absent; the delete-safe task record and summary-run audit remain available.
- **Verified**: 257 focused feedback/state-policy/workspace tests pass, including visible
  task/session ownership, repeated duplicate triggers,
  prompt/dispatch/completion failure retry, `needs_input` recovery, deferred
  processed-index commit, and abort/delete requeue behavior. The full backend
  suite reports 579 passed with the same 61 pre-existing pytest-asyncio
  event-loop failures documented on `main`; Black, isort, and mypy pass.

### fix: prevent codex/cursor session cross-wiring on cold restart

- **What**: after a full service cold restart (tmux server gone), same-type
  agent tabs no longer resume each other's conversations ("串台"). Codex and
  Cursor tabs now pin stable session ids to their tab and correctly attribute
  newly-created rollouts/chat-stores to the launching tab, with fail-closed
  quarantine whenever ambiguity is detected.
- **Why**: five interacting bugs caused the cross-wiring: (BUG-1) a single
  global launch epoch made all tabs' ts windows overlap; (BUG-2) a 600s
  discovery window picked up old unrelated rollouts; (BUG-3)
  `codex resume --last`/`--continue` fell back to any recent session in the
  same cwd when the intended sid was missing; (BUG-4) per-tab scanning with
  multiple concurrent launches caused N-way ambiguity; (BUG-5) ttyd lazy
  execution meant the epoch was stamped ~1s after codex had already started
  writing.
- **How**:
  - Removed the `--last`/`--continue` fallback for codex; only resume when the
    persisted sid is verified to exist on disk, otherwise start fresh.
  - New global `GLOBAL_CODEX_LAUNCH_LOCK` serializes cold codex launches so
    signal attribution sees exactly one new/appended rollout per tab.
  - Fence-poll with 0.7s silence after rollout activity (replaces the 600s
    wait), 200ms × 30 poll budget (~6s wall). A rolling observation snapshot
    lets the fence settle while the immutable pre-launch scan remains the
    attribution baseline.
  - Per-tab new-pin timestamp window anchored in `ensure_tmux_session`
    immediately before `tmux new-session -d`, with bounds `[-2s, +8s]`.
  - Phase-R reconciliation (R1-R8) verifies existence, cwd-realpath match,
    ts-window/growth, non-empty, no duplicate sids, bijection between
    expected and actual new/appended sids per cwd against one global pre-launch
    scan; extras trigger whole-cwd quarantine rather than risking
    misattribution. Signal failures must be salvaged before any sibling launch
    or immediately roll back the cwd batch.
  - Cursor CLI is a *constructive pin*: `agent --resume <uuid>` creates a
    fresh chat store immediately if one does not exist, so every cursor tab
    now pins a uuid4 at construction and always passes `--resume`; persisted
    ids resume only after cwd-scoped verification. Missing/wrong-cwd ids rotate
    to a constructive fresh uuid. Verification uses `store.db` meta key=0
    (hex-JSON, `agentId` field) with `meta.json` realpath fallback via
    `services/_cursor_verify.py`.
  - New persisted field `resume_quarantined` (default False, back-compat) on
    each tab; set True on atomic rollback/Phase-R failure, cleared on
    successful fresh pin or verified resume. Quarantine verifies tmux teardown
    before clearing the last known owner sid and surfaces cleanup failures.
- **Verified**:
  - V0 empirical probes confirmed codex 0.146.1 rollout format
    (`{type:session_meta, payload:{id, session_id, cwd, timestamp}}` with
    `payload.id` the canonical sid; `archived_sessions/` flat layout;
    `session_id` differs from `id` on forks).
  - 98 unit tests in `test_ttyd_manager.py` + `test_codex_sessions.py` (all
    pass), including wrong-cwd rejection and fail-closed teardown.
  - 8 V4/V6 integration tests in `test_recovery_integration_v4v6.py`
    (archived-sessions flat scan, verified-resume append, 3-codex same-cwd
    no-cross-wiring, quarantined-tab fresh start, cursor `--resume` pinning,
    R8 extra-sid quarantine, cursor DB verification, single-tab fresh pin).
  - Real-process cold-restart oracle: 7 tabs across 3 cwd values (3 Codex,
    2 Cursor, Claude, Terminal), exact tab/type/cwd/full-SID/tmux/port marker
    bijection, active + flat-archived Codex resumes, 0 cross-wiring. Uses a
    private tmux server; cold recovery 7.51s and full focused test 8.88s.
  - Full backend suite: 566 passed; the same 61 pre-existing pytest-asyncio
    running-loop failures as `main@2144b4a`; no new failure class or count.
  - `black` / `isort` / `mypy` clean on all touched files.

### fix: bound Feedback Reaper prompt size for small-context agents

- **Strategy — SIMPLE + dynamic budgeting (5 commits, 8 files)**: shrinks the
  Feedback Reaper prompt without redesigning the feedback pipeline. Bounds are
  hard per-field caps plus a **dynamic oldest-first budget trim**: at assembly
  time the oldest digests are dropped until the serialized prompt fits under
  the 100K-char hard ceiling (down to zero digests if necessary). Verbose fields
  are clipped to fixed maxima, unneeded local metadata is omitted, the inline
  worker/reviewer lesson index is tightened by small constant factors, and a
  two-phase prepare/commit pattern ensures dropped digests carry over to the
  next run. No new subsystems, no retrieval overhaul. Delivered across five
  commits (initial bound + fingerprint/limit correction + per-field caps/hard
  budget/deferred commit + legacy-fingerprint sanitization) touching 8 files:
  `CHANGELOG.md`, `backend/claude_hub/models/schemas.py`,
  `backend/claude_hub/services/feedback_lessons.py`,
  `backend/claude_hub/services/workspace_manager/_feedback.py`,
  `backend/claude_hub/services/workspace_manager/_prompts.py`,
  `backend/claude_hub/services/workspace_manager/_tasks.py`,
  `backend/tests/test_feedback_lessons.py`, `backend/tests/test_workspaces.py`.
- **What**: the internal Feedback Reaper summarization prompt (which runs
  periodically to extract reusable workspace lessons) could grow unboundedly:
  incremental mode included ALL unprocessed records (223 in one workspace →
  ~1.46M chars that exceeded codex's 1,048,576-char request limit), verbose
  validation/risks/final_summary/title/path/tag/id fields were included verbatim,
  and active_lessons carried full summary text with a 50-entry cap. Even after
  the v4 cap/fingerprint fixes, adversarial long titles/tags/paths could blow
  the promised 128K-char bound. v5 closes the last gaps. Five fixes: (1) **all
  modes cap at 30 digests per run** (the previous "INCREMENTAL skips the cap"
  was a bug that let backlogs grow without bound); remaining unprocessed
  records stay uncached and are picked up on the next run. The request schema
  keeps the legacy `limit` range 1..200 (backward compat); the store clamps to
  30 internally rather than returning HTTP 422. (2) **Every free-text field in
  both input_task_digests and active_lessons is capped**: task_id ≤ 64, title ≤
  80, final_summary ≤ 200, changed_files paths ≤ 120 chars and ≤ 6 items,
  validation/risks ≤ 160 chars and ≤ 2 items each, report_states ≤ 8 items
  each ≤ 32 chars; active-lesson id ≤ 80, title ≤ 80, summary ≤ 120, tags ≤ 6
  each ≤ 24 chars. The `fingerprint` field is **never truncated** (it is the
  authoritative 25-char `workspace:<16-hex>` merge key — Reaper echoes it
  verbatim on POST and the server merges on exact match). Ellipsis accounting
  (`value[:n-3] + "..."`) means emitted strings never exceed `n`. (3) **Dynamic
  oldest-first budgeting under a 100K-char hard cap**
  (`REAPER_PROMPT_HARD_CHAR_LIMIT = 100_000`, ≈25K tokens) enforced at
  prompt-assembly time as defense in depth: if after per-field capping the
  serialized prompt still exceeds budget, the oldest digests are popped one by
  one (strict — all the way to zero digests if necessary) until it fits.
  Together with the deferred processed-index commit (cycle-7 below) this
  guarantees carry-over: dropped digests stay unprocessed and are retried on
  the next Reaper run. (4) **Compact serialization** drops path/sha256/
  summarized_at/completed_at local metadata and unused package fields beyond
  run id/mode/input_record_ids. (5) **Active lessons dedup payload retains the
  exact `fingerprint`** plus ≤120-char summary snippet and caps at 20 so the
  Reaper can deterministically echo an existing fingerprint on POST to merge
  near-duplicates; the instruction preamble was compressed from ~75 to ~28
  lines and explicitly tells the Reaper to use the fingerprint field and
  keep its own POST fields within char bounds. Additionally, the worker/
  reviewer lesson index is tightened (limit 8→5, title 72→50 chars, tags
  capped at 4, shorter boilerplate).
- **Why**: after the prior compact-index fix the inline worker/reviewer block
  was ~340 tokens, but the Reaper prompt itself — generated when summarizing
  workspace feedback — could exceed codex's hard 1,048,576-character request
  ceiling when a workspace accumulated many completed tasks between reaper
  runs.
- **How**: `_REAPER_MAX_DIGESTS_PER_RUN = 30` caps all modes in
  `prepare_summary_input`; `REAPER_PROMPT_HARD_CHAR_LIMIT = 100_000` is the
  defense-in-depth global budget enforced in `_build_workspace_feedback_summary_
  prompt` (oldest digests dropped if exceeded). Field-level constants
  (`_DIGEST_MAX_TASK_ID=64`, `_DIGEST_MAX_TITLE=80`, `_DIGEST_MAX_FINAL_SUMMARY=
  200`, `_DIGEST_MAX_ITEM_CHARS=160`, `_DIGEST_MAX_PATH_CHARS=120`,
  `_DIGEST_MAX_CHANGED_FILES=6`, `_DIGEST_MAX_VALIDATION_ITEMS=2`,
  `_DIGEST_MAX_RISKS_ITEMS=2`, lesson caps `_LESSON_MAX_ID=80`, `_LESSON_MAX_
  TITLE=80`, `_LESSON_MAX_SUMMARY=120`, `_LESSON_MAX_TAG_LEN=24`, `_LESSON_MAX_
  TAGS=6`) are applied both at digest creation (`_digest_task_record`) and in
  `_compact_digest_for_prompt()` (so pre-v5 cached records are also compacted).
  Fingerprint is preserved verbatim — never truncated.
  `_build_workspace_feedback_summary_prompt` compresses instructions and
  includes id/fingerprint/title/summary/tags/confidence in active_lessons;
  payload example shows the optional `fingerprint` merge field and tells the
  Reaper to keep its own POST fields within bounds. `_CONTEXT_LIMIT_DEFAULT`
  8→5, title/boilerplate tightened in `_lesson_context_block_from_payload`.
  `FeedbackSummaryRequest.limit` default 50→30, schema max stays at 200
  (clamped internally at the store). `FEEDBACK_SUMMARY_PROMPT_VERSION`
  bumped 3→5 (v5 adds comprehensive per-field caps + hard budget; the v4
  fingerprint/title/summary/tag/id shapes are preserved so this is backward
  compatible with in-flight Reaper runs).
- **Verified**:
  - *Normal workspace* (277 task records, 5 active lessons): full prompt
    ~57,036 chars / ~14,259 tokens (~96.1% char reduction from the 1.46M-char
    codex failure).
  - *Adversarial worst-case* (30 tasks each with 5000-char title/final_summary/
    validation/risks, 20×1500-char changed_files, plus 20 active lessons with
    long titles/summaries/tags): prompt ~69,660 chars / ~17,415 tokens, under
    both the 100K hard budget and the 128K/32K target; fingerprint field
    preserved exactly (`workspace:<16-hex>`); long 5000-char strings do not
    appear verbatim.
  - 153 lesson/feedback/reaper tests pass (23 feedback + 130 workspace),
    including new adversarial and contract tests covering long outer
    task_id clamping, unknown-fingerprint rejection, strict-budget zero-
    digest termination, exact post-budget digest/ID alignment, next-run
    carry-over for budget-dropped records, and legacy oversized-
    fingerprint sanitization:
    `test_compact_digest_for_prompt_bounds_every_free_text_field`,
    `test_prepare_summary_input_clamps_large_limit_to_max_digests`,
    `test_feedback_summary_request_accepts_legacy_limit_range`,
    `test_create_lesson_merges_deterministically_when_fingerprint_echoed`,
    `test_create_lesson_rejects_unknown_client_fingerprint`,
    `test_prepare_summary_input_clamps_outer_task_id`,
    `test_budget_loop_drops_oldest_and_carry_over_works`,
    `test_legacy_oversized_fingerprints_are_sanitized_in_prompt`,
    `test_create_lesson_rejects_unknown_fingerprint_e2e`,
    `test_reaper_prompt_stays_under_hard_budget_with_adversarial_input` (e2e).
    black/isort/mypy clean.
- **Cycle-7 hardening**: three correctness fixes on top of v5:
    (a) **Outer `task_id` clamped** at record-build time so the compact
    wrapper `task_id`, `input_record_ids`, and digest-inner `task_id`
    all respect `_DIGEST_MAX_TASK_ID=64` even for pre-v5 legacy cache
    entries or records with oversized id-in-JSON;
    (b) **Client fingerprints validated**: `create_lesson` rejects a
    client-provided fingerprint that does not reference an existing
    active lesson with HTTP 400 — bogus fingerprints no longer create
    unreachable lessons with non-deterministic keys. The server always
    recomputes a canonical `workspace:<16hex>` fingerprint when the
    client omits the field;
    (c) **Processed-index write deferred until after budget trimming**:
    `prepare_summary_input()` no longer marks records processed on
    entry selection. The new `commit_summary_input(summary_input,
    committed_paths)` method writes the index AFTER
    `_build_workspace_feedback_summary_prompt` returns the final
    (post-budget) digest set, so records dropped by the hard global
    budget are **never** marked processed and are retried on the next
    Reaper run (carry-over). `FeedbackSummaryRun.input_record_ids`
    and the audit-log `input_record_ids=` field now reflect the final
    committed IDs, not the pre-budget selection. The budget-dropping
    loop is strict (`while len(prompt) > budget and len(digests) >= 1`)
    and terminates cleanly even when the fixed preamble alone exceeds
    the budget (zero-digest prompt, no crash, all records carried over).
    Internal `_path` bookkeeping is stripped from the serialized prompt
    so local filesystem paths never leak to the agent.
- **Cycle-9 hardening**: legacy fingerprint sanitization so pre-v5 lessons
    with non-canonical or oversized fingerprints cannot bypass the hard
    prompt ceiling. Valid canonical fingerprints
    (`workspace|family|global:<16hex>`, ≤26 chars) are still passed
    verbatim as merge keys; any fingerprint longer than 64 chars or not
    matching the canonical regex is replaced with `""` in the
    `active_lessons` payload (the Reaper cannot merge against a
    non-canonical fp anyway, since the server rejects unknown client
    fingerprints with HTTP 400). This enforces the 100K budget even on
    workspaces that accumulated lessons with adversarial fingerprints
    before the v5 validator shipped. New persisted-legacy regression
    `test_legacy_oversized_fingerprints_are_sanitized_in_prompt` writes
    four lessons (one canonical, one 5KB oversized fp, one short
    non-canon fp, one empty fp) directly to disk via
    `_write_lesson_index()` and asserts (i) the prompt stays under the
    hard budget, (ii) oversized/non-canon fps are absent from the
    serialized prompt, (iii) the good canonical fp appears verbatim,
    (iv) every fp in the payload is either `""` or matches the canonical
    regex, and (v) internal `_path` bookkeeping does not leak.

### fix: restore terminal history and resize injection on first load

- **What**: terminal iframe HTML once again receives the history replay,
  scroll-to-bottom, manual refresh, and in-iframe ResizeObserver/fit guards.
  First opening an existing agent tab can therefore recover scrollback and
  keep the bottom prompt inside the pane without repeated layout toggles.
- **Why**: the earlier desktop-fit fix added the literal CSS example
  `html/body {width:100%;height:100%}` inside a Python f-string comment without
  escaping its braces. Every terminal HTML request raised `NameError: name
  'width' is not defined` while constructing the injected script; the broad
  fallback caught the exception and silently served untouched ttyd HTML, so
  all history and resize recovery code was absent at runtime.
- **How**: escape the braces in the generated-script comment and add a proxy
  regression test that executes the complete HTML injection path, consumes the
  streaming response, and asserts the history, fit, refresh, and ResizeObserver
  guards are present with a correct content length.
- **Verified**: targeted backend unit coverage plus real Playwright checks of
  the complete proxied ttyd document and first-load xterm geometry/history.

### fix: trim workspace lessons index in agent prompts for smaller agents

- **What**: the lessons index block injected into every worker and reviewer
  prompt is shortened in three ways: (1) relevance-filters to the top 8 lessons
  via the existing token-overlap search (with a confidence+hits fallback when
  the query is empty or yields no matches) instead of dumping up to 20 lessons
  unconditionally; (2) compacts each lesson to one pipe-delimited line
  (`id | title | tags | conf`) with long titles ellipsized; (3) **removes the
  instruction to read `docs/working-logs/lessons-catalog.md`** — that file is a
  25 KB human-facing catalog covering 10 different workspaces (H20 GPU tasks,
  etc.), does not contain this workspace's lessons, and was causing weak
  agents (cursor, codex) that dutifully read it to burn ~6K tokens on
  cross-workspace cruft. On-demand detail now points exclusively to the
  workspace-scoped `GET /api/workspaces/<id>/lessons/<id>` endpoint, which
  returns only the requested lesson body.
- **Why**: two problems compounded. (a) The inline index dumped all lessons
  regardless of task relevance, wasting tokens as the catalog grew. (b) The
  catalog-file instruction — the real culprit — sent agents to a 25 KB
  cross-workspace document that was never regenerated per-workspace
  (`render_lessons_catalog_md()` is defined but never called by the backend).
  Smaller-context agents would either stall reading it or ignore lessons
  entirely. After this fix the inline block is ~1.3K chars (~340 tokens) and
  agents only pay for lessons they actively fetch.
- **How**: `FeedbackLessonStore.lesson_context_payload` calls
  `search_lessons()` (token-overlap against title/summary/do/avoid/tags) with
  a confidence+hit-count fallback instead of slicing the unordered list. It
  drops unused `scope`, `hit_count`, and `success_count` fields from the
  payload. Default limit moves from 20 to `_CONTEXT_LIMIT_DEFAULT = 8`.
  `_lesson_context_block_from_payload` renders a denser pipe-delimited list,
  ellipsizes titles over 72 chars, and replaces the catalog-file pointer with
  a workspace-scoped API endpoint reference.
- **Verified**: 3 lesson-specific tests (injection+tracking, CJK relevance
  filtering, emoji no-match fallback; negative assertion that
  lessons-catalog.md is no longer referenced), 63 lesson+review tests pass;
  full backend suite 526 passed (83 pre-existing asyncio event-loop failures
  unchanged from main). `black`, `isort`, and `mypy` are clean.

### fix: agent control-plane requests bypass loopback proxies

- **What**: every agent-facing Claude Hub API command now bypasses configured
  proxies for `localhost`, `127.0.0.1`, and `::1`. This covers resident board
  reads and task orchestration, worker progress reports, dispatcher decisions,
  reviewer verdicts, recovery prompts, lesson maintenance, and resident
  heartbeats.
- **Why**: managed tmux sessions can inherit `HTTP_PROXY` / `HTTPS_PROXY` from
  the local machine. The generated `curl -sS http://localhost:8173/...`
  commands then sent Hub control-plane traffic through that proxy, returning
  `502 Bad Gateway`. Resident cycles appeared to run but safely did no work,
  while reports and heartbeats could be lost across every agent role.
- **How**: all generated internal API examples share a curl prefix with
  `--noproxy 'localhost,127.0.0.1,::1'`. External traffic keeps its existing
  proxy behavior because bypassing is limited to loopback hosts.
  `--fail-with-body` makes HTTP 4xx/5xx responses fail visibly instead of being
  mistaken for successful reports.
- **Verified**: the regression test first failed against the old templates,
  then passed after the fix. Resident and orchestrator prompt tests, the
  non-browser backend suite, formatting, import order, isolated typing, and a
  live proxy/no-proxy board probe cover prompt rendering, orchestration,
  reporting, and runtime behavior.

### fix: desktop terminal input box no longer disappears; refresh button now recovers display

- **What**: on desktop (canvas renderer), the bottom agent input box / prompt
  line would frequently render off-screen, showing a blank area at the bottom
  of the terminal. Clicking the ↻ refresh icon in the pane header would reload
  history but **not** recover the missing rows; only switching layouts (which
  forces a window resize) made the input reappear.
- **Why**: xterm.js's FitAddon.fit() can fire during initial iframe load before
  the parent flex container chain reaches its final dimensions — TabBar and
  pane-header both have 180ms max-height CSS transitions, so the terminal
  container is ~28–76px shorter than final when the first fit() runs, producing
  too few rows and clipping the bottom input. Once the container settles there
  was no in-iframe observer to re-run fit(); the parent frame's ResizeObserver
  posts a `terminal-resize` message but that message can arrive before the
  iframe terminal is ready and get dropped, and if the container is already at
  its final size when the iframe script attaches the parent ResizeObserver
  never fires again. Additionally, `refreshHistoryFromTmux()` only called
  `term.refresh()` (a glyph repaint) without re-running fit(), so the manual
  refresh path could not correct stale rows.
- **How** (three overlapping defenses):
  1. **ResizeObserver inside the iframe** (injected via `terminal.py`'s
     `setupResizeGuard`) observes `document.body` and the xterm container
     directly and calls `fitAddon.fit()` (debounced 150ms, with an rAF follow-up
     fit to catch CSS transition frames). Ignoring sub-8px observations prevents
     fitting to a 0-sized pre-layout element. `window.resize` listener is the
     fallback where ResizeObserver is unavailable.
  2. **fit() after every history refresh**: `writeHistorySnapshot.done()` now
     schedules `term.__claudeHubRequestFit()` on the next frame after replaying
     tmux content. This makes the manual ↻ button and auto-round-complete
     refresh both recalculate rows, matching the user expectation that
     "refresh" fixes display problems — no more need to toggle the layout.
  3. **Belt-and-suspenders delayed fit on terminal-ready**: two late fits at
     250ms and 500ms after `hookTerm` cover the worst-case CSS transition
     settling window for the initial iframe load.
  On the frontend (`TerminalView.vue`), the manual refresh path now also sends
     an explicit `terminal-resize` message, and cached-tab reactivation on
     desktop schedules a resize at 200ms to guarantee fit when switching back
     to a tab that had stale rows. Mobile (WebGL + visualViewport keyboard
     handling) is unchanged.
- **Verified**: `pnpm lint` clean, `pnpm build` clean (vue-tsc + vite), backend
  `py_compile` + import clean. Manual verification: desktop claude/codex tabs
  show the prompt line on load; refresh button recovers the view without
  switching layouts; resizing the window, opening DevTools, switching tabs, and
  switching layouts all keep the terminal correctly filling its pane.

### feat: mobile terminals support long-press to select text and copy

- **What**: on touch devices you can now **long-press** directly on terminal
  text to start a selection — no need to open the mobile controls panel and
  toggle the "选择" (Select) mode first. Long-press selects the word under your
  finger, dragging extends the selection cell-by-cell, and lifting your finger
  copies the selection to the clipboard (with the existing 已复制/无选择/复制失败
  toast). A normal quick swipe still scrolls the terminal with native inertia.
- **Why**: mobile users reported they still could not long-press to select and
  copy ("移动端还是无法长按选中文本进行复制呢"). The prior work only added an
  explicit select-mode toggle; the natural long-press gesture — the first thing
  users try — did nothing.
- **How**: extended the touch handlers injected into the ttyd proxy page
  (`backend/claude_hub/api/terminal.py`). On touchstart (when explicit select
  mode is off) a ~450ms long-press timer is armed; moving the finger past a
  10px tolerance before it fires cancels it so swipes still scroll. When it
  fires, an implicit selection session starts at the press point, selects the
  word there (via xterm's `selectWordAt` when available, else a manual
  ASCII word-boundary fallback; wide/non-latin lines fall back to a single-cell
  anchor so we never highlight the wrong span), and drag/lift reuse the existing
  `_applySelection` / `copyCurrentSelection` helpers. The explicit "选择" toggle
  and desktop mouse selection are unchanged. No frontend or backend API change.
- **Verified**: automated Playwright touch test (Pixel 5 emulation, coarse
  pointer) against a live proxied terminal — (1) bare long-press selects and
  copies the whole word `[redacted]` (clipboard verified); (2)
  long-press + drag extends to `[redacted] backend %` and copies;
  (3) a quick swipe scrolls (scrollTop 737→549) with no selection. Backend
  `black`/`isort`/`mypy` and the terminal test suite (`test_terminal_proxy.py`,
  `test_terminal_replay.py`, `test_terminal_input_latency_guard.py`, 32 passed)
  pass; the rendered injected script passes `node --check`.

### fix: mobile agent terminals (Codex) lost their bottom input box — force WebGL renderer on touch devices

- **What**: after the "terminal显示优化" MR
  (`102bde1`, merged `84906d7`) switched the ttyd/xterm renderer from WebGL to
  the 2D **canvas** renderer, mobile browsers (Android/HarmonyOS) stopped
  painting the bottom rows of agent TUIs — the Codex composer/input box at the
  bottom of the terminal rendered as a blank area (see reported HarmonyOS
  screenshot). Desktop was unaffected.
- **Why**: ttyd 1.7.7 here bundles **xterm.js v5**, which selects its renderer
  via a loaded addon; the canvas renderer switch was made globally
  (`ttyd_manager` `-t rendererType=canvas`) to fix desktop mouse
  selection-highlight alignment. The 2D canvas renderer misrenders on some
  mobile GPUs (a real-device/GPU-driver issue; it does not reproduce in
  headless SwiftShader, which rasterizes canvas on the CPU). WebGL was the
  pre-MR default and renders those bottom rows correctly on mobile.
- **How**: a single ttyd process serves every client, so the renderer must be
  chosen per client. ttyd applies `?rendererType=` from the iframe URL query
  with the highest precedence (its own `parseOptsFromUrlQuery`). `TerminalView`
  now appends `?rendererType=webgl` to the terminal proxy iframe `src` on
  coarse-pointer (touch) devices only, keeping the desktop canvas renderer (and
  its selection-highlight fix) untouched. Mobile text selection is unaffected
  because it uses the renderer-independent touch "select" copy mode. No backend
  change.
- **Verified (simulated)**: full Vue app under Playwright emulation — mobile
  (touch) loads `…/?rendererType=webgl`, WebGL renderer active (1 webgl canvas),
  terminal fits (39 rows) and the bottom "input box" rows render at the bottom;
  desktop loads `…/` (no query), canvas renderer active (4 layers), bottom box
  rendered. Frontend `lint` + `build` (vue-tsc) pass.

### fix: Goal Packet (and impl-review-failed) review-pass callbacks survive a stopped worker

- **What**: when a reviewer approved (or rejected) a Goal Packet while the
  worker agent's session was `STOPPED` (post-backend-restart race, tmux crash,
  cold `claude --resume`), the task silently stranded at `status=review` with
  `goal_packet.status=approved`/`rejected` and `reviewed_cycle == review_cycle`
  — the worker never received the "begin implementation" continue prompt and
  no recovery path fired. The HTTP response to the reviewer carried a 500, but
  the UI showed "Approved" because the verdict was already persisted.
- **Why**: `continue_task(...)` raises `RuntimeError` ("Review task original
  agent is stopped") on a stopped worker BEFORE its internal try/except around
  tmux delivery. The two calls in `_handle_goal_packet_review_report` (GP
  approve / GP reject) and the one in `_handle_review_report` (impl-review
  failure reopen) were `await`ed bare, so the exception propagated all the way
  out of `_after_report_recorded` to the HTTP layer. Meanwhile the
  `create_report` fast-path had already sealed the round (advanced
  `reviewed_cycle`, transitioned `goal_packet.status`), which in turn made the
  reaper's sealed-round guard skip the task forever. Secondary: the fast-path
  called `compute_reviewer_verdict_task_update` with default
  `human_acceptance_for_passed=True`, so GP approvals incorrectly showed the
  "Awaiting human acceptance" chip (until/unless `continue_task` cleared it).
- **How**:
  - Wrap all three bare `continue_task(...)` calls in try/except that invokes
    `_mark_prompt_dispatch_stalled(...)` (session marked `NEEDS_INPUT`,
    `prompt_dispatch_stalled` risk report recorded) instead of letting the
    exception escape, matching the pattern already used by `request_task_review`
    and `continue_task`'s own tmux-delivery block.
  - In the `create_report` fast-path, detect GP reviews (same predicate already
    used for the packet status transition) and pass
    `human_acceptance_for_passed=False` + clear any pre-existing
    `human_acceptance_requested_at`, so GP verdicts never carry the
    human-acceptance flag.
  - Defensive clear of `human_acceptance_requested_at` in the GP handler's
    `already_applied` branch for any pre-fix stranded state with a stale flag.
  - New `_task_has_post_cycle_report` and `_sealed_cycle_verdict_state` helpers;
    `_auto_continue_stopped_task` now also fires for WORKER sessions in
    `status=REVIEW` when (a) the round is sealed (`current_round_has_verdict`),
    (b) `human_acceptance_requested_at is None`, (c) no next-cycle report
    exists, and (d) the sealing verdict state is `REVIEW_PASSED` or
    `REVIEW_FAILED` (NOT `review_needs_input`, which must wait for a human).
    On match it calls `continue_task` directly, which re-opens the work phase
    and dispatches the continue prompt — recovering pre-existing stranded
    tasks and any future strandings from cold-resume/session-flip races. The
    predicate explicitly excludes post-impl-approval parking (human_acceptance
    set) and `review_needs_input` parking so those still wait on human action.
    If `continue_task` raises during recovery (worker still STOPPED), the
    session is NOT forced to WORKING; downstream stall detection / the next
    monitor tick will retry.
  - Negative tests: `REVIEW+APPROVED+human_acceptance set` (post-impl parking)
    and `REVIEW+review_needs_input` (human-judgment parking) are NOT
    auto-continued. Positive tests for GP-approved, GP-rejected, and
    impl-review-failed sealed-verdict recovery.

### fix: terminal display — selection alignment, mobile text selection, and reliable scroll-to-bottom on tab switch

- **What**: three long-standing terminal display defects are fixed:
  1. **Desktop text selection drifted visually.** Dragging to select terminal
     text painted the highlight offset from the glyphs it covered, with the
     mismatch growing down the screen ("串行/错位"). The *copied* text was
     always correct — only the rendered highlight was wrong.
  2. **Mobile could not select terminal text.** Long-press/drag only scrolled;
     there was no way to select and copy text on touch devices.
  3. **Switching to a terminal tab sometimes showed history, not the bottom.**
     The newly-activated tab occasionally stuck mid-scrollback instead of at
     the latest prompt.
- **Why**:
  1. The terminal used the xterm.js v4 **WebGL renderer** (bundled by ttyd
     1.7.x). Its selection layer mis-renders the highlight rectangle (xterm.js
     issue #5198); there is no `.xterm-selection` DOM node in WebGL mode, so
     the usual CSS workaround does not apply. Confirmed via Playwright: the
     selection *model* is correct at devicePixelRatio 1/1.25/1.5/2, scrolled or
     at bottom — only the WebGL-painted highlight drifts.
  2. `.xterm-screen { pointer-events: none }` (added for mobile inertial
     scroll passthrough) plus `user-select: none` disabled all touch selection,
     and xterm.js v4 has no native touch text-selection.
  3. Tab activation issued a single fixed-delay `scroll-to-bottom` that no-ops
     when the term is not ready or content is still settling.
- **How**:
  - **#1** `rendererType` switched **`webgl` → `canvas`** in
    `ttyd_manager.py`. The 2D canvas renderer paints the selection on its own
    aligned `xterm-selection-layer`. Input latency is unaffected (the SAB fast
    path is renderer-independent); measured render throughput is comparable for
    terminal-style output. `.xterm-screen { pointer-events: none }` is now
    scoped to `@media (pointer: coarse)` so desktop mouse interaction stays on
    the screen element.
  - **#2** New mobile **"选择" (select-text) mode**: a MobileControls toggle
    posts `terminal-select-mode` to the active terminal iframe. While active,
    single-finger touches drive the xterm selection model directly from
    computed cells (xterm.js v4 ignores synthetic MouseEvents), so partial and
    multi-row selection match desktop; native inertial scroll is preserved when
    the mode is off. On lift the selection is copied to the clipboard (with a
    `document.execCommand` fallback) and MobileControls shows "已复制".
  - **#3** `scrollBottomWhenReady` now waits for any in-flight replay to
    settle, scrolls, then **verifies it reached the bottom and the
    scrollHeight is stable** across two ticks, retrying briefly otherwise. It
    remains scroll-only — no history replay is reintroduced (per the 2026-06-09
    prompt-first activation change).
- **Validation**: reproduced and verified each fix against an **isolated**
  second backend (`HOME`/`PORT`/`TTYD_BASE_PORT` overridden so the live
  workspace state was never touched) with Playwright: canvas selection
  highlight aligned + visible (drift 0), mobile touch selection + copy working,
  and 5/5 tab switches landing at the bottom (including while output was still
  streaming). Perf A/B (standalone ttyd, SwiftShader): canvas ≈ webgl for a
  4000-line burst (median 20 ms vs 19 ms). `black`/`isort`/`mypy` clean on
  touched files; frontend `lint` + `build` (vue-tsc) pass; backend
  `pytest` 571 passed (CI-style, E2E replay/latency excluded as in CI);
  `test_terminal_proxy.py` + `test_terminal_input_latency_guard.py` pass.
- **Files**: `backend/claude_hub/services/ttyd_manager.py`,
  `backend/claude_hub/api/terminal.py`,
  `frontend/src/components/TerminalView.vue`,
  `frontend/src/components/MobileControls.vue`,
  `frontend/src/types/index.ts`,
  `docs/working-logs/2026-07-24-terminal-selection-scroll.md`.
### feat: Codex local session picker — resume any local Codex conversation from the new-tab dialog

- **What**: when creating a new Codex terminal tab, the "Create New Terminal"
  dialog now shows a session picker that lists every local Codex session
  (grouped by working directory, most-recent-first). Selecting a session
  launches the tab with `codex resume <session-id>`, continuing that exact
  conversation; leaving "Start a fresh session" selected starts a new one.
- **Why**: users accumulate many Codex sessions across working directories on
  their machine and wanted to pick up a specific prior conversation from the
  Hub UI rather than retyping context. Remote-workspace session selection was
  explicitly deferred to a follow-up (out of scope).
- **How**:
  - New backend endpoint `GET /api/codex/sessions` (`api/codex.py`) returns
    sessions grouped by cwd, each with `session_id`, `cwd`, `start_time`
    (ISO), and a display `title`. Backed by `list_codex_sessions()` in
    `ttyd_manager.py`, which walks active `~/.codex/sessions/` and archived
    `~/.codex/archived_sessions/` rollouts (reusing `_codex_iter_rollouts`),
    dedupes by stable `session_id` (keeping the most recent rollout), and
    extracts the title from the first real user message via
    `_codex_session_title()`, skipping boilerplate
    `<environment_context>` / `<permissions instructions>` /
    `<recommended_plugins>` / `# AGENTS.md instructions` blocks.
  - `TerminalTabCreate` gained an optional `agent_session_id` field; the
    create-tab handler and `TTYDManager.create_tab` / `TTYDProcess` thread it
    through. A fresh tab created with an explicit session id sets
    `_has_explicit_session_id`, which makes `_should_recover()` return True so
    `_codex_launch_command` builds `codex resume <id> || codex` (solo flags on
    both branches). A generated uuid4 placeholder (for conversation pinning)
    does NOT trigger recovery, preserving fresh-tab behavior.
  - Frontend: new `CodexSessionSelector.vue` component fetches and renders the
    grouped list with a radio for "fresh session" vs. a specific session.
    Wired into `TabBar.vue`'s create-tab modal (shown only for local Codex
    tabs) and `TerminalTabCreate` / `TerminalTab` types gained
    `agent_session_id`.
- **ACs** (reviewer-checkable): endpoint returns grouped sessions with the
  four fields and correct sort order; title extraction skips boilerplate;
  duplicate session ids collapse to the newest rollout; an explicit session id
  produces `codex resume <id>` while a fresh tab stays `codex`; the picker only
  surfaces for local Codex tabs; solo flags apply to both resume and fallback.

### fix: Codex session restore across backend restarts — pin per-tab UUID instead of cwd-scoped `--last`

- **What**: codex (and to a lesser degree claude code) tabs would frequently
  restore the wrong conversation — or fail to find any — after a backend
  restart or machine reboot. Claude tabs already pinned a `--session-id` at
  launch, but codex tabs relied on `codex resume --last`, which is scoped to
  "most recent session in current cwd". Because every workspace agent tab
  shares the same working directory, concurrent restarts cross-wired tabs:
  tab A could resume tab B's conversation and vice versa.
- **Why**: codex has no `--session-id` launch flag (unlike Claude Code's
  `--session-id`/`--resume <uuid>` pair), so there was no way to hand an
  exact session UUID to a fresh codex process. The only resume handles are
  `codex resume <uuid>` (positional arg, requires that UUID to already exist
  in codex's session index) and `codex resume --last` (cwd-relative MRU,
  racy under concurrency).
- **How**:
  - `TTYDProcess.__init__` now generates a placeholder UUID for codex tabs at
    construction time (same shape as Claude) and persists it through state,
    so the tab has a stable session-id slot across restarts even before the
    real codex-assigned UUID is known.
  - New helper `_discover_codex_session_id(launch_epoch)` runs post-launch
    and reads `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (and
    `~/.codex/archived_sessions/rollout-*.jsonl` for older sessions),
    parsing the first-line `session_meta` JSON to find the rollout
    unambiguously started near the tab's launch time, then overwrites the
    placeholder with the real codex UUID. Prefers `payload.session_id`
    (stable across resumes, present since codex 0.143) and falls back to
    `payload.id` (filename match) for older rollouts. Discovered UUIDs are
    persisted to state so future restarts use the verified id.
  - Verification gate: `_codex_id_exists(sid)` checks whether a rollout
    file with a matching `session_id` exists in active or archived
    sessions — NOT `session_index.jsonl`, which empirically only records
    interactive/VSCode sessions (`source: "vscode"`) and never CLI-launched
    sessions (`source: "cli"`, which is what Claude Hub spawns). The
    initial revision (review-1) used the index and would have rejected
    every real CLI session id (0/73 workspace sessions were indexed); the
    rollout-based gate fixes this while still rejecting random placeholder
    UUIDs (they have no rollout), so unverified ids continue to fall back
    to `codex resume --last` with a `|| codex` (fresh) fallback — same
    behavior as before this fix when verification fails, never worse.
  - Three discovery paths cover every lifecycle: (a) startup backfill
    `_backfill_codex_session_ids` uses tmux `session_created` time to
    correlate long-running codex tabs with on-disk rollouts (same
    conservative thresholds as Claude backfill: 90s match window, 600s
    isolation, 5s mtime slack), (b) post-`start_all_tabs` bulk sweep
    `_discover_codex_sessions_after_start` for parallel-started tabs, (c)
    per-tab scheduled discovery after `create_tab` and
    `ensure_tab_tmux_session` (5s delay, 30s window).
  - `_codex_launch_command(recover=True)` now emits `codex resume <verified-uuid>`
    when the pinned id is in the session index, otherwise falls back to
    `codex resume --last` as before.
  - Defensive: `_claude_session_arg()` now generates a fresh UUID if a
    claude tab somehow has `agent_session_id=None` at launch, instead of
    emitting `--session-id None`.
  - Defensive: `update_tab()` resets `agent_session_id` when switching
    agent types (claude↔codex↔cursor/terminal) so an old uuid isn't
    accidentally reused against the wrong CLI.
  - Cursor (`agent --continue`) shares the same cwd-race bug but is
    explicitly OUT OF SCOPE per this task's Goal Packet (cursor resume
    semantics differ and need separate investigation).
- **Files**: `backend/claude_hub/services/ttyd_manager.py`,
  `backend/tests/test_ttyd_manager.py`, plus this changelog and working log.
- **Validation**:
  - 85/85 tests in `test_ttyd_manager.py` pass, including new tests
    covering: codex placeholder generation, cursor/terminal `None`
    preservation, verified-uuid resume in both solo/non-solo modes (launch
    and switch_env respawn), `session_meta` parsing (UTC-aware,
    `session_id`-over-`id` preference), bad-rollout handling, rollout-based
    id verification (active + archived + cwd filter + placeholder
    rejection; `_codex_iter_rollouts` walks both dirs), claude defensive
    uuid generation, agent-type-change reset, and full state round-trip.
  - Empirical sanity check against real codex home (513 unique session_ids
    across active/archived rollouts; 73 workspace-cwd rollouts):
    `_codex_id_exists` now verifies the newest workspace-cwd session (the
    review-1 index-based gate returned False for all 73 because CLI
    sessions are never added to `session_index.jsonl`); a random uuid4
    placeholder is still correctly rejected.
  - `black`, `isort --check`, `mypy claude_hub/services/ttyd_manager.py`
    all clean.
- **Risk**: low. Codex resume behavior is strictly a superset: rollout-
  verified ids use `resume <uuid>`, unverified/ambiguous/unknown fall back
  to the pre-fix `resume --last` path. Ambiguity in backfill (multiple
  rollouts in the match window) is handled conservatively — the tab keeps
  its placeholder and falls back to `--last`, rather than risking a cross-
  wire. Worst case is the same pre-fix behavior for a tab, never worse.

### perf: Prompt compaction and revision-resume briefing for long autonomous tasks

- **What**: three-legged optimization to reduce prompt size and combat context rot
  on long autonomous/complex tasks: (a) tightened static prompt scaffolding
  (assignment / review / continue blocks), (b) tiered reviewer report history
  (last 4 reports full, older reports summarized with verbose fields truncated
  to 240 chars and bulky structured fields replaced by counts), (c) a new
  revision-resume briefing used by hard recovery after the first iteration
  instead of replaying the full assignment prompt.
- **Why**: under autonomous+complex, long-running tasks accumulated unbounded
  reviewer history and replayed full assignment text on every hard recovery,
  leading to "context rot" late in iterations where the agent lost track of
  earlier decisions and issued contradictory instructions.
- **How**:
  - `_prompts.py`: removed the worked `/api/orders` compact-skeleton example,
    collapsed role primitives, model pinning, and observability rules onto
    tighter lines, kept all semantic invariants (subagent ledger, opus/sonnet
    pinning per primitive, P-JUDGE pre-flight, GP plan-gate exit criteria,
    adversarial defect hunt).
  - Reviewer bootstrap tightened from ~952 to ~487 tokens by collapsing
    repetitive "reviewer mindset" / "operating contract" / "exit rules" /
    "reporting style" sections into a single tighter block (the per-review
    prompt repeats format/exit-criteria details anyway, so the bootstrap only
    needs to set mindset and endpoint).
  - Fixed a double-serialization bug where the trigger report was rendered
    twice in review prompts (once as "Trigger report (full JSON)" and once
    inside "Task history JSON"). `_serialize_task_reports_for_review` now
    defaults to `include_trigger=False` and excludes the trigger from the
    history list, with a relabeled header making the split explicit ("prior
    reports" vs trigger block).
  - New helpers `_serialize_report_for_review` and
    `_serialize_task_reports_for_review` implement the tiered window:
    `_FULL_REPORT_WINDOW = 4`, `_SUMMARY_VERBOSE_FIELD_MAX = 240`,
    `_MAX_REPORT_HISTORY = 12`.
  - New `_build_revision_resume_prompt` produces a tight briefing (~380 tokens)
    with task metadata, compact GP (objective + top acceptance + out-of-scope),
    current changed files (dedup from worker reports, last 20), latest reviewer
    blocking feedback (truncated to 1500 chars), and 4-step resume
    instructions. `_build_hard_recovery_worker_prompt` now branches to this
    briefing on iteration ≥ 2 or review_cycle ≥ 2 for autonomous tasks.
  - Added a one-line orchestrator reminder on continue: "if your own context
    feels decayed, prefer a fresh sub-agent rather than reasoning in the main
    thread."
  - All existing enforcement/contract text for simple/reviewed/direct modes and
    non-claude runtimes (cursor/codex/terminal) preserved; tests updated only
    to match shortened wording where assertions were string-exact.
- **Validation**:
  - Static scaffold: `_orchestrator_contract_block` ~1230 → ~664 tokens;
    `_review_workflow_block` ~1338 → ~797 tokens; worker bootstrap ~491 → ~305;
    reviewer bootstrap ~952 → ~487; assignment for autonomous+complex 2538 → 1724
    tokens (~32% reduction); reviewer bootstrap+body for 1-prior case 3597 → 2554
    tokens (~29% reduction), measured apples-to-apples against main via a
    subprocess-isolated fixture (synthetic task, no lessons/REVIEW.md, trigger
    + one review_passed prior report).
  - Hard recovery on iter≥2: ~1.7k token full-replay path → ~380 token resume
    briefing.
  - Reviewer history bounded growth: past the 4-report full window each
    additional report adds ~80 tokens (truncated) instead of ~600–1200 tokens
    (full ledger + structured fields).
  - `pytest` (273 relevant tests) passes; `black`, `isort`, `mypy` clean.

### feat: Unified UI design system — Inter font, consistent buttons, refined typography

- **What**: comprehensive visual polish pass establishing a unified design
  system across the entire frontend. Buttons, inputs, toggles, and
  interactive controls now share consistent sizing, border-radius, focus
  rings, hover states, and typography; the Inter and JetBrains Mono web
  fonts replace the generic system font stack; light-theme accent color is
  now blue (matching dark theme) for cross-theme consistency.
- **Why**: button styles were defined independently in three places
  (TabBar `.btn` family, AgentWorkspaceView `.tool-button` family, and
  EnvPresetManager duplicate `.btn` family) with inconsistent padding,
  font-size, border-radius (4px vs 5px vs 7px), and hover behavior. Form
  inputs also varied between modals. The system font stack produced
  slightly different rendering on each OS; Inter provides a consistent,
  modern look.
- **How**:
  - Added Inter (400/500/600/700) and JetBrains Mono (400/500) from Google
    Fonts via `<link>` in `index.html`. Enabled OpenType features
    (`cv02`, `cv03`, `cv04`, `cv11`) and `-webkit-font-smoothing` for
    crisp rendering.
  - New global CSS primitives in `App.vue`: `.ch-btn`, `.ch-btn--primary`,
    `.ch-btn--danger`, `.ch-btn--ghost`, `.ch-btn--warning`, `.ch-btn--sm`,
    `.ch-btn--lg`, `.ch-btn--icon`, `.ch-btn--chip`, `.ch-segmented`,
    `.ch-segmented__btn`, `.ch-input`, `.ch-select`, `.ch-textarea`,
    `.ch-label`, `.ch-hint` — plus design tokens for font sizes
    (`--ch-font-size-{xs,sm,base,md,lg}`), font families
    (`--ch-font-sans`, `--ch-font-mono`), button shadows, and an
    `--ch-radius-xl` (16px) radius tier.
  - Updated radius scale from `5/7/10` to `6/8/12/16` (sm/md/lg/xl) for a
    softer, more modern look.
  - Replaced the light-theme neutral-gray accent (`#4a4a44`) with the
    same blue palette used in dark theme (`#60a5fa`/`#3b82f6`/`#2563eb`).
  - Standardized button heights: 32px default, 28px small, 40px large,
    44px for the login CTA.
  - All interactive elements now have consistent `:focus-visible` styles
    with a 3px accent ring.
  - Primary CTAs gain subtle hover elevation (`translateY(-1px)` +
    shadow).
  - Migrated all components (TabBar, AgentWorkspaceView, LoginView,
    LayoutSelector, NetworkAccessMenu, EnvPresetManager,
    AgentConfigFields, MobileControls, AgentStatusFloatingPanel,
    AgentAvatar, MarkdownContent) to use global `ch-btn` classes and
    updated CSS tokens; removed duplicate `.btn` definitions from TabBar
    and EnvPresetManager.
  - Font weights normalized: 500 for most UI text, 600 for headings/CTAs
    (reduced overuse of 700/800 weights that looked heavy).

### fix: Robust dispatch-chain recovery for goal packet review and continue prompts

- **What**: four chained fixes for the intermittent "agent fails to submit
  goal packet review request" and "goal packet approved but worker never
  resumes" bugs. Together they close three gaps where a tmux submit failure
  or stale terminal state could leave a task in WORKING/REVIEW state with an
  IDLE agent and no automatic recovery path.
- **Why**: three independent gaps combined to produce the reported symptoms:
  (1) the prompt-stall detector only checked for the initial-dispatch and
  review prefixes — a continue or hard-recovery prompt stuck in the input box
  was invisible to Enter-retry and never escalated; (2) `continue_task`
  didn't wrap `send_session_message` in a try/except, so a tmux submit
  verification RuntimeError propagated to the HTTP layer while state was
  already persisted as WORKING (leaving the worker idle with no prompt);
  (3) the auto-continue nudge logic returned `None` for the clean-idle case
  (no error/completion patterns in terminal output), so an agent sitting at
  a fresh input prompt after a failed delivery was never nudged. A fourth
  fix adds a reaper safety net for pending Goal Packet reviews whose
  reviewer-create step threw before setting `review_requested_at`.
- **How**:
  - Replaced `_expected_pending_prompt_prefix(session, task) -> str` with
    `_expected_pending_prompt_prefixes(...) -> list[str]` covering four
    prefixes: initial dispatch (`"New workspace task assigned."`), review
    (`"Review workspace task."`), continue (`"Continue workspace task from
    review."`), and hard-recovery (the ⚠️ prefix). The hard-recovery prefix
    is conditionally included based on `session.hard_recovery_task_id` and
    timestamp comparisons; both the monitor's stall detector and the
    reaper's `_reviewer_prompt_still_pending` iterate all prefixes.
  - Wrapped the `send_session_message` call in `continue_task` with
    try/except that calls `_mark_prompt_dispatch_stalled` on failure —
    matching the existing pattern in `_request_task_review`. The endpoint
    now returns 200 (state is consistent) instead of 400; the stall-marker
    report flags the session for nudge recovery.
  - Fixed `_mark_prompt_dispatch_stalled` to preserve the task's existing
    status for worker/orchestrator sessions (only reviewer stalls set
    status=REVIEW). Previously the function hardcoded status=REVIEW, which
    incorrectly re-opened a review phase when a worker's own initial or
    continue prompt failed to submit; that in turn triggered the
    ATTENTION+WORKING handler in `_refresh_session_statuses` which fired
    `_request_task_review` and completed the spurious transition.
  - Added a guard in `_refresh_session_statuses`: the ATTENTION+WORKING
    auto-review path now skips firing `_request_task_review` when the
    latest report already carries `risk_level=prompt_dispatch_stalled`
    (delivery failure on the worker's own prompt is not a request for
    human/reviewer attention — it's a transport failure the nudge loop
    recovers from).
  - Added a clean-idle nudge path in `_auto_continue_stopped_task`: when a
    non-reviewer worker is past the grace period, shows no error patterns,
    and no completion patterns, it now sends an inspect-state nudge
    (`AUTO_CONTINUE_IDLE_PROMPT_MESSAGE`) instead of returning `None`. To
    avoid false positives on agents legitimately reading/thinking, the
    clean-idle case uses a dedicated longer grace
    (`AUTO_CONTINUE_CLEAN_IDLE_GRACE_SECONDS=60`) vs the existing
    20-second grace for error/completion cases (`AUTO_CONTINUE_IDLE_GRACE_SECONDS`).
  - Extended the fallback reaper `_reap_stuck_reviews` to recognize a
    third wedged state: REVIEWED-mode task in WORKING with an approved-or-
    pending Goal Packet but no `review_requested_at` (reviewer creation
    threw between binding the task and dispatching the GP review prompt).
    `_review_dispatch_in_reaper_grace` now also treats
    `goal_packet.updated_at` as a grace anchor when the GP is in
    PENDING_REVIEW state; the trigger uses trigger_state=WORKING so the
    re-dispatched review prompt carries GP-approval instructions.
- **Tests**: `tests/test_workspaces.py` (119 pass); two existing tests
  updated to reflect corrected behavior
  (`test_continue_task_marks_working_before_send_verification_failure`,
  `test_monitor_surfaces_worker_prompt_stuck_in_input`); mypy clean.

### feat: Auto-refresh visible terminal when agent finishes a turn

- **What**: when an agent's runtime status transitions from `working` to
  `idle` (shell prompt visible) or `attention` (agent waiting for input),
  the currently-displayed terminal automatically triggers a history refresh +
  scroll-to-bottom. This avoids display misalignment caused by output content
  changes during a turn.
- **Why**: after a round of conversation processing, the terminal output can
  end up in a visually misaligned state (e.g. the prompt line not at the
  bottom). Manually hitting the refresh button worked but was easy to forget;
  auto-refreshing on the working → idle/attention edge keeps the view in sync.
- **How**:
  - Added a `currentAgentStatus` computed in `TerminalView.vue` that resolves
    the `agentStatuses` store entry for `props.tabId` (the only terminal this
    component displays).
  - Added a `lastAgentStatus` ref that tracks the previously-seen status; it is
    reset to `null` whenever `props.tabId` changes so cross-tab status
    comparisons never fire a spurious refresh.
  - Added a `watch(currentAgentStatus, …)` that detects the
    `working` → `idle`/`attention` edge and calls the component-local
    `postTerminalHistoryRefresh(props.tabId, { reason: 'auto-round-complete',
    scrollToBottom: true })`. The global
    `window.__claudeHub.refreshTerminalHistory` is intentionally **not** used
    to avoid split-pane targeting issues.
  - Only the displayed terminal (`props.tabId`) is refreshed; hidden/cached
    iframes and other panes are untouched.
- **Backend accuracy**: the auto-refresh depends on the `working` →
  `idle`/`attention` transition, so the backend `_classify_agent_status`
  (`ttyd_manager.py`) was made more responsive:
  - A bare shell prompt (`❯`, `$`, `#`, …) on the last line and the
    Claude/Codex idle hints (`? for shortcuts`, `/ for commands`) now take
    priority over working markers (`esc to interrupt`, the spinner line, …)
    in the scrollback above. Previously an agent that had finished and
    returned to a prompt but still showed `esc to interrupt` a few lines up
    lingered in `working` for up to 3 minutes.
  - `_WORKING_FRAME_STALE_SECONDS` was reduced from 180.0 to 45.0, so a
    frozen working frame (an agent that stopped without a clean shell prompt)
    flips to `attention` in ~45s instead of ~3min. 45s is still well above
    the ~1s spinner tick and 5s frontend poll, so slow tool calls that
    briefly stop repainting are not false-positived.
- **Validation**: `pnpm lint` and `pnpm build` (vue-tsc + vite) both pass
  with no errors. Backend: `black`/`isort`/`mypy` clean on touched files;
  `pytest tests/test_ttyd_manager.py` — 74 passed (4 new tests for the
  reorder and staleness window).

### feat: Hard context recovery for agents stuck on persistent API errors

- **What**: when a Claude agent (worker or reviewer) gets stuck on a
  repeated API error (4xx/5xx, overloaded, etc.) and soft "please continue"
  prompts fail to revive it after 3 attempts, the monitor now escalates to
  **hard recovery**: interrupt the agent (Escape+Ctrl-C), send `/clear` to
  wipe the corrupted context window, wait for settle, then re-inject the
  task/review prompt within the **same conversation** (session_id preserved).
  This avoids losing the entire conversation when transient API errors leave
  the agent wedged on an error screen.
- **Why**: previously, the monitor would only send soft text prompts (up to 10
  attempts) and then mark the task NEEDS_INPUT for manual intervention. When
  the error was a transient API issue that left the Claude CLI stuck showing
  an error dialog, no amount of "please continue" prompts could get the agent
  back to a usable state because the dialog blocked input; only `/clear`
  resets the conversation to a working prompt.
- **How**:
  - Added `agent_session_id: Optional[str]` to `TerminalTab` schema; surfaced
    from `TTYDProcess.to_schema()` so the CLI's `--session-id` UUID is logged
    during recovery for diagnostics.
  - Added `hard_recovery_task_id`, `hard_recovery_attempts`,
    `last_hard_recovery_at` fields to `ManagedSession`; counter resets on new
    task dispatch, `continue_task`, and review request.
  - New constants: `AUTO_CONTINUE_SOFT_ATTEMPTS_BEFORE_HARD_RECOVERY=3`,
    `AUTO_CONTINUE_MAX_HARD_RECOVERIES=2`, `INTERRUPT_SETTLE_SECONDS=1.0`,
    `CLEAR_CONTEXT_SETTLE_SECONDS=1.5`.
  - Extended `_auto_continue_stopped_task` to also fire for REVIEW-phase
    reviewers (previously WORKING-only) with per-phase ownership guards and a
    reviewer-specific continue message.
  - Added `_perform_hard_recovery()`: logs warning with `agent_session_id`,
    calls `_interrupt_session`, waits 1s, sends `/clear`, waits 1.5s, sends
    role-specific recovery prompt (worker gets task description + goal packet
    + curl endpoint; reviewer gets task reports JSON + trigger report + goal
    packet).
  - Hard recovery is **Claude-only** (`/clear` is a Claude CLI slash command);
    Codex/Cursor continue on the existing soft-prompt path.
  - After 2 hard recoveries exhaust without progress: workers → REVIEW +
    NEEDS_INPUT (manual intervention); reviewers → `_release_stale_reviewer_for_task()`
    so the existing reviewer reaper re-dispatches with a fresh session.
  - Added `AUTO_CONTINUE_REVIEWER_MESSAGE`, `HARD_RECOVERY_WORKER_MESSAGE`,
    `HARD_RECOVERY_REVIEWER_MESSAGE` constants; added `_build_hard_recovery_worker_prompt()`,
    `_build_hard_recovery_reviewer_prompt()`, `_agent_session_id_for_session()`,
    and `_latest_report_for_task()` helper methods in `_prompts.py` and
    `_monitor.py`.
  - Reset hard recovery fields in `_release_task_session`,
    `_release_reviewer_session`, `_cleanup_reviewer_for_terminal_task`,
    `_assign_current_task`, `_dispatch_task_to_session`, `continue_task`, and
    `_request_task_review` to prevent stale counters across task lifecycles.
- **Validation**: `black`/`isort`/`mypy` clean on all touched production
  files; 151 unit tests pass (including 13 new tests in
  `tests/test_hard_recovery.py` covering schema fields, constants,
  normalization defaults, escalation thresholds, agent-type gating, role
  detection, and `_latest_report_for_task`).
- **Doc**: `docs/working-logs/2026-07-11-agent-error-hard-recovery.md`
  covers module design, key issues/pitfalls, and test inventory.

### fix: Codex restart now keeps solo mode when resuming a prior session

- **What**: when a Codex agent that was launched in **solo mode** restarted —
  either via the **Switch Env** ⚙ hot-swap or via reboot recovery — the relaunch
  command was `codex resume --last || codex --ask-for-approval never --sandbox
  danger-full-access`. The solo flags rode on the *fresh fallback* only. Because
  `codex resume --last` normally **succeeds**, the resumed session relaunched as
  plain `codex`, silently dropping solo mode (`--ask-for-approval never --sandbox
  danger-full-access`).
- **Why**: `codex resume` accepts `-a/--ask-for-approval` and `-s/--sandbox`
  (verified against codex-cli 0.144.1), but the resume branch never passed them.
  The `||` fallback masked the defect in tests that only asserted the flags
  appeared *somewhere* in the command string.
- **How**: extracted a single `TTYDProcess._codex_launch_command(recover)` helper
  used by both `_agent_start_command()` (reboot recovery) and `switch_env()`
  (hot-swap). It appends the solo flags to **both** the `codex resume --last`
  branch and the fresh fallback when `solo_mode` is set, and to neither when it
  is not. Non-solo behavior is unchanged.
- **Validation**: `black`/`isort`/`mypy` clean on touched files;
  `tests/test_ttyd_manager.py` **70 passed**. Strengthened the codex recovery and
  switch-env solo tests to assert the solo flags appear on the *resume branch*
  specifically (`codex resume --last --ask-for-approval never --sandbox
  danger-full-access`), and that non-solo resume carries no solo flags.

### fix: "Clear context" now applies to the reviewer, not just the worker

- **What**: when a task has the **"Clear context"** checkbox ticked
  (`task.clear_context`), the independent reviewer session now receives `/clear`
  before its review prompt — matching the worker/orchestrator behavior. Before
  this fix the flag was honored only on the worker dispatch path, so the reviewer
  ran with stale context.
- **Why**: the reviewer's `/clear` decision keyed solely off its own prior-review
  history (`previous_review_task_id`), never reading the user's per-task
  `clear_context` choice. A fresh reviewer (no prior review) or a same-task
  re-review therefore skipped `/clear` even when the user explicitly asked to
  clear context.
- **How**: in `_request_task_review` (`workspace_manager/_reports.py`) the clear
  decision now ORs the user flag with the existing unrelated-prior-review
  heuristic: `should_clear_context = bool(task.clear_context) or (previous_review_task_id is not None and previous_review_task_id != task.id)`.
  Default behavior is preserved when the flag is unset (fresh reviewer pays no
  round-trip; same-task re-review keeps context; unrelated prior review still
  clears).
- **Validation**: `black`/`isort`/`mypy` clean on touched files; full
  `tests/test_workspaces.py` **119 passed** including a new regression test
  (`test_reviewer_honors_task_clear_context_flag`) asserting a fresh reviewer
  receives `/clear` before the review prompt when `clear_context` is set.

### fix: env restart (switch-env) solo mode now works for Claude; add Codex env restart with solo mode

- **What**: the **Switch Env** ⚙ hot-swap action previously had two issues.
  (1) It was Claude-only — Codex tabs had no way to change env / toggle solo
  mode without deleting and recreating the tab. (2) The relaunch command for
  Claude already correctly propagated solo mode (`IS_SANDBOX=1 claude
  --dangerously-skip-permissions`), verified by existing tests.
- **Backend**: `TTYDProcess.switch_env()` now supports both `AgentType.CLAUDE`
  and `AgentType.CODEX`. For Codex it respawns with `codex resume --last ||
  <fresh>` (solo: `codex --ask-for-approval never --sandbox danger-full-access`),
  matching the existing `_solo_command()` / `_agent_start_command()` launch
  semantics. Unsupported agent types (cursor, terminal) and remote tabs still
  raise 400 as before. Docstrings updated on `switch_env`, the manager-level
  method, the API endpoint, and `SwitchEnvRequest`.
- **Frontend**: the gear / Switch Env button now appears for both Claude and
  Codex tabs in TabBar and AgentWorkspaceView (`canSwitchAgentEnv` updated).
  The solo-mode help text in the modal is agent-type-aware: Codex shows
  `--ask-for-approval never --sandbox danger-full-access`; Claude shows
  `IS_SANDBOX=1` / `--dangerously-skip-permissions`.
- **Tests**: added `_make_codex_process` helper and four new test cases
  covering non-solo respawn, solo respawn, solo toggle, and rollback on tmux
  failure for Codex. Updated the unsupported-agent-type test to assert on
  cursor/terminal instead of codex. All 70 ttyd_manager tests pass.

### feat: resident behavior — run-now, next-run visibility, managed periodic tasks

- **What**: the per-workspace resident agent gains three interaction
  improvements. (1) A **"Run now"** control (status card + agent-manager list,
  backed by `POST /api/workspaces/{id}/resident/run`) forces the resident to
  run on the next monitor tick. (2) A **next-run countdown** in the status card
  ("next run in 4m" / "due now" / "queued" / "paused") makes the otherwise
  opaque trigger visible. (3) **Structured recurring tasks** — an add / edit /
  remove / enable list (`resident_agent_periodic_tasks`) that replaces burying
  recurring work in the free-text directive; enabled entries render as an
  explicit every-cycle checklist in both resident prompts. Directive edits now
  spell out their timing: **Save** applies on the next scheduled cycle, **Save &
  run now** applies immediately.
- **Why**: the resident was meant to run periodic tasks *or* act on an updated
  guiding directive, but editing the directive gave no signal about what changed
  or when it would take effect, there was no way to see or force the next run,
  and recurring tasks could not be managed.
- **How**: new `ResidentPeriodicTask` model and workspace fields
  (`resident_agent_periodic_tasks`, `resident_agent_run_requested_at`,
  `resident_agent_next_run_at`). `request_resident_run` stamps a one-off flag
  that `_resident_agent_due` honors *before* the paused early-return (respects
  Enable, bypasses Pause); `_run_resident_agent` consumes it on fire but the
  WORKING-skip defers a busy resident without dropping the request.
  `_resident_next_run_at` mirrors the overdue-backstop arm for the advisory
  countdown (never gates execution). Periodic tasks are trimmed / blank-dropped
  / order-preserving and render `""` when none are enabled, keeping legacy
  prompts byte-identical.
- **Validation**: `black`/`isort`/`mypy` clean; frontend `eslint` + `vue-tsc` +
  `vite build` clean; backend tests via the CI path
  (`--ignore=tests/test_terminal_replay.py
  --ignore=tests/test_terminal_input_latency_perf.py`) **536 passed**
  (+19 new: 14 resident unit, 5 API). See
  `docs/working-logs/2026-07-01-resident-behavior-optimization.md`.

### fix: restore green CI on main (misplaced browser perf test + non-blocking E2E)

- **What**: the backend CI job now also ignores
  `tests/test_terminal_input_latency_perf.py`, and the `terminal-e2e`
  (Playwright) job is marked `continue-on-error: true` so it reports signal
  without gating merges to `main`.
- **Why**: `test_terminal_input_latency_perf.py` is a Playwright browser E2E
  harness (it drives xterm.js via chromium and needs tmux/ttyd, none of which
  the backend job installs). Worse, merely *collecting* it left a running
  asyncio event loop, which broke every later `asyncio.run()` test in the same
  process — so the backend `Run pytest` step stayed red even after the
  black/isort/mypy fixes landed in `5d34b11`. Separately, the browser-driven
  `terminal-e2e` job has never been reliably green on shared GitHub runners
  (ttyd/tmux startup blows past Playwright deadlines under CPU contention), so
  it was blocking otherwise-passing merges.
- **How**: add `--ignore=tests/test_terminal_input_latency_perf.py` to the
  backend pytest invocation (alongside the existing `test_terminal_replay.py`
  ignore) and set `continue-on-error: true` on the `terminal-e2e` job, mirroring
  the informational `security-audit` job. Both browser suites still run for
  signal in `terminal-e2e`; neither can mask or gate the backend job.
- **Validation**: `black --check .`, `isort --check .`, `mypy .`, and
  `uv run pytest --ignore=tests/test_terminal_replay.py
  --ignore=tests/test_terminal_input_latency_perf.py` all green locally; backend
  job goes red → green in CI.

### feat: tag agent-created workspace tasks + rename resident mode to "Autopilot"

- **What**: workspace tasks now carry an **origin** (`human` | `resident`), and
  the task board renders an **"Agent" tag** on any task the resident self-driven
  agent created — so human-created and resident-proposed/orchestrated tasks are
  visually distinguishable at a glance. The resident's self-driving mode is now
  labelled **"Autopilot"** in the UI (previously "Master") with its own dedicated
  badge style (violet "agent" theme) instead of reusing the muted paused-badge
  styling, so the resident row reads clearly.
- **Why**: with Autopilot the resident now creates and dispatches its own
  tasks; previously these were indistinguishable from human-entered tasks on the
  board, making it hard to see what the agent was driving on its own. "Master"
  was an opaque label and collided conceptually with the existing `orchestrator`
  worker role and `autonomous` task mode; "Autopilot" reads as plain self-driving.
- **How**:
  - Backend: new `WorkspaceTaskOrigin` enum (`backend/claude_hub/models/schemas.py`)
    with an `origin` field on `WorkspaceTaskCreate` and `WorkspaceTask`
    (defaults to `human`). `_create_task` persists the payload origin; legacy
    normalization (`_normalize_task_item`) backfills missing/invalid values to
    `human`. The resident prompt (`_workspaces.py`, both autopilot and read-only
    paths) now always includes `"origin":"resident"` in its `POST /tasks`
    payloads. The value is **self-declared by the resident** — the `POST /tasks`
    endpoint only sees the authenticated user, not the calling session — so it is
    a display hint, not a backend-enforced ownership guarantee.
  - Frontend (`frontend/src/components/AgentWorkspaceView.vue`,
    `frontend/src/types/index.ts`): `WorkspaceTaskOrigin` type + `origin?` field;
    an `Agent` origin badge on task cards (shown when `origin === 'resident'`);
    a dedicated badge style for the resident Autopilot badge. The "Autopilot"
    rename is **UI-copy only** — the backend field (`resident_agent_master_mode`),
    API, and prompt-internal naming are unchanged.

### refactor: resident Master mode is now an autonomous orchestrator (not a coder)

- **What**: redefined the resident agent's **Master mode** from "self-iterate on
  its own git worktree and commit code" into an **autonomous orchestrator /
  product-owner**. With Master mode ON, each bounded cycle the resident now:
  reads the board (`GET /api/workspaces/{ws}/board`), decides what the workspace
  needs next from recent task outcomes + the user directive, **creates tasks**
  (`POST /tasks`, default `reviewed` mode, capped at 3/cycle),
  **dispatches** each to an **existing orchestrator worker session** (`POST
  /tasks/{id}/start` with an explicit `target_session_id`), lets them go through
  review, and **accepts the results itself** once review has passed (`PATCH
  /tasks/{id}` → `{"status":"done"}`) or sends them back with feedback (`POST
  /tasks/{id}/continue`). It posts a heartbeat report each cycle. Master mode OFF
  is unchanged (read-only: propose TODO tasks + curate lessons, no reports).
- **Why**: the user wanted Master mode to let the resident drive the workspace's
  requirements end-to-end — create work, get it executed and reviewed, and
  validate it — rather than write code on a side branch. The orchestrator framing
  keeps the resident out of the editor and reuses the existing task/worker/review
  machinery.
- **How**: this is a **prompt-level** change only — no new endpoints, schema
  fields, or service methods. `_build_resident_master_prompt`
  (`backend/claude_hub/services/workspace_manager/_workspaces.py`) was rewritten
  to the orchestrator prompt; the now-unused `_resident_worktree_slug` helper was
  deleted. Tasks use the **default `reviewed` mode**, so a reviewer agent vets the
  work before it returns to the resident for final acceptance — the backend may
  reuse an idle reviewer or auto-spawn a short-lived ephemeral one, which is
  allowed. The resident's acceptance step keys off the post-review
  `human_acceptance_requested_at` signal (set after a reviewer PASS or an
  auto-skipped low-risk review), so it never accepts while the reviewer is still
  working. The resident's own hard limit is **never provisioning or deleting
  orchestrator worker sessions**: it only dispatches to pre-existing
  `orchestrator` sessions with an explicit `target_session_id` (so `start_task`
  never auto-creates a default worker), and degrades to proposal-only (TODO
  tasks, no dispatch) when no worker agent exists. Toggling Master mode still does
  **not** respawn the resident session (the prompt is recomputed each cycle). The
  frontend Master-mode hint copy was updated to describe the orchestrator
  behavior.

### fix: allow Done when a task reaches final acceptance with a stale Goal Packet

- **What**: a workspace task that has reached final acceptance (status
  `review` with a final-acceptance signal — `human_acceptance_requested_at`
  set, `review_skipped_at` set, a final `review_passed` verdict, or a reported
  `completed`) can now be marked **Done**, even when its `goal_packet.status`
  is still `pending_review`/`rejected`. This unblocks autonomous tasks (e.g.
  the long-running `workspace常驻agent` task) that were stuck in `review` with
  no actionable Done control.
- **Why**: the Done button is gated frontend-side by
  `awaitingHumanAcceptance()` in `AgentWorkspaceView.vue`. Its first check
  short-circuited to `false` whenever `goal_packet.status` was
  `pending_review`/`rejected` — *before* evaluating any final-acceptance
  signal. That short-circuit is a **pre-implementation** plan-approval gate
  (commit `00aecc6`), but autonomous tasks never transition their packet to
  `approved`, so a stale `pending_review` permanently hid Done even after the
  work was complete and review-passed. The backend already permits the
  `review → done` transition; the blocker was purely the frontend gate.
- **How**:
  - Extracted the gate into a pure, store-free module
    `frontend/src/utils/taskAcceptance.ts`
    (`hasReportedCompletion`, `hasFinalAcceptanceSignal`,
    `awaitingHumanAcceptance`, `hasBlockingReviewResult`, `canMarkDoneTask`),
    each taking the task plus its resolved latest report / latest review
    report.
  - The Goal Packet `pending_review`/`rejected` gate is now applied **only
    when there is no final-acceptance signal yet**, so the pre-implementation
    plan-approval gate is preserved (during plan approval the verdict path
    sets `human_acceptance_for_passed=False`, so no final signal exists) while
    a post-review stale packet no longer strands the task. A blocking
    `review_failed`/`review_needs_input` verdict still suppresses Done.
  - `AgentWorkspaceView.vue` now delegates to the util via thin store-backed
    wrappers; call-site signatures are unchanged.
  - Tests: `frontend/tests/taskAcceptance.test.mjs` (node:test) covers stale
    `pending_review` + `review_passed` → Done shown; `pending_review`/`rejected`
    + no signal → Done hidden (plan gate preserved); `review_failed` /
    `review_needs_input` → Done suppressed; happy `completed` path; and the
    `ready_for_review`/non-`review`-status exclusions. `pnpm lint` + `pnpm
    build` clean.

### fix: new codex agent no longer queues its bootstrap prompt line-by-line

- **What**: creating a new codex (GPT-5.5) workspace agent no longer piles up the
  initial bootstrap prompt as one "Queued follow-up input" per line, leaving the
  agent stuck re-feeding its own startup message instead of executing. The
  multi-line prompt now lands as a single composer entry and the agent begins
  work normally.
- **Why**: `_send_tmux_message`
  (`services/workspace_manager/_tmux_queries.py`) delivered the prompt with
  `tmux paste-buffer` and no flags. Plain `paste-buffer` (a) replaces every LF
  with CR and (b) emits no bracketed-paste control codes. The codex TUI runs
  with bracketed-paste mode enabled, so it read each bare CR as Enter and
  submitted every prompt line on its own, stacking "Queued follow-up inputs".
  Claude/Cursor masked the same byte stream by collapsing the CR burst into a
  `[Pasted Content N chars]` placeholder; codex does not. This is distinct from
  the whole-message auto-continue re-feed loop fixed earlier (commit `1553f9b`).
- **How**:
  - Paste with `paste-buffer -p -r`: `-p` wraps the buffer in bracketed-paste
    markers (`ESC[200~ … ESC[201~`) and `-r` disables tmux's default LF→CR
    replacement so newlines stay newlines. The pairing is required — `-p` alone
    still converts LF→CR; `-r` alone omits the markers a non-bracketed reader
    needs. The existing single-Enter submit + pending-input verify/retry path is
    unchanged.
  - Verified by a tmux byte-stream repro (before: `…H2O\rSession…\r…`; after:
    `ESC[200~…H2O\nSession…\nESC[201~`).
  - Tests: `backend/tests/test_workspaces.py` adds
    `test_send_tmux_message_pastes_with_bracketed_paste_flags`, asserting
    `paste-buffer` is invoked with both `-p` and `-r`, targets the pane, and runs
    after `load-buffer`.

### fix: resolve task markdown artifacts produced inside git worktrees

- **What**: clicking a task report's markdown artifact link (e.g.
  `docs/working-logs/2026-06-26-adhd-skill-analysis.md`) no longer shows
  "Artifact not found" in the Markdown Preview when the file was produced inside
  the agent's git worktree. Such worktree-only artifacts now preview correctly
  and also appear in the workspace's "Markdown Outputs" list.
- **Why**: agents do their work in isolated git worktrees (sibling dirs created
  per the mandatory workflow), so a report's markdown artifact frequently lives
  only in the worktree — not under the main workspace path. The preview
  resolver (`_markdown_allowed_roots` in
  `services/workspace_manager/_artifacts.py`) only allowed the workspace path and
  the session `workspace_path` (which is also the main path) as roots, so the
  relative ref resolved to a nonexistent file → `KeyError` → 404. The same gap
  silently dropped those artifacts from the markdown-documents list.
- **How**:
  - `_markdown_allowed_roots` now also includes the workspace's git worktree
    directories, enumerated via `git worktree list --porcelain` run from the
    workspace path (new `_git_worktree_roots` / `_read_git_worktree_roots`
    helpers). The existing `_ensure_path_under_roots` containment check, the
    markdown-only suffix gate, and the `_path_looks_like_real_file` guard are all
    preserved, so path-escape safety is unchanged.
  - Worktree enumeration is cached per workspace for a short TTL
    (`WORKTREE_ROOT_CACHE_TTL_SECONDS`, bounded by `WORKTREE_LIST_TIMEOUT_SECONDS`)
    so building the board — which resolves every report ref — does not spawn one
    `git` subprocess per ref. When git is unavailable or the path is not a repo,
    enumeration returns empty and behavior is unchanged (graceful degradation).
  - Fix is resolution-side only: agent reporting, the report schema, session
    bookkeeping, and the frontend are untouched, so historical reports become
    previewable too.
  - Tests: `backend/tests/test_workspaces.py` adds
    `test_preview_markdown_artifact_resolves_from_git_worktree`, which creates a
    real git worktree, reports a markdown artifact that exists only there, and
    asserts the preview returns 200, the doc appears in `markdown_documents`, and
    an out-of-all-roots markdown path still 404s.

### fix: stop auto-continue from spamming a busy codex agent

- **What**: a codex (GPT-5.5) agent that is actively working is no longer
  misclassified as idle and re-prompted, which previously caused codex to pile
  up "Queued follow-up inputs" — the "codex keeps infinitely sending tasks"
  symptom.
- **Why**: both the runtime-status classifier
  (`ttyd_manager._classify_agent_status`) and the auto-continue busy-check
  (`workspace_state_policy.auto_continue_output_looks_busy`) only inspected the
  bottom ~10–12 lines of the captured pane. Codex renders its working indicator
  (`⠞ Working  4.03k tokens` or `• Working (3s • esc to interrupt)`) **above** a
  tall persistent bottom chrome — the `›`/`❯` composer, a "Queued follow-up
  inputs" panel that grows per queued item, and a model footer — so a busy codex
  frame fell outside both scan windows and read as IDLE. The 5s monitor loop
  then auto-prompted the still-WORKING task, and codex queued each prompt.
- **How**:
  - New leaf module `backend/claude_hub/services/agent_status_markers.py` is the
    single authoritative home for the codex working-marker set
    (`CODEX_WORKING_STATUS_RE` + `codex_output_is_working`), covering both the
    braille-spinner/token format and the legacy bullet/`esc to interrupt`
    format. It scans a wider, bounded window (60 lines) so the indicator above
    the chrome is seen. Keeping one explicit marker set per agent type (rather
    than loosening the shared Claude/Cursor regexes) follows the cursor-agent
    lesson.
  - `_classify_agent_status` calls the codex detector (keyed on
    `agent_type == CODEX`) after the ATTENTION check and routes through the
    existing `working_or_stale()` guard, so a frozen codex frame past
    `_WORKING_FRAME_STALE_SECONDS` still surfaces as ATTENTION.
  - `auto_continue_output_looks_busy` calls the same detector first, so the
    classifier and the busy-check agree by construction.
  - Tests: `backend/tests/test_ttyd_manager.py` and
    `tests/test_workspace_state_policy.py` add codex working/idle/frozen frames
    (modeled on real `backend.log` captures) with a tall queued-inputs chrome
    that defeats the old bottom-N window; the non-codex agent type is asserted
    unaffected.

### feat: hot-switch env/model on a live Claude tab (resume conversation)

- **What**: a new per-Claude-tab **Switch Env** action opens a dialog where you
  can pick a different env preset (or edit KEY=VALUE pairs directly) and toggle
  solo mode. Confirming kills the running `claude` process inside the tab's tmux
  pane and relaunches it with `claude --resume <session-id>` against the new
  env/model/base-url, preserving the conversation history. Pane scrollback and
  the WebSocket connection survive because we use `tmux respawn-pane -k`
  instead of restarting ttyd.
- **Why**: previously the only way to change model or API endpoint was to open
  a brand-new tab and lose context; ad-hoc edits via `PUT /api/tabs/{id}`
  restarted ttyd but kept the old tmux session running, so the live agent never
  actually saw the new env.
- **How**:
  - Backend (`backend/claude_hub/services/ttyd_manager.py`): new
    `TTYDProcess.switch_env()` validates local+Claude+live-session preconditions,
    rewrites `<tabid>.sh` and `<tabid>.settings.json`, builds the resume command
    (solo: `IS_SANDBOX=1 claude --dangerously-skip-permissions --settings ...
    --model ... --resume <sid> || <fresh-pinned>`; non-solo: `claude --settings
    ... --model ... --resume <sid> || <fresh-pinned>`, both wrapped with
    `; exec $SHELL` so the pane stays alive on error), then runs
    `tmux respawn-pane -k -t <session> -- $SHELL -lc <wrapped>`. New
    `TTYDManager.switch_env()` persists state and invalidates the status cache.
  - API (`backend/claude_hub/api/tabs.py`, `models/schemas.py`): new
    `SwitchEnvRequest { env, solo_mode? }` and
    `POST /api/tabs/{tab_id}/switch-env` returning the updated tab; 404 for
    missing tabs, 400 for non-Claude / remote / stopped tabs.
  - Frontend (`frontend/src/components/TabBar.vue`, `stores/terminalStore.ts`,
    `types/index.ts`): hover-revealed ⚙ button on each Claude tab opens a modal
    with warning text, env preset dropdown, Manage Presets, KEY=VALUE textarea
    pre-filled from the current tab's env, solo-mode checkbox defaulted to the
    tab's current setting, and a Restart Agent button that calls the endpoint
    and refreshes.
- Out of scope: server-side preset storage, Codex/Cursor switching, cwd/remote
  profile changes, graceful drain of in-flight work (the dialog warns and the
  running process is killed).
- Agent Workspace support: the same ⚙ Switch Env action is available on Claude
  workers/reviewers/orchestrators in both the in-board agent status cards and
  the Manage Agents modal (hidden for non-Claude agents and remote targets),
  wired through to the same backend endpoint via the underlying `tab_id`.
  Workspace mode now also renders its own toast stack (combining workspace and
  terminal-store notifications) so success/error feedback shows up there.
- Toast backgrounds (warning/success/info) are now opaque instead of
  semi-transparent, fixing the visual overlap where badges/buttons behind the
  toast showed through.

### feat: per-workspace resident self-driven agent + delete-workspace endpoint

- **What**: workspaces can now opt into a **resident self-driven agent** — a
  standing Claude session that wakes on a configurable interval to maintain the
  workspace. Each cycle it performs the user's recurring-task directive, curates
  the workspace lesson catalog (create/merge new lessons, archive stale ones),
  and **proposes** new tasks in `TODO` for the user to approve. It never
  auto-starts work, spawns workers, merges branches, or takes destructive
  actions. A new `DELETE /api/workspaces/{workspace_id}` endpoint (204) also
  fully removes a workspace and all of its state.
- **Why**: long-lived workspaces accumulate maintenance work (lesson hygiene,
  recurring checks, surfacing follow-up tasks) that no one explicitly dispatches;
  a resident agent keeps that work moving without taking risky autonomous action.
  Workspaces previously had no delete path at all.
- **How**: new `WorkspaceSessionRole.RESIDENT = "resident"` role (excluded from
  task dispatch and review). `Workspace` / `WorkspaceCreate` / `WorkspaceUpdate`
  gain `resident_agent_enabled`, `resident_agent_interval_minutes`, and
  `resident_agent_directive` (plus server-managed `resident_agent_session_id` /
  `resident_agent_last_run_at`). The background monitor calls a new
  `_tick_resident_agents()` each loop; due workspaces ensure a resident session,
  receive `build_resident_agent_prompt(...)`, and stamp the last-run time.
  `delete_workspace(...)` tears down sessions + ttyd tabs unconditionally and
  removes the on-disk state dir. See
  `docs/working-logs/2026-06-25-workspace-resident-agent.md`.
- **UI**: the resident config lives in a dedicated **Resident Agent** popup
  (opened from a summary row on the Create/Edit Workspace modal) that mirrors the
  Add-Agent form — Title, Agent Type / YOLO / Env Preset (shared
  `AgentConfigFields`), Run On (Local/Remote), Remote Server, Working Directory
  with a reused directory browser, and Auto reconnect. Every field stays visible
  at all times; the block is disabled/grayed via a `<fieldset disabled>` until
  **Enable** is checked, so the resident config reads like the normal agent
  launcher but its role is fixed to `resident` and it never dispatches normal
  tasks. `Workspace` / `WorkspaceCreate` / `WorkspaceUpdate` gain
  `resident_agent_title` / `resident_agent_target` /
  `resident_agent_remote_profile_id` / `resident_agent_cwd` /
  `resident_agent_remote_reconnect`; these placement fields flow into the
  resident `EnsureWorkspaceAgentRequest` and a change to any of them invalidates
  the live resident session so the next monitor tick respawns it with the new
  placement. The popup is a **fixed-height** flex column (pinned title + Enable
  toggle, scrolling config body, pinned Done footer) so it keeps a stable size
  whether or not Enable is checked and never exceeds the viewport.
- **Master mode**: a new optional `resident_agent_master_mode` toggle (default
  off) lets the resident do real **self-iteration** instead of read-only upkeep.
  When on, `build_resident_agent_prompt(...)` (now threaded with the resident's
  own `session_id`) emits a different prompt: the resident **self-provisions its
  own git worktree** on a `resident/<slug>` branch (idempotent — reuse the dir,
  re-attach an orphaned branch, or create fresh), does **one bounded enrichment
  iteration per wake**, and commits only on that branch. It still **NEVER**
  merges, pushes, force-pushes, touches the main checkout, or auto-starts tasks —
  a human integrates the branch later. Each cycle it posts a **session-scoped
  heartbeat report** so its activity is finally legible. Toggling the flag does
  NOT respawn the resident (the prompt is recomputed every cycle), so it is
  deliberately excluded from the launch-config invalidation set. The resident
  card now shows a **Master** badge plus a "last run … ago" + latest-heartbeat
  meta line; the config popup gains the Master-mode checkbox and a `· Master`
  pill in the summary row.
- **Resident lifecycle buttons**: the Resident Agent config popup's bottom row
  now carries three lifecycle buttons (replacing the single "Done") plus a Done
  to dismiss the sub-modal. In **edit mode** each button acts immediately via
  `PATCH /api/workspaces/{id}` through the Pinia store and refreshes the board —
  no separate Save needed: **Create resident** sends the full resident payload
  with `resident_agent_enabled: true` (disabled once a resident already exists),
  **Pause/Resume** toggles `resident_agent_paused`, and **Delete resident**
  confirms then sends `resident_agent_enabled: false` to tear down **only** the
  resident (its session/tab) while keeping the workspace. In **create mode**
  (no workspace id yet) the three buttons are disabled and a hint notes the
  resident is created together with the workspace via the parent "Create
  workspace" button. A directive-timing hint under the directive textarea
  clarifies a changed directive is saved immediately but only takes effect on
  the resident's next scheduled cycle (保存后于下个周期生效，不会立即重新运行).
- **Resident modal UI polish**: shortened the lifecycle button labels from
  "Create resident" / "Delete resident" to **Create** / **Delete** (the modal
  title and single-word Pause already give context) and added
  `white-space: nowrap` to `.modal-actions` buttons so labels never wrap or
  overflow below the button. Removed the redundant **Working Directory** field
  from the resident config — the resident now always runs in the workspace's
  own directory (`resident_agent_cwd` is left empty, so the backend's
  `payload.cwd or workspace.path` fallback applies). Rewrote the resident copy
  to pure, concise English (no mixed Chinese), keeping each hint to 1-2 lines.
- **Resident schedule legibility**: clarified the modal copy so it no longer
  reads as if the resident only acts when there is work to dispatch. The
  **Enable** hint now states it "wakes every interval on its own — even when
  idle, with no task running" (matching the trigger's overdue backstop in
  `_resident_agent_due`), and the **Master mode** hint now leads with "Changes
  what each cycle does, not whether it runs" so the toggle is understood as
  per-cycle behavior (self-iterate + heartbeat vs. read-only upkeep) rather
  than an on/off switch for scheduling. Copy-only change; no behavior change.

### fix: allow Done after a reported Completed even without a review verdict

- **What**: a reviewed/auto task that reported `completed` (so it sits in `review`
  status) now shows an enabled **Done** button even when no AI review verdict was
  ever produced. Previously the Done button only appeared after a reviewer verdict
  (`review_passed`), a review skip, or an explicit human-acceptance request — so a
  simple task the agent just reported `completed` on was stuck in `review` with no
  way for the human to finish it.
- **Why**: some tasks are simple enough that the agent reports `completed`
  directly and no review verdict is needed. In that state
  `human_acceptance_requested_at` / `review_skipped_at` stay null and there is no
  `review_passed` report, so `awaitingHumanAcceptance` returned false and hid
  Done. The backend already permits the `REVIEW → DONE` transition; the blocker
  was purely the frontend gate. Reporting Completed should itself permit
  transition to Done.
- **How** (`frontend/src/components/AgentWorkspaceView.vue`): added
  `hasReportedCompletion(task)` (latest board report state is `completed`) and
  OR'd it into `awaitingHumanAcceptance`. `ready_for_review` is excluded — it
  signals the agent is asking for AI review, so the task waits for a verdict. All
  existing guards are preserved: a `pending_review` / `rejected` Goal Packet still
  hides Done, and `hasBlockingReviewResult` (latest review verdict `review_failed`
  / `review_needs_input`) still suppresses it. Active reviews are unaffected —
  while a review is running the latest report is `review_started`, not
  `completed`, so the badge still reads "AI reviewing".

### feat: recover agent conversations on startup after a machine reboot

- **What**: when the backend starts and restores tabs from `~/.claude_hub/tabs.json`,
  any agent tab whose tmux session is gone (the signature of a machine reboot, as
  opposed to a backend-only restart where tmux survives) now relaunches by
  **resuming its prior conversation** instead of starting fresh. Claude, Codex,
  and Cursor agent tabs are covered; terminal and remote tabs are unaffected.
- **Why**: tmux sessions (`claude-hub-<tab_id>`) survive a backend restart — the
  tab reattaches and no resume is needed — but die on a full machine reboot.
  Previously a reboot relaunched every agent as a brand-new conversation, losing
  all prior context. Agents already expose CLI resume, so startup recovery just
  wires it up.
- **How** (`backend/claude_hub/services/ttyd_manager.py`):
  - Each claude tab gets a stable `agent_session_id` (UUID) pinned at first
    launch via `claude --session-id <id>`, persisted in `tabs.json`, and used on
    recovery via `claude --resume <id> || <fresh-pinned>`. A per-tab id is
    required because many agent tabs share one cwd, so the cwd-scoped
    `--continue` would collide across tabs; `--session-id`/`--resume` keeps each
    tab's conversation distinct. The `|| <fresh>` fallback re-pins the same id so
    a legacy tab with no recorded session still recovers cleanly next time.
  - Codex (cannot pin an id at launch) recovers via `codex resume --last || <fresh>`;
    Cursor via `agent --continue || agent`.
  - Recovery is gated by `_should_recover()` = restored-from-persisted-state AND
    tmux session absent AND local target AND a resumable agent type — so live
    reattaches (backend restart), terminal tabs, and remote tabs never resume.
- **Tests** (`backend/tests/test_ttyd_manager.py`): cover stable id pinning on
  fresh claude launch, non-claude agents not pinning an id, the `_should_recover`
  gate (persisted + session-gone only; fresh/terminal/remote never), the
  resume-with-fallback command for each agent type, live-session reattach
  emitting no resume flag, and `agent_session_id` round-tripping through
  `to_dict`/`_load_state`.
- **Backfill for tabs already running before this feature**: such tabs have no
  pinned `agent_session_id`, so they could not resume on reboot. On startup,
  while tmux sessions are still alive, `_backfill_agent_session_ids()`
  correlates each pre-feature claude tab's `tmux session_created` time with the
  start times of conversations logged under
  `~/.claude/projects/<cwd-key>/<sid>.jsonl`, and pins the id **only on an
  unambiguous match** (best within 90s, runner-up ≥ 600s away, file modified
  during the session) — every uncertain case is logged and skipped, because
  cross-wiring a tab to the wrong conversation is worse than a fresh start.
  Pinned ids are persisted so the next reboot resumes. Covered by 8 tests
  (5 pure-decision cases + 3 manager-level pin/skip cases) and an adversarial
  safety review.

### fix: restate report endpoint in follow-up nudges so context-cleared agents can report

- **What**: after an agent's context was cleared (`/clear`), follow-up messages
  that asked it to report progress — the continue-from-review prompt and the
  background auto-continue nudges — told the agent to "report" but no longer
  included the report endpoint. The endpoint only appeared in the bootstrap and
  assignment prompts, which `/clear` wipes, so a cleared agent had no curl
  target and could not find the 上报 (report) API.
- **Root cause**
  (`backend/claude_hub/services/workspace_manager/_prompts.py`,
  `_monitor.py`): `_build_continue_prompt` and the
  `AUTO_CONTINUE_MESSAGE` / `AUTO_REPORT_MISSING_MESSAGE` nudges instructed the
  agent to report with the same `task_id` but omitted the endpoint. The two
  `/clear`-sending dispatch paths (assignment prompt, reviewer review prompt)
  already re-supply it and were unaffected.
- **Fix**: added a shared `_report_endpoint_curl(session, task_id)` helper that
  renders the per-session curl example (honoring `remote_forward_port`), and
  injected it into the continue prompt and both auto-continue nudges so every
  message that asks a possibly-cleared agent to report carries a concrete curl
  target.
- **Tests** (`backend/tests/test_workspace_orchestrator_contract.py`): cover the
  helper (session/task interpolation, `TASK_ID` placeholder default, remote
  forward port), the continue prompt including the endpoint, and a behavioral
  test driving the real `_auto_continue_stopped_task` for both the interruption
  and report-missing branches, asserting each sent nudge restates the endpoint.

### fix: fallback reaper no longer re-dispatches a genuinely-working reviewer

- **What**: a review card could show a duplicate `ready_for_review` entry
  labelled "fallback reaper" ("重新分派卡住的 review 任务（fallback
  reaper）") posted while a reviewer was actively reviewing — a confusing
  duplicate report and wrong-looking status.
- **Root cause** (`backend/claude_hub/services/workspace_manager/_tmux_queries.py`):
  the fallback reaper `_reap_stuck_reviews` gated re-dispatch on
  `not _reviewer_is_active(task)`, which treats a bound, non-stopped reviewer
  as inactive whenever its `runtime_status` is `IDLE`. The terminal classifier
  reports IDLE between bursts, and a reviewer silently reading a large review
  prompt produces no frame change for minutes, so `last_activity_at` goes stale,
  the 60s reaper grace lapses, and the reaper re-dispatched a healthy reviewer.
- **Fix**: the reaper now requires positive evidence of a failed dispatch. New
  reaper-only predicate `_reviewer_dispatch_stuck(task)` returns True only when
  there is no `review_session_id`, the reviewer session is missing, the session
  is `STOPPED`, or the reviewer is bound to a different task. A bound,
  not-stopped reviewer is presumed mid-review and is never reaped, no matter how
  long it sits IDLE. A backstop `_reviewer_prompt_still_pending(task)` still
  recovers a genuine silent send-failure by checking whether the review prompt
  is verifiably stuck in the reviewer's tmux input box (the same signal the
  monitor's stall detector uses). `_reviewer_is_active` is left unchanged for
  its other callers (report-recovery, `continue_task`, task updates), where
  IDLE-means-available is correct.
- **Tests** (`backend/tests/test_workspaces.py`): a unit test of the
  `_reviewer_dispatch_stuck` predicate, plus integration cases asserting the
  reaper keeps a bound + IDLE reviewer, still re-dispatches a missing/STOPPED
  reviewer, and re-dispatches when the review prompt is still pending in the
  input box.
- See `docs/working-logs/2026-06-19-review-dispatch-reaper-active-reviewer.md`.

### fix: prune orphan reviewer terminal tabs invisible in Manage Agents

- **What**: a workspace could accumulate reviewer terminal tabs that no longer
  had a backing `ManagedSession`. They showed in the terminal tab bar but were
  absent from the "Manage Agents" board (which lists sessions), so they could
  not respond to dispatch and could not be deleted from that UI — appearing as
  "many reviewers that don't work and can't be removed".
- **Root cause**: terminal tabs (`ttyd_manager`) and managed sessions
  (`workspace_manager`) persist to separate state files. When a session was
  removed without its tab (e.g. historical temporary-reviewer lifecycle
  desync), the tab was orphaned permanently — nothing reconciled tabs against
  sessions.
- **Fix** (`backend/claude_hub/services/workspace_manager/_tmux_queries.py`):
  added `_prune_orphan_workspace_tabs`, an idempotent reconciler that deletes
  managed tabs (with this `workspace_id`) that have no backing session. It is
  conservative: manual tabs (no `workspace_id`) are never touched, tabs backing
  a live session are kept, and tabs created within
  `ORPHAN_TAB_PRUNE_GRACE_SECONDS` (60s) are kept to avoid racing the
  create-tab → session-registration window. It runs on `get_board` (so opening
  the workspace cleans up) and in `_dispatch_workspace_locked`.
- **Tests**: `backend/tests/test_orphan_tab_reconcile.py` covers prune-orphan,
  preserve-manual, preserve-live-session, preserve-within-grace,
  ignore-other-workspace, and a mixed set.

### fix: "Clear context" checkbox now honored on every dispatch path

- **What**: a task created with the "Clear context" checkbox often did not
  actually clear the delegated worker agent's context. The send mechanism was
  fine (`/clear` works for claude, codex, and cursor — verified live), but the
  dispatch decision logic silently dropped the stored `task.clear_context`
  flag on the most common paths.
- **Root cause** (`backend/claude_hub/services/workspace_manager/_dispatch.py`,
  `_choose_dispatch_target`): the related-task continuity branch and the
  "Continuing previous task assignment" branch returned a hardcoded
  `clear_context=False`; the user-selected-target branch and the
  dispatcher-decision paths read only `payload.clear_context`, ignoring the
  flag persisted on the task at creation. So a checkbox set at task-creation
  time never reached `_dispatch_task_to_session`, which is the code that sends
  `/clear`.
- **Changes**:
  - `_choose_dispatch_target` resolves an explicit `requested_clear` once
    (inline `payload.clear_context` wins, then stored `task.clear_context`,
    then `None` → each branch's existing default/prior-history heuristic) and
    applies it consistently across all five dispatch branches.
  - The dispatcher-decision wait path preserves the stored flag instead of
    overwriting it with `payload.clear_context`.
  - `apply_dispatch_decision` ORs the stored flag so an explicit user opt-in is
    never overridden by the dispatcher agent's discretion.
  - New regression test `test_related_task_clear_context_checkbox_sends_clear`
    asserts `/clear` precedes the task prompt on the related-task path.
- **Not changed**: `/clear` is the correct clear command for all three agent
  types (no per-agent divergence needed); the reviewer cross-task `/clear`
  heuristic and the tmux send/paste mechanism are untouched.

### fix: CLI task detail keeps reviewed acceptance evidence visible

- **What**: `task status` and Feishu `task_detail` cards now surface the most
  recent non-empty `acceptance_check` from task report history even when a newer
  reviewer report is the latest progress report.
- **Files**: `backend/claude_hub/cli/commands/tasks.py`,
  `backend/claude_hub/cli/commands/feishu.py`,
  `backend/claude_hub/cli/feishu_cards.py`, `backend/tests/test_cli.py`,
  `backend/tests/test_feishu_commands.py`.

### feat: typed CLI control-plane status displays

- **What**: third-party agents can now inspect Claude Hub backend state without
  scraping raw board JSON.
- **Changes**:
  - Adds typed display commands for workspace summaries, markdown/snapshot
    discovery, agent runtime rosters, single-session runtime status, and task
    Goal Packet / review / acceptance detail.
  - Enriches Feishu status, overview, and task-detail cards with task/session
    counts, runtime state, snapshot/Markdown discovery, Goal Packet status, and
    acceptance-check summary.
- **Files**: `backend/claude_hub/cli/commands/workspaces.py`,
  `backend/claude_hub/cli/commands/sessions.py`,
  `backend/claude_hub/cli/commands/tasks.py`,
  `backend/claude_hub/cli/commands/feishu.py`,
  `backend/claude_hub/cli/feishu_cards.py`.

### feat: reviewer prompt hardened against sycophancy / low defect-detection

- **What**: the independent reviewer agent caught bugs/risks too rarely and
  deferred too easily to the implementation agent (user体感 report). The
  reviewer prompt is reframed from confirmatory ("review against criteria") to
  adversarial defect-hunting.
- **Changes** (prompt-only, in
  `backend/claude_hub/services/workspace_manager/_prompts.py`):
  - **Bootstrap contract** (`_build_reviewer_bootstrap_prompt`) gains a
    "Reviewer mindset" preamble: the reviewer's primary job is to FIND defects,
    not confirm success; approval is the exception not the default; do not defer
    to the implementation agent's confidence/tone/report polish; disregard
    formatting and verbosity and judge substance. Self-reported validation is
    reframed as "claims to verify, not proof" with a requirement to
    independently inspect the highest-risk claims.
  - **Standard implementation review** (`_review_workflow_block`, non-Goal-Packet
    branch) gains a forced pre-verdict "Adversarial defect hunt" step that
    enumerates concrete failure modes (edge/boundary inputs, error paths,
    concurrency/races, regressions, scope leakage, security assumptions) and
    requires checking each against the code before any verdict.
  - **`review_passed` bar tightened** in both the bootstrap exit rules and the
    workflow exit criteria: passing now requires having actively attempted to
    break the change and found no blocking defect; passing on the absence of an
    attempt or on a confident-looking report is disallowed.
- **Why**: grounded in LLM-as-a-Judge research (forced reasoning before verdict,
  adversarial verification, disregard-style/leniency-bias mitigation) and common
  community AI-review practice (treat self-reported validation skeptically).
  Changes are additive wording; the Goal Packet approval gate and all verdict /
  state-machine logic are unchanged.
- **Files**: `backend/claude_hub/services/workspace_manager/_prompts.py`.

### fix: related/continuity-pinned queued tasks migrate off a stuck agent

- **What**: a queued task pinned to a specific agent for context continuity
  (`dispatch_reason` "Related to task ...", "Continuing previous task
  assignment", or a prior reassignment) could starve forever when that agent was
  runtime-idle but still bound to a non-`DONE` task parked in `REVIEW`
  (review passed yet awaiting human acceptance). The board showed the task
  `Queued` and the agent `idle`, while other agents sat free — the live "queue
  排不上" symptom that survived the earlier WORKING-agent fix.
- **Root cause**: the rebalancer (`_next_reassignable_queued_task`) only
  migrated tasks whose `dispatch_reason` was exactly "Queued behind existing
  workspace agent". Every continuity-pinned task was skipped, so it waited
  indefinitely for an agent that `_can_dispatch_to` rejects until a human
  resolves its review task.
- **Fix**: invert the gate. A queued task is now migratable under any
  `dispatch_reason` *except* an explicit operator pin ("User selected target
  agent"), and only when its assigned agent currently cannot be dispatched to
  (`not _can_dispatch_to`). Agent preference is preserved: an available pinned
  agent still picks the task up itself via `_next_queued_task`; migration (with
  `clear_context=True`) only happens when the pinned agent is genuinely stuck.
- **Files**: `backend/claude_hub/services/workspace_manager/_dispatch.py`,
  `backend/tests/test_workspaces.py`.

### fix: auto-queued tasks migrate off a busy WORKING agent, not only a REVIEW-held one

- **What**: a task that auto-queued behind a busy agent could stay stuck in the
  `Queued` column (board showed "task queued" while its agent showed "runtime
  working") even when another agent sat idle. This is the reported "queue排不上"
  symptom.
- **Root cause**: dispatch pins each auto-queued task to a specific agent and
  only launches it when that agent is `IDLE`. The rebalancing path
  (`_next_reassignable_queued_task`) that migrates a queued task to a newly free
  agent only triggered when the originally-assigned agent was holding an
  unresolved `REVIEW` task — a task queued behind a genuinely `WORKING` agent
  was never rebalanced and starved until that one agent went idle.
- **Fix**: broaden the rebalance condition from "assigned agent is holding a
  REVIEW task" to "assigned agent cannot currently be dispatched to"
  (`not _can_dispatch_to`), covering WORKING / REVIEW-held / STOPPED / OFFLINE.
  Only auto-queued tasks (`dispatch_reason == "Queued behind existing workspace
  agent"`) are eligible, so user-selected and related-task-pinned tasks stay
  bound to their agent for context continuity.
- **Files**: `backend/claude_hub/services/workspace_manager/_dispatch.py`,
  `backend/tests/test_workspaces.py`.

### fix: bound reviewer on a reopened task is no longer auto-prompted as a pseudo-worker

- **What**: after a `review_failed` reopen, the task could stall for ~5 minutes
  — the system repeatedly auto-prompted the reviewer to "report" while silently
  dropping every verdict it re-posted, until the fallback reaper finally
  unstuck it. This is the reported "reviewer被占据 / 上报始终收不到完成信号"
  symptom.
- **Root cause**: after `review_failed`, the reviewer session intentionally
  stays bound to the task (`current_task_id`) so the same reviewer handles the
  next cycle. But the monitor's `_auto_continue_stopped_task` treated *any* idle
  session bound to a `WORKING` task as the task's worker, so it auto-prompted
  the bound reviewer (`action=report_missing`). The reviewer re-posted
  `review_failed`, which is correctly dropped as a stale duplicate (no review in
  flight), stranding the task until `_reap_stuck_reviews` fired.
- **Fix**: guard `_auto_continue_stopped_task` so only the task's worker
  (`task.session_id`) is auto-continued; an idle reviewer
  (`task.review_session_id`) bound to the reopened task is skipped. This
  preserves the intentional reviewer-binding design while stopping the stall.
- **Files**: `backend/claude_hub/services/workspace_manager/_monitor.py`,
  `backend/tests/test_workspaces.py`.

### feat: Claude Hub CLI exposes the full REST control surface

- **What**: broadens the `claude-hub` CLI from task/session inspection into a
  full Claude Hub control plane for external agents such as Hermes. New typed
  command groups cover auth checks, system network access, terminal tabs,
  terminal history/proxy URLs, local filesystem browsing, remote profiles and
  remote filesystem browsing, clipboard image upload, and a generic `api raw`
  escape hatch for any current or future REST endpoint.
- **Workspace/task/session/lessons coverage**: existing command groups now cover
  workspace update/dispatch/artifact preview/attachment download, task
  update/delete/spawn/dispatch-decision/feedback reap, session delete and
  attachment-aware send, richer agent creation flags, and lesson create /
  summarize flows. Complex request bodies can be supplied with `--payload-json`
  so agents are not blocked on one flag per schema field.
- **Feishu/Hermes surface**: `feishu build-card` adds cards for tabs, runtime
  status, network access, filesystem, remote profiles, remote filesystem,
  generic command results, and an action catalog. `feishu parse-action` now
  returns a suggested CLI command when the callback contains enough IDs. The
  Hermes `claude-hub` skill documents typed commands plus `api raw` as the
  complete-control model and no longer advertises a nonexistent built-in
  `feishu-bot` command.
- **Files**: `backend/claude_hub/cli/client.py`,
  `backend/claude_hub/cli/main.py`, `backend/claude_hub/cli/commands/common.py`,
  `backend/claude_hub/cli/commands/rest.py`,
  `backend/claude_hub/cli/commands/workspaces.py`,
  `backend/claude_hub/cli/commands/tasks.py`,
  `backend/claude_hub/cli/commands/sessions.py`,
  `backend/claude_hub/cli/commands/lessons.py`,
  `backend/claude_hub/cli/commands/feishu.py`,
  `backend/claude_hub/cli/feishu_cards.py`, `backend/tests/test_cli.py`, and
  `backend/tests/test_feishu_commands.py`.

### feat: CLI task/session inspection and richer Feishu collaboration cards

- **What**: expands the `claude-hub` CLI surface used by third-party agents such
  as Hermes. `task get/report/review/accept` expose task detail, progress,
  review history, and human-acceptance transitions; `session list/logs` expose
  managed-session inventory and recent terminal output; `session report` can now
  submit bilingual messages and structured report fields via `--payload-json`.
- **Feishu cards**: `feishu build-card` now covers display kinds for
  `workspaces`, `overview`, `agents`, `task_detail`, `reports`, `terminal`, and
  `lessons` in addition to the existing interactive/status/task cards, giving
  Feishu-facing agents card-ready JSON for the main Claude Hub workflows.
- **Files**: `backend/claude_hub/cli/client.py`,
  `backend/claude_hub/cli/commands/tasks.py`,
  `backend/claude_hub/cli/commands/sessions.py`,
  `backend/claude_hub/cli/commands/feishu.py`,
  `backend/claude_hub/cli/feishu_cards.py`,
  `backend/tests/test_cli.py`, and `backend/tests/test_feishu_commands.py`.

### feat: Feishu interactive cards over the `claude-hub` CLI

- **What**: a `feishu` CLI group with two stateless, IO-free helpers for an
  external agent that is itself a Feishu bot — it sends cards to a human and
  receives the `card.action.trigger` callback in the same process, then drives
  Hub through the CLI ("Scenario A"). `feishu build-card` prints a card's JSON
  for the agent to send; `feishu parse-action` parses a raw callback into a
  normalized `{token, action, form, operator_id, chat_id}` decision (payload as
  an argument or on stdin; foreign cards exit non-zero with a `null` line).
  Kinds: `approval`, `needs_input`, `plan_confirm` (interactive, carry a
  correlation token) and `status`, `task` (render live workspace data, no token).
- **How**: card construction and callback parsing are pure functions in
  `feishu_cards.py`; the two CLI commands just shell them out as JSON. Because
  the agent sends and receives in one process, Hub is not in the Feishu loop —
  no outbound sender, no token/result store, no `/api/feishu/cards/*` endpoints,
  and no chat-id bindings. `build-card` reaches the backend only to read live
  board data for the display kinds.
- **Files**: `backend/claude_hub/cli/feishu_cards.py` (card builders +
  `parse_card_action`), `backend/claude_hub/cli/commands/feishu.py` (the two
  thin commands), `README.md`,
  `docs/working-logs/2026-06-16-feishu-card-cli.md`,
  `backend/tests/test_feishu_parse.py`, and
  `backend/tests/test_feishu_commands.py`.

### fix: reviewer /clear decision keyed off the reviewer session, not other tasks' fields

- **What**: when a reviewer session was reused for an unrelated new task, it
  sometimes started reviewing without first clearing its terminal context, so
  the prior task's conversation leaked into the new review (wasted context and
  risk of mid-review auto-compact).
- **Root cause**: the cross-task `/clear` decision relied on
  `_has_prior_review_history`, which scanned other tasks for one whose
  `review_session_id` pointed back at the reviewer. That field is nulled by the
  abort (`_dispatch.py`), review-skip, and stale-reviewer-release paths, so a
  reviewer that genuinely still held a prior task's context could appear to have
  no history — and the unrelated review dispatched without `/clear`.
- **Fix**: track the reviewer's last-dispatched review task on the session
  itself (`ManagedSession.last_review_task_id`), set whenever a review prompt is
  actually sent. `_request_task_review` now clears iff that value is set and
  differs from the incoming task id. New task → clear; same task re-review
  (review_failed→fix→completed, or goal-packet then implementation) → keep;
  brand-new reviewer with no prior review → no `/clear` round-trip. Removed the
  now-unused `_has_prior_review_history`.
- **Files**: `backend/claude_hub/models/schemas.py`,
  `backend/claude_hub/services/workspace_manager/_reports.py`,
  `backend/claude_hub/services/workspace_manager/_dispatch.py`,
  `backend/claude_hub/services/workspace_manager/_normalize.py`,
  `backend/tests/test_workspaces.py`.

### feat: click task attachment image to preview at full size

- **What**: task attachment thumbnails in the task detail panel were not
  clickable, so users could not view the image at full size. Clicking a
  persisted attachment thumbnail now opens a full-screen lightbox preview.
- **Behavior**: the enlarged image is scaled to fit the viewport while
  preserving aspect ratio; the overlay closes on backdrop click, the `Escape`
  key, or the close button. The thumbnail shows a pointer cursor and an accent
  border on hover.
- **Files**: `frontend/src/components/AgentWorkspaceView.vue`.

### feat: add the `claude-hub` command-line interface

- **What**: a new `claude-hub` CLI (Click-based, installed as a console script
  via `[project.scripts]`) that drives the Agent Workspace REST API from a
  shell. Command groups: `workspace` (list/create/board, with `status` as an
  alias), `task` (list/create/start/send/continue/abort), `agent`
  (list/create), `session` (send/report), and `lessons` (list/get). Global
  options `--base-url`/`CLAUDE_HUB_URL`, `--token`/`CLAUDE_HUB_TOKEN`,
  `--cookie`, `--json`, `--config`/`CLAUDE_HUB_CONFIG`, and `-v`/`--verbose`.
- **Convenience**: `task send` lets a human or agent push a follow-up message
  to a running task without finding the underlying session id.
- **Hardening**: defensive rendering for non-dict rows in table output,
  real request-URL logging under `--verbose`, and cookie/config edge handling
  (config precedence flags > env > TOML file > defaults; loopback bypasses
  auth so a local backend needs no token). The HTTP client uses
  `trust_env=False` so ambient proxy env vars do not hijack loopback requests.
  Commands exit non-zero on API errors.
- **Files**: `backend/claude_hub/cli/` (package), `backend/tests/test_cli.py`,
  `backend/pyproject.toml` (adds `click` + the `claude-hub` script), `README.md`,
  `docs/working-logs/2026-06-15-claude-hub-cli.md`.

### fix: stop.sh now reliably kills the backend worker and all ttyd processes

- **Symptom**: restarting the backend appeared to "not take effect" — after
  running `stop.sh` and relaunching, the served terminal JS was still the old
  version, and stale `ttyd` processes piled up across runs.
- **Root cause**: two pattern bugs in `stop.sh`. (1) With `--reload`, uvicorn
  runs a 3-process tree; the process that actually binds the port is a
  multiprocessing-spawned worker whose command line is `python -c from
  multiprocessing.spawn import spawn_main; ...` — it contains no `uvicorn`
  token, so `pkill -f "uvicorn claude_hub.main:app"` killed the launcher and
  supervisor but left the worker holding the port (the supervisor would then
  resurrect it). (2) `pkill -f "ttyd --port 100"` only matched ports `100xx`,
  while ttyd is spawned across `10xxx`–`11xxx`, so nearly every ttyd survived.
- **Fix**: after the pattern kill, reap whatever still LISTENs on the backend
  port (`lsof -tiTCP:$PORT -sTCP:LISTEN`, TERM then KILL); broaden the ttyd
  pattern to `ttyd --port`. Backend port is configurable via `CLAUDE_HUB_PORT`.
- **Files**: `stop.sh`.

### fix: prevent reviewer dispatch from stealing a busy reviewer

- **Symptom**: multiple tasks waiting for review would all be bound to the
  same reviewer (e.g. `cb-reviewer-1`), but only one would actually progress
  — the others appeared stuck in "Awaiting AI review" until the fallback
  reaper recovered them after ~60s.
- **Root cause**: `_select_or_create_reviewer` unconditionally reused
  `task.review_session_id` (the reviewer from a prior round) without checking
  whether that reviewer was already busy with another task's active review.
  Since every task historically used the first created reviewer, all tasks
  carried `review_session_id=<first-reviewer>` and the last one to request
  review "won", stranding the rest.
- **Fix**: add `_reviewer_is_busy_with_other_task()` that checks both the
  reviewer session's own task binding and whether any other task in the
  workspace claims this reviewer with an in-flight review. When the
  historically-assigned reviewer is busy, fall through to
  `_first_available_reviewer` instead of stealing the session.
- **Files**: `backend/claude_hub/services/workspace_manager/_review.py`,
  `backend/tests/test_workspaces.py`.

### perf: remove per-frame regex/decode from terminal output path (input latency v4)

- **Symptom**: terminal typing still felt laggy ("不跟手") *under heavy output*
  even after the v3 layout-reflow fix. Measured with a new Playwright
  keystroke-to-glyph harness: idle was fine (p50 18ms) but under a wide-line
  flood it ballooned to **p50 151ms / p95 613ms** (n=45) — exactly the felt lag.
- **Root cause**: the v3 round removed the per-frame DOM reflow but left a second
  per-frame cost. On **every output frame** the injected `term.write` wrapper ran
  `noteResyncPressure(data)` → `terminalDataStats(data)`, which did a
  `TextDecoder().decode()` + **four regex `.replace()` passes** + a `.match(/\n/g)`
  over the whole frame. Under fast output that dominated the main thread and
  starved keystroke echo.
- **Fix**: replace `terminalDataStats` with an allocation-free O(n) byte/char
  scan — count `0x0a` for exact `lineBreaks`, use raw length as an approximate
  `chars`. The only consumers are the coarse burst thresholds in
  `hasEnoughResyncPressure()` (`chars >= 4096` OR `lineBreaks >= 8`), so an
  approximate `chars` merely arms the idle resync marginally earlier — harmless.
  Removed the now-dead `terminalDataText` helper.
- **Result** (same harness, after): under-load **p50 79ms / p95 225ms**
  (from 151 / 613) — ~48% / ~63% lower; idle unchanged. Resync E2E correctness
  guards (`test_terminal_replay.py`) still pass.
- **Diagnostic harness**: `backend/tests/test_terminal_input_latency_perf.py` —
  opt-in, run-on-demand (`uv run pytest … -s`), **not** a CI timing gate
  (absolute latencies are machine-dependent). The static guard
  `test_terminal_input_latency_guard.py` now also asserts `terminalDataStats`
  contains no `TextDecoder`/`.replace(`/`.match(`.
- **Files**: `backend/claude_hub/api/terminal.py`,
  `backend/tests/test_terminal_input_latency_perf.py`,
  `backend/tests/test_terminal_input_latency_guard.py`. See
  `docs/working-logs/2026-06-14-terminal-input-latency-v4.md`.

### perf: remove per-frame layout reflow from terminal output path (input latency v3)

- **Symptom**: terminal typing felt laggy / detached ("不跟手") again, despite a
  prior optimization round. Root cause: the injected `term.write` wrapper in
  `backend/claude_hub/api/terminal.py` consulted "is the viewport at the bottom?"
  on **every output frame** (`viewportIsAtBottom()`/`needsBottomScroll()`), and
  each call read `scrollTop`/`scrollHeight`/`clientHeight` off `.xterm-viewport`
  — forcing a synchronous layout reflow per frame. Under fast output the main
  thread spent its time in layout instead of processing keystrokes.
- **Why the earlier round didn't help**: the prior SharedArrayBuffer/Atomics
  keystroke path only carries *synthetic*/mobile keys; focused desktop typing
  goes straight xterm.js → ttyd WS → tmux, so that work was off the real hot
  path. WebGL/TCP_NODELAY/COOP-COEP are all still present.
- **Fix**: replace the per-frame DOM geometry read with an event-driven cached
  flag (`domAtBottomCached`) plus a cached viewport node (`cachedViewportEl`).
  `recomputeDomAtBottom()` is the single geometry-reading function, called only
  at state-changing edges: the viewport `scroll` listener, each programmatic
  scroll-to-bottom (bottom-follow `run()`, history-snapshot done, auto-resync
  completion), and the resize/fit paths. The hot path now does zero DOM reads.
- **Resize staleness**: the closure exposes `term.__claudeHubRecomputeBottom` so
  the sibling `setupResizeGuard` can refresh the flag after a debounced
  `onResize` or mobile-keyboard `fit()` (layout changes that don't fire a scroll
  event). Behavior-preserving for scroll/bottom-follow.
- **Files**: `backend/claude_hub/api/terminal.py`. See
  `docs/working-logs/2026-06-14-terminal-input-latency-v3.md`.

### perf: speed up agent-workspace board, add loading skeleton, smooth mobile input

- **Board latency (backend)**: loading/switching workspaces felt slow (the
  board API took 2-3s). Root cause was a blocking `os.system("tmux has-session")`
  spawned **per tab** inside the async status refresh, serializing the event
  loop on every board poll. Fixes: (1) batch existence into a single
  `tmux list-sessions` call (`_tmux_list_sessions`) whose result set is passed
  down to each `get_tab_agent_status`; (2) convert remaining async-context
  callers to a non-blocking `_tmux_session_exists_async`; (3) drop the redundant
  per-tab existence check inside `_classify_agent_status` (the caller already
  verified aliveness); (4) make the sync startup fallback use `subprocess.run`
  (no shell) instead of `os.system`. Measured board latency dropped to ~115-170ms
  warm (274ms cold) from the reported 2-3s.
- **Loading animation (frontend)**: the board had no loading state on workspace
  switch. Added a shimmering skeleton overlay (`boardLoading`) with a fade
  transition, collapsed to a single-column layout on mobile and disabled under
  `prefers-reduced-motion`.
- **Mobile input lag (frontend)**: typing in the task-detail compose field felt
  laggy on mobile. The 2.5s board poll replaces the entire `board` object,
  forcing Vue to re-render the large open detail subtree (which hosts the focused
  textarea) and competing with keystroke handling on weaker mobile CPUs. Fix:
  `refreshBoard` now skips a background tick while a text field is focused and
  resumes on blur; explicit refreshes are unaffected.
- Also removed a stray `//` JS comment from `frontend/package.json` that made the
  file invalid JSON and broke all `pnpm` commands (lint/type-check/build) in CI.
- **Board payload (backend + frontend)**: even after the latency fix, mobile/LAN
  users still felt multi-second lag on load and every 2.5s poll. Root cause was
  **payload size**: `GET /workspaces/{id}/board` shipped ~2.6 MB uncompressed
  every tick, of which report history was ~87% (1138 reports), while the UI only
  needs the latest report per task for board cards plus the open task's full
  history for the detail panel. Fixes: (1) enable `GZipMiddleware`
  (`minimum_size=1024`), placed inside `CoopCoepMiddleware` so COOP/COEP headers
  still apply and the WebSocket scope is untouched; (2) trim `board.reports` to
  the latest report per task (new `latest_reports_per_task_for_workspace`);
  `markdown_documents` stays complete (built server-side from full history);
  (3) add an on-demand `GET /workspaces/{id}/tasks/{task_id}/reports` endpoint
  the detail panel hydrates from when a task is opened, with the 2.5s poll
  refetching a task's history only when its latest report id changes. Measured on
  a ~40-session production-like state: board dropped from 2.6 MB → 657 KB
  uncompressed (1138 → 80 reports) → **164 KB on the wire with gzip** (~94%
  reduction).
- **Conditional board requests (ETag / 304)**: the board endpoint now sends a
  content-based `ETag` and honors `If-None-Match`. The tag is hashed over
  normalized, order-independent board content with volatile per-session
  timestamps excluded (`sessions[].updated_at`, `sessions[].last_activity_at`,
  `markdown_documents[].updated_at`) — at idle these tick every refresh but
  change nothing the UI renders, so excluding them lets an unchanged board match.
  An idle 2.5s poll now returns a **bodyless `304`** instead of re-shipping the
  gzipped payload (verified against the ~40-session state: steady-state polls
  drop from ~176 KB to 0 bytes on the wire); the tag rotates the instant real
  content changes, so a new report still surfaces within one poll. `Cache-Control:
  no-cache` forces revalidation each tick rather than blind caching. Frontend
  `fetchBoard` stores the per-workspace ETag, sends it back, and keeps the
  existing `board.value` on a 304.
- **Files**: `backend/claude_hub/services/ttyd_manager.py`,
  `frontend/src/components/AgentWorkspaceView.vue`, `frontend/package.json`,
  `backend/claude_hub/main.py`,
  `backend/claude_hub/services/workspace_manager/_tmux_queries.py`,
  `backend/claude_hub/api/workspaces.py`,
  `frontend/src/stores/workspaceStore.ts`,
  `backend/tests/test_workspaces.py`.

### fix: replace reviewer-verdict timestamp heuristics with an ordinal review-cycle model

- A passed/parked task could be silently stranded in the "Working" column and
  never re-enter review. Two coupled defects: (1) stale reviewer-verdict
  timestamps from an earlier round survived into a later round and swallowed a
  fresh `ready_for_review`; (2) the runtime layer mutated the review layer —
  free-form terminal chat flipped the agent runtime to WORKING, the monitor
  reopened the REVIEW task, and the reconcile path then re-forced REVIEW with
  the stale timestamps. The two fought and the verdict never advanced.
- **Product behavior locked**: a passed task is a *parked* (awaiting-acceptance)
  state — `status=REVIEW` with `human_acceptance_requested_at` set and
  `human_accepted_at=None`. It leaves parked **only** via human acceptance
  (→ DONE) or `continue_task` from the task board (→ a fresh work round).
  Free-form agent activity in the terminal never moves it or touches review
  fields.
- Replaced the wall-clock timestamp heuristics with an ordinal mechanism:
  `WorkspaceTask.review_cycle` (current round, default 1),
  `WorkspaceTask.reviewed_cycle` (round of last applied verdict, default 0), and
  `AgentReport.review_cycle` (stamped at intake with the task's current round).
  A reviewer verdict applies iff it opens a fresh round
  (`report.review_cycle > reviewed_cycle`) **and** a review is actually in flight
  — the in-flight requirement rejects a stale echo that arrives after
  `continue_task` already bumped the cycle and cleared `review_requested_at`.
  Reopen paths (`continue_task`, review-failed, goal-packet supplement) increment
  `review_cycle`; applying a verdict advances `reviewed_cycle`.
- Decoupled the runtime layer: removed the monitor's runtime-reopen of REVIEW
  tasks and made the reconcile path cycle-aware, so terminal activity can no
  longer drag a parked task back to WORKING or resurrect a prior-round verdict.
- New pure predicates `report_opens_review_round` and `current_round_has_verdict`
  in `workspace_state_policy`; `compute_reviewer_verdict_task_update` now emits
  `reviewed_cycle`.
- **Files**: `backend/claude_hub/models/schemas.py`,
  `backend/claude_hub/services/workspace_state_policy.py`,
  `backend/claude_hub/services/workspace_manager/_reports.py`,
  `backend/claude_hub/services/workspace_manager/_review.py`,
  `backend/claude_hub/services/workspace_manager/_monitor.py`,
  `backend/claude_hub/services/workspace_manager/_dispatch.py`,
  `backend/claude_hub/services/workspace_manager/_normalize.py`,
  `backend/tests/test_workspace_state_policy.py`,
  `backend/tests/test_workspaces.py`

### refactor: unify reviewer-verdict state logic in the pure policy layer

- Behavior-preserving cleanup of the workspace task state machine following the
  stale-verdict fix below. The review-state predicates that had been
  copy-pasted inline across the `workspace_manager` mixins (~10 sites) and the
  three independent `status=REVIEW` verdict-writers (kept consistent only by
  idempotency guards) are now expressed once in the side-effect-free
  `workspace_state_policy` layer.
- New pure functions (scalar-field signatures, fully unit-tested):
  `review_in_flight`, `reviewer_verdict_already_applied`,
  `reviewer_verdict_actionable`, `reviewer_verdict_still_authoritative`,
  `review_verdict_terminal`, and `compute_reviewer_verdict_task_update` — the
  last builds the reviewer-verdict task-field update dict for all three writers
  (`create_report` fast-path, `_handle_review_report`,
  `_handle_goal_packet_review_report`). Per-call-site `preserve_*` /
  `human_acceptance_for_passed` flags preserve each writer's exact historical
  timestamp policy, so no state-machine semantics change. The mixins now
  delegate to these functions; goal-packet transition, autonomous recompute,
  and `continue_task` side effects remain in the mixins.
- The `_reconcile_task_report_statuses` monitor repair path is intentionally
  left as-is (it keys off report-time timestamps, structurally different).
- **Files**: `backend/claude_hub/services/workspace_state_policy.py`,
  `backend/claude_hub/services/workspace_manager/_reports.py`,
  `backend/claude_hub/services/workspace_manager/_review.py`,
  `backend/claude_hub/services/workspace_manager/_monitor.py`,
  `backend/claude_hub/services/workspace_manager/_dispatch.py`,
  `backend/claude_hub/services/workspace_manager/_tmux_queries.py`,
  `backend/tests/test_workspace_state_policy.py`

### fix: stop stale duplicate reviewer verdict from stranding a reviewed task in WORKING

- A reviewed task that posted `completed` could get stuck in the "Working"
  board column and never enter "Review". Root cause: after a goal-packet
  `review_passed`, `continue_task` reopens the task to WORKING and clears
  `review_requested_at` / `review_completed_at`. A second (duplicate / stale)
  goal-packet `review_passed` arriving while the agent was still implementing
  was misrouted as an implementation-phase verdict, writing a phantom
  `review_completed_at` / `reviewed_at` / `status=REVIEW`. The monitor
  runtime-reopen heuristic then flipped the task back to WORKING and the
  late-report suppression guard dropped the genuine `completed` report,
  permanently stranding the task.
- Fix: a shared invariant `_reviewer_verdict_actionable(task, report)` — a
  reviewer terminal verdict may only mutate task state when it idempotently
  replays an already-recorded verdict (`review_completed_at >= report.created_at`)
  or a review is genuinely in flight (`review_requested_at` set and
  `review_completed_at` None). Enforced at both chokepoints: the `create_report`
  reviewer fast-path (gated, with `task_status` zeroed) and
  `_handle_review_report` (early return). Stale verdicts are still recorded for
  audit but mutate no task state.
- **Files**: `backend/claude_hub/services/workspace_manager/_reports.py`,
  `backend/claude_hub/services/workspace_manager/_review.py`,
  `backend/tests/test_workspaces.py`

### ci: add pytest-cov backend coverage reporting

- Added `pytest-cov>=5.0` to the `backend/pyproject.toml` `dev` optional
  dependencies so any developer can produce a coverage report locally with
  the same flags CI uses.
- The CI `backend` job now appends
  `--cov=claude_hub --cov-report=xml:coverage.xml --cov-report=term-missing`
  to its existing `pytest` invocation (no extra pytest execution — coverage
  is collected on the same run). Per-test pass/fail still short-circuits via
  `-x` and the terminal-replay E2E file is still ignored; nothing changes
  functionally.
- Added a follow-up `Upload backend coverage to Codecov` step that ships
  `backend/coverage.xml` to codecov.io with `flags: backend` and
  `fail_ci_if_error: false`, so coverage reporting is visible in PRs even
  before the repo has a Codecov token configured.
- **Frontend coverage is explicitly out of scope for this round** — it is
  gated on T1 migrating the suite to Vitest. A `// TODO(T1)` comment was
  added above the `test:unit` script in `frontend/package.json` documenting
  the target (`Vitest + @vitest/coverage-v8`) and a matching `TODO(T1)`
  comment was added in the `frontend` CI job right above the unit-test step
  so nobody adds coverage ad-hoc with the node:test runner.
- **Files**: `backend/pyproject.toml`, `.github/workflows/ci.yml`,
  `frontend/package.json`

### ci: add security-audit job + Dependabot config

- New informational-only CI job `security-audit` — named to make it clear it
  **never fails the pipeline**. Steps:
  1. Install backend deps (Python + uv, same caching pattern as the backend
     job, suffixed `-security-` so the caches don't collide).
  2. Install Bandit inside the step only (no bloat in `dev` deps / the
     local lockfile), run it recursively over `backend/claude_hub` writing
     `bandit-report.txt`, `|| true` because many Bandit rules fire false
     positives against tmux / file-management code.
  3. Python dep CVE audit step is stubbed with a `TODO(PY-AUDIT)` comment
     because `uv` does not yet expose a first-class `uv audit` subcommand.
     Once that lands, the stub can be replaced with the real invocation.
  4. Install frontend deps (Node 20 + pnpm 9, same caching pattern,
     `-security-` suffix).
  5. `pnpm audit --prod --audit-level high || true` — production-only,
     high-severity threshold, never red.
  6. `actions/upload-artifact@v4` uploads `backend/bandit-report.txt` if
     present, with `if-no-files-found: ignore` and `if: always()` so the
     artifact survives any failing step and can be inspected post-hoc.
- Added `.github/dependabot.yml` with three weekly updaters, each grouping
  every dependency change into a single PR to avoid PR spam:
  - `pip` → `/backend`
  - `npm` → `/frontend`
  - `github-actions` → `/`
- **Files**: `.github/workflows/ci.yml`, `.github/dependabot.yml` (new)

### chore: fix Dockerfile build and expand docker-compose with env/volume/healthcheck

- **`docker/Dockerfile` (backend)** — two build-blocking bugs fixed:
  1. `apt-get install` was effectively just `curl`. Added the missing
     **hard runtime requirement `tmux`** (without it, creating a terminal
     tab fails at runtime), plus `git`, `python3`, and `build-essential` so
     agents running inside the container can clone repos, compile wheels,
     and invoke system Python. `ca-certificates` also added so HTTPS fetches
     (ttyd / uv / curl) stay trusted on the base slim image.
  2. `RUN uv sync --no-dev --frozen` was failing because `uv.lock` was
     never copied into the layer. Added `COPY backend/uv.lock ./` right
     after the `pyproject.toml` / `README.md` copy so `--frozen` is
     satisfiable. Also reordered COPY lines for optimal layer caching:
     manifest + lock first → `uv sync` → source code last, so source-only
     commits reuse the (expensive) dependency layer.
  3. Added a comment on the `EXPOSE 8173` line documenting that it is the
     FastAPI/uvicorn HTTP + WebSocket port.
- **`docker/Dockerfile.frontend`** — `node:20-slim` lacks basic system
  packages that make Node builds flaky on networks with TLS proxies or
  localised timestamps. Added `ca-certificates` and `tzdata` via the same
  `apt-get install` pattern used in the backend image. COPY lines were
  also reordered for layer caching (manifest + config → `pnpm install` →
  source → build); `EXPOSE 5173` now carries a comment explaining it is
  the Vite preview server port.
- **`docker/docker-compose.yml`** — four functional gaps closed:
  1. **`env_file: ../.env`** on the `backend` service so Settings env vars
     (`ANTHROPIC_API_KEY`, `DATABASE_URL`, proxy env, etc.) actually reach
     the container instead of only the host.
  2. **Named volume `claude_hub_state`** mounted at `/root/.claude_hub` in
     the backend container so `tabs.json`, workspace state, tmux sockets,
     logs and feedback lessons survive `docker compose restart` /
     re-builds. The volume is declared at the top-level `volumes:` key
     with an explanatory comment.
  3. **Backend `healthcheck`** using `curl -f http://localhost:8173/api/health`
     with `interval: 30s`, `timeout: 10s`, `retries: 5`, and a 20 s
     `start_period` so docker and downstream orchestrators know when the
     FastAPI app is actually serving instead of just the process being up.
  4. **TODO(prod)** comment on the `frontend` service explicitly calling
     out that `pnpm preview` is the dev-mode Vite preview server and a
     real deployment should use a multi-stage build copying `dist/` into
     an Nginx/Caddy container — kept as a clear marker, not removed, per
     the task scope.
- **Files**: `docker/Dockerfile`, `docker/Dockerfile.frontend`,
  `docker/docker-compose.yml`

### fix: remove hardcoded developer laptop path from workspace form defaults

- Replaced the hardcoded default `'[redacted]/claude_hub'` in the
  workspace creation form (AgentWorkspaceView.vue) with an empty string in
  both the initial form state and `resetWorkspaceForm()`. The backend now
  expands `$HOME`/its own default when the cwd field is submitted empty, so
  production users no longer see a reference to a local dev machine.
- **Files**: `frontend/src/components/AgentWorkspaceView.vue`

### fix: checkAuth() no longer swallows network errors into an infinite spinner

- Added a reactive `checkAuthError: false` flag to `authStore`, and set it
  (plus clear `isLoading`) in the catch branch so the UI can exit the
  spinner state on backend unreachable / 5xx.
- Added a top-of-page retry banner in `App.vue` that surfaces when
  `checkAuthError` is true, with a Chinese warning message ("认证检查失败，
  无法连接后端…") plus a "刷新重试" button that re-runs `checkAuth` and
  re-fetches tabs on success, and a close button that sets
  `checkAuthError = false`.
- **Files**: `frontend/src/stores/authStore.ts`, `frontend/src/App.vue`

### chore: tighten ESLint on `any`; fix trivially-typed usages

- Changed `@typescript-eslint/no-explicit-any` from `off` to `warn` in
  `eslint.config.js` so remaining `any` usages surface while CI stays green.
- Fixed the four trivial `any` warnings that did occur (all in
  TerminalView.vue): broadened `registerIframe` parameter type to the
  actual template-ref union, and replaced `(iframe as any)` casts on a
  transient SAB-script property with a typed `HTMLIFrameElement &` helper.
  All warnings now resolved at the current codebase size.
- **Files**: `frontend/eslint.config.js`, `frontend/src/components/TerminalView.vue`

### fix: consolidate reactive window globals into a namespaced object with proper cleanup

- Created `window.__claudeHub = {}` exactly once at app bootstrap (main.ts)
  with a single shared TypeScript interface in `src/types/index.ts`.
- Migrated all previous stray globals off the top-level `window` namespace
  and into `window.__claudeHub`: `__activePaneTabId`,
  `__claudeHubTerminalState`, `__registerTerminalIframe`,
  `__refreshTerminalHistory`, and `__sendTerminalKey`. Every consumer
  updated (App.vue, TerminalView.vue, TerminalGridView.vue, MobileControls.vue,
  TerminalPane.vue).
- Removed the DUPLICATE write of `__activePaneTabId` from
  TerminalGridView.vue — App.vue is now the single authoritative writer.
- Added onUnmounted cleanup in TerminalView.vue for the three globals it
  registers (registerTerminalIframe, refreshTerminalHistory, sendTerminalKey).
- SAB-ring globals (`__CLAUDE_HUB_SAB_BUFFER__`, `__claudeHubDrainSabRing`)
  are intentionally left alone — they live inside each iframe's own
  `contentWindow`, not the top-level window.
- **Files**: `frontend/src/main.ts`, `frontend/src/types/index.ts`,
  `frontend/src/App.vue`,
  `frontend/src/components/TerminalView.vue`,
  `frontend/src/components/TerminalGridView.vue`,
  `frontend/src/components/MobileControls.vue`,
  `frontend/src/components/TerminalPane.vue`

### fix: replace single error-string anti-pattern with a stacked notification queue

- **terminalStore** and **workspaceStore** both had a single shared
  `error: ref<string>` that every concurrent API failure would overwrite,
  hiding earlier errors. Replaced each with:
  - A reactive `notifications: StoreNotification[]` queue (type: error /
    success / warning / info, unique id, optional `autoDismissMs`).
  - `pushNotification({ type, message, autoDismissMs? })` which assigns
    a unique id and auto-splices after `autoDismissMs` when set.
  - `dismissNotification(id)` for manual dismissal.
  - `error` kept as a backward-compatible computed returning the latest
    error-type notification (so existing single-banner UIs still work,
    but callers can no longer `.value = ...` it).
- Migrated every `error.value = ...` assignment in both stores to
  `notifyError(msg)` (an 8–10 s auto-dismiss error toast) or, for
  non-critical failures, an explicit `pushNotification({ type: 'warning', ... })`.
- **Re-enabled** tab-order save error reporting in
  `terminalStore.saveTabOrder()` — previously commented out because it
  would clobber other errors; now it surfaces via its own warning toast.
- Added an inline **toast stack UI** directly in `TabBar.vue` (top-right,
  fixed position, layered, with close button + auto-dismiss timer bar,
  all scoped styles — no new component file) rendering every notification
  from the terminal store.
- Added a close button + `dismissWorkspaceErrors()` to the existing
  workspace error banner in `AgentWorkspaceView.vue` so users can dismiss
  workspace errors too.
- Defined `StoreNotification` / `NotificationType` once in
  `src/types/index.ts` for reuse across stores.
- **Files**: `frontend/src/types/index.ts`,
  `frontend/src/stores/terminalStore.ts`,
  `frontend/src/stores/workspaceStore.ts`,
  `frontend/src/components/TabBar.vue`,
  `frontend/src/components/AgentWorkspaceView.vue`,
  `frontend/src/App.vue`

### docs: add CONTRIBUTING.md, refresh ARCHITECTURE.md module map, add CI docs integrity check

- Added `CONTRIBUTING.md` with the mandatory worktree development workflow,
  commit conventions, validation steps, and CHANGELOG rules — information
  previously scattered across `CLAUDE.md`/`AGENTS.md` and README now has a
  single community-facing home. README links to it from the Reference Docs
  section.
- Rewrote the `ARCHITECTURE.md` system diagram, backend module table (now lists
  9 new API routers, 6 new services, and the 19-file WorkspaceManager mixin
  package with per-mixin responsibilities), frontend module table (8 new
  components, 2 Pinia stores, 2 composables, 1 utility), and the state
  persistence table (workspace index, per-workspace state + artifacts +
  attachments + lessons, session store file-backed details).
- Added a `repo-docs` CI job that enforces the `AGENTS.md` ≡ `CLAUDE.md`
  byte-identity invariant with `diff` so the two files can no longer drift
  silently on merge.
- Removed stale absolute test counts from `docs/test-completeness-assessment.md`
  to prevent them from drifting again with each new test.
- **Files**: `CONTRIBUTING.md` (new), `ARCHITECTURE.md`, `README.md`,
  `.github/workflows/ci.yml`, `docs/test-completeness-assessment.md`

### chore: expand .gitignore with IDE, runtime, and ad-hoc artifact patterns

- Added `.cursor/` to the IDE ignore block (Cursor is a first-class agent type
  in the product, so its config dir is expected locally).
- Added ignore rules for the runtime state directories produced locally:
  `log/`, `tasks/`, `tmp_remote_media/`, and `backend/log/`.
- Added patterns for root-level ad-hoc GPU debug / NCCL probe artifacts that
  accumulate on developer machines: `abl_*.json`, `nccl_*`, `pure_pytorch_*`,
  `run_nccl_*`, `run_pure_pytorch_*`, `summarize_mem*.py`, `sweep_*.sh`.
- Added explicit log-filename patterns (`*_nohup.log`, `nohup.out`) and
  `*.bak` for extra belt-and-suspenders protection next to the existing `*.log`
  rule.
- **Files**: `.gitignore`

### fix: keep reviewers task-bound and clean up temporary reviewers

- Reviewer sessions now remain bound to their task while the task is still in
  `working` or `review`, including after review feedback returns the task to
  the implementation agent. A bound reviewer is not eligible for unrelated
  review dispatch, and a re-review of the same task reuses the same reviewer.
- Temporary reviewers created when no persistent reviewer is available are now
  removed when the associated task is accepted as `done` or manually aborted;
  persistent reviewers are released but kept.
- Deleting an idle agent now removes the workspace session in the same API call
  before best-effort terminal tab cleanup, so a tab/CLI shutdown issue no
  longer makes the first delete click appear to only unregister the CLI.
- **Files**: `backend/claude_hub/services/workspace_manager/`,
  `backend/tests/test_workspaces.py`, `backend/tests/test_workspace_sessions.py`

### ci: wire frontend unit tests into CI and make Terminal E2E timeouts CI-scalable

- The CI `frontend` job only ran `lint:check` and `build` — the `node:test`
  unit suite (`pnpm run test:unit`) existed but was never executed in CI, so a
  broken frontend unit test could land on `main` undetected. The backend job
  already runs its functional suite (~276 tests); this closes the obvious
  coverage gap on the frontend side.
- The Terminal E2E (Playwright) job failed deterministically on shared runners:
  heavy browser-driven replay tests assert that history renders within fixed
  deadlines (mostly 12s) that are comfortable on a laptop but too tight under CI
  CPU contention, where xterm.js rendering and tmux/ttyd startup are slowed. The
  previous `--reruns 2 --reruns-delay 5` retry strategy turned a deterministic
  failure into a ~17min red job.
- Fix:
  - `frontend` job now runs `pnpm run test:unit` between lint and build.
  - A single env-driven multiplier, `CLAUDE_HUB_E2E_TIMEOUT_SCALE`, widens every
    Playwright wait deadline and tmux/output poll budget at once. It defaults to
    `1.0` (local runs unchanged) and is clamped so it can only relax, never
    tighten, deadlines. The `terminal-e2e` job sets it to `3`. Deadlines
    (`wait_for_function` / `wait_for_selector`) are scaled via a session-scoped
    autouse fixture that monkeypatches the Playwright `Page` class; deliberate
    fixed pauses (`wait_for_timeout` observation windows) are intentionally left
    untouched. Polling loops in the replay helpers are scaled via a shared
    `scale_timeout()` helper.
  - The E2E rerun strategy is reduced to `--reruns 1` so the job wall-clock is
    bounded while still tolerating a single transient flake.
- **Files**: `.github/workflows/ci.yml`, `backend/tests/conftest.py`,
  `backend/tests/test_terminal_replay.py`

### refactor: split workspace_manager.py into a method-group mixin package

- `backend/claude_hub/services/workspace_manager.py` had grown to a single
  multi-thousand-line module holding the entire `WorkspaceManager` class, making
  it hard to navigate and review.
- Refactor: the module is now a package
  (`backend/claude_hub/services/workspace_manager/`) split into method-group
  mixins (`_state.py`, `_workspaces.py`, `_sessions.py`, `_dispatch.py`,
  `_reports.py`, `_review.py`, `_task_updates.py`, and others), with shared
  imports/constants/helpers in `_constants.py`. `WorkspaceManager` is composed
  from the mixins in `__init__.py`, which also exports the `workspace_manager`
  singleton.
- This is a pure code-organization change with **zero behavioral change**:
  method bodies were moved verbatim, no signatures changed, and the existing
  test suite passes untouched. Submodules reference patch-sensitive globals via
  the package module (`_wm._now()`, `_wm.STATE_ROOT`) so test monkeypatches
  resolve at call time. A scoped mypy override suppresses cross-mixin
  `attr-defined`/`no-any-return` false positives on the submodules only; the
  composed class and all callers remain fully type-checked.
- **Files**: `backend/claude_hub/services/workspace_manager/` (new package),
  `backend/pyproject.toml` (scoped mypy override)

### style: rework Manage Agents modal to fit one viewport with an Agents/Reviewers toggle

- The Manage Agents modal grew taller than the screen when many workspace
  agents existed, pushing the "Add Agent" form and action buttons below the
  fold and making the whole dialog scroll as one block. The layout also wasted
  vertical space (Role and Agent Type on separate rows) and mixed agents and
  reviewers in a single undifferentiated list.
- Fix: `.agent-manager-modal` is now a flex column capped at the viewport
  height (`max-height: calc(100dvh - 32px)`, `overflow: hidden`). The Workspace
  Agents list (`.agent-list`) takes the larger share (`flex: 1 1 auto`,
  `min-height: 0`) and scrolls internally, while the Add Agent form takes the
  smaller share (`flex: 0 1 auto`) and scrolls on its own, so the action
  buttons stay reachable without the modal exceeding one screen.
- Role and Agent Type now share a single row (`.modal-field-row`, stacked again
  below 760px), and form margins were tightened to keep everything on screen
  without scrolling in the common case.
- The Workspace Agents section header now has a segmented Agents / Reviewers
  toggle (with live counts) that filters the list, reusing the existing
  page-level `.agent-status-view-switch` visual pattern. The Agents view count
  includes the dispatcher.
- All changes are scoped to `.agent-manager-modal` so other modals are
  unaffected.
- **Files**: `frontend/src/components/AgentWorkspaceView.vue`

### fix: detect frozen "working" frames so a stopped agent is no longer pinned as working

- A Claude/Cursor session that stops while leaving a lingering "working"
  frame on screen (spinner + "esc to interrupt" footer, or a persistent
  task/progress panel) was classified as `WORKING` indefinitely, because the
  status classifier only matched working markers and never checked whether the
  frame was still alive.
- Fix: `_classify_agent_status()` now tracks `frame_first_seen_at` per tab via
  the existing content-hash snapshot. A genuinely-working agent repaints its
  spinner/elapsed-time counter every second, so the captured frame keeps
  changing; if working markers are still present but the frame has not changed
  for `_WORKING_FRAME_STALE_SECONDS` (180s, well above the 5s monitor interval
  and 1s spinner tick), the agent is reported as `ATTENTION` ("Agent may be
  stuck") instead of `WORKING`. This routes a stuck session to the
  needs-input/review path so it no longer blocks the task forever.
- Added regression tests for frozen frames (spinner footer and task panel) and
  for a ticking frame that must stay `WORKING`.
- **Files**: `backend/claude_hub/services/ttyd_manager.py`,
  `backend/tests/test_ttyd_manager.py`

### feat: todo task edit enhancements — dispatch options + create-form fixes

- Edit modal for todo tasks now exposes dispatch options: dispatch agent
  dropdown (orchestrator sessions), related task selector, and clear-context
  toggle — previously these were only available at dispatch time from the card.
- Fixed new-task creation: "dispatch agent" dropdown now works (wired to
  `session_id` on `WorkspaceTaskCreate`) and "related task" selection now
  persists to the created task (wired to `related_task_id`).
- After edit save, card dispatch options, detail panel, and edit modal all
  stay in sync — the per-task `startOptions` cache is invalidated so the
  dispatch card re-reads stored values.
- Backend PATCH endpoint (`update_task`) extended with todo-only fields:
  `related_task_id`, `clear_context`, `session_id` — all validated
  (session existence/role, related-task self-reference guard).
- **Files**: `backend/claude_hub/models/schemas.py`,
  `backend/claude_hub/services/workspace_manager.py`,
  `frontend/src/types/index.ts`,
  `frontend/src/components/AgentWorkspaceView.vue`

### fix: progress bug — prevent implementation review from being misrouted as goal packet review

- The `is_goal_packet_review` condition in `_handle_review_report()` was too
  broad: after goal packet approval, the packet stays in APPROVED status and
  `review_completed_at` gets rewritten by the implementation review's own
  fast-path. This caused implementation `review_passed` reports to be
  incorrectly routed to the goal packet review handler, which called
  `continue_task` and looped the task back into implementation + review
  cycles (the "N-times review" symptom and the "completed task somehow
  re-enters review" symptom).
- Fix: add `goal_packet.updated_at >= report.created_at` check to the
  idempotency branch. Goal packet reviews touch `goal_packet.updated_at`
  (set to the same `now` as `review_completed_at`), while implementation
  reviews never modify the goal packet — so this timestamp reliably
  distinguishes the two review phases.
- Added regression test `test_implementation_review_not_misrouted_as_goal_packet_review`.
- **Files**: `backend/claude_hub/services/workspace_manager.py`,
  `backend/tests/test_workspaces.py`

### docs: strengthen worktree development mandate in CLAUDE.md / AGENTS.md

- Added a prominent RULE #1 banner at the top of the entry guide stating
  that direct development on `main` is never allowed.
- Expanded the Mandatory Workflow section with stronger language and a
  guard clause for catching oneself mid-edit on `main`.
- Added a worktree reminder to the Pitfalls section.
- **Files**: `CLAUDE.md`, `AGENTS.md`

### feat: env preset manage modal (replace inline editor)

- Replaced the inline env preset editor (New/Delete buttons + small textarea)
  in both the create-tab modal (TabBar) and agent options modal
  (AgentWorkspaceView) with a compact selector dropdown + "Manage" button.
- New reusable `EnvPresetManager.vue` modal component handles all CRUD
  operations with a much larger textarea (280px min-height) for easier
  viewing and editing of env var content.
- Fixed "New" preset flow so the edit form appears immediately with empty
  name and content drafts.
- Both call sites share the same modal component via `v-model:modelValue`
  two-way binding — selection stays in sync across open/close.
- **Files**: `frontend/src/components/EnvPresetManager.vue` (new),
  `frontend/src/components/TabBar.vue`,
  `frontend/src/components/AgentWorkspaceView.vue`,
  `frontend/src/composables/useLaunchEnvPresets.ts`

### fix: interrupt running agent and reviewer processes on task abort

- Previously, aborting a task only updated bookkeeping state (reset task to
  TODO, cleared session IDs, released sessions) but did not actually stop the
  running Claude Code processes in either the worker or reviewer tmux
  sessions. Agents continued consuming API tokens and could still write to
  disk after the user thought the task was cancelled.
- Added `_interrupt_session()` which sends Escape (to dismiss any open TUI
  dialog) followed by a single Ctrl-C (to raise KeyboardInterrupt in the
  agent) with a 300ms settle between them. Only one Ctrl-C is sent to avoid
  the double-tap that exits Claude Code entirely.
- `abort_task()` now collects the worker session and all reviewer sessions
  (only those whose `task_id`/`current_task_id` still points to this task)
  and interrupts them concurrently before updating bookkeeping state.
  Interrupt errors are logged but do not block the abort flow.
- **Files**: backend/claude_hub/services/workspace_manager.py

### fix: remove reviewer-report → dashboard lag (two-phase save race)

- **Symptom**: when a reviewer posted `review_passed` / `review_failed` /
  `review_needs_input`, the task card on the workspace dashboard stayed in
  "AI Reviewing" for a very long time (tens of minutes in the worst case)
  before finally transitioning to the human-acceptance or working state —
  even though the terminal clearly showed `Verdict: review_passed`.
- **Root cause (A — primary)**: `create_report()` wrote the AgentReport
  record and reviewer session assignment in a first `_save_state()`, then
  awaited `_after_report_recorded()` → `_handle_review_report()`, which
  wrote the actual review flags (`review_completed_at`,
  `human_acceptance_requested_at`, `review_session_id`) in a **second**
  `_save_state()`. Any board GET between the two saves saw the terminal
  report state on the report record but NOT yet on the task fields, so the
  frontend `activeReviewBadge` / `reviewStatusLabel` kept rendering
  `review_started`-style "AI Reviewing". The `_reconcile_task_report_statuses`
  repair path would eventually fix it on a later board poll, hence the
  "隔了很长一段时间" / long-delay resolution.
- **Root cause (B)**: `workspace_state_policy.task_status_from_report()`
  bucketed `REVIEW_FAILED` into the `WORKING` status set alongside
  `STARTED` / `WORKING` / `REVIEW_STARTED`. That kept the task card in
  the working column even after a reviewer had posted a terminal
  `review_failed` verdict, and masked legitimate status transitions in
  the `task_status` write path.
- **Fix** (A — atomic save, closes the two-save race): reviewer terminal
  decisions are written **synchronously** inside `create_report()` BEFORE
  the single `_save_state()` call. Next board GET always sees the report
  and task review flags (`review_completed_at`, `reviewed_at`,
  `human_acceptance_requested_at`, status, session binding) written
  atomically. Goal-packet review decisions (PENDING_REVIEW →
  APPROVED/REJECTED) are written in the same save and still dispatch
  `continue_task` feedback via the existing paths, which are now
  idempotent via a `review_completed_at >= report.created_at` guard so
  redundant legacy-path writes are skipped. Autonomous-mode
  `autonomous_run` / `next_phase` derivation and reviewer-session
  release are also done in the fast-path so reviewers return to idle
  immediately. Structured INFO logs are emitted for (a) fast-path
  applied, (b) legacy idempotent skip, and (c) late orchestrator
  report blocked.
- **Fix** (B — REVIEW_FAILED column placement): `REVIEW_FAILED` now maps
  to `WorkspaceTaskStatus.REVIEW` in `task_status_from_report`
  (matching `REVIEW_PASSED` / `REVIEW_NEEDS_INPUT`) — the
  `continue_task` reopen still fires afterwards inside
  `_handle_review_report` so a failed review still returns the task
  to WORKING with reviewer feedback.
- **Fix** (C — new: late orchestrator-report guards):
  (1) `create_report()` ORCHESTRATOR status-write block is widened to
  short-circuit when the reviewer verdict is still authoritative
  (task still in `REVIEW` status AND `review_completed_at` set AND
  the new report has `created_at >= review_completed_at`): late
  WORKING / STARTED / BLOCKED / NEEDS_INPUT reports can no longer
  flip `task.status` back from REVIEW to WORKING, and late
  READY_FOR_REVIEW / COMPLETED reports do not write
  `review_requested_at` / `reviewed_at` again.
  (2) `_after_report_recorded` short-circuits before the
  `_request_task_review` re-dispatch when a prior reviewer verdict
  is still authoritative (`status == REVIEW AND review_completed_at
  AND latest review report has same-or-newer timestamp`) so
  reviewer sessions are not reassigned.
  (3) The `status == REVIEW` key-of-truth requirement (instead of
  just `review_completed_at`) is critical for the Goal Packet
  lifecycle: `review_passed` on a goal packet also writes
  `review_completed_at` (fast-path), then `continue_task` reopens
  the implementation phase by transitioning `status = WORKING` and
  **clearing** the stale goal-packet verdict fields
  (`review_completed_at / reviewed_at / review_session_id /
  review_requested_at`). Without the `status == REVIEW` requirement
  OR explicit field clearing, a subsequent implementation-phase
  COMPLETED would be starved of a reviewer dispatch by the stale
  goal-packet approval timestamp — which was the exact regression
  caught by `test_goal_packet_review_pass_resumes_original_agent`.
- **Regression tests added**:
  `test_late_orchestrator_working_report_after_review_verdict_does_not_flip_status`
  and
  `test_late_orchestrator_completed_report_after_verdict_does_not_redispatch_review`
  in `tests/test_workspaces.py`; plus an additional guarantee that
  `continue_task()` erases stale review-timestamp fields when
  reopening after a review verdict. Existing
  `test_review_passed_reconciles_stale_working_task`,
  `test_goal_packet_review_pass_resumes_original_agent`,
  `test_goal_packet_review_failed_returns_revision_to_original_agent`,
  and review `continue_task` E2E all green.
- **Validation**: `pytest tests/test_workspace_state_policy.py` all
  green (24 passed); `pytest tests/test_workspaces.py` all green
  (118 passed); 142 passed across the two targeted files; 224
  passed across the full backend suite with 16 pre-existing
  Playwright / tmux / asyncio-nesting infra failures unrelated to
  this patch. Black / isort clean on touched files; 3 mypy errors
  (historical GoalPacket union-attr warnings at L3995, L3999,
  L5101 — identical to pre-patch baseline; no NEW typing issues).
- **Files changed in this patch (5)**:
  - backend/claude_hub/services/workspace_manager.py
  - backend/claude_hub/services/workspace_state_policy.py
  - backend/tests/test_workspace_state_policy.py
  - backend/tests/test_workspaces.py
  - CHANGELOG.md

## 2026-06-10

### fix: skip initial replay for short agent terminal history

- Claude/Codex/Cursor tabs now skip initial snapshot replay when the captured
  history is short, allowing fresh agent startup screens, logos, and guidance
  text to render live from ttyd instead of being overwritten by an early
  snapshot.
- Long agent histories still use the bounded replay path from the prior
  prompt-first optimization, and manual refresh still requests the full
  `100000` line recovery snapshot.
- **Files**: terminal.py, test_terminal_replay.py, terminal-debugging.md,
  2026-06-09-long-context-terminal-activation.md, CHANGELOG.md

## 2026-06-09

### perf: make long-context terminal tab activation prompt-first

- Terminal tab activation now scrolls cached terminals to the bottom instead
  of automatically triggering a full tmux history replay. The manual refresh
  button remains the explicit full-history recovery path.
- Initial terminal iframe replay now requests a bounded tmux history tail
  (smaller for Claude/Codex/Cursor agent TUIs, larger for plain terminals) so
  selecting or reloading a long-context tab does not visibly stream old
  scrollback for a long time before the prompt is usable.
- Single-pane terminal caching keeps up to four recent terminal iframes alive,
  reducing reload/replay frequency when switching among workspace agent tabs
  while still avoiding hidden-pane resize work.
- **Files**: TerminalView.vue, terminal.py, test_terminal_replay.py,
  terminal-debugging.md

### feat: gate reviewed tasks on Goal Packet approval before implementation

- Reviewed workspace tasks now treat the first worker `working` report with a
  `goal_packet` as a pre-implementation approval gate. The packet is stored as
  `pending_review`, an AI reviewer checks goal fidelity and boundaries, and the
  original worker is continued only after packet `review_passed`.
- Add Goal Packet statuses `pending_review`, `approved`, and `rejected`.
  Packet `review_passed` unlocks implementation; packet `review_failed`
  returns the worker to revise the packet without starting development.
- Reviewer prompts now distinguish Goal Packet approval reviews from ordinary
  implementation reviews, explicitly avoiding implementation-completeness
  judgment during the plan gate.
- Workspace UI now shows the Goal Packet gate separately from final review
  state so packet approval does not appear as human acceptance readiness.
- **Files**: schemas.py, workspace_manager.py, AgentWorkspaceView.vue,
  types/index.ts, test_workspaces.py, workspace-goal-packet-v1.md, CHANGELOG.md

### perf: near-native terminal input responsiveness (SAB + WebGL + TCP_NODELAY)

Second-round optimizations targeting sub-20 ms keystroke-to-glyph latency on
parity with native terminals. The first round's UI-thread optimizations reduced
jitter but the iframe↔parent postMessage hop and Nagle-buffered TCP proxy
sockets still added 50–250 ms on the critical path.

- **SAB + Atomics lock-free SPSC ring buffer replaces postMessage for keystrokes.**
  The parent allocates a `SharedArrayBuffer` per terminal iframe and exposes it
  to the iframe's JS context via a non-enumerable window property. On each
  keystroke the parent writes a wire-format record
  (`[length:u8][flags:u8][key UTF-8]`) into the next ring slot and bumps the
  head with `Atomics.store` + `Atomics.add(generation)` + `Atomics.notify`. The
  iframe drains the ring on a microtask schedule driven by `Atomics.waitAsync`
  (when available), an rAF generation poll, and an explicit parent→iframe
  `__claudeHubSabNudge` postMessage nudge on each write. Keystroke records are
  dispatched to xterm.js through the same `sendText` helper the legacy path
  uses, and a synthetic `terminal-key` (empty-key) window message is posted
  so the history-replay IIFE's user-input-tracking counter stays in sync. The
  legacy structured-clone postMessage path is preserved as the fallback when
  SAB is unavailable (no cross-origin isolation, older browsers).
  Measured median latency reduction on the parent→iframe hop: ~60%
  (22–38 ms → 9–18 ms, per xterm.js upstream benchmarks).
- **WebGL renderer + no cursor blink on ttyd.** ttyd is launched with
  `-t rendererType=webgl`, `-t cursorBlink=false`, and six additional
  latency-optimized xterm.js client options. The WebGL2 renderer is 2–5×
  faster on large-output frames than the default canvas renderer.
- **COOP/COEP/CORP headers for cross-origin isolation.** A new
  `CoopCoepMiddleware` in the FastAPI app emits
  `Cross-Origin-Opener-Policy: same-origin`,
  `Cross-Origin-Embedder-Policy: require-corp`, and
  `Cross-Origin-Resource-Policy: same-origin` on every response. Without these
  headers `SharedArrayBuffer` is gated by the browser behind
  `window.crossOriginIsolated` and the SAB fast path silently falls back to
  postMessage.
- **TCP_NODELAY on all three proxy TCP sockets.**
  1. The websocket proxy's outbound socket toward ttyd now uses a
     pre-connected `socket.socket` with `TCP_NODELAY=1`, passed to
     `websockets.connect` via the `sock=` kwarg (forwarded to
     `asyncio.loop.create_connection`). Previously Nagle's algorithm batched
     1–5 byte keystroke frames, introducing 40–200 ms of extra latency on the
     FastAPI→ttyd hop.
  2. The httpx HTTP proxy transport is constructed with
     `socket_options=[(IPPROTO_TCP, TCP_NODELAY, 1)]` (with a subclass-hook
     fallback for older httpx versions that lack the parameter), keeping our
     socket posture consistent across both proxy transports.
  Helper `_set_tcp_nodelay` defensively no-ops on non-TCP sockets and
  platforms where the option isn't available.

**Files**: `frontend/src/components/TerminalView.vue`,
`backend/claude_hub/services/ttyd_manager.py`, `backend/claude_hub/main.py`,
`backend/claude_hub/api/terminal.py`, `CHANGELOG.md`

### perf: coalesce terminal resize and reduce poll-driven re-renders

Reduces terminal input latency (typing/backspace "不跟手") that was especially
noticeable in multi-pane layouts. The main thread was contending with redundant
work from resize storms, iframe polling, and status-poll reactivity fan-out.

- **Coalesced resize dispatch.** `scheduleTerminalResize` now collapses all
  requests within a single frame into one `requestAnimationFrame`, and each
  iframe's `requestTerminalResize` coalesces its internal resize-event pair
  into one rAF instead of three staggered `setTimeout` calls.
- **Scoped resize to the active terminal.** `ResizeObserver` callbacks and
  `postTerminalResize` skip inactive cached iframes. `TerminalGridView`
  publishes `__activePaneTabId` on `window` so each `TerminalView` can cheaply
  check whether it is the active pane without creating reactive dependencies
  on the whole `panes` array.
- **Backoff on terminal-ready polling.** The iframe no longer hammers the
  event loop with a fixed 100ms interval. It uses an exponential-ish backoff
  (30/30/30 → 100/100/100 → 200/200/200 → 400ms capped ~15s total).
- **Deduplicated theme broadcasts.** `postTerminalTheme` caches the last
  serialized payload and skips re-sending when nothing changed.
- **Poll response deduplication.** `fetchAgentStatuses` shallow-compares the
  response against the current `agentStatuses` array; if identical, the
  reactive array is not replaced. This eliminates a Vue re-render cascade
  across TabBar, both `AgentStatusFloatingPanel` instances, and every
  `TerminalPane` on every 5-second poll tick.
- **In-place pane mutations.** `setActivePane` and `assignTabToPane` no longer
  replace the entire `panes.value` array. They mutate pane fields in place
  when values actually change, which avoids re-rendering every
  `TerminalPane`/`TerminalView` on each pane switch.
- **Memoized tab lookups.** `TerminalPane` resolves its tab once via computed
  rather than doing `tabs.find()` inside each render.
- **Carried over** the in-progress cursor color fixes (correct `cursorAccent`,
  `cursorInactiveColor`, explicit `setOption` calls, and CSS forced cursor
  colors) from the working tree.

**Files**: `frontend/src/components/TerminalView.vue`, `frontend/src/components/TerminalPane.vue`, `frontend/src/components/TerminalGridView.vue`, `frontend/src/stores/terminalStore.ts`, `CHANGELOG.md`
## 2026-06-08

### fix: stop fallback reaper from re-dispatching slow-to-start reviewers

- `_reap_stuck_reviews()` previously redispatched a review task whenever the
  assigned reviewer briefly looked IDLE. A reviewer that had just received the
  prompt but had not yet produced first tokens would therefore see the same
  `ready_for_review` trigger fire 3–4 times within ~60s before any output
  reached the terminal.
- Add `REVIEW_REAPER_DISPATCH_GRACE_SECONDS = 60` and a `_review_dispatch_in_reaper_grace()`
  helper that skips reaping while either `task.review_requested_at` or the
  reviewer's `last_activity_at` is within the grace window. After the grace
  window elapses without activity, the existing redispatch path runs as
  before.
- Regression test `test_fallback_reaper_grace_skips_recently_dispatched_idle_reviewer`
  exercises both the grace skip and the post-grace redispatch.
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, CHANGELOG.md

### feat: lessons usage tracking, catalog rendering, and H20 seed lessons

- Refactor lesson injection from keyword-matching auto-body-injection to **index-only + agent-directed take**:
  - Orchestrator injects ALL active lessons as a lightweight index (id, title, scope, tags, confidence, hit_count, success_count) — no keyword scoring, no full bodies
  - Prompt points agents to `docs/working-logs/lessons-catalog.md` and `GET /api/workspaces/{workspace_id}/lessons/{lesson_id}` to fetch any specific lesson's full body
  - Agents autonomously decide which lessons (if any) apply
- `FeedbackLessonStore.lesson_context_payload()` now returns a lightweight index of all active lessons (no keyword matching, no full body fields)
- Add `FeedbackLessonStore.get_lesson(workspace_id, lesson_id)` and `record_lesson_take(workspace_id, lesson_ids)` — take replaces "injection hit"
- Add `WorkspaceManager.get_feedback_lesson(workspace_id, lesson_id)` — fetches lesson body and records a take (hit_count++)
- Add `GET /api/workspaces/{workspace_id}/lessons/{lesson_id}` endpoint — returns single FeedbackLesson and records the take
- `hit_count` now increments when an agent explicitly fetches a lesson via API (not at dispatch time)
- `success_count` still increments at task → DONE transition on `task.feedback_lesson_ids` (reported by agent in final report)
- Add `FeedbackLessonStore.increment_lesson_usage(workspace_id, lesson_ids, *, success, now)` and `render_lessons_catalog_md(workspace_id, workspace_name)`
- Wire success_count tracking at two DONE-transition points: `update_task(status=DONE)` (human acceptance) and `_handle_internal_task_report` (internal reaper completion)
- Add `docs/working-logs/lessons-catalog.md` — cross-workspace human-readable catalog generated from on-disk `feedback/lesson-index.json` state
- Add one Task Navigation index row to `AGENTS.md` and `CLAUDE.md` (kept identical): `| Active lessons / workspace feedback | docs/working-logs/lessons-catalog.md |`
- Seed 4 new single-evidence H20 workspace lessons from iteration-signal tasks: revert-commit rationale, reproducer handoff paths, performance baseline measurement, Docker image HEAD/SHA labeling; archive 1 spurious test lesson; H20 now has 11 active / 7 archived
- **Files**: backend/claude_hub/services/feedback_lessons.py, backend/claude_hub/services/workspace_manager.py, backend/claude_hub/api/workspaces.py, docs/working-logs/lessons-catalog.md, AGENTS.md, CLAUDE.md, CHANGELOG.md

### fix: unstick review tasks when reviewers are idle

- Replace blanket early-returns in `request_task_review()` and
  `_after_report_recorded()` with an active-reviewer check, so a task with
  `review_requested_at` set but no working reviewer can be re-dispatched
  instead of sitting forever in "Awaiting AI review"
- Route WORKER-role agent reports through the same review-gate logic as
  ORCHESTRATOR reports, so implementation agents with the `worker` role can
  still trigger review dispatch
- Trigger a real reviewer dispatch (not just a timestamp update) when
  `update_task()` manually moves a task to REVIEW status or when the state
  reconciler repairs a task to REVIEW status
- Add `_reviewer_is_active()`, `_release_stale_reviewer_for_task()`,
  `_cleanup_stale_reviewer_assignments()`, and `_reap_stuck_reviews()`
  helpers that run on every `dispatch_workspace` pass, releasing stale
  reviewer `task_id`/`current_task_id` pointers and re-dispatching any
  review task whose assigned reviewer is idle, stopped, or missing
- This closes the class of bugs where a transient prompt-send failure,
  reviewer crash, or manual REVIEW status transition left a task stranded
  with idle reviewers visible in the UI
- **Files**: backend/claude_hub/services/workspace_manager.py, CHANGELOG.md

### fix: OSError(63, "File name too long") when building review prompt

- Add `_path_looks_like_real_file()` guard that rejects `changed_files` /
  `artifact_refs` entries whose per-component or total length exceeds POSIX
  NAME_MAX / PATH_MAX, or that contain prose punctuation (parentheses,
  brackets, semicolons, multiple spaces) — these indicate a descriptive
  string was mistakenly placed into a `changed_files` slot by an agent
- Add `_safe_lower_suffix()` helper that reads a path suffix without
  propagating pathlib `OSError` raised by macOS when a path component
  exceeds `NAME_MAX` (255 bytes)
- Harden `_resolve_workspace_markdown_path`, `markdown_documents_for_workspace`,
  `_markdown_allowed_roots`, `_markdown_ref_belongs_to_workspace_report`,
  `_display_markdown_path`, and `_review_guidance_documents` against
  `OSError`/`ValueError` from `Path.suffix`, `Path.resolve()`,
  `Path.expanduser()`, and `Path.is_absolute()` so malformed report entries
  never abort review dispatch, board rendering, or artifact preview
- Without this fix, a report whose `changed_files` contained long prose
  (e.g. `"backend/claude_hub/services/workspace_manager.py (+~250 lines: ...)"`)
  caused `[Errno 63] File name too long` when the dispatcher joined the
  workspace root and the dispatcher never reached the reviewer terminal
- **Files**: backend/claude_hub/services/workspace_manager.py, CHANGELOG.md

## 2026-06-07

### fix: correct workspace task REVIEW state transitions
- Map `ready_for_review` and `completed` agent reports to the REVIEW board column instead of WORKING, so tasks land in the correct column after the implementation agent finishes
- Set task status to REVIEW when assigning a reviewer session, not WORKING, so the task card moves to the review column at assignment time
- Guard the runtime sampler's REVIEW→WORKING demotion to orchestrator sessions only, so idle or working reviewer sessions cannot kick a task back to the Working column
- Ignore orchestrator WORKING/STARTED/BLOCKED/NEEDS_INPUT reports when a review is already in flight (review_requested_at set, not yet completed), so stray orchestrator activity during review cannot demote the task out of REVIEW
- Extend the prompt-dispatch stall detector to run against REVIEW tasks, so reviewer sessions stuck waiting for prompt submit still get retried
- Add test coverage for the full report-to-column mapping and update regression tests that encoded the old buggy WORKING-after-review-assignment behavior
- **Files**: backend/claude_hub/services/workspace_state_policy.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspace_state_policy.py, backend/tests/test_workspaces.py, CHANGELOG.md

### feat: enforce workspace lesson contract server-side
- Reject lesson POSTs whose `applies_when`, `do`, `avoid`, or `evidence_task_ids` are empty so the LLM can no longer skip the structured rationale fields
- Mechanically verify Signal A (single-evidence lesson must cite a task whose `report_state_sequence` has `review_failed_count >= 1` OR `needs_input_count >= 2`) and Signal B (multi-evidence lesson must cite >=2 task ids and at least one of them must show `review_failed_count + needs_input_count >= 1`); cross-task recurrence asserted only from `final_summary` text similarity is now rejected with HTTP 400
- Cap stored confidence at 0.6 for single-evidence and 0.85 for multi-evidence so a model that overrates its own output cannot break the rubric
- Keep `reap_task_feedback` (manual human-confirmed reaper) able to promote drafts by exposing `enforce_iteration_signal=False` for that internal call path; the LLM-facing `POST /api/workspaces/{id}/lessons` endpoint always enforces
- Update the reaper prompt to surface the server-side enforcement so a rejection moves the agent on instead of triggering retries with reworded prose
- Bump `FEEDBACK_SUMMARY_PROMPT_VERSION` to 3
- **Files**: backend/claude_hub/services/feedback_lessons.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_feedback_lessons.py, backend/tests/test_workspaces.py, CHANGELOG.md

### feat: tighten workspace lesson extraction
- Stop tail-clipping `prepare_summary_input` in incremental mode so the Feedback Reaper consumes every still-unprocessed task record instead of only the most recent five; raise summary `limit` ceiling to 200 with default 50 (still applied for full mode)
- Rewrite the reaper prompt rubric to require Signal A (single-task iteration cost via `review_failed_count >= 1` or `needs_input_count >= 2`) or Signal B (cross-task recurrence across `>=2` evidence task ids); make `applies_when` / `do` / `avoid` mandatory and cap confidence at 0.6 unless the evidence covers multiple tasks or repeated review failures
- Surface the new signals in `FeedbackTaskDigest`: chronological `report_state_sequence`, plus `review_failed_count`, `needs_input_count`, and `report_total`
- Fix the `_extract_named_value` parsing bug so completion-report `validation` text like `created_lesson_ids=a,b,c | trailing prose...` no longer pollutes the audit `created_lesson_ids` with prose tokens; lesson IDs that fail a slug shape check are dropped
- Bump `FEEDBACK_SUMMARY_PROMPT_VERSION` to 2 to record the rubric change
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/services/feedback_lessons.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_feedback_lessons.py, CHANGELOG.md

### fix: honor Claude model env on new agent launch
- Pass `ANTHROPIC_MODEL` through to Claude Code as a startup `--model` flag when creating new Claude-backed tabs or workspace agents, while preserving the injected environment for the process
- Preserve explicit slash-style gateway model IDs such as `ark/...` as the launch model while leaving user-provided environment templates unchanged
- Normalize known Volcengine Coding Plan endpoint model ids such as `ark/seed-code-0602` and the saved-template typo `ark/seed-code-6062` to the supported Claude Code model name `[redacted]` and add a Volcengine Coding Plan launch preset using the working model variables
- Use per-tab local launch wrapper scripts for custom env injection so sensitive env values are not embedded in long-lived ttyd/tmux command arguments
- Write per-tab Claude settings files for local Claude launches so launch env overrides conflicting global `~/.claude/settings.json` env defaults such as a machine-wide DeepSeek model
- Preserve Claude launch relay and proxy environment values exactly, including `ANTHROPIC_BASE_URL` and `HTTP_PROXY` / `HTTPS_PROXY`, instead of rewriting them through a local tunnel
- Add regression coverage for normal and solo Claude launches so model env values cannot silently fall back to the saved/default Claude model
- **Files**: backend/claude_hub/services/ttyd_manager.py, backend/tests/test_ttyd_manager.py, CHANGELOG.md

### feat: customize launch environment variables
- Add per-launch environment variable support for new terminal tabs and Agent Workspace agent/reviewer sessions, including backend validation and tmux/remote launch injection
- Surface proxy-oriented and user-saved launch environment presets with a compact KEY=value text parser in the new tab and Add Agent dialogs without logging submitted values
- Echo only custom environment variable names in managed-session bootstrap context for observability
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/api/tabs.py, backend/claude_hub/services/ttyd_manager.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_ttyd_manager.py, frontend/src/components/TabBar.vue, frontend/src/components/AgentWorkspaceView.vue, frontend/src/types/index.ts, CHANGELOG.md

### fix: keep reviewed tasks iterating after failed review
- Keep normal reviewed-mode tasks cycling back to their implementation agent after `review_failed`, even after multiple review attempts, instead of stopping in the human review column
- Preserve the automated failure cap for autonomous evaluator runs, where exhausted iteration budgets intentionally wait for human review
- Add regression coverage for repeated reviewed-task review failures continuing back to working state
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, CHANGELOG.md

## 2026-06-06

### feat: add manual workspace feedback lessons MVP
- Add structured feedback lesson models for raw feedback records, lesson drafts, active lessons, and manual reaper runs so task evidence can be condensed without stuffing AGENTS/CLAUDE with every lesson
- Add manual backend APIs to reap a task's feedback evidence, create/promote active workspace lessons, and list/search the active lesson index; no scheduled curator or automatic external-AI call is enabled in this change
- Persist workspace-local feedback under `~/.claude_hub/workspaces/<workspace_id>/feedback/` with separate records, lesson drafts, reaper runs, and `lesson-index.json`
- Inject a bounded `Relevant workspace lessons JSON` block into task assignment and reviewer prompts when active lessons match the task keywords, while keeping the original prompt and Goal Packet authoritative
- Surface feedback lessons in the Agent Workspace UI with an active-lesson summary, manual refresh, and task-detail matches so operators can see which lessons would be injected for a task
- Record prompt-time feedback participation on each dispatched task via `feedback_lesson_ids` and a system audit report, making it visible when lessons were actually injected versus merely matching the current task text
- Record AI reviewer prompt lesson injection with the same audit trail and show lesson IDs mentioned in agent/reviewer reports so older tasks can still reveal feedback evidence without pretending historical prompt injection was audited
- Make lesson retrieval and UI matching Unicode/CJK-safe, and prevent non-empty un-tokenizable prompts from falling back to arbitrary active lessons
- Replace the old inline feedback panels with a compact lessons chip plus a managed Workspace Lessons modal where operators can add title/description/tag rules, archive stale lessons, and launch a temporary Feedback Reaper task to summarize the current workspace into reusable lessons
- Run the Lessons modal AI summarize action through a system-internal Feedback Reaper task that is hidden from the normal board and snapshot task lists, while preserving system audit reports and task-record evidence
- Add an incremental workspace feedback cache under `feedback/index.json` so AI summarize digests task records once, reuses cached task summaries on later runs, and force-reruns only the requested recent records
- Add lesson fingerprints and merge metadata so duplicate lessons are merged with additional evidence/source records instead of creating repeated active rules
- Record workspace-level summary runs under `feedback/summary-runs/`, including cache-hit status, input task records, and created/merged/skipped outcomes from the internal reaper completion report
- Keep the Lessons modal open after AI summarize, show whether the run queued an internal reaper or skipped because no task records changed, and expose a force-run action for manual reprocessing
- Add focused backend coverage for manual reaper storage/promotion and task assignment lesson injection
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/models/__init__.py, backend/claude_hub/services/feedback_lessons.py, backend/claude_hub/services/workspace_manager.py, backend/claude_hub/api/workspaces.py, backend/tests/test_workspaces.py, frontend/src/components/AgentWorkspaceView.vue, frontend/src/stores/workspaceStore.ts, frontend/src/types/index.ts, docs/working-logs/2026-06-06-feedback-harness-plan.md, CHANGELOG.md

### fix: collapse task detail secondary panels by default
- Keep the top task description visible while rendering Goal Packet, Assignment, Autonomous Run, Progress, and Markdown Outputs as closed-by-default collapsible panels in the task detail drawer
- Place Markdown Outputs at the bottom of the task detail drawer so status and progress information appears before generated artifacts
- Keep Progress expanded by default and limit the expanded-panel highlight to a clean accent border and soft outline instead of a left-side stripe, with a smooth transition
- Preserve the existing panel contents and report-card expand/collapse behavior once users open a section
- **Files**: frontend/src/components/AgentWorkspaceView.vue, CHANGELOG.md

### fix: allow trivial workspace review skips
- Allow completed reviewed workspace reports to skip independent AI review for explicitly trivial low-risk file changes, while keeping human acceptance and preserving forced review for nontrivial changes, dirty tracked workspaces, missing Goal Packet evidence, failed review follow-ups, blocked input, and higher-risk reports
- Update the worker routing prompt to describe when `review_decision=skip` is appropriate and add regression coverage for trivial host-bind style changes
- **Files**: backend/claude_hub/services/workspace_state_policy.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspace_state_policy.py, backend/tests/test_workspaces.py, CHANGELOG.md

### fix: surface stuck workspace prompts
- Detect worker and reviewer prompts that remain pasted in a terminal input box after dispatch, automatically send one Enter retry, then record a visible needs-input report with prompt-dispatch risk metadata if the prompt still does not execute
- Keep existing auto-continue behavior for idle interrupted workers while covering reviewer prompts, which previously skipped auto-continue while a review was pending
- Add retry metadata to managed sessions and regression coverage for both stuck worker task prompts and stuck reviewer review prompts
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, frontend/src/types/index.ts, CHANGELOG.md

### feat: preview Markdown workspace outputs in task details
- Add a scoped workspace artifact preview API that safely serves local Markdown from official report `artifact_refs`, Markdown `changed_files`, and workspace snapshots while keeping task-detail output lists task-associated
- Surface a visible Markdown Outputs panel in task details, prioritizing agent-reported artifacts while listing only Markdown tied to the selected task or its reports and excluding project maintenance docs such as `CHANGELOG.md` from the output list
- Link Markdown paths mentioned in task descriptions, report messages, validation notes, risks, and changed-file chips so clicking an inline path opens a scrollable preview modal
- Support safe relative and absolute Markdown references by resolving them only under trusted workspace/session roots or the explicit workspace snapshot path
- Add regression coverage for artifact, changed-file, and snapshot Markdown discovery plus preview path-boundary and unreadable-file handling
- **Files**: backend/claude_hub/api/workspaces.py, backend/claude_hub/models/schemas.py, backend/claude_hub/models/__init__.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, frontend/src/components/AgentWorkspaceView.vue, frontend/src/stores/workspaceStore.ts, frontend/src/types/index.ts, CHANGELOG.md

### fix: rebalance queued workspace tasks when another agent frees up
- Reassign automatically queued tasks away from an agent held by an unresolved Review task when another idle workspace agent becomes available, so work does not stay stuck behind a human-acceptance gate unnecessarily
- Preserve explicit user-selected, related-task, and continuation assignments by only rebalancing tasks whose dispatch reason is the system-generated "Queued behind existing workspace agent"
- Add regression coverage for the two-agent case where both agents are review-held when a task queues, then one agent is human-accepted and should immediately receive the queued task
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, CHANGELOG.md

### docs: plan workspace feedback harness
- Map OpenAI's harness-engineering feedback-loop ideas onto Claude Hub's current Goal Packet, reviewer/evaluator, task-record archive, and Auto Mode observability architecture
- Propose a workspace-scoped Feedback Reaper that turns completed/failed task records into structured feedback for future prompt hints, review profiles, validation expectations, and eventual mechanical enforcement
- Treat AI reviewer/evaluator findings as first-class feedback inputs and add a lesson-index retrieval layer so future agents can find relevant lessons without bloating every prompt
- Recommend keeping `AGENTS.md` / `CLAUDE.md` semantically stable while adding task-oriented doc navigation cues that point agents to the right working logs, review guidance, tests, and policy files
- Convert `AGENTS.md` and `CLAUDE.md` into identical short entry guides with task-oriented doc navigation, and move terminal replay / Playwright debugging details into `docs/terminal-debugging.md`
- Define a phased rollout from read-only feedback records through prompt-time injection, promotion workflow, and workspace efficiency metrics while preserving reviewed/autonomous human acceptance gates
- **Files**: AGENTS.md, CLAUDE.md, docs/terminal-debugging.md, docs/working-logs/2026-06-06-feedback-harness-plan.md, CHANGELOG.md

### fix: render agent TUIs in proper color and font under ttyd/tmux
- Spawn ttyd/tmux panes with a normalized environment that drops inherited `NO_COLOR` and forces `COLORTERM=truecolor` / `FORCE_COLOR=3`, so agent TUIs (Cursor/Claude/Codex) no longer collapse into a colorless, low-contrast render when the backend is launched from a parent process that disables color
- Advertise 24-bit color inside tmux by adding `terminal-features ,xterm-256color:RGB` and scrubbing/forcing the same color env vars on the tmux server's global environment, so new panes emit the full agent palette instead of the 8-color fallback
- Pass an explicit monospace `fontFamily` plus `fontSize=14` / `lineHeight=1.2` to ttyd as JSON-encoded `-t` options (string values quoted per ttyd's JSON-parsing rule) so xterm.js renders crisp glyphs instead of the chunky Courier-style fallback
- **Files**: backend/claude_hub/services/ttyd_manager.py, CHANGELOG.md

## 2026-06-04

### fix: make autonomous image workflow timing observable
- Tighten the Auto Mode orchestrator contract so long delegated, remote, or external image/API steps must emit working heartbeats with role, primitive, elapsed time, observed status/artifact, and next action instead of disappearing into prose-only ledgers
- Treat bare autonomous `blocked` / `needs_input` placeholders such as "needs your response" as contract violations unless they include blocker evidence, attempted next action, and the exact required decision
- Add elapsed and since-previous duration metadata to archived task-record timeline events so completed autonomous runs can be audited for where time was spent
- Surface autonomous task timing in the Agent Workspace detail panel with total elapsed, working elapsed, latest report age, a live Progress overview timeline, and per-report delta chips
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspace_orchestrator_contract.py, backend/tests/test_workspaces.py, frontend/src/components/AgentWorkspaceView.vue, docs/working-logs/2026-06-04-auto-mode-observability.md, CHANGELOG.md

### fix: normalize workspace task card action buttons
- Render task-card actions as a responsive grid with consistent button widths, height, typography, and truncation behavior so actions such as Abort, Open tab, and Delete no longer appear as uneven content-sized controls
- Give Abort its own warning-color treatment so it remains visually distinct from the red Delete action on cards and task detail actions
- Align task detail action typography with task-card actions and keep the follow-up input on the same compact UI text scale
- Keep mobile task cards overflow-free by preserving full-width touch targets at narrow widths while leaving task status chips and detail-panel behavior unchanged
- **Files**: frontend/src/components/AgentWorkspaceView.vue, CHANGELOG.md

### feat: allow editing todo task title and description
- Add PATCH support for workspace task `title` and `prompt`, trimming saved text and rejecting blank title/description updates
- Restrict title/description edits to `todo` tasks so already dispatched or completed task context is not silently rewritten; attachment-only todo tasks may still be renamed without adding prompt text
- Surface Edit actions on todo task cards and detail views with a focused title/description modal that refreshes the board after save
- Add backend regression coverage for successful todo edits, blank value rejection, and non-todo edit rejection
- **Files**: backend/claude_hub/api/workspaces.py, backend/claude_hub/models/schemas.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, frontend/src/components/AgentWorkspaceView.vue, frontend/src/stores/workspaceStore.ts, frontend/src/types/index.ts, docs/working-logs/2026-06-04-edit-todo-task.md, CHANGELOG.md

### fix: make task abort confirmation send an audited default reason
- Prefill the workspace task Abort prompt with a default operator reason and treat OK with a blank value as that default, so an explicit confirmation always reaches the backend abort route instead of silently doing nothing
- Keep Cancel as the no-op path and preserve the backend requirement that every manual abort has an audit reason
- Add a focused frontend unit test for blank-OK default reason, Cancel no-op, and trimmed typed reasons
- **Files**: frontend/package.json, frontend/src/components/AgentWorkspaceView.vue, frontend/src/utils/taskAbort.ts, frontend/tests/taskAbort.test.mjs, CHANGELOG.md

### feat: add manual abort for stuck workspace tasks
- Add an explicit operator abort action for queued, working, and review tasks so abnormal states caused by unresponsive workers or reviewers can be recovered without marking reviewed work as done
- The backend abort route records a blocked audit report, persists manual abort metadata, clears pending review/human-acceptance fields, releases worker and reviewer session assignments, and returns the task to `todo` with a manual abort reason
- Reject late worker/reviewer reports for an aborted task until it is explicitly restarted or reassigned, preventing stale terminal output from resurrecting aborted tasks back into working/review states
- Surface the action in workspace task cards and detail actions with a required reason prompt; add focused regression coverage for stuck active-review recovery, late worker/reviewer report rejection, restart acceptance, and done-task rejection
- **Files**: backend/claude_hub/api/workspaces.py, backend/claude_hub/models/schemas.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, frontend/src/components/AgentWorkspaceView.vue, frontend/src/stores/workspaceStore.ts, frontend/src/types/index.ts, CHANGELOG.md

## 2026-06-03

### fix: parallelize tab startup to shrink post-reload Reconnecting window
- Restart `start_all_tabs` with `asyncio.gather` so the FastAPI lifespan hook no longer reattaches saved tabs one-by-one. Each `process.start()` awaits a ~1 s settle sleep, so for ~24 tabs the previous serial loop blocked the lifespan for ~40 s before any HTTP/WS request could be served — every uvicorn `--reload` therefore showed a long "Reconnecting…" overlay across all open terminals
- After the change, the startup window is dominated by the slowest single tab (~2 s on this host) instead of N × 1.6 s, dropping the front-end reconnect window roughly proportionally to tab count
- **Files**: backend/claude_hub/services/ttyd_manager.py, CHANGELOG.md

### fix: make autonomous model ledger checks runtime-aware
- Relax the Auto Mode orchestrator contract for non-Claude runtimes: Codex/Cursor workers now record `model_or_api` evidence such as an actual runtime model, `runtime-default`, `unsupported:<reason>`, or `external:<api>` instead of being forced to claim Claude opus/sonnet pinning
- Keep strict primitive-to-model verification for Claude-runtime autonomous work while telling reviewers not to fail Codex/Cursor/terminal tasks solely because Claude pinning is unavailable
- Add regression coverage for Codex assignment and reviewer prompt wording so autonomous evaluation remains strict about ledger evidence without imposing runtime-inapplicable model rules
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspace_orchestrator_contract.py, CHANGELOG.md

### fix: detect pending Codex task paste above blank viewport rows
- Trim trailing blank rows from tmux capture output before checking whether a dispatched workspace prompt is still sitting in an agent input bar; this prevents Codex panes with large pasted task prompts and empty space below the prompt from being falsely treated as submitted
- Add regression coverage for the failure shape shown in the task screenshot: `› Ne[Pasted Content ...]` followed by model/status text and many blank capture rows
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, CHANGELOG.md

## 2026-06-02

### feat: Auto Mode orchestrator contract with CLI-native sub-agent delegation
- Force autonomous tasks into orchestrator mode at the prompt layer: when `task_mode=autonomous` the worker now receives an Orchestrator Contract instructing it to decompose the task and delegate to sub-agents via the runtime's native sub-agent capability (Claude `Task` tool, Cursor sub-agent, Codex fan-out) instead of doing bulk implementation/test/review in its own context
- Define six domain-agnostic role primitives (P-PLAN / P-EXECUTE / P-VALIDATE / P-JUDGE / P-INTEGRATE / P-RESEARCH) so the same contract covers coding, image generation, doc writing, data analysis, etc.; orchestrator must declare a `workflow:` block (roles + deps + notes) in its first working report
- Pin models per primitive on the claude runtime (P-PLAN/P-EXECUTE/P-JUDGE/P-INTEGRATE = opus; P-VALIDATE/P-RESEARCH = sonnet); P-EXECUTE that calls an external API (e.g. T2I) records `model=external:<api>` instead of an LLM model. Users cannot override per task
- Provide two worked few-shot examples in the contract (linear coding task; image generation with feedback loop + external API) so the orchestrator learns the shape without being locked into a fixed template enum
- Standardize the subtask hand-off envelope (`{role.id, primitive, objective, success_criteria, inputs, output_schema, tools_allowed, context_budget, return_mode}`) and default `return_mode: final-only` so sub-agents do not flood the orchestrator's context with full transcripts (lesson from Anthropic multi-agent research system + LangGraph)
- Require a textual `subagent-ledger:` summary in the worker's review-gate report; extend `_autonomous_review_block` so the external evaluator verifies the ledger is present, role.id matches the declared workflow, and key primitives ran on opus — wrong-tier or missing entries are flagged as contract violations
- Surface the multi-agent cost trade-off where the decision is actually made: keep only the three orchestrator-mode criteria + a soft "expensive" anchor in the AI prompt; show the concrete ~10–15× token-cost figure as hover tooltips on the Add Task complexity buttons (Auto / Simple / Complex) in the frontend
- Per-CLI capability hint helper (`_subagent_capability_hint`) emits runtime-specific invocation snippets for claude / cursor / codex and a graceful-degradation note for plain terminal sessions; cursor and codex sub-agent model pinning is acknowledged as version-dependent and deferred to a V1.1 spike
- Revising prompts now include an orchestrator-mode reminder so the worker keeps dispatching new sub-agent subtasks (and appending to the existing ledger) instead of folding the fix into its own context
- New `tests/test_workspace_orchestrator_contract.py` (16 cases) asserts the contract wording, per-CLI hint branches, ledger verification text, complexity-level enforcement, and revision reminder; full backend suite passes (excluding the pre-existing Playwright `test_terminal_replay.py` asyncio-teardown issue on `main`)
- Companion design doc captures the proposal, the cross-framework survey (Anthropic, OpenAI Swarm/Agents SDK, AutoGen, LangGraph, CrewAI, MetaGPT, Cognition/Devin, multi-agent.wiki), the eight cross-cutting lessons, and the rationale for each design choice
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspace_orchestrator_contract.py, frontend/src/components/AgentWorkspaceView.vue, docs/working-logs/2026-06-01-auto-mode-cli-subagent-orchestration.md, CHANGELOG.md

## 2026-05-31

### fix: avoid frontend freeze on terminal load with large scrollback
- Tokenise tmux history in the injected replay script with a single `split(/\r\n|\n|\r/)` instead of two regex `replace` passes plus split, eliminating multi-pass scans of the multi-MB `historyText`
- Skip building `replayPlainText` for plain-terminal tabs (it is only consumed by `isDuplicateInitialFrame` on agent TUI tabs) and cap the agent-TUI variant to the last 200 lines / 16 KB so duplicate-frame `indexOf` checks stay cheap
- Lower `FULL_REPLAY_VERIFY_ATTEMPTS` from 20 to 4 (each retry re-pushes the whole replay payload through xterm) and bump `FULL_REPLAY_VERIFY_DELAY_MS` to 350 ms so a stuck buffer-expansion path no longer pumps tens of MB through the parser repeatedly
- The `/api/terminal/proxy/{tab_id}/` iframe is same-origin with the parent app, so this previously freezing synchronous work was sharing the renderer event loop with the rest of the frontend; fixing it inside the injected JS keeps the entire UI responsive during terminal load
- **Files**: backend/claude_hub/api/terminal.py, CHANGELOG.md

## 2026-05-30

### fix: hold workspace agent through entire review until task is done
- Tighten `_can_dispatch_to` so a session whose current task is in REVIEW status is no longer freed when `_is_review_passed` becomes true; the agent stays locked to the task across `ready_for_review` → `review_passed` → human-acceptance, only releasing when the task moves to DONE via `_release_task_session`
- Drop the symmetric early-clear branch in `_refresh_session_statuses` that nulled `task_id`/`current_task_id` once an idle worker's task hit REVIEW + review_passed; status sweeps now respect the same lifetime contract
- Update `_is_holding_unresolved_review_task` to treat any REVIEW-state task as still holding the agent so `_can_assign_or_queue_to` keeps allowing related/explicit queueing onto the same agent without preempting it
- Replace the now-stale `test_idle_review_task_releases_agent_for_queued_dispatch` and `test_request_changes_rejects_busy_original_agent` cases with assertions that match the new lock-until-done semantics: the second task queues behind the held agent, the human PATCH→DONE transition releases it, and `continue` on the held REVIEW task now succeeds because the agent never lost context
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, CHANGELOG.md

### feat: concise bilingual reviewer reports
- Tighten the reviewer prompts (`_build_reviewer_bootstrap_prompt`, `_build_review_prompt`) so the review report's `message` is a short scannable summary instead of a full dump of every section: Verdict + 1-2 sentence task summary + acceptance-criteria rollup + (only if failed) top required fixes + one-line notes
- Move detailed evidence into the structured fields the UI already renders separately (`validation`, `risks`, `acceptance_check`, `profile_results`, `artifact_refs`), removing the duplicated long-form prose from the message body
- Require reviewers to emit bilingual `message_en` / `message_zh` in addition to the legacy `message`, matching the contract already used by implementation agents; update curl example accordingly
- **Files**: backend/claude_hub/services/workspace_manager.py, CHANGELOG.md

## 2026-05-29

### fix: clear reviewer context between unrelated review tasks
- Send `/clear` to the reviewer session before assigning a new review when the reviewer has prior task history and the incoming task differs from its last reviewed task; this prevents the reviewer's conversation from accumulating across unrelated tasks and triggering Claude Code's auto-compact mid-review
- Skip the clear when re-reviewing the same task on the same reviewer (e.g., review_failed → fix → completed loop) so the reviewer keeps the prior round's context for consistency
- Skip the clear for the very first review on a fresh reviewer (no prior task history) so that no extra `/clear` round-trip is paid in the common case
- Add focused tests covering the cross-task clear, the same-task continuation path, and confirming the existing first-review path still passes without `/clear`
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, CHANGELOG.md

### fix: confirm pasted task input on Cursor agent dispatch
- Recognize Cursor's `→` prompt indicator and `[Pasted text` placeholder in `_message_still_in_input`, so the workspace dispatch submit-verifier no longer reports a Cursor pane as already-submitted while the task content is still sitting in the input bar; the C-m retry loop now actually runs and pushes the paste through
- Broaden the placeholder check from Codex-only `[Pasted Content` to also accept `[Pasted text +N lines]`, the format Claude Code and Cursor render for multi-line paste; this incidentally closes the same latent risk on Claude tabs (Codex's `›` + `[Pasted Content` was already covered)
- Add Cursor banner markers (`Cursor Agent`, `/auto-run`) to `_agent_input_ready` so `send_session_message` no longer times out the 12 s pre-send wait against a fresh Cursor tab and proceeds with the load-buffer/paste flow promptly
- Add focused pytest coverage for Cursor paste-pending detection, Cursor message-prefix detection, post-submit clearing, Cursor banner readiness, and Claude `[Pasted text` placeholder detection
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, CHANGELOG.md

## 2026-05-27

### feat: show agent CLI type avatar in status surfaces
- Add `AgentAvatar.vue` rendering inline brand-evocative SVG marks for each `agent_type` (claude / codex / cursor / terminal) so each agent has a recognizable icon without bundling third-party logo assets
- Replace the bare status dot in the workspace agent status card and the floating `AgentStatusFloatingPanel` rows with the avatar plus an overlaid runtime status dot, and show a colored CLI-type pill alongside the role label
- **Files**: frontend/src/components/AgentAvatar.vue, frontend/src/components/AgentWorkspaceView.vue, frontend/src/components/AgentStatusFloatingPanel.vue, CHANGELOG.md

### fix: detect Cursor agent Working state
- Add Cursor-specific working signals to `_classify_agent_status`: the `ctrl+c to stop` tail hint and a strict `Running <N> tokens` regex, so Cursor tabs no longer show as Idle while actively running
- Cover the new path with a pytest case mirroring the captured Cursor pane
- **Files**: backend/claude_hub/services/ttyd_manager.py, backend/tests/test_ttyd_manager.py, CHANGELOG.md

### fix: align Agent Workspace review detail markers
- Scope the report timeline marker pseudo-element to top-level timeline entries so nested review profile and acceptance-check lists no longer show stray blue dots
- Align inline report metadata such as Confidence on a clean baseline with the label and value in one compact row
- **Files**: frontend/src/components/AgentWorkspaceView.vue, CHANGELOG.md

### feat: add workspace task execution complexity
- Add task-level `execution_complexity` with `auto`, `simple`, and `complex` values, defaulting old and new tasks to `auto`
- Inject concise complexity guidance into assignment prompts so simple tasks execute directly, complex tasks orchestrate/delegate bounded subwork where available, and auto tasks choose and state a strategy first
- Carry execution complexity into dispatcher and reviewer prompts so reviewers can verify that the implementation strategy matched the selected complexity
- Surface an Auto/Simple/Complex selector in the Add Task modal and show the selected execution style in task assignment details
- Add focused backend coverage for persistence defaults, legacy normalization, assignment prompt guidance, and reviewer prompt visibility
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/models/__init__.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, frontend/src/types/index.ts, frontend/src/components/AgentWorkspaceView.vue, docs/working-logs/2026-05-27-task-execution-flow.md

## 2026-05-26

### feat: add workspace Review Profiles v1
- Add profile-aware reviewer metadata for `general`, `code`, `ui`, `artifact`, `delivery`, and `boundary` review lenses, including structured profile results, artifact refs, confidence, and human-judgment flags on reports and autonomous evaluation records
- Infer default review profiles from task mode, strictness, artifact policy, changed files, attachments, and report evidence, and inject profile-specific guidance plus bounded `REVIEW.md` instructions into reviewer prompts
- Surface configured profiles, profile results, artifact refs, confidence, and autonomous evaluation profile summaries in Agent Workspace task detail
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/models/__init__.py, backend/claude_hub/api/workspaces.py, backend/claude_hub/services/workspace_manager.py, backend/claude_hub/services/workspace_state_policy.py, backend/tests/test_workspace_state_policy.py, backend/tests/test_workspaces.py, frontend/src/types/index.ts, frontend/src/components/AgentWorkspaceView.vue, docs/working-logs/2026-05-26-review-profiles-v1.md

### feat: add Agent Workspace autonomous mode v1
- Add `direct` / `reviewed` / `autonomous` task modes with optional autonomy policy, autonomous run state, rubric/evaluation records, iteration records, and old-state defaults that keep existing tasks reviewed by default
- Keep Direct tasks out of automatic AI-review routing: Direct completion/ready reports proceed to the human Done gate unless review is explicitly requested, while Direct blocked/input-needed reports remain non-accept-ready
- Treat existing reviewer sessions as Autonomous Mode V1 evaluators: autonomous worker completion always routes to evaluation, evaluator pass moves the run to passed and Review awaiting human acceptance, evaluator failure revises while budget remains, and exhausted/needs-input states stop for human review
- Extend assignment and reviewer prompts with autonomous policy/run context while preserving the Goal Packet, acceptance-check, and final human Done gate
- Add mode-aware workspace UI: Add Task mode selector, autonomous controls, compact Auto round badges, and a run-detail panel with phase, iteration, score, policy, next action, and evaluation history
- Add focused backend coverage for mode defaults, old-state compatibility, Direct no-review/default-review/blocked/input-needed behavior, autonomous pass, budget exhaustion, and pure autonomous policy transitions
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/models/__init__.py, backend/claude_hub/api/workspaces.py, backend/claude_hub/services/workspace_manager.py, backend/claude_hub/services/workspace_state_policy.py, backend/tests/test_workspace_state_policy.py, backend/tests/test_workspaces.py, frontend/src/types/index.ts, frontend/src/components/AgentWorkspaceView.vue, docs/working-logs/2026-05-26-autonomous-mode-v1.md, CHANGELOG.md

## 2026-05-23

### refactor: extract Agent Workspace state policy
- Add `workspace_state_policy.py` as a pure policy boundary for report/session/task status mapping, runtime observation mapping, review routing, review-skip eligibility, completion evidence gaps, and auto-continue output classification
- Keep `WorkspaceManager` responsible for persistence and tmux/reviewer side effects while delegating transition decisions to the policy helpers
- Add focused policy unit tests and keep workspace lifecycle integration coverage passing
- **Files**: backend/claude_hub/services/workspace_state_policy.py, backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspace_state_policy.py, docs/working-logs/2026-05-23-state-machine-assessment.md, CHANGELOG.md

### docs: assess Agent Workspace state-machine boundaries
- Document current terminal runtime detection, managed session lifecycle, task/report/review transitions, and frontend status derivation
- Recommend a bounded state-policy/state-machine layer for Agent Workspace lifecycle events while keeping ttyd/tmux status classification as a separate heuristic observation source
- **Files**: docs/working-logs/2026-05-23-state-machine-assessment.md, CHANGELOG.md

### feat: add workspace Goal Packet v1
- Add optional task-level Goal Packets so workspace agents can record objective, acceptance criteria, validation plan, assumptions, out-of-scope boundaries, and handoff requirements directly on a task
- Add report-level acceptance checks for ready-for-review/completed handoffs, and carry Goal Packet + acceptance evidence into reviewer prompts so reviewers audit both goal fidelity and delivery evidence
- Update assignment prompts to ask agents to derive a Goal Packet before substantive implementation while preserving existing started/working/blocked/needs_input/ready_for_review/completed/review_* state transitions
- Clarify agent-decided routing: `review_decision=skip` only skips AI reviewer checks, not final human completion; AI-passed or AI-skipped tasks remain in review awaiting human completion
- Add human acceptance timestamps to tasks and keep Agent Workspace completion action as Done; Request review opens a prompt and sends the human's review instructions to the reviewer
- Make request-changes safe when the original agent has already moved to another task, and hide Done when the latest reviewer result is failed or needs input
- Block low-risk review-skip completion reports that lack a stored Goal Packet or acceptance-check evidence; the agent is prompted to supplement the missing audit evidence and the task stays working instead of silently skipping review
- Render a compact read-only Goal Packet section and acceptance-check evidence in the task detail panel, including an empty state for older tasks
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/services/workspace_manager.py, backend/claude_hub/api/workspaces.py, backend/tests/test_workspaces.py, frontend/src/types/index.ts, frontend/src/components/AgentWorkspaceView.vue, docs/working-logs/2026-05-23-workspace-goal-packet-v1.md

## 2026-05-22

### feat: cursor + terminal agent types in workspace, keep manage-agents modal open after create
- Manage Agents modal now exposes the same four agent types as the new-tab dialog: Codex, Claude, Cursor, Terminal (previously the workspace dropdown only had three slots and mislabeled `cursor` as "Terminal")
- The YOLO/solo-mode field is hidden for both Cursor and Terminal in the workspace agent form (matches the new-tab behavior); creation also force-clears `solo_mode` for these types when sending to the backend
- After "Create agent" succeeds, the modal stays open (only the file browser closes and the title field resets), so users can add multiple agents in a row without re-opening the dialog
- TabBar tightens the agent-type type literal to the canonical `AgentType` union and renames the remote-tab default label to use the proper Cursor/Terminal display name; the agent-type watcher also clears solo_mode for `terminal` (was only doing so for `cursor`)
- **Files**: frontend/src/components/AgentWorkspaceView.vue, frontend/src/components/TabBar.vue, CHANGELOG.md

### docs: merge AGENTS.md into CLAUDE.md and prune stale gstack section
- Make `AGENTS.md` and `CLAUDE.md` identical: keep `CLAUDE.md` as the canonical conventions doc, fold in the `Mandatory Branch Workflow` and `Protected Local State` sections that previously lived only in `AGENTS.md`, and rewrite `AGENTS.md` as a verbatim copy
- Drop the outdated `gstack` and `Skill routing` sections that referenced gstack-only commands (`/office-hours`, `/ship`, `/qa`, etc.) which are not part of this project's tooling
- Refresh the overview to mention the workspace orchestration layer + Claude/Cursor/Terminal agent types, expand the protected-local-state list, and add an `Agent Types` reference plus a workspace orchestration row in `Common Dev Scenarios`
- **Files**: AGENTS.md, CLAUDE.md, CHANGELOG.md

### feat: cursor agent support and dedicated terminal agent_type
- Repurpose `AgentType.CURSOR` to launch the Cursor CLI (`agent`); cursor agent is always YOLO by default and the solo-mode toggle no longer applies
- Add new `AgentType.TERMINAL` for plain user-shell sessions (the previous `cursor` placeholder behavior); the UI dropdown now lists Cursor and Terminal as separate options
- Treat cursor as an agent TUI in `IS_AGENT_TUI` and disable the auto tmux-history replay loop that was previously running for cursor — the periodic snapshot replay was overwriting the cursor TUI mid-update, causing the "stuck halfway" display and input deletion lag reported in cursor sessions; auto-replay now only runs for the new plain `terminal` mode
- Extend probe-response filtering, foreground idle detection, and clipboard-image paste handling to include cursor
- **Files**: backend/claude_hub/models/schemas.py, backend/claude_hub/services/ttyd_manager.py, backend/claude_hub/api/terminal.py, backend/tests/conftest.py, backend/tests/test_ttyd_manager.py, frontend/src/types/index.ts, frontend/src/components/TabBar.vue, frontend/src/components/TerminalView.vue, CHANGELOG.md

### fix: hold orchestrator agent only while review is unresolved
- Hold the orchestrator's `task_id`/`current_task_id` binding while a task's review is still in flight or after `REVIEW_FAILED` (so reviewer-failure feedback can re-engage the same context), but auto-release the agent once the latest review report is `REVIEW_PASSED` so the queue advances without waiting for a manual "done" click
- Replaces the earlier behavior that held the agent all the way through to `done` and could leave the queue looking stuck when a single resident agent finished review
- **Files**: backend/claude_hub/services/workspace_manager.py, backend/tests/test_workspaces.py, CHANGELOG.md

## 2026-05-21

### fix: replace yellow working badge with AI reviewing on task card
- When a task is under active AI review, show only the existing "AI reviewing" pill on the task card header instead of stacking it next to a redundant yellow `working` status pill; the status pill still renders for non-reviewing states
- **Files**: AgentWorkspaceView.vue

### fix: stop re-prompting orchestrator after review is in flight
- Skip the auto-continue "no workspace report was recorded" nudge when `review_requested_at` is set without `review_completed_at`, or when the latest report for the task is already `ready_for_review` / `completed` / `blocked` / `needs_input`
- Previously the orchestrator session stayed parked with `task.status == WORKING` while the reviewer ran, so the monitor kept matching completion patterns in scrollback and re-sending the nudge every ~15s up to 10 attempts
- **Files**: workspace_manager.py, test_workspaces.py

### fix: disabled segment-button styling on edit workspace modal
- Add a `:disabled` style for segmented controls so the locked Local/Remote toggle in the Edit Workspace modal renders with reduced opacity and a not-allowed cursor on both desktop and mobile, instead of looking falsely interactive
- **Files**: AgentWorkspaceView.vue

### feat: editable workspace working dir as default for new agents

### feat: bilingual report detail with EN | 中 toggle in task progress
- Add optional `message_en` and `message_zh` fields to the AgentReport schema so workers can submit each progress update in both languages; legacy `message` remains a fallback
- Render a small EN | 中 toggle next to the Progress section in task details that switches the timeline message body between languages, with sticky preference in localStorage
- Update workspace agent dispatch prompts and curl examples to require bilingual messages on every report
- **Files**: schemas.py, workspace_manager.py, AgentWorkspaceView.vue, index.ts

### feat: surface AI review state on working tasks
- Show a colored "AI reviewing" / "Awaiting AI review" / "Review needs input" badge in the task card header for tasks still in the Working column while a reviewer agent is engaged
- Drive the badge from existing `review_session_id`, `review_requested_at`, and the latest `review_*` AgentReport so it pulses live during `review_started` and clears once review completes
- **Files**: AgentWorkspaceView.vue

### fix: task progress timeline cleanup
- Remove the redundant inner status dot on each progress card so the timeline rail dot is the only marker per entry
- **Files**: AgentWorkspaceView.vue

### fix: let mobile overflow menus scroll when expanded
- Bound terminal and workspace mobile overflow menus to the viewport so long nested sections do not run off-screen
- Enable touch scrolling inside the menu panels while keeping scroll chaining contained
- **Files**: TabBar.vue, AgentWorkspaceView.vue

### fix: collapse mobile frontend access links
- Keep the mobile overflow menu compact by showing Frontend Access as a collapsed submenu by default
- Fetch and reveal the local frontend URLs only when the nested menu is opened, then reset it collapsed when the parent overflow menu closes
- **Files**: NetworkAccessMenu.vue

### fix: drop generated terminal probe replies in agent tabs
- Filter xterm.js device-attribute and cursor-position replies from Claude/Codex tab WebSocket input so terminal capability probes no longer appear as stray text like `0;276;0c` in the agent prompt
- Keep the filter scoped to generated probe replies on agent tabs, leaving normal typing, escape keys, resize frames, and plain terminal tabs unchanged
- **Files**: terminal.py, test_terminal_proxy.py

### fix: keep status panel refresh icon idle during polling
- Make the Workspace Agents status-panel refresh button use a local manual-refresh pending state instead of the global background status-poll loading flag
- Keep automatic panel-open and periodic status refreshes silent so the header icon no longer appears to spin continuously while data is polling
- **Files**: AgentStatusFloatingPanel.vue

### fix: release idle reviewed agents and dedupe pasted task images
- Let an idle implementation agent accept the next queued task after its previous task has reached Review, while preserving working/pending-review assignments
- Reconcile stale review-stage `current_task_id` session state during status refresh so queues do not remain blocked by already-reviewed tasks
- Deduplicate clipboard image files against embedded HTML/plaintext data URLs so a single pasted screenshot does not create two task attachments
- **Files**: workspace_manager.py, test_workspaces.py, AgentWorkspaceView.vue

### feat: let agents skip low-risk reviewer checks
- Add explicit `review_decision` metadata to workspace reports so agents can request, skip, or defer to automatic reviewer routing
- Keep backend guardrails that force review for changed files, tracked dirty worktrees, blocked/input-needed states, runtime attention diagnostics, and failed-review follow-ups
- Mark approved skip decisions in the Review column with a reason and expose a manual Request review action for skipped tasks
- **Files**: workspace_manager.py, schemas.py, workspaces.py, test_workspaces.py, AgentWorkspaceView.vue, workspaceStore.ts, index.ts

### fix: keep terminal typing responsive during history refresh
- Release the initial terminal replay hold as soon as the user types, so opening a populated tab no longer delays local input echo behind the scrollback stabilization window
- Cancel or postpone automatic tmux history repair when input arrives during live-output refresh, keeping typed text responsive while preserving a later quiet-window recovery path
- Add replay E2E coverage for typing during tab open and typing while a delayed live-output resync is pending
- **Files**: terminal.py, test_terminal_replay.py

### fix: avoid duplicate split-pane terminal clients
- Keep a terminal tab assigned to only one visible pane at a time so split layouts cannot attach duplicate ttyd/tmux browser clients to the same Claude session
- Drop hidden iframe caches when leaving single-pane mode, preventing stale hidden clients from continuing Claude TUI redraw and resize work while another pane displays that tab
- Cap single-pane terminal iframe caching to the active tab plus one recent tab so large workspaces do not keep many hidden ttyd clients rendering and resizing in the background
- Reduce global agent-status polling pressure for large tab sets and avoid cursor/plain terminal history resync during ordinary typing
- **Files**: terminalStore.ts, TerminalView.vue, terminal.py, test_terminal_replay.py

### fix: serialize workspace task dispatch
- Serialize per-workspace dispatch so the background monitor and task start path cannot send `/clear` and the assignment prompt for the same queued task twice
- Keep pasted Codex task prompts marked pending when only a command-result marker follows, avoiding false success that leaves task content pasted but not submitted
- Keep tasks in Review after `review_passed` until a human clicks Done, while releasing reviewer assignments and preventing runtime refreshes from moving reviewed tasks back to Working
- Require future development to use isolated worktrees with task branches; frontend changes should use a dedicated debug server and stop it before merge or handoff
- Add regression coverage for concurrent workspace dispatch and pasted-input submit detection
- **Files**: AGENTS.md, CLAUDE.md, workspace_manager.py, test_workspaces.py

## 2026-05-20

### feat: add workspace reviewer loop
- Add reviewer workspace sessions and review-specific report states so completed, blocked, or ready tasks can be routed through an independent reviewer gate
- Send task-specific review prompts with acceptance criteria guidance, recent task reports, and verdict reporting rules; failed reviews continue the task back to the implementation agent
- Rename assigned agent and reviewer terminal tabs to the active task title for easier terminal identification
- Surface reviewer status, review attempts, reviewer assignments, and temporary reviewer sessions in the Agent Workspace UI
- **Files**: workspace_manager.py, schemas.py, workspaces.py, test_workspaces.py, AgentWorkspaceView.vue, AgentStatusFloatingPanel.vue, workspaceStore.ts, terminalStore.ts, index.ts, ttyd_manager.py

### fix: support workspace task screenshot paste
- Read pasted workspace task images from clipboard files, clipboard items, and data URL payloads so screenshots can attach in both new task and task interaction forms
- Avoid secure-context-only draft attachment IDs by falling back when `crypto.randomUUID()` is unavailable on LAN HTTP access
- Keep the workspace task UI paste-only without adding a separate file-picker attachment control
- **Files**: AgentWorkspaceView.vue

## 2026-05-19

### fix: stabilize remote Claude agent display
- Configure remote tmux sessions before attach so Claude/Codex tabs hide nested tmux status bars, keep mouse off, enable focus events, and preserve a large history limit
- Suppress SSH log-level noise in remote launch and capture commands so known-host warnings do not mix into the terminal canvas
- Let remote Claude/Codex tabs attach live immediately instead of replaying a slow initial SSH history snapshot that can overwrite fresh prompt/input state; manual history refresh still captures the remote tmux session on demand
- **Files**: terminal.py, ttyd_manager.py, test_ttyd_manager.py

## 2026-05-18

### fix: restore live terminal updates after tab activation
- Stop dropping ttyd ws frames in the Phase B full-replay hold; flush buffered frames and reconcile with a fresh tmux snapshot so sparse-update TUIs (Claude) keep showing the latest output instead of a stale screen
- Rework `runResync` to set the resyncing flag before the async fetch so concurrent live writes buffer instead of forcing abort + retry under hot write streams
- Replace `startPostReplayWatch`'s stale `replayPayload` rewrite with a fresh tmux refetch so the recovery path no longer rolls back several seconds of real ws data
- Trigger a history refresh on cursor/plain desktop tab switches (mobile already had this via `terminal-activate`) so switching back to a plain terminal repaints the latest content immediately
- **Files**: terminal.py, TerminalView.vue

### fix: keep live terminal output pinned to latest
- Preserve bottom-follow behavior during active terminal output by scrolling after xterm renders when the viewport was already at the latest line
- Treat wheel and touch scroll-away events as user intent so live following does not override manual history inspection
- Ignore xterm-internal scroll events and keep bottom-follow active briefly after live writes so dynamic Claude/Codex status UIs do not leave the viewport stuck mid-buffer
- Disable automatic idle history replay for Claude/Codex TUI tabs, preventing tmux snapshot replays from corrupting relative cursor redraws while agents are working
- Limit automatic tab-activation history refreshes to plain cursor terminals; Claude/Codex tabs now scroll to bottom without replaying tmux snapshots unless the user requests a manual refresh
- Avoid refresh-heavy bottom-follow loops during live input echo so Claude prompt typing stays responsive
- Preserve Claude/Codex scrollback continuity by filtering held duplicate ttyd initial-screen frames while keeping real live output produced during Phase B history reconstruction
- Freeze Claude/Codex live redraws while the user is browsing history, then restore from tmux when returning to the bottom so the visible historical viewport is not overwritten by the fixed input/status area
- Add terminal replay coverage for live-output bottom pinning, dynamic internal scroll events, DOM bottom-gap drift, and agent history viewport stability
- **Working log**: docs/working-logs/2026-05-19-fix-claude-terminal-live-history.md
- **Files**: terminal.py, TerminalView.vue, test_terminal_replay.py

### feat: show copyable frontend LAN access links
- Add a top-bar network menu that lists copyable frontend URLs for loopback and discovered local IPv4 addresses
- Keep mobile top bars compact by placing the same access list inside the existing terminal and workspace overflow menus
- Discover interface IPv4 addresses from the backend and allow Vite review sessions to route the system endpoint to a branch backend
- **Files**: system.py, test_system.py, NetworkAccessMenu.vue, App.vue, TabBar.vue, AgentWorkspaceView.vue, vite.config.ts

## 2026-05-17

### fix: refresh terminal history on demand
- Add a pane-level history refresh action that forces the embedded terminal to recapture tmux scrollback and rebuild the xterm buffer
- Refresh and scroll mobile terminals to the latest output when switching back to cached tabs, avoiding stale initial-screen views
- **Files**: terminal.py, TerminalView.vue, TerminalPane.vue, test_terminal_replay.py

### fix: mute dark terminal ANSI background colors
- Replace dark terminal base ANSI colors with lower-saturation values so remote Claude prompts that paint large ANSI background regions do not turn the pane bright green
- Apply a modest dark-mode xterm minimum contrast ratio to keep colored terminal text readable on muted ANSI backgrounds
- **Files**: App.vue, TerminalView.vue

### fix: keep remote Claude launches out of bare shells
- Fall back to the remote home directory when a remote tab or workspace agent is launched with a cwd that does not exist on the SSH host, then continue starting Claude/Codex instead of dropping straight into a login shell
- Reset remote tab/agent cwd defaults when switching to a remote target so local macOS paths are not carried into SSH launches
- **Files**: ttyd_manager.py, test_ttyd_manager.py, TabBar.vue, AgentWorkspaceView.vue

## 2026-05-16

### feat: expand mobile terminal space while typing
- Drive the app shell height from `visualViewport` so the mobile keyboard does not double-shrink the terminal layout
- Enter a compact terminal mode while the keyboard is open, hiding nonessential chrome and tightening tab, pane, and mobile-control spacing
- Move the mobile split-layout shortcuts into a top-bar dropdown so the standalone layout row no longer consumes vertical space on phones
- Keep the mobile terminal tab bar anchored while the keyboard is open and smooth the compact layout plus floating virtual-key panel transitions
- Fold the mobile tab bar without dropping the terminal pane frame so the keyboard transition keeps a continuous border
- Animate mobile top chrome and pane-header collapse so the terminal frame slides with the keyboard instead of jumping into place
- Keep the floating virtual-key toggle pinned to the active viewport bottom during keyboard-open mode
- Coalesce terminal resize messages during mobile keyboard animation so xterm redraws only after the layout settles
- Replace the mobile keyboard folding chrome with a stable compact top bar and app menu so the terminal canvas does not resize when the keyboard opens
- Keep the mobile virtual-key overlay content-sized while tracking the visual viewport, preserving native xterm touch inertia
- Measure the browser's fixed-position keyboard baseline before shifting the mobile virtual-key button, avoiding duplicate upward movement on browsers that already anchor fixed controls to the visual viewport
- Give the mobile Agent Workspace view the same compact shell language as terminal mode, with a low sticky workspace toolbar, primary task action, overflow menu with distinct mode/theme controls, and slimmer agent status chips
- **Files**: App.vue, AgentStatusFloatingPanel.vue, AgentWorkspaceView.vue, LayoutSelector.vue, MobileControls.vue, TabBar.vue, TerminalGridView.vue, TerminalPane.vue, TerminalView.vue

### fix: avoid false pending workspace dispatch
- Treat submitted Claude slash-command output and older prompt echoes as completed sends, so queued workspace tasks are not blocked after a successful `/clear`
- Add regression coverage for the Claude `/clear` output shape that kept the H20 workspace task queued
- **Files**: workspace_manager.py, test_workspaces.py

### fix: replay remote tab tmux history
- Capture scrollback from the remote tmux session for remote tabs so reconnect/history replay includes the agent's actual remote terminal history instead of only the local SSH wrapper screen
- Keep local tmux capture as a fallback when remote SSH capture fails, using non-interactive SSH options to avoid blocking page load
- Add backend coverage for remote history preference, local fallback, and remote capture command construction
- **Files**: ttyd_manager.py, test_ttyd_manager.py

### fix: harden terminal replay hold on Linux CI
- Extend the full-replay hold window and perform a final replay before marking history as complete, so late ttyd initial frames cannot collapse xterm scrollback immediately before E2E assertions
- Verify the xterm buffer contains expected scrollback before publishing replay readiness, with a short post-ready watchdog for late Linux runner redraws
- Normalize styled tmux prompts in terminal E2E comparisons and wait for the expected xterm buffer depth before asserting scrollback state
- **Files**: terminal.py, conftest.py, test_terminal_replay.py

### fix: stabilize terminal replay CI and refresh README
- Replace synchronous browser history preload with an async preload gate before hooking xterm, so Chromium on Linux CI reliably receives tmux history before replay
- Keep full terminal replay writes buffered until ttyd's initial frame stream goes quiet, preventing late frames from collapsing scrollback to only visible rows
- Allow terminal replay E2E tests to bind a temporary backend URL so local validation can avoid the live 8173 service
- Update README, backend package description, and current Agent Workspace screenshot to reflect the workspace-agent, remote-tab, clipboard-image, and validation flows
- **Files**: terminal.py, conftest.py, README.md, backend/README.md, pyproject.toml, agent_workspace_demo.png

### fix: match terminal padding to rendered canvas background
- Compute the light-mode terminal inset color through the same canvas filter used by xterm so the padding matches the rendered terminal surface
- **Files**: TerminalView.vue

### fix: soften embedded terminal edge padding
- Restore a small terminal-colored inset around xterm content so light mode feels less crowded without reintroducing page-colored gutters
- **Files**: TerminalView.vue

### fix: fill embedded terminal viewport edge-to-edge
- Remove ttyd's default embedded terminal padding and stretch the xterm screen/canvas to the pane edges so light mode no longer shows white gutters
- **Files**: TerminalView.vue

### fix: refit terminal canvas after light theme layout changes
- Trigger ttyd/xterm resize from the active iframe after theme, tab, and container-size changes so the terminal canvas fills the pane in light mode
- **Files**: TerminalView.vue

### fix: align compact done task cards
- Prevent crowded task columns from flex-shrinking task cards below their content height
- Make Done task cards an explicit compact single-line surface so titles and status badges stay vertically centered
- **Files**: AgentWorkspaceView.vue

### style: polish workspace and terminal surfaces
- Refine workspace cards, columns, task detail sections, and report timeline to reduce visual noise and clarify hierarchy
- Lighten terminal tabs, layout controls, and active pane treatment while keeping dark/light theme tokens consistent
- Add shared radius and motion tokens for future frontend polish
- **Files**: App.vue, AgentWorkspaceView.vue, TabBar.vue, LayoutSelector.vue, TerminalPane.vue

## 2026-05-15

### fix: reopen completed review tasks from live runtime work
- Treat later live Working activity after the review grace window as a valid Review-to-Working transition for both `ready_for_review` and `completed` reports
- Keep the immediate post-report grace window so a completion report's own terminal output does not reopen the task
- **Files**: workspace_manager.py, test_workspaces.py

### feat: add button-level loading feedback
- Add a reusable loading button component and pending-action helper for frontend interactions
- Show per-control processing feedback for workspace switching, workspace task actions, agent management, follow-up sends, terminal tab creation/duplication/closing, directory browsing, status refresh, login redirect, and logout
- Keep pending state scoped by task, agent, session, tab, or browser action so unrelated controls remain usable
- **Files**: LoadingButton.vue, usePendingActions.ts, AgentWorkspaceView.vue, TabBar.vue, AgentStatusFloatingPanel.vue, LayoutSelector.vue, LoginView.vue

### docs: require branch-based agent development
- Add an agent-facing `AGENTS.md` entrypoint that points to `CLAUDE.md` and forbids direct development on `main`
- Clarify that small fixes, documentation changes, and managed workspace tasks must still use a feature/fix branch or isolated worktree before merging back
- **Files**: AGENTS.md, CLAUDE.md

### feat: make workspace agents manageable
- Rename the workspace agent entry point to agent management and show the existing agent list before the add-agent form
- Add visible delete actions to the agent status strip and management modal, with disabled-state hints while an agent still owns open tasks
- **Files**: AgentWorkspaceView.vue

### fix: enable terminal image paste for Claude tabs
- Reuse the browser-image-to-macOS-clipboard paste bridge for Claude Code tabs as well as Codex tabs, so pasted screenshots can reach the TUI through Ctrl+V
- **Files**: TerminalView.vue

### fix: keep ready reports authoritative
- Keep `ready_for_review` and `completed` reports as the authoritative task state instead of reopening Review tasks from raw terminal Working samples
- Preserve runtime-based Review-to-Working recovery when the assigned terminal shows new Working activity after the review timestamp, covering direct terminal follow-ups
- Add a short grace window after explicit ready reports so the reporting agent's own terminal activity cannot immediately reopen the task
- Add an explicit `working` report when a Review task is continued through the workspace flow so follow-up work has a durable state transition
- Restore tasks whose latest report is ready/completed back to Review during board reconciliation unless the task has later explicit or runtime Working activity
- Make auto-continue prompts semantic: interruption-like idle output asks the agent to continue, while completion-like idle output asks the agent to submit the missing final report
- **Files**: workspace_manager.py, test_workspaces.py

### fix: restore main ci checks
- Keep terminal history full replay buffered briefly after xterm accepts the replay write so late ttyd initial screen frames cannot collapse reconstructed scrollback on Linux CI
- Apply backend Black/isort cleanup for files that were failing formatting/import-order gates
- Fix backend mypy failures that were hidden behind the earlier formatting stop, including terminal status typing, remote workspace path fallback, and TerminalTab test construction
- Relax mypy's untyped-def requirement for tests while keeping production code strict
- **Files**: terminal.py, remote.py, models/__init__.py, ttyd_manager.py, workspace_manager.py, pyproject.toml, test_tabs.py, test_ttyd_manager.py, test_workspaces.py

### feat: support image attachments in workspace tasks
- Let task creation and follow-up instructions accept pasted image attachments from the browser clipboard
- Persist image attachments under the workspace state directory, show previews in task detail, and include attachment file paths in the agent prompt
- Add backend validation for supported image types and attachment size limits, plus test coverage for pasted-image persistence
- **Files**: schemas.py, workspace_manager.py, workspaces.py, test_workspaces.py, AgentWorkspaceView.vue, workspaceStore.ts, types/index.ts

## 2026-05-14

### fix: classify Codex selection prompts as attention
- Treat Codex interactive menus with `Enter to select`, arrow-key navigation, or `Esc to cancel` as Attention instead of Working
- Keep active work detection on interrupt-oriented hints such as `Esc to interrupt` and Claude spinner status lines
- Add backend coverage for Codex selection-menu status classification
- **Files**: ttyd_manager.py, test_ttyd_manager.py

### fix: keep continued review tasks in working
- Prevent board reconciliation from restoring a stale `ready_for_review` report over a later continue transition
- Mark review tasks as Working before sending follow-up text to the agent so tmux submit verification failures cannot leave the board in Review while the agent is active
- Move review tasks back to Working when the assigned agent shows new working runtime activity after the review timestamp, covering direct terminal-tab follow-ups
- Keep `completed` reports in Review unless the task is explicitly continued, even if the terminal has later runtime activity
- Auto-send `please continue` only when an assigned Working task's idle agent shows a recognized interruption such as `API Error: 400 unknown error`
- Add backend coverage for stale review reconciliation, completed-report review stability, direct-tab runtime continuation, interrupted-idle auto-continue, normal-idle suppression, and continue-send failure ordering
- **Files**: workspace_manager.py, test_workspaces.py

### feat: archive completed workspace task records
- Write a per-workspace `task_records/{completed_at}-{task_id}.json` archive whenever a task is marked Done
- Include task/session snapshots, agent reports, an ordered timeline, changed files, validation, risks, and final summary in the archive
- Keep archived task records independent from task deletion so completed work remains reviewable after board cleanup
- **Files**: workspace_manager.py, test_workspaces.py

### fix: reopen review tasks from follow-up send
- Route follow-up sends on review tasks through the task continue API so the board moves the task back to Working immediately
- Preserve generic session sends for non-review tasks
- **Files**: AgentWorkspaceView.vue

### feat: show workspace agent runtime cards
- Add a visible current-workspace agent status strip to Agent Workspace, matching the terminal status panel's dot and pill language
- Show each agent's role/type, runtime text, detail, current task, queued count, target, and quick-open action
- Poll terminal agent status while the workspace view is mounted so the cards reflect live terminal state
- Keep the agent status strip horizontally scrollable on mobile
- **Files**: AgentWorkspaceView.vue

## 2026-05-13

### feat: add remote tab launch support
- Add Local/Remote run targets to the new-tab modal, including remote server selection, remote working directory input and browsing, auto-reconnect, and mobile-friendly scrolling
- Discover remote profiles from `~/.claude_hub/remote_profiles.json` and SSH config `Host` aliases
- Add a remote filesystem listing API over SSH so remote working directories can be browsed before launch
- Launch remote tabs through the local ttyd/tmux layer into SSH, prefer remote tmux persistence when available, and fall back to direct agent startup when remote tmux is missing
- Bootstrap common NVM Node paths before starting Claude or Codex so Merlin machines with non-login shell PATH differences can still find agent CLIs
- Preserve local tab behavior while persisting and duplicating remote launch configuration
- Add backend coverage for remote command construction and shell compatibility
- **Files**: schemas.py, remote_profiles.py, remote.py, tabs.py, ttyd_manager.py, test_ttyd_manager.py, TabBar.vue, types/index.ts

## 2026-05-12

### c3e0c64 feat: color tab indicator dot by agent runtime status
- Bind the per-tab indicator dot to agent status from the store: idle green, working yellow, attention purple, offline gray
- Add a soft glow on working and attention so active or waiting tabs are easier to spot
- Reuse the palette from AgentStatusFloatingPanel for consistency
- **Files**: TabBar.vue

### 3a48945 fix: stop agent status panel from flickering between working and attention
- Replace broad substring scans over the last 18 lines with anchored checks on the bottom 5 lines so historical scrollback no longer drives classification
- Strip ANSI escapes before matching and hashing so cursor blinks stop churning the activity hash; remove the "hash changed → working" heuristic that was the main flicker source
- Drop the `bypass permissions` attention pattern — Claude Code shows it as a permanent footer in bypass mode and was forcing every idle tab into Attention
- Tighten ATTENTION to explicit prompts (`do you want to proceed`, `(y/n)`, `[y/n]`, `press enter to continue`); WORKING keys off `esc to interrupt` / `ctrl+c to interrupt` / `esc to cancel`
- Rename ATTENTION display text to "Agent waiting for input"; IDLE remains "Idle" and is the default fallback
- **Files**: ttyd_manager.py

## 2026-04-28

### de5c9b8 fix: restore terminal cursor position after history replay
- Add tmux cursor coordinates (`cursor_x`, `cursor_y`) to the terminal history API response
- Restore xterm's cursor after initial history replay and idle history resync so the prompt cursor appears in the input line instead of the bottom row
- Add a Playwright regression test that compares xterm cursor coordinates against tmux pane coordinates
- **Files**: terminal.py, ttyd_manager.py, test_terminal_replay.py

### 7b93181 fix: stabilize terminal history while live output is streaming
- Reconcile xterm with tmux history after live output bursts go idle, restoring complete wrapped output that ttyd may skip in the live stream
- Tighten bottom-position detection so idle resync only rewrites the buffer when the user is truly at the bottom
- Preserve user history views while scrolling, including near-bottom views that show both older history and new output
- Add Playwright coverage for touch/wheel scroll alignment, wrapped live output continuity, and near-bottom resync protection
- **Files**: terminal.py, test_terminal_replay.py

### 81cb44c fix: persist tab order updates
- Persist drag-and-drop tab ordering so refreshing the web UI keeps the user's custom tab order
- Add backend coverage for saving and returning ordered tab lists
- Add `.agent_office/` to `.gitignore` for local workflow artifacts
- **Files**: .gitignore, tabs.py, test_tabs.py

## 2026-04-27

### c379b9f feat: add codex backend solo mode
- Add `AgentType.CODEX` and launch Codex tabs with the `codex` CLI by default
- Add Codex solo mode using `codex --ask-for-approval never --sandbox workspace-write`
- Extend the new-tab modal to choose Claude, Codex, or Terminal backends, with solo mode available for Claude and Codex
- Add backend tests for Codex command construction and tmux reattach behavior
- **Files**: schemas.py, ttyd_manager.py, test_ttyd_manager.py, TabBar.vue, types/index.ts

### 31af616 fix: restore ci checks after codex backend merge
- Apply black formatting to `ttyd_manager.py`
- Add the missing `MonkeyPatch` type annotation for backend mypy
- Avoid the frontend ESLint `no-undef` error from the browser `EventListener` type alias
- **Files**: ttyd_manager.py, test_ttyd_manager.py, App.vue

### 5609dbf ci: update uv setup and split replay tests
- Update GitHub Actions to use `astral-sh/setup-uv@v7` instead of the stale `0.5.x` version selector
- Keep terminal replay tests in the dedicated Playwright job and exclude them from the generic backend pytest job
- **Files**: ci.yml

### be03355 fix: stabilize terminal replay in ci
- Use full terminal replay after `term.open()` to avoid Ubuntu headless xterm scrollback loss during CI
- **Files**: terminal.py

### 40702ad fix: run codex solo mode without sandbox limits
- Change Codex solo mode to launch with `codex --ask-for-approval never --sandbox danger-full-access`
- Update the Codex solo mode UI description and command construction test
- **Files**: ttyd_manager.py, test_ttyd_manager.py, TabBar.vue

## 2026-04-26

### feat: mobile UX improvements — viewport sync, key reliability, combo keys, inertial scroll

**4 个移动端体验问题修复：**

1. **键盘弹出时视口错乱** — 添加 `visualViewport` API 监听，键盘弹出时设置 `--keyboard-height` CSS 变量，App 容器和 MobileControls 自动适配
2. **虚拟按键切换 Tab 后失效** — 添加 terminal-ready 信号（iframe→parent postMessage）+ 按 key 队列缓存，Tab 切换后自动 flush
3. **缺少组合键** — 重组虚拟键盘布局：移除 PgUp/PgDn，加入方向键到主行，新增 Ctrl+C/D/L/A/E 和 Shift+Tab 快捷按钮，Ctrl/Shift 粘滞修饰键支持 Ctrl+任意字母
4. **终端历史滚动无惯性** — 通过阅读 xterm.js 源码定位根因并修复（详见下方）

**惯性滚动修复（6 次迭代）：**

迭代过程中发现三个杀死惯性滚动的机制：
- xterm 的 `handleTouchMove` 手动设 `scrollTop += delta`（替换浏览器原生滚动，无惯性）
- xterm 的 `_innerRefresh` 每帧重置 `scrollTop = ydisp * rowHeight`（行对齐，打断惯性）
- xterm 的 `.xterm-screen` 层遮住 `.xterm-viewport`，触摸事件到不了 viewport 元素

最终修复（3 层方案）：
- CSS: `.xterm-screen { pointer-events: none }` 让触摸穿透到 `.xterm-viewport`
- JS: `term._core.viewport.handleTouchMove` → no-op，阻止 xterm 手动设 scrollTop
- JS: 拦截 `_innerRefresh`，触摸+fling 期间跳过 scrollTop 重置

关键发现：viewport 对象在 `term._core.viewport`（非 `term.viewport`），`document.body` 在脚本执行时为 null（需用 `document.documentElement`）

**改动文件：**
- `backend/claude_hub/api/terminal.py` — 注入 CSS（pointer-events, -webkit-overflow-scrolling）+ JS（触摸穿透、handleTouchMove no-op、_innerRefresh hook、terminal-ready postMessage、Ctrl+字母/Shift+Tab 编码）
- `frontend/src/App.vue` — visualViewport 同步 + `--keyboard-height` CSS 变量
- `frontend/src/components/MobileControls.vue` — 重组键盘布局 + 快捷按钮 + Ctrl/Shift 粘滞修饰 + 自动释放
- `frontend/src/components/TerminalView.vue` — terminal-ready 信号 + key 队列 + Ctrl+字母/Shift+Tab 处理

## 2026-04-25

### 75f9d1c fix: terminal history replay misalignment with Playwright E2E tests

**核心问题：** 切换 Tab 或刷新页面重连终端时，scrollback 内容丢失、可见屏幕被重复渲染、历史和实时数据交错。

**根因：**
1. `Object.defineProperty(window, 'term', ...)` 拦截器被 ttyd 的 webpack bundle 绕过 — ttyd 在打包时捕获了原生 `Object.defineProperty` 引用，我们的拦截器从未被调用，导致 `hookTerm()`、`replayHistory()` 从未执行
2. 轮询检测到 `window.term` 时，ttyd 已调用 `term.open()` 并写完可见屏幕 — 此时清除 buffer 再只写 scrollback，可见屏幕变空且无新 WS 数据填充

**修复方案 — Phase A/B 双模式回放：**
- **Phase A**（`term.open()` 未调用）：只写 scrollback + `\x1b[NS` Scroll Up 序列把底部行推入 scrollback，让 ttyd WS 填充可见屏幕
- **Phase B**（`term.element` 存在，ttyd 已写完可见屏幕）：清除整个 buffer（`\x1b[H\x1b[2J\x1b[3J`），写入完整终端内容（scrollback + 可见屏幕），丢弃缓冲中 ttyd 的 WS 数据（它是重复的可见屏幕内容）

**关键改动：**
- 用 `setInterval` 轮询替代 `Object.defineProperty` 拦截器来检测 `window.term`
- `hookTerm()` 增加 `term.element` 检查：已存在时直接调用 `replayHistory(term, true)`，否则 hook `term.open()`
- 服务端 `capture-pane` 移除 `-E -1` 参数，返回完整终端内容（scrollback + 可见屏幕）
- `capture_history()` 增加 tmux session 不存在时的空字符串提前返回（ttyd 延迟创建 session）
- 添加 `__claudeHubReplayDone` 标志供测试轮询
- 移除 `if (!historyText) return;` 提前退出（hook/resize-guard 逻辑必须始终运行）

**新增 5 个 Playwright E2E 测试：**
- `test_scrollback_complete` — 200 行历史全部出现在 xterm scrollback
- `test_bottom_rows_preserved` — scrollback 行数与 tmux 一致
- `test_no_duplicate_visible_screen` — 无重复可见屏幕内容
- `test_empty_scrollback` — 空历史时干净加载
- `test_replay_with_active_output` — 历史和实时输出不交错

**CI 修复：**
- 修复 mypy 类型错误（conftest.py 缺类型注解、read_xterm_buffer 返回 Any）
- 添加缺失的 `client` AsyncClient fixture（test_health/test_tabs 需要）
- 添加 `types-requests` dev 依赖
- 移除 CI yaml 中未安装的 `--timeout=120` 标志

**迭代过程（本分支历次提交）：**
- `1cc28ed` 移除 `-J` flag，添加 write buffer 防止历史/实时数据交错
- `9015dac` 移动端键盘弹起 3 层防抖：CSS `100lvh`、xterm `onResize` debounce、`visualViewport` 键盘状态检测
- `1c153f0` 恢复 scrollback-only 回放，修复全量回放导致的可见屏幕重复
- `53a8780` 完整重写为 Phase A/B 模型 + 5 个 Playwright E2E 测试
- `6670033` CI 修复：mypy、client fixture、pytest-timeout

**Files**: terminal.py, ttyd_manager.py, test_terminal_replay.py, conftest.py, ci.yml, pyproject.toml

## 2026-04-13

### cd1e247 fix: preserve terminal scrollback across tab switches
- Tab switching no longer loses scrollback history
- **Files**: terminal.py, ttyd_manager.py, TerminalView.vue

## 2026-04-11

### 07300a6 feat: improve tab bar scrolling experience on mobile
- **Files**: TabBar.vue

### ffaddb2 chore: standardize backend port to 8173
- Consolidate all config, docs, scripts to use port 8173
- **Files**: README.md, config.py, docker/*, docs/DEPLOYMENT.md, scripts/*

### 5ccd61b fix: make backend CI checks pass
- Fix type annotations and import issues for mypy/black/isort
- **Files**: filesystem.py, tabs.py, terminal.py, main.py, ttyd_manager.py, tests/*

### 108108c fix: stabilize frontend lint step in CI
- Fix ESLint config and dependencies for CI
- **Files**: eslint.config.js, package.json

### 5394fea fix: align backend tooling and typing with CI checks
- Add missing type annotations across auth, api, models, services
- **Files**: api/*.py, auth/*.py, models/*.py, services/*.py, pyproject.toml

### 6e2172a fix: keep tmux CI session alive for validation
- **Files**: ci.yml

## 2026-04-10

### cc7682d fix: resolve terminal text selection by disabling tmux mouse mode
- Set `tmux mouse off` — tmux mouse mode intercepted all mouse events, preventing xterm.js native text selection
- Allow browser context menu when text is selected
- **Files**: terminal.py, ttyd_manager.py, TerminalView.vue

### e3f8ab2 fix: enable text selection and copy in terminal, prevent browser context menu
- Remove interfering CSS, add context menu guard for selected text
- **Files**: terminal.py, TerminalView.vue

## 2026-04-09

### 3679463 feat: add cursor agent terminal support
- New `AgentType.CURSOR` — launches user's shell instead of `claude` CLI
- Tab creation supports `agent_type` field (claude/cursor)
- **Files**: tabs.py, schemas.py, ttyd_manager.py, TabBar.vue, terminalStore.ts, types/index.ts, vite.config.ts, start.sh

## 2026-04-02

### 7e33500 fix: support updating commented env vars in start-temp-tunnel.sh
- **Files**: scripts/start-temp-tunnel.sh

## 2026-04-01

### ec55c80 fix: improve mobile terminal scrolling by removing aggressive CSS constraints
- **Files**: TerminalView.vue

### b44ba93 feat: skip auth for local network requests
- Private IPs (10.x, 172.16-31.x, 192.168.x, loopback) bypass Feishu auth
- **Files**: auth.py, dependencies.py, config.py

### c2fd589 feat: add tab rename and fix duplicate tab
- **Files**: TabBar.vue

### df930a0 feat: add layout memory and duplicate tab features
- Persist layout choice in localStorage, add duplicate tab button
- **Files**: TabBar.vue, terminalStore.ts

### 011f481 feat: add open_id whitelist support and improve WebSocket cookie parsing
- Add `AUTH_ALLOWED_OPEN_IDS` config, manually parse WS cookie header (FastAPI Cookie decorator unreliable on WS)
- **Files**: auth.py, dependencies.py, config.py

### 900bdf7 feat: add one-click temp tunnel scripts and update vite config
- `scripts/start-temp-tunnel.sh` — start backend + frontend + Cloudflare Tunnel
- `allowedHosts: true` in Vite config for tunnel support
- **Files**: vite.config.ts, scripts/*

### fbbbd47 feat: add Cloudflare Tunnel support for public hosting
- Cloudflared setup/run scripts, config example
- **Files**: scripts/*, docs/DEPLOYMENT.md

### efc9a70 feat: merge Feishu OAuth authentication and public deployment support
- Full Feishu OAuth 2.0 integration (login/callback/logout/session)
- Email whitelist, Nginx and frp config for public deployment
- DEPLOYMENT.md documentation
- **Files**: api/auth.py, auth/*.py, config.py, models/schemas.py, api/tabs.py, api/terminal.py, docker/*, docs/DEPLOYMENT.md

## 2026-03-27

### Initial: solo mode fix
- Fix solo mode to launch `IS_SANDBOX=1 claude --dangerously-skip-permissions` correctly
- Use `bash -c` wrapper instead of `tmux send-keys`
- Add file logging to `~/.claude_hub/logs/backend.log`
