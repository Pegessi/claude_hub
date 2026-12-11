# Provider quota: stale-while-revalidate cache and a faster Antigravity probe

## Symptom

Opening the Provider quota panel showed MASO and Cursor while Antigravity sat on
`Loading quota...`. Roughly 30 seconds later the card failed with
`Unavailable · Updated 12m ago · Antigravity quota query timed out. ... Showing
the last successful reading.` Pressing Refresh reproduced the wait, and a Hub
restart started it over because nothing was cached on disk.

## Root cause

`GET /api/quota` awaited a live probe per provider. The reading cache was
process-local memory with a 2-5 minute TTL, so every restart was a cold start,
and the panel's first paint waited for the slowest provider.

The Antigravity probe ran `agyx -p /usage --output-format json`, which boots a
whole print-mode agent session to print four lines of quota. The CLI's own log
gives the phase breakdown of one 28.8 s run:

| time | phase |
| --- | --- |
| +0.045 s | CLI startup complete (local) |
| +0.62 s | `v1internal:loadCodeAssist` request sent |
| +18.1 s | `v1internal:fetchAvailableModels` request sent |
| +22.4 s | print-mode silent auth succeeded, experiment refresh follows |
| +23.9 s | slash command `/usage` actually runs |
| +29.4 s | process exits |

The dominant cost is the eligibility round trip (`loadCodeAssist`) through the
local geo-bypass proxy, whose own comments note that a *fresh* egress dial to the
cloudcode host stalls ~10-15 s while a reused keep-alive tunnel answers in
milliseconds. That is outside this repository. The avoidable part is the
print-mode session around it (silent auth gate, conversation resume, experiment
refresh, slash-command expansion), which the CLI's native `usage` subcommand
skips, and the fact that the whole probe sat on the request's critical path with
a 30 s budget it routinely exceeded.

## What changed

- `services/provider_quota_cache.py` (new) owns freshness: per-provider TTLs
  (Codex/MASO 120 s, Cursor/Antigravity 300 s), shorter retry TTLs after a
  failure, single-flight probe tasks per provider, a `refreshing` flag on the
  response, one JSON snapshot per provider under
  `<runtime home>/cache/provider_quota/` written atomically with owner-only
  permissions, and a one-shot timer chain that keeps readings warm but stops
  after 15 minutes without a read.
- `services/provider_quota.py` keeps only the provider readings. It registers
  the four probes with the cache as lambdas that resolve module globals at call
  time, so a replaced reader is honoured without re-registration.
- Antigravity asks `agyx usage --json` first and falls back to the print-mode
  prompt only for an unknown subcommand or flag (exit code 2 plus an
  "unknown command"/"unknown flag"/"unexpected argument" message). The probe
  budget is 90 s and every run is reaped on timeout or cancel. CLI stderr is
  never copied into a message, a log line or an exception.
- `QuotaMenu.vue` polls only providers that answered `refreshing`, at 2 s
  intervals bounded at 90 s, and clears that timer on close and unmount. A
  reading whose only cached copy is stale keeps its numbers and says
  "Checking this provider again". A provider whose very first probe is running
  renders as `Reading`, not as unavailable.

## Measurements (this host, 2026-12-11)

End-to-end `GET /api/quota` through the real FastAPI app over an in-process ASGI
transport, same data, same machine:

| case | before | after |
| --- | --- | --- |
| modal open after a restart (no memory cache) | 25,428 ms | 1.07 ms median (n=20, max 1.30 ms) |
| modal open, warm memory | 1.8 ms | 0.91 ms median (n=20) |
| very first open ever (no snapshot anywhere) | 25,428 ms | 1,508 ms bounded, loading card for the slow provider |
| Refresh button, one provider (Antigravity) | 18,756 ms | 3,004 ms, cached value + `refreshing` |
| Refresh button, all four forced | blocked on the slowest | 3,007 ms bounded (per-card refresh x4 in 3,007 ms) |
| `/api/quota` all providers, warm | n/a (memory only) | 1.10 ms median, p95 1.33 ms (n=20) |
| cold start, four probes | serialised behind the slowest on the request | 1,507-1,508 ms to first paint; the four probes then drain concurrently in 16.0-25.0 s (wall time is the slowest provider, not their sum) |

Antigravity probe alone, alternating samples:

| probe path | samples | median |
| --- | --- | --- |
| `agyx -p /usage --output-format json` (before) | 23.9 s, 28.8 s, 12.1 s, 12.3 s | 18.0 s (tail 28.8 s) |
| `agyx usage --json` (after) | 15.4 s, 14.1 s, 15.2 s, 14.3 s, 11.8 s, 14.3 s | 14.3 s (tail 15.4 s) |

The native subcommand removes the print-mode session but cannot remove the
eligibility round trip, which is why the fix is to keep the probe off the
request path rather than to make it fast. A refresh that lands in the
background is only ever one poll away from the open panel.

## Verification

- `env -u FORCE_COLOR -u COLORTERM -u CLICOLOR_FORCE -u PY_COLORS ./scripts/verify.sh all`
  — all nine targets pass (docs, checkout-safety, backend-format, backend-types,
  backend-tests, frontend-lint, frontend-types, frontend-tests, frontend-build).
- `backend/tests/test_provider_quota_swr.py` (23 cases) covers snapshot round
  trips and rejection of corrupt/stale/mismatched files, restart-without-probe,
  expired snapshots served stale while a probe runs, four probes starting before
  any answers, shared single-flight probes, the bounded forced refresh, the
  warm-up chain's idle stop, a probe stranded on a closed event loop, and the
  Antigravity command/fallback/error classification.
- No test contacts a provider, spawns the real CLI, or reads a developer home:
  `conftest.py` points every test at its own snapshot directory.

## Residual risks

- The 10-15 s eligibility stall belongs to the CLI plus the local bypass proxy.
  If that path degrades further, the probe fails and the panel keeps showing the
  last reading, marked stale — the failure no longer reaches the user as a wait.
- Snapshot TTLs are per provider and conservative (5 minutes for Cursor and
  Antigravity). A reading can therefore be up to one TTL old while still being
  presented as current; each limit's own `resets_at` is re-checked on every
  serve, and a window that has rolled over is released rather than shown.
