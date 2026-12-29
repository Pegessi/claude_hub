# Opt-in Cursor Official Python SDK Bridge Transport (`cursor-sdk==1.7.0`)

## Baseline and Scope

- **Worktree**: `/home/tiger/claude_hub_worktree/cursor-sdk-transport-spike-behin-fa28057b`
- **Branch**: `feat/cursor-sdk-transport-spike-behin-fa28057b`
- **Provisioned base SHA**: `cc079eedf4eab9afec21fef145893d18e2b3791d` (controller main baseline `a9947395cb4906d0295e9ca9d7639fcf171ea978`)
- **Dependency**: `cursor-sdk==1.7.0` added to `backend/pyproject.toml` and locked in `backend/uv.lock` (verified import from worktree `.venv/lib/python3.11/site-packages/cursor_sdk/__init__.py`).
- **Safety boundary**: Default Cursor Chat transport remains `CursorSession` (`agent acp` in `backend/claude_hub/services/agent_stream/providers/cursor.py`). The ACP path is untouched; `CursorSdkSession` is strictly opt-in behind `session.cursor_transport == "sdk"` or environment flags (`CLAUDE_HUB_CURSOR_TRANSPORT=sdk`, `CURSOR_TRANSPORT=sdk`, `CLAUDE_HUB_CURSOR_SDK_TRANSPORT=1`).

## Architecture and Chosen Seam

Rather than introducing a second runtime consumer loop or rewriting `CursorCliTranscriptAdapter`, `CursorSdkSession` (`backend/claude_hub/services/agent_stream/providers/cursor_sdk.py` and `cursor_sdk_helpers.py`) implements the `ProcessSession` (`send_message` / `read_line` / `answer_pending_question` / `cancel_active_turn` / `rotate_conversation` / `stop`) contract and emits synthetic ACP/stream-json records normalized by `CursorCliTranscriptAdapter`:

