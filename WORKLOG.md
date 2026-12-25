# Claude Hub - Development Worklog

> AI-friendly troubleshooting reference. Each entry documents a real bug encountered during development, its root cause, and the fix applied.

## Bug #1: New Terminal Tab Creation Appears Silent

**Symptom**: Clicking "+" button and entering a tab name does nothing — no new tab appears, no error shown.

**Root Cause**: Pinia store state destructured without `storeToRefs()` in `TabBar.vue` and `App.vue`. Plain destructuring (`const { tabs, activeTabId } = store`) loses Vue reactivity — the template binds to a snapshot, not the live ref.

**Fix**: Use `storeToRefs(store)` for all reactive state/getters; keep actions accessed directly from `store`.

**Files Changed**:
- `frontend/src/components/TabBar.vue`
- `frontend/src/App.vue`

**Key Lesson**: In Pinia `setup()` stores, state (`ref`) and getters (`computed`) MUST be extracted via `storeToRefs()`. Actions (plain functions) can be destructured directly.

---

## Bug #2: Terminal iframe Shows Blank Black Screen

**Symptom**: Tab is created, ttyd process is running, but the iframe area is completely black with no content.

**Root Cause**: The backend HTTP proxy (`terminal.py`) forwards ttyd's response headers as-is, including `content-encoding: gzip`. However, `httpx.AsyncClient` automatically decompresses gzip responses before returning the body. The result: the browser receives an uncompressed body but the header claims it's gzip, so the browser fails to decode it → blank iframe.

**Fix**: Strip hop-by-hop and encoding headers (`content-encoding`, `transfer-encoding`, `content-length`, `connection`) from proxied responses, then set a fresh `content-length` on the actual (decompressed) body.

**Files Changed**:
- `backend/claude_hub/api/terminal.py`

**Key Lesson**: When using `httpx` as a reverse proxy, it transparently decompresses responses. You must remove the original `content-encoding` header before forwarding to the client, or the client will double-decompress and get garbage.

---

## Bug #3: WebSocket URL Rewriting Corrupts ttyd Page

**Symptom**: Even after fixing the gzip issue, the terminal shows "Press ↵ to Reconnect" — WebSocket fails immediately.

**Root Cause**: The proxy code rewrote `/ws` references in the HTML to redirect WebSocket connections. But:
1. `html.replace("/ws", ws_url)` is a global substring replace — it corrupts unrelated strings containing `/ws` (e.g. `/workspace`).
2. Multiple regex rules each matched the same `"/ws"` string, producing a doubled path like `/api/terminal/proxy/{id}/api/terminal/proxy/{id}/ws`.
3. **ttyd doesn't need rewriting at all** — its JS constructs the WebSocket URL dynamically from `window.location.pathname + "/ws"`, which is already correct when served behind the proxy path.

**Fix**: Remove all HTML rewriting logic entirely. ttyd's built-in relative URL construction handles proxy paths natively.

**Files Changed**:
- `backend/claude_hub/api/terminal.py`

**Key Lesson**: Before writing URL-rewriting proxy logic, check if the upstream app already uses relative URL construction (e.g. `window.location`). If so, rewriting is unnecessary and harmful.

---

## Bug #4: WebSocket Connection Fails with Code 1006

**Symptom**: ttyd page loads, but WebSocket connection drops immediately with code 1006 (Abnormal Closure). Console shows `WebSocket connection to 'ws://...' failed`.

**Root Cause**: ttyd's JavaScript opens WebSocket with subprotocol `["tty"]`: `new WebSocket(url, ["tty"])`. The backend proxy:
1. Called `websocket.accept()` without echoing back the `tty` subprotocol → browser rejects the handshake.
2. Called `websockets.connect(server_uri)` to ttyd without specifying the `tty` subprotocol → ttyd may reject or misbehave.

**Fix**: Accept with `websocket.accept(subprotocol="tty")` and connect with `websockets.connect(uri, subprotocols=["tty"])`.

**Files Changed**:
- `backend/claude_hub/api/terminal.py`

**Key Lesson**: When building a WebSocket reverse proxy, you must forward subprotocol negotiation. Check what subprotocols the upstream server expects (inspect JS source for `new WebSocket(url, [...])`).

