# Antigravity Bounded In-Turn Transient Error Recovery and Conversation Continuation

## Symptom

During multi-step tool execution in Antigravity Chat sessions (`agy` `1.5.27` launched via `agyx --input-format stream-json --output-format stream-json`), a single transient upstream HTTP `404` / gRPC `NOT_FOUND` (`NOT_FOUND (code 404): Requested entity was not found.` from `daily-cloudcode-pa.googleapis.com` `v1internal:streamGenerateContent?alt=sse`), stream timeout (`DEADLINE_EXCEEDED` / `stream idle timeout`), connection drop (`EOF` / `unexpected EOF` / `connection reset` / proxy EOF / HTTP `500`/`502`/`503`/`504`), or unexpected subprocess exit terminated the active turn with `status="failed"`. Users had to manually send a follow-up prompt so Hub would respawn `agyx --conversation <id>` and continue from the saved trajectory.

## Root Cause

1. **`agy` treats HTTP 404 / gRPC `NotFound` and mid-turn process exits as terminal**:
   - `agy 1.5.27`'s internal retry check (`utils.isRetryableAPIError`) only retries HTTP `408`/`429` among `4xx` responses and returns `false` for gRPC `NotFound(5)`. When upstream returns a transient `NOT_FOUND (code 404)` after several successful model/tool steps, `agy` emits `{"event": "result", "result": {"status": "ERROR", "error": "NOT_FOUND (code 404): Requested entity was not found."}}` and exits the process.
2. **No in-turn recovery or continuation layer in `AntigravitySession`**:
   - Unlike `ClaudeSession` (`recover_active_turn_after_eof`), `CursorSession` (`_retry_startup` / `_transient_turn_error`), and `MasoStreamMixin` (`_read_stream` reconnect and `status_record` backoff), `AntigravitySession` passed every non-recovered `result(status="ERROR")` record and unexpected mid-turn stdout EOF directly to `SessionTailer`, immediately failing the turn.
   - In addition, because `agy 1.5.27` exits after emitting an error `result`, a trailing stdout EOF sentinel could race or follow a terminal `result` record.

## Fix

- **`backend/claude_hub/services/agent_stream/antigravity_events.py`**:
  - Add `_is_retryable_antigravity_error()` and `_has_non_retryable_antigravity_error()` to whitelist transient upstream/transport failures (`NOT_FOUND` / HTTP `404`, `DEADLINE_EXCEEDED` / timeouts, `EOF` / `connection reset` / proxy EOF, `5xx` `UNAVAILABLE` / `INTERNAL` / `502` / `504`, and non-cancelled abnormal process exits) while strictly excluding authentication/keyring failures (`401`, `authentication failed`, `skipping keyring auth`), location/eligibility restrictions (`not currently available in your location`, `UNSUPPORTED_LOCATION`), tool permission denials (`403`, Solo Mode prompts, `failed to decode stream input`), quota exhaustion (`429`, `RESOURCE_EXHAUSTED`), invalid models/arguments (`400`, `model ... not found`), TLS certificate errors, and user cancellations.
  - Normalize synthetic `retry_status` records into `AgentStreamEventType.STATUS` events (`provider_status="retrying"`, `attempt`, `max_attempts`, `retry_in_seconds`, `error`, `resumed`, `continuation`), close any interrupted in-flight `ACTIVE` tool steps as `"failed"` before the retry starts, reset per-message text reconciliation state across attempts, and fold per-attempt token usage into `_UsageState.retry_usage` so `TURN_COMPLETED` (and `consume_turn_usage` on terminal failure) reports the exact sum across all attempts in the turn.
  - Refine `_actionable_headless_error()` so upstream `streamGenerateContent` / HTTP `unexpected EOF` errors are not mislabeled as stdin permission prompt failures.
- **`backend/claude_hub/services/agent_stream/providers/antigravity.py`**:
  - Override `_drain_oneshot_stdout()` and add bounded in-turn recovery (`recover_active_turn` / `_run_turn_recovery`, up to `_MAX_TURN_RECOVERY_RETRIES = 2` retries per turn with backoff `_TURN_RECOVERY_RETRY_DELAYS = (0.5, 1.0)`).
  - Preserve `_is_recovered_turn_result_error()` so completed turns carrying stale `agy` trajectory retry strings finish immediately without triggering a retry.
  - When a verified `conversation_id` exists and the turn has already executed tool steps (`_active_turn_saw_tool_step`), restart `agyx` with `--conversation <id>` and send `_RECOVERY_CONTINUE_PROMPT` so completed tools are not re-executed; on cold-start failures before `init` (or before any tool step), retain `_inflight_images` on disk and replay the original prompt.
  - Maintain `_min_valid_stdout_generation` across in-turn process replacements so queued records from the interrupted attempt (`init`, `step_update`, `retry_status`) are never dropped while `cancel_active_turn()`, `stop()`, and rotation still fence and discard retired streams immediately.
  - Suppress trailing stdout EOF sentinels after a terminal `result` record has already been queued (`_active_turn_result_seen`) so `agy` exiting after an error `result` cannot emit duplicate `TURN_COMPLETED` events or hard-fail the session.
- **`backend/claude_hub/services/agent_stream/runtime/watchdog.py` & `native_consumer.py`**:
  - Track `retry_status` backoff windows in `_note_raw_provider_wait()` (`_provider_retry_until["main"]` and `_last_event_at`) so the stream inactivity watchdog does not reap a turn during scheduled retry backoff, and drop in-flight synthetic `retry_status` records when a turn has already completed or is in cancellation teardown (`_active_turn_id is None`, `_turn_completed_seen`, or `_turn_teardown_pending`).
  - Normalize `agy` `step_type="subagent"` (`invoke_subagent` with `subagent_info`) and sub-agent management steps (`send_message`, `manage_subagents`) into `TOOL_CALL_STARTED` / `TOOL_CALL_COMPLETED` and `STATUS(provider_status="subagent_lifecycle")` events so `_active_subagent_threads` is populated while native sub-agents run.
  - Detect `agy` stderr background-task wait notices (`root agent idle; waiting ... for N background task(s)`), expose `AntigravitySession.has_pending_background_work()` and `latest_background_activity_monotonic()` (tracking child sub-agent `transcript.jsonl` and background task log progress on disk), and consult them in `WatchdogMixin._waiting_for_external_activity()` and `_turn_hard_liveness_expired()` so long-running native sub-agents do not falsely trigger `Turn stopped after the stream went silent.`.
  - When a stream genuinely goes silent past `STREAM_INACTIVITY_TIMEOUT_S` with no active tools or sub-agents, invoke `transport.recover_active_turn_after_inactivity()` in `NativeConsumerMixin._run_native()` so Antigravity performs bounded in-turn recovery (`--conversation <id>` continuation) before falling back to `_reap_active_turn_locked`.

## Cancellation and persistent-process regression coverage

The native consumer checks turn ownership before normalizing Antigravity records and again when publishing multiple events from one record. A late sub-agent update during Stop cannot reopen a cancelled turn. The retry notification restores the backoff window after the interrupted tool closes.

The stderr reader recognizes wait notices split across reads. Each match must include newly received bytes. Reusing the process for another turn clears previous diagnostics before writing the next request.

## Validation

- `./scripts/verify.sh backend-tests -- tests/test_antigravity_native.py tests/test_subagent_runtime_guardrails.py -q` (158 passed)
- `./scripts/verify.sh all` (9/9 targets passed)
