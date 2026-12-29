# Opt-in Cursor Official Python SDK Bridge Transport (`cursor-sdk==1.7.0`)

## Baseline and Scope

- **Worktree**: `/home/tiger/claude_hub_worktree/cursor-sdk-transport-spike-behin-fa28057b`
- **Branch**: `feat/cursor-sdk-transport-spike-behin-fa28057b`
- **Provisioned base SHA**: `cc079eedf4eab9afec21fef145893d18e2b3791d` (controller main baseline `a9947395cb4906d0295e9ca9d7639fcf171ea978`)
- **Dependency**: `cursor-sdk==1.7.0` added to `backend/pyproject.toml` and locked in `backend/uv.lock` (verified import from worktree `.venv/lib/python3.11/site-packages/cursor_sdk/__init__.py`).
- **Safety boundary**: Default Cursor Chat transport remains `CursorSession` (`agent acp` in `backend/claude_hub/services/agent_stream/providers/cursor.py`). The ACP path is untouched; `CursorSdkSession` is strictly opt-in behind `session.cursor_transport == "sdk"` or environment flags (`CLAUDE_HUB_CURSOR_TRANSPORT=sdk`, `CURSOR_TRANSPORT=sdk`, `CLAUDE_HUB_CURSOR_SDK_TRANSPORT=1`).

## Architecture and Chosen Seam

Rather than introducing a second runtime consumer loop or rewriting `CursorCliTranscriptAdapter`, `CursorSdkSession` (`backend/claude_hub/services/agent_stream/providers/cursor_sdk.py` and `cursor_sdk_helpers.py`) implements the `ProcessSession` (`send_message` / `read_line` / `answer_pending_question` / `cancel_active_turn` / `rotate_conversation` / `stop`) contract and emits synthetic ACP/stream-json records already normalized by `CursorCliTranscriptAdapter`:

1. **Isolated Bridge & Agent Lifecycle**:
   - `AsyncClient.launch_bridge(workspace=..., state_root=...)` launches `cursor-sdk-bridge` with `state_root` defaulting to `resolve_runtime_home() / "cursor_sdk_state"` (or `CURSOR_SDK_STATE_ROOT`), keeping worktree/test bridge state isolated from shared `~/.cursor/sdk`.
   - `AsyncAgent.create(options, client=...)` creates a fresh local agent when no verified SDK agent ID exists. `AsyncAgent.resume(agent_id, options, client=...)` is used only when `agent_session_id_verified` is true and `_legacy_acp_store_exists()` confirms the ID does not belong to `~/.cursor/acp-sessions/<sid>/store.db`.
   - `stop()` / `aclose()` cancels active runs, resolves pending approval/question futures, closes the `AsyncAgent` (unregistering custom tools on the callback server), and awaits `client.aclose()` to shut down the bridge process tree and loopback `ToolCallbackServer`.

2. **Turn Execution, Native Image Input, and Stream Normalization**:
   - `_stage_images()` validates MIME types via `_runtime.detect_image_mime` and stages base64 payloads passed to `SDKImage.from_data(b64, mime_type)` on `UserMessage(text=..., images=...)`, bypassing ACP's temp-file prompt-guidance workaround.
   - `agent.send(user_msg, options=SendOptions(..., on_delta=...))` enables real-time `InteractionUpdate` deltas (`SendOptions.to_json()` only sets `"enableDeltas": True` when `on_delta` is provided).
   - Deltas (`TextDeltaUpdate`, `ThinkingDeltaUpdate`, `ToolCallStartedUpdate`, `ToolCallCompletedUpdate`, `ShellOutputDeltaUpdate`, `ShellToolCallDeltaUpdate`, `SummaryStartedUpdate`, `SummaryCompletedUpdate`, `TurnEndedUpdate`) and `run.stream()` messages (`SDKSystemMessage`, `SDKThinkingMessage`, `SDKAssistantMessage`, `SDKToolUseMessage`, `SDKTaskMessage`, `SDKStatusMessage`, `SDKSummaryMessage`, `SDKUsageMessage`) are converted into `session/update`, `tool_call`, `acp_status`, `result`, and `turn_ended` records with deduplication when both delta and message-level events arrive.