---

## Bug #5: Vite Dev Proxy Doesn't Forward WebSocket

**Symptom**: WebSocket works when tested directly against backend (port 8173), but fails through Vite dev server (port 5173).

**Root Cause**: Vite proxy config for `/api` lacked `ws: true`. WebSocket upgrade requests starting with `/api/` were not being proxied to the backend.

**Fix**: Add `ws: true` to the `/api` proxy entry in `vite.config.ts`. Remove the unused standalone `/ws` proxy entry.

**Files Changed**:
- `frontend/vite.config.ts`

**Key Lesson**: Vite's `server.proxy` requires explicit `ws: true` per entry to handle WebSocket upgrade requests. HTTP and WebSocket proxying are configured independently.

---

## Bug #6: Terminal Runs Plain Shell Instead of Claude

**Symptom**: Terminal connects and is interactive, but shows a regular shell prompt instead of the Claude CLI.

**Root Cause**: `ttyd_manager.py` defaults to `os.environ.get("SHELL", "/bin/bash")` — the user's login shell, not the Claude CLI.

**Fix**: Add `default_command: str = "claude"` to `config.py` settings. Update `ttyd_manager.py` to use `settings.default_command` as the default.

**Files Changed**:
- `backend/claude_hub/config.py`
- `backend/claude_hub/services/ttyd_manager.py`

**Key Lesson**: Configurable defaults belong in the settings layer, not hardcoded in service code.

---

## Bug #7: Duplicate and Fork Fail with "Failed to duplicate tab"

**Symptom**: Every Chat duplicate, fork and new session fails with a generic toast; the backend log shows `Duplicating tab …` or `Forking tab …` with no traceback and no following `create_tab called with` line.

**Root Cause**: `create_tab` compared `len(self.processes)` with `max_total_tabs` (200). Archived sessions stay in `processes` and `tabs.json` after releasing their runtime, so 170 archived plus 30 live sessions reached the limit. The duplicate route did not map `TabLimitExceededError`, and the store discarded the response body, so the reason never reached the user.

**Fix**: Count only non-archived sessions, check the same limit before unarchiving, return 429 with the reason from duplicate and unarchive, and include the server's `detail` in the store's error toasts.

**Files Changed**:
- `backend/claude_hub/services/ttyd_manager.py`
- `backend/claude_hub/api/tabs.py`
- `frontend/src/stores/terminalStore.ts`

**Key Lesson**: A resource limit must count only the records that hold that resource. When a request fails before its first log line, check guards that run before that line.

---

## Bug #8: Switched Hub Sub-Agent Sessions Cannot Open or Resume Direct Interaction

**Symptom**: Clicking a finished `claude-hub agent run` sub-agent in the `Agents` dock or inline link either does nothing (unless the Archive modal was opened first), or restores the tab into an invisible ghost state where sending a follow-up message in a Codex sub-agent starts a fresh thread instead of continuing the sub-agent's conversation.

**Root Cause**:
1. `toSubagentJumpChip` checked `options.archivedTabIds.has(summary.tab_id)`, which is empty until `fetchArchivedTabs()` is manually triggered by opening the Archive modal, so auto-archived sub-agents called `setActiveTab` (a no-op for archived tabs) instead of `unarchiveTab`.
2. `_start_missing_tab_identity_safe` (`manager/tabs.py`), `start_all_tabs` (`startup.py`), and `_schedule_codex_discovery` (`attribution.py`) treated `SessionKind.CHAT` Codex tabs as TUI rollout tabs, polling `~/.codex/sessions` for a TUI process that does not exist (`SessionKind.CHAT` runs `/bin/bash` in tmux while `CodexAppServerTransport` owns the conversation) and calling `_quarantine_codex_tab`, which wiped `agent_session_id = None` and set `resume_quarantined = True`.
3. Unarchiving a sub-agent tab cleared `subagent_id` and `parent_tab_id` but left display-only `workspace_id`/`workspace_name` (`workspace_role = None`), causing both the main Chat list (`!tab.workspace_id`) and Workspace Subagents list (`Boolean(tab.parent_tab_id)`) to hide the tab.

