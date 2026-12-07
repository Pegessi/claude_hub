# Interrupted-Turn Context Continuation Across Providers (2026-12-07)

## Symptom

When a user sent an initial message (or a multi-turn message on Cursor ACP) and
then sent a follow-up supplement mid-turn via Steer (`delivery="steer"`) or
manual Stop followed by a new message, the model on the replacement turn could
lose the interrupted turn's user prompt, image attachments, completed tool calls,
and first-turn `<claude_hub_instructions>`, responding as if the follow-up
supplement were the first message in a brand-new conversation.

## Four-Provider Persistence Matrix on Turn Interruption

| Provider | Native In-Place Steer | Fallback Cancel+Resend / Manual Stop + Next Send |
| --- | --- | --- |
| **Cursor ACP** (`cursor-native`) | Not supported (`supports_active_steering=False`); always uses `session/cancel` + `session/prompt`. | `AgentSession.Prompt` saves checkpoints only after model/tool steps via `AgentStore.handleCheckpoint`. If `session/cancel` aborts a turn before any post-step checkpoint commits to `store.db` (`ConversationStateStructure.turns` count unchanged), `agentStore` drops the cancelled turn's user message, attachments, and tool calls. |
| **Claude** (`claude-native`) | Supported via persistent `stream-json` stdin (`SDKUserMessage` with `preserve_prior_uuid=True`). Retains prior turn in place. | `cancel_active_turn` terminates the CLI process. If terminated before `system/init` / `"type": "user"` JSONL write, the turn is absent from `<sid>.jsonl` (or leaves a `queue-operation`-only stub that blocks the next `--session-id <sid>` launch). Once `"type": "user"` is written, `--resume <sid>` retains the turn. |
| **Codex** (`codex-native`) | Supported via `turn/steer` RPC. Retains prior turn in place. | Once `turn/start` is accepted on a verified thread, `turn/interrupt` records the user message and `<turn_aborted>` in the rollout JSONL. If cancelled before `turn/start` or thread verification, the turn is not in provider history. |
| **MASO** (`maso_http`) | Supported via `POST /messages` with `send_timing="next_turn"`. Retains prior turn in place. | Initial turns accepted by `POST /messages` are persisted with `stop_reason="aborted"` on `abort`+`exit`. However, unacknowledged sends, session rotations, or queued `next_turn` steers deleted by `_delete_pending_message` before `message_injected` are not retained by MASO. |

## Resolution

1. **Authoritative Provider Retention Check (`last_cancelled_turn_retained`)**:
   - `CursorSession` compares the committed `ConversationStateStructure.turns`
     count in `<config_root>/acp-sessions/<sid>/store.db` before `session/prompt`
     and after `cancel_active_turn`, resetting `_hub_runtime_guidance_injected`
     when `turns_after == 0`.
   - `ClaudeSession` checks both `_persistent_stream_initialized` and the
     on-disk `.claude/projects/<slug>/<sid>.jsonl` `"type": "user"` count on
     cancel, unlinking `queue-operation`-only stubs when `after_count == 0` and
     promoting `_conversation_id_verified` when `after_count > 0`.
   - `CodexProtocolSession` / `TraexSession` check whether `turn/start` had
     assigned a provider turn ID on a verified thread.
   - `MasoHttpSession` checks `_post_acknowledged`, `_delivery_uncertain`, and
     whether a steered message had already been injected (`_awaiting_message_id is None`),
     and includes `steered=True` turns in `_rotated_conversation_seed`.
   - `SessionCore` rolls back `_hub_runtime_guidance_injected` whenever a turn
     that injected first-turn guidance fails delivery or is cancelled without
     provider retention.

2. **Seamless Continuation Without UI Pollution (`interrupted_turn.py`)**:
   - When a user-initiated cancel/steer leaves the interrupted turn unpersisted
     (`last_cancelled_turn_retained is False`), `SessionTailer` snapshots the
     turn's clean user prompt, image bytes, completed tool call summaries, and
     partial assistant draft into `_pending_interrupted_turns` (with a one-shot
     cold-store fallback if the tailer was recreated while the provider still has
     zero committed turns).
   - On the next user turn, `SessionTailer` prepends a sentinel-wrapped
     `<<<INTERRUPTED_TURN_CONTEXT_V1>>>` block and carries over any image bytes
     at the provider transport boundary (`transport.send_message`), while
     keeping `turn_started.summary` (`visible_text`) and `turn_started.attachments`
     strictly equal to the user's new input.
   - `ClaudeJsonlAdapter`, `CodexItems`, `CursorCliTranscriptAdapter`, and
     `transcript_fork._extract_user_text` strip `<<<INTERRUPTED_TURN_CONTEXT_V1>>>`
     so backfill and edit-resend paths never surface the internal wrapper.
