# Voice Companion 4009 Handoff, Dynamic Hub/Dot Context & Wake-Word Continuous Mode

Date: 2026-12-08
Scope: `backend/claude_hub/api/voice.py`, `backend/claude_hub/services/voice/{companion,config,intent,preferences,session,wake}.py`, `frontend/src/features/chat/voice/{ChatVoicePanel.vue,useVoiceSession.ts,voiceProtocol.ts}`

## 1. Root Cause & Fix for 4009 `Voice mode is already open for this Chat`

### Symptoms and Root Causes

1. **Same-tab rapid mode switch (`Dot <-> Companion`) before `ready` arrives**:
   In `useVoiceSession.ts`, `stop(rememberClosure = true)` previously recorded `recentlyClosedConnections.set(connectionTabId, now + 30000)` only when `connected.value` was already `true`, and `connectionTabId` was only assigned after `POST /api/voice/tabs/{tab_id}/ticket` resolved. When a user opened Voice Mode (`direct`) and immediately clicked `Companion` before the first WebSocket received `ready`, `stop()` did not record the closure in `recentlyClosedConnections`. When the second WebSocket hit `_connections[tab_id]` on the server while the first connection was still initializing or tearing down, the server closed the second WebSocket with `4009` (`Voice mode is already open for this Chat`) and the client refused to retry, leaving the panel stuck in `Unavailable`.
2. **Cross-window or stale tab residual connection**:
   In `backend/claude_hub/api/voice.py`, `if tab_id in _connections:` unconditionally rejected any new ticket-authenticated WebSocket with `4009`. If another browser window or a lingering connection before TCP timeout still held `_connections[tab_id]`, the user's active window could never open Voice Mode for that Chat.

### Handoff & Non-Retryable Eviction Design

- **Server-side serialized takeover (`backend/claude_hub/api/voice.py`)**:
  - Each active WebSocket is tracked via `_ActiveVoiceConnection(tab_id, websocket, evicted, done, session)` under a per-tab `asyncio.Lock` (`_tab_handoff_locks[tab_id]`), while preserving `_connections[tab_id] = websocket` for external invariants and the global 16-tab capacity guard (`len(_connections) >= 16` still returns `4009` when 16 distinct tabs are active).
  - When a new ticket-authenticated WebSocket connects for `tab_id` and finds an existing connection, it sets `old_handle.evicted.set()`, sends `{"type": "error", "fatal": True, "code": "superseded", "message": "Voice mode was opened in another window or session."}` to the old socket, closes the old socket with code `4010`, and awaits `old_handle.done.wait()` (bounded by `5.0 s`).
  - The old connection's receive loop wakes immediately on `evicted`, runs its `finally` block (`session.close()`, cancelling tasks, `await session.aclose()` to commit Companion history and join in-flight native ASR/TTS inference), and signals `done.set()` before the new connection loads `VoiceHistoryStore`.
- **Client-side non-retryable eviction & pre-`ready` closure tracking (`useVoiceSession.ts`)**:
  - `connectionTabId` is set at the start of `start()` and `stop(true)` records `recentlyClosedConnections` whenever `connected.value || socket.value !== null || request !== null`, so any transient `4009` during rapid mode switching retries cleanly.
  - When a client receives `code === "superseded"` or WebSocket close code `4010`, it deletes `recentlyClosedConnections.delete(id)` and transitions to `error` (releasing microphone and audio playback hardware immediately) without scheduling a reconnect timer, preventing two open windows from entering a takeover ping-pong loop.

## 2. Dynamic Companion System Prompt Injection

### Design

- **Platform mechanics & ASR homophone anchors (`companion.py`)**:
  - `SYSTEM_PROMPT` now includes concise Claude Hub concepts: Workspaces and isolated feature worktrees, Hub Tasks and their lifecycle (`todo`, `working`, `review` / independent blind review `盲审`, `awaiting_acceptance` / human acceptance `待验收`, `needs_input`, `blocked`, `done`, `failed`), and the distinction between the personal secretary Chat (`Dot`, or a user-configured name such as `Ted` managing Focus and Tracked work) vs. ordinary Workspace coding Chats.
  - Added bilingual ASR homophone anchors (`CloudHub / 克劳德哈勃 -> Claude Hub`, `多特 / 到特 -> Dot`, `泰德 / 太德 / 特德 -> Ted`, `菲莉 / 费莉 -> Fairy`, `工作区 / 工作树 -> Workspace / worktree`, `忙审 -> 盲审`, `代验收 -> 待验收`, `伴声 / 半生 -> 伴生模式`).