**Fix**:
- Mark `!live && state === 'closed'` sub-agents as `archived` in `toSubagentJumpChip` and fall back to `unarchiveTab` in `useParentSubagents.jump` when the tab is absent from `terminalStore.tabs`.
- Exclude `SessionKind.CHAT` from all TUI Codex rollout attribution/quarantine paths (`tabs.py`, `startup.py`, `attribution.py`) and clear `resume_quarantined` on unarchive/state load.
- Clear display-only `workspace_id`/`workspace_name` in `_detach_subagent_process`, detach on web user send (`dispatch.py`), and detach instead of auto-archiving when a user views a sub-agent tab during the 3s grace window (`subagents.py`).

**Files Changed**:
- `backend/claude_hub/services/terminal_runtime/manager/{tabs,startup,attribution,retirement,state,host}.py`
- `backend/claude_hub/services/subagents.py`
- `backend/claude_hub/api/routes/agent_stream/{dispatch,runtime}.py`
- `frontend/src/features/chat/presentation/{subagentJump,hubSubagentThread}.ts`
- `frontend/src/features/chat/controllers/{useParentSubagents,nativeSubagentDock}.ts`
- `frontend/src/features/chat/components/{ChatNativeSubagentOverlay,ChatSubagentRow,ChatHubSubagentLink}.vue`

**Key Lesson**: `SessionKind.CHAT` and `SessionKind.TERMINAL` have distinct session-identity owners (`ProviderSession` vs. TUI rollout scanner); lifecycle hooks on `TTYDManager` must guard TUI-only attribution by `session_kind != SessionKind.CHAT`, and detaching a child tab must clear all parent-derived display metadata so sidebar predicates remain partitioning.

---

## Bug #9: Feishu Poller / Realtime Router ~85% MainThread CPU Burn and CA Bundle Re-Reads

**Symptom**: Live `uvicorn` sustained ~85% `MainThread` CPU and accumulated 23+ GB of `/proc/<pid>/io` `rchar` within minutes while Feishu web-session polling and real-time event routing were active.

**Root Cause**:
1. `FeishuWebClient._do_request` (`feishu_web_session/client.py`) constructed and closed a fresh `create_async_client(...)` on every HTTP poll request, and `create_async_client` (`proxy_rules.py`) left `verify=True`, causing `httpx` to call `ssl.create_default_context()` and re-parse CA PEM bundles from disk on `MainThread` every request while discarding TCP/TLS keep-alive pools.
2. `FeishuRealtimeEventRouter.has_owner_replied` and `owner_active_in_p2p` (`feishu_realtime_events.py`) walked `wt._msg_cache` on `MainThread`, calling `describe(c.type, c.content, "")` (protobuf decode + rich-text AST walk) and `self._chat_keys(..., wt)` (re-running `_sync_transport_chats(wt)` inside the inner loop) before cheap sender, timestamp/position, scope, and chat-key filters.

**Fix**:
- Cache thread-local default `ssl.SSLContext` instances in `proxy_rules.py` keyed by `(threading.get_ident(), cert_file, _stat_sig(cert_file), cert_dir, _stat_sig(cert_dir))` and pass `verify=default_ssl_context()` when `verify is True`.
- Pool `httpx.AsyncClient` instances across `FeishuWebClient` instances in a module-level `WeakKeyDictionary[AbstractEventLoop, ...]` keyed by `(proxy_url, ssl_context_cache_key(), timeout)` for `follow_redirects=False`, with a stateless `_NullCookieJar` (preventing concurrent `Set-Cookie` races during `response.aread()`), neutral `base_url`, lifespan teardown (`close_pooled_feishu_http_clients` in `main.py`), and one-shot fallback when `follow_redirects=True` or `create_async_client` is monkeypatched.
- Call `_sync_transport_chats` once before scanning `_msg_cache`, skip redundant `_link_pair`/`_link_chat_pair` set rebuilds, and evaluate cheap sender/scope/time/chat predicates before calling `describe()` in `has_owner_replied` and `owner_active_in_p2p`.

**Files Changed**:
- `backend/claude_hub/main.py`
- `backend/claude_hub/services/proxy_rules.py`
- `backend/claude_hub/services/feishu_web_session/client.py`
- `backend/claude_hub/services/feishu_realtime_events.py`