3. **Tool Approvals (`on_tool_approval`)**:
   - `LocalAgentOptions.on_tool_approval` handles `ShellToolApprovalRequest`, `WriteToolApprovalRequest`, `DeleteToolApprovalRequest`, `ReadToolApprovalRequest`, and `McpToolApprovalRequest`.
   - In `solo_mode=True` outside `ChatMode.PLAN`, approvals auto-return `ToolApproved()`. Otherwise, the callback bridges onto Hub's asyncio loop (`asyncio.run_coroutine_threadsafe` when invoked from `ToolCallbackServer`'s HTTP thread or a foreign loop), emits an `askQuestionToolCall` started notification (`call_id="permission:<id>"`) with `Approve` (`allow_once`), `Reject` (`reject_once`), and `Reject & Stop` (`reject_interrupt`), and awaits the future resolved by `answer_pending_question()`.

4. **Custom Question Tool (`hub_ask_user`)**:
   - `cursor-sdk==1.7.0`'s local bridge auto-rejects Cursor's built-in `askQuestion` tool instead of forwarding it to a client callback.
   - `CursorSdkSession` registers a `CustomTool` named `hub_ask_user` (`HUB_ASK_USER_INPUT_SCHEMA`), sets `AgentOptions(disallowed_tools=("askQuestion",))` (mapped by `@cursor/sdk` to `x-cursor-agent-exclude-tools: ask_question_tool_call`), and appends system-prompt guidance directing structured user questions to `hub_ask_user`.
   - `_execute_hub_ask_user` normalizes questions via `CursorCliTranscriptAdapter._normalize_questions`, emits the `askQuestionToolCall` card notification, awaits `answer_pending_question()`, and returns `{"outcome": "answered", "answers": [...], "selectedOptionIds": {...}}` with duplicate `tool_call_id` idempotency and cancel/stop cleanup.

## Validation

- `./scripts/verify.sh backend-format`: exit 0 (`901 files would be left unchanged`).
- `./scripts/verify.sh backend-types`: exit 0 (`Success: no issues found in 875 source files`).
- `./scripts/verify.sh docs`: exit 0.
- `./scripts/verify.sh checkout-safety`: exit 0.
- `./scripts/verify.sh backend-tests -- tests/test_cursor_sdk_transport.py tests/test_agent_stream_native.py tests/test_provider_spec_registry.py`: exit 0 (`339 passed in 12.18s`).
- `./scripts/verify.sh backend-tests -- <all 21 cursor/agent_stream/question test modules>`: exit 0 (`1046 passed in 32.05s`).

## Live SDK Smoke Status

- **Status**: Blocked / not run (`~/.cursor/sdk/auth.json` does not exist on the host; verified via boolean path check without reading any credential files or starting a competing login).
- **Offline loopback verification**: `test_real_sdk_tool_callback_server_loopback_integration` exercises `cursor_sdk._tool_callback.ToolCallbackServer` over real loopback HTTP (`CallCustomTool` and `CallToolApproval`) against `CursorSdkNativeSession`.

## Remaining Gaps vs. ACP Parity and Follow-ups

1. **Question UI & Freeform Answers**: `hub_ask_user` reuses Hub's option-based `ask_question` card schema (`title`, `questions[].id/prompt/options/allow_multiple`). Freeform text input is not yet wired in the question card protocol; if a model ignores `disallowed_tools=("askQuestion",)`, the SDK bridge returns its built-in rejection.
2. **Approval Granularity**: SDK `on_tool_approval` provides per-call `ToolApproved()` / `ToolRejected(reason, interrupt)` decisions (`allow_once`, `reject_once`, `reject_interrupt`), whereas ACP also exposes session-sticky `allow_always` option IDs on some permission requests.
3. **Subagent & Tool Fidelity**: SDK `SDKTaskMessage` notifications carry `task_id`, `description`, `subagent_type`, `status`, and `summary`, which map to `subagent_spawned` / `subagent_state_update`, but do not stream nested subagent child tool calls unless surfaced by the bridge as `ToolCallStartedUpdate` / `ToolCallCompletedUpdate`.
4. **Resume & Store Migration**: SDK agent state lives under the bridge's `state_root` (`cursor_sdk_state`), separate from legacy ACP `~/.cursor/acp-sessions/<sid>/store.db` SQLite stores. Switching an existing tab from `acp` to `sdk` starts a fresh SDK agent rather than migrating ACP SQLite history.
5. **Proxy & Network Environment**: `AsyncClient.launch_bridge()` spawns `cursor-sdk-bridge` using the process environment; per-session custom proxy overrides in `session.env` currently require bridge support for custom subprocess `env` injection in `cursor_sdk._bridge.AsyncBridge.start`.
6. **Bridge Resource Usage**: Each active `CursorSdkSession` currently owns one `AsyncClient` + `cursor-sdk-bridge` subprocess (`max_retries=0`); pooling a shared bridge per workspace/runtime home is a potential follow-up once live multi-tab memory usage is benchmarked.
