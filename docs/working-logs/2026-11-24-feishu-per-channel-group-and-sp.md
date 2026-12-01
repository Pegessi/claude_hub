# Feishu per-channel group member isolation and shared Bot system prompt (2026-11-24)

## Context and goal

When building an evaluation-launching Feishu Bot in `per_channel` mode:

1. Every Feishu channel (both private DMs and group conversations) needs a shared
   initialization system prompt (`system_prompt`) configured once on the Bot.
2. Inside an authorized bound group in `per_channel` mode, different group
   members speaking to the Bot need isolated Chat contexts (one Chat tab per
   `(chat_id, sender_open_id)`) while still coexisting with private DM channels
   on the same Bot.

## Changes

- **Bot-level shared `system_prompt`**:
  - Added `system_prompt: str | None` (`_MAX_SYSTEM_PROMPT_CHARS = 16_384`) to
    `BotEntry`, `EffectiveBot`, `FeishuBotSummary`, and `PATCH /api/feishu/bot/bots/{bot_id}`.
  - Injected `<feishu_bot_instructions>` into `format_feishu_provider_text_v3`
    when `system_prompt` is configured and recorded `feishu.system_prompt` in
    turn metadata so `provider_text_for_stored_turn` reconstructs the exact
    provider text on edit-resend while `visible_text` remains untouched.
  - Added the `Shared system prompt (optional)` field to `FeishuBotSettingsDialog.vue`.
- **Per-member group channels in `per_channel` mode**:
  - Added optional `member_open_id: str | None` on group `BotBinding` records.
  - In `per_channel` mode, the first speaker in a bound group claims the
    unclaimed group binding (`claim_group_member`), preserving existing
    initial-tab routing; subsequent distinct speakers in that bound group
    auto-provision dedicated Chat tabs (`Feishu · <group> · ou…xxxx`) via
    `bind_group_member` under the Bot's channel cap and cooldown guards.
  - `FeishuBindingPanel.vue` displays abbreviated member open IDs on claimed
    group channel rows (`Group · <name> · ou…xxxx`) with per-row release.
  - Added optional `workspace_id` on `BotEntry` / `FeishuBotSummary` /
    `PATCH /api/feishu/bot/bots/{bot_id}` and `FeishuAutoChatCreator.resolve_workspace`
    so `per_channel` auto-provisioned tabs run inside the Bot's configured
    Workspace (or auto-create and persist a dedicated `Feishu · <bot.name>`
    Workspace when unspecified).
  - Added `Copy Link` actions across the Agent Workspace UI
    (`WorkspaceHeader.vue`, `WorkspaceAgentStatus.vue`, `WorkspaceTriagePro.vue`,
    and `TaskDetailActions.vue`) using `buildWorkspaceShareText` and
    `buildTabShareText`.
  - Added `claude-hub feishu bot list|configure|groups` CLI subcommands in
    `backend/claude_hub/cli/commands/feishu.py` so an AI agent can create or
    update a Feishu Bot's credentials, serving mode, `system_prompt`,
    `workspace_id`, and group binding in one idempotent command.

## Verification

- `./scripts/verify.sh backend-format`
- `./scripts/verify.sh backend-types`
- `./scripts/verify.sh backend-tests -- tests/test_feishu*.py`
- `./scripts/verify.sh frontend-lint`
- `./scripts/verify.sh frontend-types`
- `./scripts/verify.sh frontend-tests`
- `./scripts/verify.sh frontend-build`
- `./scripts/verify.sh docs`