**Key Lesson**: Never leave `httpx` client construction (`verify=True` -> `ssl.create_default_context()`) or protobuf/AST message decoding inside high-frequency MainThread polling or cache-scan loops; cache immutable TLS contexts by cert env keys, bind pooled async clients to `(running_loop, proxy_signature)`, and evaluate O(1) identity/timestamp predicates before decoding rich message payloads.

---

## Bug #10: `/health` at 9.8 s and Hanging Session List from Whole-Document Commits

**Symptom**: On the primary Hub (:8173) `/health` took 9.8 s, the session list more than 16 s to first byte, and the Python main thread held 100% of one CPU core. Stack samples landed in `ChatMessageInbox._save()` and in workspace state persistence.

**Root Cause**: Every inbox state touch – including pump retries that re-reported an unchanged waiting reason – ran `_dump()` over all 5,867 envelopes (~16 MB of row JSON), parsed the result back with `json.loads`, and diffed the full `document_rows` table (265 ms per commit, of which 205 ms was the JSON round-trip). Workspace patrol steps rewrote the whole 8,533-row board document (~630 ms) per changed record, so a single patrol tick blocked the event loop for 1.6 s.

**Fix**:
- Add `local_storage.write_document_slice` (one `BEGIN IMMEDIATE` transaction that replaces whole fields, updates named records by stored identity, appends new ones, drops stale rows of replaced fields, skips byte-identical rows) plus `document_collection_size`, and raise `DocumentNotSliceable` when the shape cannot absorb the merge so callers fall back to the authoritative full write.
- Commit the Chat inbox per changed envelope (`chat_message_inbox_persistence.py`), keep `_save()` without `dirty` as the full-write path for shared-container mutations, skip writes when a parking reason is unchanged (keeping `updated_at` so timeout fences still measure progress), and compact expired tombstones to their replay-guard identity.
- Commit patrol observations per record (`monitoring/slices.py`): session status refresh, Task liveness claims, lifecycle marks, attention notices and report reconciliation write only the rows they changed, append `persist=False` mailbox events in the same commit, wake waiters after the commit, and refresh the derived Markdown snapshot through a whole-state commit at least every 60 s.

**Files Changed**:
- `backend/claude_hub/services/local_storage.py`
- `backend/claude_hub/services/chat_message_inbox.py`
- `backend/claude_hub/services/chat_message_inbox_persistence.py`
- `backend/claude_hub/services/workspace_manager/monitoring/{slices,liveness,refresh,reports}.py`

**Key Lesson**: A document store that rewrites the whole document per mutation makes commit cost follow history size, not change size; give the writer a row-level entry point (and an explicit "cannot express this shape" signal) before adding callers that touch it on a timer. Measured: patrol tick 2,112 ms -> 30.5 ms, `/health` p99 2,070 ms -> 1.43 ms on copies of the production documents.

---

## Bug #11: One Uncertain Hub Message Permanently Blocks a Chat's Queued Messages

**Symptom**: A Hub message that ends up `uncertain` ("Delivery uncertain") is followed by several `queued` messages that never advance, even though the Chat tab completes later turns and is idle. The queue only clears when the cards are dismissed by hand.

**Root Cause**: A failed provider submit publishes `turn_completed` with `delivery_rejected=true`. `inspect_chat_delivery` treated every such tombstone as `started` (to avoid replay), and `reconcile` had no exit for a direct `uncertain` receipt, so the ambiguity was permanent. Because `blocks_queue` is true for `uncertain` and `pump()` stops at any `uncertain` item, that sink was also a permanent FIFO fence.

**Fix**: Evidence now separates `rejected` (the submit failed before the transport confirmed a provider write) from `started` (`delivery_uncertain`: the provider may own the turn), and both stay non-terminal: a bare `delivery_rejected` is not proof of non-delivery on every provider, because a stdin-based provider can fail after the prompt left. Instead of replaying, `reconcile` releases the *queue fence*: `pump()` ignores an `uncertain` receipt once `queue_released` is set by a rejection, by a durable idle plus strictly newer real turn (ordered by stream sequence), or by a 10-minute bounded window. The receipt stays visible with Dismiss (`POST .../dismiss`) and Retry (fresh `hub-message-<id>-r<n>` turn id); bare `DELETE` stays unsent-only.