- **Dynamic per-turn session context (`build_tab_companion_context` in `api/voice.py` & `VoiceCompanion.system_prompt`)**:
  - **Dot / Secretary Tab (`_is_dot(tab_id)`)**: reads Dot's configured identity name (e.g. `Ted`), active Focus items (`priority`, `title`, `why`, active step, `waiting_on`), and open Tracked Hub Tasks enriched with live `workspace_manager.tasks` status (including `blind review passed / awaiting_acceptance 待验收`) and workspace names without creating or mutating an uninitialized Dot home.
  - **Ordinary Workspace Tab**: resolves the tab's name, primary working agent provider (`claude`, `codex`, `maso`, `cursor`), chat mode, matched Workspace name and default branch, checkout directory basename, active Goal summary, and linked/workspace Hub Tasks with latest progress summary.
  - **Strict budget & secret redaction (`sanitize_companion_context`)**: strips any `[[RELAY]]` / `[[RECALL]]` control markers, redacts API keys (`sk-...`), Bearer tokens, secret assignments, credential URLs, emails, and user home paths, and caps the injected block at `<= 1600` characters so prefill latency (TTFT) is unaffected.

## 3. Wake-Word & Continuous Follow-Up State Machine

### Survey of Mainstream Voice & Agent Assistants

| Assistant System | Activation & Continuous Conversation Mechanism | Key Design Takeaways Adopted |
| --- | --- | --- |
| **Amazon Alexa (Follow-Up Mode)** | After wake word (`"Alexa"`) and assistant TTS completion, keeps mic in an active follow-up window (~5-8s) without re-waking; exits immediately on `"thank you"`, `"stop"`, or `"cancel"`. | Start the follow-up countdown **after TTS playback finishes** (not when LLM text generation finishes); support explicit exit/dismiss phrases to return to Standby immediately. |
| **Xiaomi XiaoAi (小爱同学连续对话)** | Supports both one-shot `"小爱同学 + 指令"` and wake-only `"小爱同学"` -> awake listening window -> multi-turn follow-up renewal after each TTS reply; filters non-directed side talk. | Support both one-shot `[wake word] + [instruction]` (automatically stripping the wake prefix before sending to the LLM) and wake-only `[wake word]` entering an `Awake` window; auto-renew `Follow-up` across consecutive follow-up turns. |
| **Apple Siri / HomePod & In-Car Voice Agents (NOMI / XiaoP)** | Tolerates prosodic greetings (`"Hey ..."`, `"你好..."`) and ASR phonetic variations; physical Push-to-Talk button bypasses wake word. | Tolerate optional greeting openers (`Hey`, `Hi`, `你好`, `嘿`) and Mandarin/English ASR homophones (`泰德/太德` for `Ted`, `菲莉/费莉` for `Fairy`); bypass Standby when **Hold to talk** is held or text is typed. |

### State Machine Specification (`backend/claude_hub/services/voice/wake.py` & `session.py`)

