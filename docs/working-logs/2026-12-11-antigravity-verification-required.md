# Antigravity Intermittent "Verification Required" Turn Failure

## Symptom

Antigravity Chat sessions (`agy` launched through `agyx` with
`--input-format stream-json --output-format stream-json`) occasionally showed a
red error box containing only the literal text `Verification Required`, which
failed the active turn even though the same account kept working on the next
message. The failures were not reproducible on demand and were observed only
mid-turn, after one or more tool steps had already run.

## Evidence chain

### What the Hub received

The failing turns ended with an `agy` stream-json record of the form

```json
{"event": "result",
 "result": {"status": "ERROR", "error": "Verification Required",
            "finished_reason": "error", "response": ""}}
```

A matching `step_update` with `step_type="error_message"` and
`error="Verification Required"` preceded the terminal `result`. The Hub
persisted the bare string as an `ERROR` event and closed the turn with
`status="failed"`.

### Where the string originates

The `agy` command line log for each incident recorded the upstream transport
failure underneath the short label:

```
transport error (PermissionDenied, HTTP 403):
Verify your account to continue.:
PERMISSION_DENIED (code 403)
```

followed by a run-end line stating that the turn ended with
`... no response: Verification Required`.

The `agy` binary contains the symbols `AuthResult_VerificationRequired` and
`GetVerificationUrl`, plus the strings `Verification Required` and
`Verify your account to continue`. This establishes the layering:

1. The upstream model endpoint answers `streamGenerateContent` with
   HTTP `403` / gRPC `PERMISSION_DENIED` and the message
   `Verify your account to continue.`
2. `agy` maps that response onto its `AuthResult_VerificationRequired`
   authentication result and surfaces the bare, user-facing label
   `Verification Required` on the stream-json `result`/`error_message` records.
3. The Hub's generic error classifier treated any `403` / `PERMISSION_DENIED`
   text as a non-retryable fatal error, so the turn failed immediately.

### Why `agy` did not recover itself

`agy`'s API retry predicate only retries HTTP `408` and `429` among the `4xx`
class. A `403` is never retried inside the process, even though this
particular `403` is a verification challenge rather than a lost permission.
After emitting the error `result`, the `agy` process exits with a non-zero code
and performs no in-process reconnection.

### Why the failure was intermittent and self-healing

Across the observed incidents, the `agy` process spawned immediately after each
failure reused the identical OAuth token (still well within its validity
window) and the same account, then served a long run of successful
`streamGenerateContent` calls with no `403` and without any re-login. The
verification challenge is therefore a transient, server-side account check, not
a genuine revocation of credentials or permission. A fresh process clears the
in-process authentication state and the next request is accepted, which is why
manually resending the message always worked.

## Root cause

The intermittent upstream `403` verify-account challenge is recoverable, but
two layers treated it as terminal:

- `agy` maps the challenge to `Verification Required` and, because its retry
  predicate excludes `403`, exits without retrying.
- The Hub classifier placed `Verification Required` (and the underlying
  `PERMISSION_DENIED` / `403` wording) in the non-retryable bucket, so the
  existing bounded in-turn process-rotation recovery never ran.

The fix is to recognize this narrowly-worded challenge as a transient,
retryable condition while leaving every genuine permission denial fatal.

## Fix

All production changes are confined to
`backend/claude_hub/services/agent_stream/antigravity_events.py`. The provider
session (`providers/antigravity.py`) already consumes these classifiers in its
three recovery entry points — `_should_retry_result`,
`recover_active_turn_after_inactivity`, and `_maybe_recover_after_eof` — so no
provider change was required and the existing bounded in-turn recovery
(max two retries, then fail) applies automatically.

- Add `_is_account_verification_challenge()` plus marker strings
  (`verification required`, `verify your account to continue`,
  `verify your account in your browser`,
  `complete verification in your browser`) and a word-boundary
  `verification required` regular expression. It matches both the bare
  `agy` result label and the detailed transport form, whether the text arrives
  on a `result` record, an `error_message` step, or a stderr diagnostic.
- In `_has_non_retryable_antigravity_error()`, exempt the verification
  challenge **before** the generic fatal markers and the `403` status-code
  rule, so the verify wording wins over the otherwise-matching
  `PERMISSION_DENIED` / `forbidden` classification.
- In `_is_retryable_antigravity_error()`, return retryable for the challenge
  before the fatal-marker guard, then keep the existing transient whitelist.
- Add `_actionable_verification_error()` and a constant guidance string, wired
  into `_normalize_result` after the headless-error translation. It only takes
  effect once bounded retries are exhausted (a successful retry never reaches
  the terminal error path), replacing the opaque `Verification Required`
  literal with an instruction to complete verification in a browser and resend,
  noting that conversation history is preserved. The string contains no
  account identifier, email address, credential, or internal host name.

A `403` / `PERMISSION_DENIED` error that does not carry the verify-account
wording remains non-retryable, keeping the carve-out narrowly scoped to the
known transient challenge.

## Tests

Added five test functions (eleven cases) to
`backend/tests/test_antigravity_native.py`:

- `test_antigravity_verification_challenge_is_retryable` — parametrized over
  the bare label and several detailed transport/browser wording forms; asserts
  the classifier recognizes the challenge, marks it retryable, and does not mark
  it non-retryable.
- `test_antigravity_non_verification_403_stays_non_retryable` — parametrized
  over a genuine `PERMISSION_DENIED` `403`, a banned-account `forbidden`, a
  `401` auth failure, and a `429` quota error; asserts none are treated as a
  verification challenge or made retryable.
- `test_persistent_tailer_recovers_mid_turn_verification_required_with_continuation`
  — reproduces the production failure after several tool steps: the tailer
  rotates the process, resumes with `--conversation <id>` and the continuation
  prompt (completed tools are not re-run), and completes the turn with no
  terminal `ERROR` event.
- `test_persistent_tailer_verification_retry_exhausted_surfaces_actionable_guidance`
  — drives one launch plus two bounded retries that all receive the challenge,
  then asserts a single failed completion whose error text is the actionable
  guidance rather than the bare literal.
- `test_persistent_tailer_generic_permission_denied_403_fails_without_retry` —
  confirms a genuine `403` without verify wording fails on the first process
  with no rotation, proving the carve-out is narrow.

## Validation

- `./scripts/verify.sh backend-tests -- tests/test_antigravity_native.py`
  (151 passed; baseline 140 plus the 11 new cases, zero regressions)
- `./scripts/verify.sh backend-format` (clean)
- `./scripts/verify.sh backend-types` (mypy: no issues in 816 source files)

## Out of scope and safety

The running Hub service and the shared local bypass proxy were not restarted or
modified. No OAuth credentials, account identifiers, email addresses, internal
host names, or real conversation text appear in the change; all test fixtures
use synthetic content.