**Files Changed**:
- `backend/claude_hub/services/chat_delivery_evidence.py`
- `backend/claude_hub/services/chat_message_inbox.py`
- `backend/claude_hub/services/agent_stream/store.py`
- `backend/claude_hub/api/routes/agent_stream/messages.py`
- `backend/claude_hub/models/chat_message.py`
- `frontend/src/features/chat/components/ChatMessageInbox.vue`
- `frontend/src/features/chat/presentation/chatMessageInbox.ts`

**Key Lesson**: "Might have reached the provider" and "provably never reached the provider" are different durable facts. A queue fence may only be held by a receipt whose delivery is still genuinely unknown, and every non-terminal state needs a durable exit that ends in a terminal state.

## Bug #12: Antigravity "Verification Required" Fails an Otherwise Healthy Turn

**Symptom**: Antigravity Chat sessions intermittently show a red error box containing only the literal `Verification Required` and the active turn fails, always mid-turn after tool steps. The same account works again on the very next message with no re-login.

**Root Cause**: The upstream model endpoint intermittently answers `streamGenerateContent` with HTTP `403` / gRPC `PERMISSION_DENIED` and the text `Verify your account to continue.` The `agy` CLI maps this onto its `AuthResult_VerificationRequired` path and emits the bare label `Verification Required` on the stream-json `result`/`error_message` records. Its API retry predicate only retries `408`/`429` among `4xx`, so a `403` is never retried in-process and the process exits. The Hub classifier then treated any `403`/`PERMISSION_DENIED` text as a non-retryable fatal error, so the existing bounded in-turn recovery never ran. The challenge is server-side and transient: the next freshly spawned process reusing the identical token and account serves many successful requests with no `403`.

**Fix**: Recognize only the narrowly-worded verify-account challenge as transient and retryable. `_is_account_verification_challenge()` matches the bare label and the detailed transport/browser wording; `_has_non_retryable_antigravity_error()` exempts it before the generic `403`/`forbidden` markers, and `_is_retryable_antigravity_error()` returns retryable for it. The provider's existing recovery paths consume these classifiers, so the bounded process rotation resumes with `--conversation <id>` and the continuation prompt with no provider change. A genuine `403` without the verify wording stays fatal. After retries are exhausted, `_actionable_verification_error()` replaces the opaque literal with browser-verification guidance that carries no account identifier or credential.

**Files Changed**:
- `backend/claude_hub/services/agent_stream/antigravity_events.py`
- `backend/tests/test_antigravity_native.py`
- `docs/working-logs/2026-12-11-antigravity-verification-required.md`

**Key Lesson**: An HTTP status code alone is not a reliable retry verdict. A `403` can be a transient, recoverable account check when the response carries a specific verification wording, while a `403` without it is a genuine denial. Carve out the known-recoverable form by content first, then let the generic fatal rule handle everything else, and give the exhausted-retry case an actionable message instead of the provider's opaque short label.

## Bug #13: Replaying the Sub-Agent Time Budget Dropped the Injected Continuation Turn and the Timeout Lease

**Symptom**: A Chat turn driven by an external waiter (Feishu bridge, `dispatch_tab_chat_and_wait`) that receives a background child result in place never returns: it runs to its deadline and raises `TimeoutError`, and the cancellation it issues targets a turn that already ended. Separately, when a timed-out sub-agent's resume fails to persist, the documented retry with the same `call_id` is rejected with `409 Only subagents created with keep=true accept follow-up turns`, and the Chat tab is never archived.

**Root Cause**: Two cross-feature seams. (1) `main` closes an injected turn with `status=cancelled, steered, injected, superseded_by_turn_id=<continuation>`; the waiter adopted the continuation only into `expected_turn_id`, while the activity-aware deadline had replaced the event filter with `accepted_turn_ids` and moved progress, wind-down and `cancel_turn` onto `live_turn_id`. Neither was updated, so every continuation event was discarded and every probe asked about the superseded turn. (2) `SubagentService.send()` cleared `record.retain_until` and cancelled the retention reaper before its atomic save so the reaper could not close the Chat under a live turn; the rollback path restored `record.turns` but not the lease, leaving the record unresumable and unreapable.