```
                    wake_word_enabled = false
               +---------------------------------+
               |               off               |
               +---------------------------------+
                 | wake_word_enabled = true
                 v
       +-------------------+   Wake-only ("Hey Ted", "菲莉")   +-------------------+
       |                   | -------------------------------> |                   |
       |      standby      | <------------------------------- |       awake       |
       | (ignore unwoken   |   Silent timeout (wake_window)   | (accepts speech   |
       |  speech & block   |   or dismiss phrase ("没事了")    |  without wake     |
       |  unwoken barge-in)|                                  |  word; strips     |
       +-------------------+                                  |  redundant prefix)|
         |               ^                                    +-------------------+
         | One-shot      | Silent timeout (follow_up_window)            |
         | "Hey Ted, X"  | or dismiss phrase ("退下吧", "that's all")    | User utterance
         | or PTT/text   | or microphone muted                          | accepted
         +---------------+----------------------------------------------+
                         |                                              |
                         |            +--------------------+            |
                         |            |  Turn processing & | <----------+
                         |            |    TTS playback    |
                         |            +--------------------+
                         |                      |
                         |                      | TTS playback / reply finishes
                         |                      v
                         |            +--------------------+
                         +----------- |     follow_up      | ---+ Follow-up speech
                                      | (no wake word      |    | renews turn &
                                      |  needed for next   | <--+ follow_up window
                                      |  follow-up turn)   |
                                      +--------------------+
```

1. **Standby (`standby`)**:
   - Microphone capture and VAD/ASR remain active, but any utterance that does not match a configured wake word (`Ted`, `Hey Ted`, `Fairy` by default) is ignored (`reason="wake_word_standby"`).
   - Unwoken speech never triggers `input_candidate`, never invokes the LLM barge-in classifier, never interrupts TTS in `_run_early_barge_probe`, and never ducks browser playback gain in `useVoiceSession.ts`.
2. **Awake (`awake`)**:
   - Entered when the user speaks only the wake word (`"Ted"`, `"Hey Ted"`, `"你好菲莉"`) for `wake_window_seconds` (default `8.0 s`, configurable `2..60 s`), or immediately without a countdown while a one-shot `[wake word] + [command]` turn is being processed.
   - If no valid utterance is spoken before `wake_window_seconds` elapses (waiting if VAD speech or recognition is actively in progress), the session transitions back to `standby` (`reason="timeout"`).
3. **Follow-up (`follow_up`) & Hold-to-Talk (`bypass_wake`)**:
   - Entered only after all assistant output has settled (`_has_pending_assistant_output() == False`: LLM reply stream finished, Direct mode worker `TURN_COMPLETED` observed when applicable, TTS synthesis `_synthesizing_speech` finished, `_speech` queue empty, `_unplayed_audio` drained, and browser `_playing == False`) for `follow_up_window_seconds` (default `10.0 s`, configurable `2..60 s`).
   - Hold-to-talk snapshots `bypass_wake=True` directly onto captured/flushed `_Utterance` items and clears `_ptt_bypass_active` on `flush_audio` / `ptt: false` / `_enter_standby`, while `set_muted(True, cancel=False)` preserves wake state while a flushed PTT utterance is still in flight.
   - Any spoken follow-up question within the window is accepted without requiring a wake word (redundant wake prefixes are still stripped cleanly) and automatically renews a fresh `follow_up` window after the next reply finishes.
   - Speaking a dismiss phrase (`"没事了"`, `"退下吧"`, `"不用了谢谢"`, `"先这样吧"`, `"never mind"`, `"that's all"`, `"go to sleep"`) immediately transitions back to `standby` (`reason="dismissed"`) without calling the LLM.
4. **Persistence & UI**:
   - `WakeWordPolicy` (`enabled`, `wake_words`, `wake_window_seconds`, `follow_up_window_seconds`) is persisted atomically in `<runtime_home>/voice/preferences.json` (`PUT /api/voice/wake-policy` and WebSocket `wake_policy`), exposed in `GET /api/voice/status` and `ready`, and mirrored in `localStorage`.
   - `ChatVoicePanel.vue` displays a live `Standby` / `Awake` / `Follow-up` badge and status prompt in the header strip and provides wake-word toggle, custom wake-word list, and window duration controls in the **Voice settings** popover.

## 4. Verification Summary

- Backend unit & integration tests:
  - `./scripts/verify.sh backend-tests -- tests/test_voice_handoff_context_wake.py tests/test_voice_mode.py tests/test_voice_session.py tests/test_voice_intent_barge_in.py tests/test_voice_companion_provider.py -q`
- Frontend unit tests, lint, typecheck & build:
  - `node --test frontend/tests/chatVoiceProtocol.test.mjs frontend/tests/chatVoiceSession.test.mjs`
  - `./scripts/verify.sh all`
