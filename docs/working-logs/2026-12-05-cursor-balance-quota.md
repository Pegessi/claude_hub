# Cursor Balance & Quota Collection and End-to-End Display

Date: 2026-12-05

## Goal

Investigate whether Cursor's balance-based quota (included allowance, spend
limits, remaining balance, and credit grants) can be read reliably from the
local Cursor CLI (`agent` / `cursor-agent` `2026.11.11-043ef28`) without
triggering paid LLM completions or mutating user state, and integrate `cursor`
into Claude Hub's backend quota service, CLI (`claude-hub quota`),
`UnifiedModelSelector` reserve guard, and `QuotaMenu` UI.

## Probe Findings

1. **CLI subcommands & ACP surface**:
   - `agent status` (`whoami`) and `agent about` call `DashboardService/GetMe`
     and `DashboardService/GetPlanInfo` (reporting account identity and plan
     name, e.g., `Enterprise`), while `/usage` is an interactive TUI slash
     command (`1212.index.js` `./src/usage/usage-data.ts`) rather than a
     top-level CLI flag.
   - The ACP stdio handler (`6136.index.js`) exposes `initialize`,
     `authenticate`, `session/new`, `session/load`, `session/prompt`,
     `session/cancel`, and `session/set_mode`, with no quota RPC method.
2. **Local credential & configuration files**:
   - Access tokens are stored by Cursor's `FileCredentialManager` in
     `$XDG_CONFIG_HOME/cursor/auth.json` or `~/.config/cursor/auth.json` on
     Linux (`~/.cursor/auth.json` on macOS, or `CURSOR_AUTH_TOKEN`).
   - Active team context (`authInfo.activeTeamId` / `authInfo.teamId`) is
     stored in `$CURSOR_CONFIG_DIR/cli-config.json` or `~/.cursor/cli-config.json`
     (respecting `CURSOR_HOME` when set).
3. **ConnectRPC `aiserver.v1.DashboardService` on `https://api2.cursor.sh`**:
   - Requests require `Connect-Protocol-Version: 1`,
     `User-Agent: connect-es/1.6.1` (default `Python-urllib` user-agents are
     rejected by Cloudflare with HTTP 403 error code `1010`),
     `Authorization: Bearer <accessToken>`, `x-cursor-client-type: cli`,
     `x-ghost-mode: true`, and `x-cursor-team-id: <activeTeamId>` when a team ID
     is configured.
   - `POST /aiserver.v1.DashboardService/GetCurrentPeriodUsage` with
     `{"includePooledUsage": true, "teamId": <activeTeamId>}` returns:
     - `billingCycleStart`, `billingCycleEnd` (epoch milliseconds as string)
     - `planUsage`: `{limit, includedSpend, bonusSpend, remaining, totalSpend, autoPercentUsed, apiPercentUsed, totalPercentUsed, remainingBonus}`
     - `spendLimitUsage`: `{totalSpend, pooledLimit, pooledUsed, pooledRemaining, individualLimit, individualUsed, individualRemaining, overallLimit, overallUsed, overallRemaining, limitType}` (all amounts in USD cents)
     - `displayThreshold`, `displayMessage`
   - `POST /aiserver.v1.DashboardService/GetPlanInfo` with `{}` returns
     `{"planInfo": {"planName": "Enterprise", "price": "Custom", "billingCycleEnd": "..."}}`.
   - `POST /aiserver.v1.DashboardService/GetCreditGrantsBalance` returns
     `{hasCreditGrants, creditBalanceCents, totalCents, usedCents}`.

## Implementation

- **Backend (`backend/claude_hub/services/provider_quota.py`, `spec.py`, `goal_runs.py`, `cross_reviewer.py`)**:
  - Added `cursor` to `QuotaProviderName` and `_QUOTA_PROVIDERS`
    (`("codex", "maso", "cursor", "antigravity")`) and set
    `ProviderSpec.quota = QuotaSource.HTTP_ACCOUNTING` for `AgentType.CURSOR`.
  - Implemented `read_cursor_quota` to read local Cursor CLI credentials,
    query `GetCurrentPeriodUsage`, `GetPlanInfo`, and `GetCreditGrantsBalance`
    concurrently over HTTP with a 5s timeout (`trust_env=False` +
    `environment_proxy_for_url`), format USD balances (`$X` / `$X.XX`), and
    populate `ProviderQuota(plan=..., credit_balance=..., enforcing=True, limits=...)`.
  - Personal/member limits (`spend_limit`, `included`, `on_demand`) govern
    provider state and reserve checks ahead of shared `team_pool` limits unless
    `team_pool` itself is exhausted (`over`).
- **CLI (`backend/claude_hub/cli/commands/rest.py`, `client.py`)**:
  - Updated `claude-hub quota` to display `cursor` (including `plan`,
    `credit_balance`, `enforcing`, and limit rows) and added `--provider`
    filtering (`codex|maso|cursor|antigravity`).
- **Frontend (`frontend/src/utils/quotaDisplay.ts`, `QuotaMenu.vue`, `modelCatalog.ts`)**:
  - Added `cursor` to `QUOTA_PROVIDERS` and `PROVIDER_TITLES`.
  - Rendered USD `credit_balance` values cleanly as `Credit balance: $...` in
    `QuotaMenu.vue` while preserving existing `Prepaid credit: ... (unit not reported)`
    formatting for bare numeric strings.
  - Updated `computeProviderQuotaBadge` so `UnifiedModelSelector`,
    `ChatModelPicker`, `SubagentSettingsDialog`, and `TaskCreateDialog` display
    Cursor's remaining percentage, USD balance tooltip, and `<reserve%` guard.