**Fix**: Adopting an injected continuation now updates `expected_turn_id`, `live_turn_id` and `accepted_turn_ids` together. A failed resume save restores `retain_until` and re-arms `schedule_retention_reaper` for the timed-out turn.

**Files Changed**:
- `backend/claude_hub/api/routes/agent_stream/dispatch.py`
- `backend/claude_hub/services/subagents.py`
- `backend/tests/test_subagent_result_injection.py`
- `backend/tests/test_subagents.py`
- `docs/working-logs/2026-12-14-subagent-timeout-rebase.md`

**Key Lesson**: When one branch replaces an identity check with a set plus a "live id" variable, every later handoff point that mutates the original id must mutate all of them; a textual merge cannot see that. And any lease or timer a function clears before its atomic save has to be part of that save's rollback, or a retryable failure becomes a permanent one.

## Bug #14: One "Fork from here" Click Sometimes Left Two or Three Sessions

**Symptom**: Clicking "Fork from here" once occasionally produced two or three sessions named `… (fork)` in the sidebar, sometimes two rows for a single session.

**Root Cause**: Four independent gaps in the same lane.

1. The fork endpoint had no request identity: `POST /api/tabs/{id}/fork` created a tab per delivery, so any second delivery of one user action created a second real session.
2. The only client guard was `forkingOrdinal`, a ref inside each pane's `useChatActions`. `TerminalPane.vue` caches one `StructuredPane` per tab with `KeepAlive :max="8"`; activating a ninth tab evicts the instance, so a pane remounted while its fork was running started again with `forkingOrdinal = null` and its Fork button was enabled even though the request was still in flight.
3. `forkTab` aborts the request after `FORK_TIMEOUT_MS = 30000`, but the Hub keeps building the tab. The retry prompted by "Fork timed out — please try again" created a second session next to the one the first attempt eventually produced.
4. `tabs.value.unshift(newTab)` was not idempotent. A poll-started `GET /api/tabs` can resolve while the fork request is in flight, already contain the new session, and be applied first; the fork response then prepended the same tab id, so the sidebar rendered two rows (and the cached tab summary persisted the duplicate). Additionally, the turn `v-memo` in `ChatTimeline.vue` watched only `forkingOrdinal === ordinal`, so turns other than the clicked one kept their pre-fork enabled button (`:disabled="forkingOrdinal !== null"` never re-rendered for them).

**Fix**: The store now owns fork mutual exclusion (`forkPending` per fork point, `isForkInFlight(tabId)`) and sends one `request_id` per logical fork, reused by a retry after a timeout. The Hub keeps per `(source tab, request_id)` records and runs the attempt in its own shielded task: a replay returns the tab the first delivery created, a duplicate arriving mid-fork joins it, and a dead/archived/expired record never answers. New sessions are inserted with `upsertTabAtTop` (one row per tab id), and the Chat memo watches the shared `forkBusy` flag from `controllers/forkGate.ts`.

**Files Changed**:
- `backend/claude_hub/api/tabs.py`
- `backend/claude_hub/config.py`
- `backend/claude_hub/services/terminal_runtime/manager/create.py`
- `backend/claude_hub/services/terminal_runtime/manager/host.py`
- `frontend/src/stores/terminal/index.ts`
- `frontend/src/stores/terminal/helpers.ts`
- `frontend/src/features/chat/controllers/useChatActions.ts`
- `frontend/src/features/chat/controllers/forkGate.ts`
- `frontend/src/features/chat/components/ChatTurn.vue`
- `frontend/src/features/chat/components/ChatTimeline.vue`
- `backend/tests/test_ttyd_manager.py`
- `backend/tests/test_tabs.py`
- `frontend/tests/forkFromTurn.test.mjs`
- `frontend/tests/chatForkGate.test.mjs`
- `docs/working-logs/2026-12-23-fork-duplicate-sessions.md`

**Key Lesson**: A "prevent double submit" lock belongs where the request lives, not in the component that started it — a `KeepAlive` cache silently recreates component state while the request keeps running. And a client-side timeout does not tell the server to stop: a write that can finish after the client gave up needs a server-side idempotency key, or the documented retry creates a duplicate.