1. **Per-Session Isolated Bridge, Local Store & Agent Lifecycle**:
   - `cursor_sdk_state_root(session)` scopes state per session under `<runtime_home>/cursor-sdk/<session_id>/state` (or `<CURSOR_SDK_STATE_ROOT>/<session_id>/state`).
   - Because vendored `cursor-sdk-bridge` (`server.js` / `bridge-local-agent-store.js`) uses `--state-root` only for bridge discovery metadata and writes local agent stores to shared `~/.cursor/sdk-agent-store/<workspaceHash>` unless `local.store` is configured, `CursorSdkSession` passes `LocalAgentOptions(cwd=workspace, store=LocalAgentStoreConfig(type="jsonl", root_dir=str(state_root)))` both to `AsyncClient.launch_bridge(...)` (`--local-store-type jsonl --local-store-root-dir <state_root>`) and to `AgentOptions.local`.
   - When `CURSOR_MODEL` is unset (default Cursor Chat), `_sdk_model()` supplies `DEFAULT_CURSOR_SDK_MODEL = "default"` (matching `@cursor/sdk`'s built-in Auto model catalog ID `{id: "default", displayName: "Auto", aliases: ["auto"]}`) while `current_model()` continues to report `None`.
   - `_resolve_sdk_api_key(session)` resolves `GROK_BUILD_API_KEY` or `CURSOR_API_KEY` from `session.env` / `os.environ` and sets `api_key` on `AgentOptions` so both `AsyncAgent.create` and `AsyncAgent.resume` receive per-session credentials.
   - `start()` preserves the single `self._notification_queue` across restarts (relying on `self._stdout_generation` filtering in `read_line()`), enforces `_required_conversation_id` resume fencing (refusing to fall back to `AsyncAgent.create()` when a specific conversation is required, and verifying `agent.agent_id == expected_sid` on `AsyncAgent.resume()`), and refuses to reinterpret legacy ACP `~/.cursor/acp-sessions/<sid>/store.db` session IDs.
   - `capabilities()` checks the bundled `cursor_sdk._vendor.resolve_bridge_path()` binary rather than probing legacy `agent` on `PATH`.
   - `stop()` / `aclose()` cancels active runs, resolves pending approval/question futures, closes the `AsyncAgent`, and awaits `client.aclose()` to shut down the bridge process tree and loopback `ToolCallbackServer`. `adopt_rotated_conversation()` unregisters custom tools and schedules `_safe_close_agent(old_agent)`.

2. **Turn Execution, Native Image Input, Real `ToolCallSchema` & Usage Normalization**:
   - `_stage_images()` validates MIME types via `_runtime.detect_image_mime` and stages base64 payloads passed to `SDKImage.from_data(b64, mime_type)` on `UserMessage(text=..., images=...)`.
   - `agent.send(user_msg, options=SendOptions(..., on_delta=...))` enables real-time `InteractionUpdate` deltas (`SendOptions.to_json()` sets `"enableDeltas": True` when `on_delta` is provided).
   - `_emit_tool_delta()` and `_enqueue_acp_tool_update()` inspect `@cursor/sdk` `ToolCallSchema`'s `type` discriminator (`shell`, `write`, `edit`, `delete`, `read`, `ls`, `glob`, `grep`, `readLints`, `mcp`, `semSearch`, `generateImage`, `createPlan`, `updateTodos`, `task`, etc.) before `name`/`toolName`, suppress MCP tool deltas for `hub_ask_user` (`{type: "mcp", args: {providerIdentifier: "custom-user-tools", toolName: "hub_ask_user"}}`), and unwrap `{status: "success", value: ...}` / `{status: "error", error: ...}` result envelopes (marking non-zero shell `exitCode`, MCP `isError: True`, and `status: "error"` as failed).
   - Deltas and `run.stream()` messages (`SDKSystemMessage`, `SDKThinkingMessage`, `SDKAssistantMessage`, `SDKToolUseMessage`, `SDKTaskMessage` with `run_id`/`status`/`text`, `SDKStatusMessage`, `SDKSummaryMessage`, `SDKUsageMessage`) normalize into `CursorCliTranscriptAdapter`'s `AgentStreamEventType` stream (`TEXT_DELTA`, `THINKING_DELTA`, `TOOL_CALL_STARTED`, `TOOL_CALL_COMPLETED`, `APPROVAL_REQUIRED`, `STATUS`, `ERROR`, `TURN_COMPLETED`).
   - Because `@cursor/sdk` `TokenUsage.inputTokens` already includes `cacheReadTokens` and `cacheWriteTokens`, `_normalize_sdk_usage_payload()` emits pre-normalized keys (`input`, `cached`, `cache_write`, `output`, `reasoning`, `total`) so `normalize_provider_usage(raw, "cursor")` takes its idempotent branch without double-counting cache tokens.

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
- `./scripts/verify.sh backend-tests -- tests/test_cursor_sdk_transport.py tests/test_agent_stream_native.py tests/test_provider_spec_registry.py`: exit 0 (`342 passed`).
- `./scripts/verify.sh backend-tests -- <all 21 cursor/agent_stream/question test modules>`: exit 0 (`1049 passed`).

## Live SDK Smoke Status & Verified `cursor-sdk==1.7.0` SDK-Login Blocker

- **Status**: Blocked / not run (`~/.cursor/sdk/auth.json` does not exist on the host, and no `CURSOR_API_KEY` / `GROK_BUILD_API_KEY` is configured in the environment; verified via boolean path/env check without reading any credential files or starting a competing login).
- **Verified Python `cursor-sdk==1.7.0` SDK-Login Blocker**:
  - In `cursor_sdk/_helpers.py:163-197` (`_resolve_create_agent_options`), the Python SDK client enforces a client-side check that raises `ConfigurationError("Agent.create requires api_key (pass api_key=... or set GROK_BUILD_API_KEY or CURSOR_API_KEY on a local client)", code="missing_api_key")` before sending `CreateAgent` over RPC whenever no explicit `api_key` or `GROK_BUILD_API_KEY` / `CURSOR_API_KEY` env var is present — even though the underlying Node.js bridge (`@cursor/sdk`) supports `~/.cursor/sdk/auth.json` when `apiKey` is omitted.
  - Per the task stop condition ("do not monkey-patch SDK internals"), we did not patch `cursor_sdk._helpers`; `test_real_async_client_validation_default_model_api_key_and_sdk_login_blocker` verifies both API-key operation (`GROK_BUILD_API_KEY` / `CURSOR_API_KEY`) and the exact `ConfigurationError(code="missing_api_key")` behavior when no API key is provided.
- **Offline loopback verification**: `test_real_sdk_tool_callback_server_loopback_integration` exercises `cursor_sdk._tool_callback.ToolCallbackServer` over real loopback HTTP (`CallCustomTool` and `CallToolApproval`) against `CursorSdkNativeSession`.

## Remaining Gaps vs. ACP Parity and Follow-ups

1. **SDK Login (`~/.cursor/sdk/auth.json`) without API Key**: Supporting `~/.cursor/sdk/auth.json` without `CURSOR_API_KEY` / `GROK_BUILD_API_KEY` requires an upstream `cursor-sdk` Python client update allowing `api_key=None` on local bridge `create_agent` calls (matching `@cursor/sdk` in TypeScript).
2. **Question UI & Freeform Answers**: `hub_ask_user` reuses Hub's option-based `ask_question` card schema (`title`, `questions[].id/prompt/options/allow_multiple`). Freeform text input is not yet wired in the question card protocol; if a model ignores `disallowed_tools=("askQuestion",)`, the SDK bridge returns its built-in rejection.
3. **Approval Granularity**: SDK `on_tool_approval` provides per-call `ToolApproved()` / `ToolRejected(reason, interrupt)` decisions (`allow_once`, `reject_once`, `reject_interrupt`), whereas ACP also exposes session-sticky `allow_always` option IDs on some permission requests.
4. **Subagent & Tool Fidelity**: SDK `SDKTaskMessage` notifications carry `agent_id`, `run_id`, `status`, and `text`, which map to `subagent_spawned` / `subagent_state_update` (`AgentStreamEventType.STATUS` with `provider_status="subagent_lifecycle"`), whereas ACP `Task` tool calls emit dedicated subagent thread timelines.
5. **Resume & Store Migration**: SDK agent state lives under the per-session JSONL store (`<runtime_home>/cursor-sdk/<session_id>/state`), separate from legacy ACP `~/.cursor/acp-sessions/<sid>/store.db` SQLite stores. Switching an existing tab from `acp` to `sdk` starts a fresh SDK agent rather than migrating ACP SQLite history.
6. **Proxy & Network Environment**: `AsyncClient.launch_bridge()` spawns `cursor-sdk-bridge` using `_bridge_subprocess_env()` (`os.environ`); per-session custom proxy overrides in `session.env` require upstream bridge support for custom subprocess `env` injection in `cursor_sdk._async_bridge.AsyncBridge.launch`.
7. **Bridge Resource Usage**: Each active `CursorSdkSession` currently owns one `AsyncClient` + `cursor-sdk-bridge` subprocess (`max_retries=0`); pooling a shared bridge per workspace/runtime home is a follow-up once live multi-tab memory usage is benchmarked.

## Controller Live Smoke and Login/Proxy Follow-up

- Official TypeScript SDK Login completed on the dev host and persisted `~/.cursor/sdk/auth.json` with mode `0600`.
- A minimal Python `cursor-sdk` bridge smoke (`outputs/adhoc/cursor-sdk-live-smoke-20261229/smoke_cursor_sdk.py` in the EVO workspace) created an isolated JSONL-backed agent and completed one turn: status `finished`, result `pong`, with usage reported. The key was read from the Login JSON and injected only into the smoke process environment; it was not printed.
- The branch `CursorSdkNativeSession.start()` / `stop()` path also passed against the real bundled bridge with an empty per-session environment, exercising the Login-file fallback and loopback `trust_env=False` HTTP client. This startup smoke created/resumed the local SDK agent but did not send a chat turn.
- Python `cursor-sdk==1.7.0` still does not read the TypeScript Login JSON itself. Hub now falls back to `~/.cursor/sdk/auth.json` (or `CURSOR_SDK_AUTH_FILE`) in `_resolve_sdk_api_key()` after session/process environment variables.
- The SDK RPC client talks only to the loopback bridge. Hub now supplies an explicit `httpx.AsyncClient(trust_env=False)` to `AsyncClient.launch_bridge(...)` so ambient proxy/`NO_PROXY` values (including IPv6 CIDR entries rejected by httpx 0.28.1) cannot break loopback client construction. The Node bridge subprocess still inherits the normal provider proxy environment for upstream Cursor traffic.
- Added offline coverage for Login-file key resolution/precedence and for the loopback HTTP client `trust_env=False` launch argument.