## Bug #15: Wide-Screen Subagents Rail Stretched Full Height and Cut Through Bottom Efficiency Banner and Composer

**Symptom**: On wide desktop panes, the right-side Subagents rail rendered as a full-height vertical strip with a bare left border line (and a dark background slab on illustrated palettes) that ran all the way down across the bottom session efficiency banner and composer input area, even when only two rows were active. On medium-wide panes (`1360px`–`1484px`), the rail also overlapped the right edge of the centered `860px` chat and composer column.

**Root Cause**: Four compounding regressions introduced during the unified dock rewrite:
1. `.work-dock-rail` used `position: absolute; top: 40px; right: 12px; bottom: 84px; border-left: 1px solid ...` with no card border, radius, glass backdrop, or shadow. Because `bottom: 84px` is shorter than the combined bottom stack (`.structured-composer` + `.chat-efficiency-banner` + optional `.goal-status` / `.message-inbox` = `136px`–`250px+`), the rail stretched straight over the bottom bars and composer.
2. `CHAT_COLUMN_PX` was lowered from `900` to `820`, narrower than the actual `860px` `.structured-timeline-content` and `.composer-shell` max-width, causing up to `12px` horizontal overlap before the rail width capped.
3. `theme-treatments.css` bundled `.subagent-rail` into the borderless footer rule (`:is(.structured-composer, .message-inbox, .subagent-rail)`), giving it `background-color: var(--ch-color-main-bg)` and a dimmed `border-top-color` on illustrated palettes.
4. Neither `.work-dock-rail` nor `.work-dock-popover` tracked the live height of the bottom dock stack when computing `max-height`.

**Fix**:
- Restored `.work-dock-rail` in `ChatUnifiedWorkDock.vue` to a content-hugging frosted-glass floating card (`top: 38px; right: 8px`, `border`, `border-radius`, `backdrop-filter: blur(8px)`, `box-shadow`, `overflow-y: auto`), removing `bottom: 84px` and `border-left` while keeping `<Teleport>` to `.terminal-pane`.
- Added `frontend/src/features/chat/presentation/workDockLayout.ts` restoring `CHAT_COLUMN_PX = 900`, `RAIL_MIN_PX = 230`, `RAIL_MAX_PX = 300`, `RAIL_GUTTER_INSET_PX = 24`, plus pure `computeRailMaxHeight`, `computePopoverMaxHeight`, and `computePopoverMaxWidth` helpers.
- Observed `.structured-timeline` (via `ResizeObserver`) and `.pane-structured` / `.structured-pane` (via `MutationObserver`) to measure the exact live bottom dock inset and dynamically cap both rail and desktop popover `max-height` above the bottom banner/composer stack; restored `claude-hub:subagent-rail-collapsed` persistence.
- Split `.subagent-rail` out of the borderless footer rule in `theme-treatments.css` to keep an opaque `--ch-color-surface-raised` card surface on illustrated palettes.

**Files Changed**:
- `frontend/src/features/chat/presentation/workDockLayout.ts`
- `frontend/src/features/chat/components/ChatUnifiedWorkDock.vue`
- `frontend/src/features/app-shell/styles/theme-treatments.css`
- `frontend/tests/unifiedWorkDockPending.test.mjs`
- `CHANGELOG.md`
- `WORKLOG.md`

**Key Lesson**: An ambient floating overlay anchored to `.terminal-pane` sits in a higher stacking context than `.pane-structured`. Its height must hug content and derive `max-height` dynamically from `.structured-timeline`'s bottom edge rather than hardcoding `bottom: 84px`, and its horizontal gutter threshold must stay wider than the actual `860px` chat/composer column.

## Bug #16: Sleep Evolution Approval Notification Arrived Without Its Buttons

**Symptom**: The nightly Sleep Evolution digest notice showed up in Feishu as a title plus one line of the old English summary, with no `[合并生效]` / `[看 diff]` / `[驳回]` buttons, and approving still had to happen by replying in chat. No Hub log said anything was wrong: the send returned success and no fallback/retry warning was emitted.

**Root Cause**: `build_sleep_evolution_digest_card` emitted a Feishu **Schema 2.0** card (`"schema": "2.0"`, `"body": {"elements": …}`). For a client/tenant that only renders card 1.0, `POST /open-apis/im/v1/messages` still answers `code=0`, and the server stores and displays a downgraded card: the title plus a "please upgrade your client to view this content" line. The body (markdown, buttons, `column_set`) is discarded during that render, so the Hub saw a 200 and the user saw a useless card. Reading the message back through `GET /open-apis/im/v1/messages` proved it: the stored body was `{"title": …, "elements": [[{img}, {text: "请升级至最新版本客户端，以查看内容"}]]}`, identical for every interactive card this Bot had sent.

**Fix**:
- Emit card **1.0** from `build_sleep_evolution_digest_card` (`config`/`header`/`elements`, `div` + `lark_md` text, `action` element with the three buttons carrying their callback payload in `value`), keeping `config.update_multi` so `PATCH /im/v1/messages/:id` card updates still pass `patch_message_card`'s shared-card guard. `card.action.trigger` already reads `action.value`, so the callback path needed no change.
- Render digest v2 fields in the label-light layout the maintainer picked after reviewing rendered samples: one clean `**结论**：…` line plus a quiet `` `digest-…` · 候选 N 项 · 待处理 M 项 `` line; each item is a single title line carrying the raw `outlet` token in code style inside square brackets plus `change_summary` (or the derived `change_stats`/`diff_stat`) in Chinese parentheses, followed by a plain `- ` list — `highlights` as 2-4 bullets that keep their bold/inline code, `mr_url` as the list's last entry (`- **MR 链接**：[查看 MR](url)` / `[MR !57](url)` / `MR !57`) — with no `**目标**`/`**改了什么**`/`**踩坑证据**`/`改动统计` label stacking, and an optional top-level `recommendation` (legacy `footer` aliases kept) closing the card as `**建议**：…`. Titles get 140 characters and are cut at a sentence/clause boundary instead of mid-word. Every v1 field is still read: `friction_evidence` is split on its `(1) (2) (3)` markers into the same `- ` list, an item without an outlet degrades to a title line with no code tag and never prints the `待查看 diff` placeholder, and `change_stats`/`files_changed` still feed the parenthetical statistics.
- Collapse `/home/<user>/…` and `/Users/<user>/…` to `~` anywhere in the rendered text (title, summary, evidence, statistics) so a machine-local path cannot leak onto a public card; the item target scope is no longer rendered at all.
- Stop offering approvals that cannot be answered: `push_to_tab` passes `include_actions=bool(getattr(effective, "callback_enabled", False))` into `promote_sleep_evolution_digest_card`, which threads `include_actions` (default `True`) through `build_sleep_evolution_digest_card_by_id` into `build_sleep_evolution_digest_card`. With `include_actions=False` the card keeps every section (conclusion, title line plus parenthetical change overview, `- ` bullets, MR entry, batch line) and omits only the per-item `action` block, closing with a default `**建议**` that asks for a text reply when the digest supplies no `recommendation` of its own.
- Stop the promotion from degrading silently: `push_to_tab` logs the promotion decision (promoted / digest JSON missing), tolerates 4-16 hex suffix ids, and falls back to the summary notice when the card build raises instead of losing the notice.

**Files Changed**:
- `backend/claude_hub/services/sleep_evolution.py`
- `backend/claude_hub/api/feishu_bot.py`
- `backend/tests/test_attention_topic_sleep_evolution.py`
- `CHANGELOG.md`
- `WORKLOG.md`

**Key Lesson**: A Feishu message API `code=0` only proves the payload was accepted, not that it will render. Verify a card by reading the message back (`GET /open-apis/im/v1/messages`) and checking the stored body still contains the elements and buttons; when a client cannot render a card schema, Feishu replaces the body with a client-upgrade placeholder and keeps answering success.

## Environment Notes

- **System proxy** (`http_proxy=127.0.0.1:7890`) was active on the dev machine. The backend already handles this by clearing proxy env vars at import time and using `trust_env=False` on httpx. But `curl` commands during debugging needed `--noproxy '*'` to avoid false 502 errors.
- **ttyd version**: 1.7.7 (Homebrew, macOS ARM). WebSocket subprotocol `tty` is mandatory in this version.
- **Claude CLI version**: 2.1.77 (Claude Code, installed via nvm/Node.js).

