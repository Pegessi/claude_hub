<template>
  <div
    class="structured-turn"
    :data-turn-key="turn.key"
  >
    <!-- A background child result is a system event, never a fake user bubble:
         it joins the transcript as one compact card. -->
    <ChatSubagentDeliveryCard
      v-if="isSubagentDeliveryTurn(turn)"
      :turn="turn"
    />
    <!-- A right-aligned user bubble and a left-aligned assistant bubble make
               this the same conversation as the terminal, not terminal text
               pasted into a second surface. -->
    <ChatUserMessage
      v-else-if="turn.userText || turn.attachments?.length"
      :turn="turn"
    />

    <!-- The message's own actions: a row under the bubble that the turn's
               hover reveals, with room for both the buttons and the time.
               Normal flow, not pinned over the turn — absolutely positioned it
               sat behind the bubble (which is itself positioned) and swallowed
               clicks. -->
    <div
      v-if="turn.userText && !isSubagentDeliveryTurn(turn) && !isEditingTurn(turn)"
      class="turn-actions turn-actions--message"
    >
      <button
        v-if="canEditTurn(turn)"
        type="button"
        class="edit-resend-hover-btn"
        :disabled="editReasonFor(turn) !== null"
        :title="editReasonFor(turn) || 'Edit message'"
        :aria-label="editReasonFor(turn) ? `Edit message (${editReasonFor(turn)})` : 'Edit message'"
        @click="startEdit(turn)"
      >
        ✎ 编辑
      </button>
      <time
        v-if="messageClockLabel(turn)"
        class="turn-time"
      >{{ messageClockLabel(turn) }}</time>
    </div>

    <!-- Ordered parts: thinking, text, tool, error, and status render in
               the exact order the provider emitted them. Paseo does not defer
               protocol errors to the turn end, so neither do we. -->
    <ChatTurnParts
      v-for="part in turnPartsFor(turn)"
      :key="part.key"
      :turn="turn"
      :part="part"
    />

    <!-- A `plan_first` Goal's planning turn shows the scope and execution
               budget for approval before any implementing turn runs. Identity
               comes from the Goal snapshot (`plan_turn_id`), never from text. -->
    <GoalPlanCard
      v-if="planCardMode(turn)"
      :plan="goal?.plan ?? null"
      :mode="planCardMode(turn)!"
      :heading-id="planHeadingId(turn)"
      :warning="goal?.plan_warning ?? null"
      :approve-disabled-reason="planApprovalReason(turn)"
      :revise-disabled-reason="planReviseReason(turn)"
      @approve="approvePlan(turn)"
      @revise="revisePlan()"
    />

    <!-- Every live turn gets the same footer, including the moment before the
         provider has reported anything: the clock and the state belong on one
         line instead of a bare three-dot spinner. -->
    <ChatTurnWorking
      v-if="isLive(turn)"
      :started-at="turn.startedAt"
    />

    <!-- A user Stop (or a watchdog reap) terminalized the turn: mark the
               cancelled round instead of leaving its thinking/working
               placeholder spinning. -->
    <div
      v-if="turn.completed && turn.completionStatus === 'cancelled' && !turn.steered"
      class="turn-cancelled-marker"
      role="status"
    >
      <span
        class="turn-cancelled-dot"
        aria-hidden="true"
      >■</span>
      Stopped
    </div>

    <!-- Turn-level actions close the turn the way the message actions
               open it, so a long turn's controls sit with its result rather
               than floating back at the top. -->
    <div
      class="turn-actions turn-actions--turn"
      :class="{ 'turn-actions--live': isLive(turn) }"
    >
      <button
        v-if="turnCopyText(turn)"
        type="button"
        class="turn-fork-button turn-copy-button"
        :class="{ 'turn-copy-button--feedback': copyFeedbackLabel(turn.key) }"
        :aria-label="copyTurnButtonLabel(turn.key)"
        :title="copyTurnButtonLabel(turn.key)"
        @click="copyTurn(turn)"
      >
        <svg
          aria-hidden="true"
          viewBox="0 0 16 16"
        >
          <path d="M5 1.75h7.25a2 2 0 0 1 2 2V11h-1.5V3.75a.5.5 0 0 0-.5-.5H5v-1.5Z" />
          <path d="M3.75 4h6.5a2 2 0 0 1 2 2v6.25a2 2 0 0 1-2 2h-6.5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Zm0 1.5a.5.5 0 0 0-.5.5v6.25c0 .276.224.5.5.5h6.5a.5.5 0 0 0 .5-.5V6a.5.5 0 0 0-.5-.5h-6.5Z" />
        </svg>
        <span
          v-if="copyFeedbackLabel(turn.key)"
          class="turn-copy-result"
          :class="`turn-copy-result--${copyFeedbackState(turn.key)}`"
          aria-live="polite"
        >{{ copyFeedbackLabel(turn.key) }}</span>
      </button>
      <button
        v-if="!isManagedChat && completedPlanText(turn)"
        type="button"
        class="turn-fork-button turn-implement-button"
        :disabled="implementingPlanKey !== null || turnInFlight || goalComposerLocked"
        :title="goalComposerReason || 'Switch to Agent mode and ask the CLI to implement this plan'"
        @click="implementPlan(turn)"
      >
        {{ implementingPlanKey === turn.key ? 'Starting…' : 'Implement plan' }}
      </button>
      <button
        v-if="!isManagedChat && canForkFromTurn"
        type="button"
        class="turn-fork-button"
        :disabled="forkingOrdinal !== null"
        title="Fork a new chat from this turn"
        @click="forkFromTurn(ordinal, turn.turnId)"
      >
        {{ forkingOrdinal === ordinal ? 'Forking…' : 'Fork from here' }}
      </button>
      <span
        v-if="turn.usage"
        class="turn-usage-pill"
        :title="formatTurnUsageTooltip(turn.usage)"
      >
        {{ formatTurnUsageCompact(turn.usage) }}
      </span>
      <time
        v-if="turnClockLabel(turn)"
        class="turn-time"
      >{{ turnClockLabel(turn) }}</time>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick } from 'vue'
import { requireChatOwner, chatActionsKey, chatComposerKey, chatDeliveryKey, chatGoalKey, chatTimelineKey, chatIdentityKey } from '../owners'
import { messageClockLabel, turnClockLabel } from '../timeline/turnProcess'
import ChatUserMessage from './ChatUserMessage.vue'
import ChatSubagentDeliveryCard from './ChatSubagentDeliveryCard.vue'
import ChatTurnParts from './ChatTurnParts.vue'
import ChatTurnWorking from './ChatTurnWorking.vue'
import { isSubagentDeliveryTurn } from '../timeline/eventValues'
import GoalPlanCard from '../goal-plan/GoalPlanCard.vue'
import { canOfferEdit } from '@/utils/chatEditResend'
import { formatTurnUsageCompact, formatTurnUsageTooltip } from '@/utils/tokenUsageDisplay'
import { GOAL_PLAN_APPROVAL_MESSAGE, GOAL_PLAN_REVISE_PREFIX, goalPlanApprovalDisabledReason, goalPlanCardMode, goalPlanHeadingId, goalPlanReviseDisabledReason, type GoalPlanCardMode } from '../goal-plan/planCard'
import type { TimelineTurn } from '../timeline/types'
const { isEditingTurn, startEdit, editReason, turnCopyText, copyFeedbackLabel, copyTurnButtonLabel, copyTurn, copyFeedbackState, completedPlanText, implementingPlanKey, implementPlan, forkingOrdinal, forkFromTurn } = requireChatOwner(chatActionsKey)
const { turnInFlight, isSending, submit, draftMessage } = requireChatOwner(chatDeliveryKey)
const { goalComposerLocked, goalComposerReason, goal } = requireChatOwner(chatGoalKey)
const { turnPartsFor, latestTurnKey, hasOlderHistory } = requireChatOwner(chatTimelineKey)
const { composerTextareaEl, syncComposerTextareaHeight } = requireChatOwner(chatComposerKey)
const { supportsEditResend, isManagedChat } = requireChatOwner(chatIdentityKey)
/** Whether the history-rewrite editor may be offered for this turn.
 *
 *  Hidden for turns the Hub wrote itself (a Goal continuation, a restart
 *  continuation, a workspace turn): their provider text is not the summary on
 *  screen, so resending them as the reader's own message would rewrite history
 *  with text that was never sent. ``utils/chatEditResend`` owns the rule. */
function canEditTurn(turn: TimelineTurn): boolean {
  // A folded background result is rendered as a system card; its provider text
  // is Hub protocol, so it must never be rewritten as the reader's own message.
  if (isSubagentDeliveryTurn(turn)) return false
  return canOfferEdit({
    supportsEditResend: supportsEditResend.value,
    providerOrigin: turn.providerOrigin,
    hasTurnId: Boolean(turn.turnId),
  })
}

/** Why the editor cannot open yet, or ``null`` when it can. */
function editReasonFor(turn: TimelineTurn): string | null {
  return editReason(turn)
}

/** Live means still streaming now: the latest turn while one is in flight.
 *  An incomplete turn whose completion never arrived is history, not live. */
function isLive(turn: TimelineTurn): boolean {
  return !turn.completed && turn.key === latestTurnKey.value && turnInFlight.value
}

/** Which plan card this turn owns, if any. `null` for every ordinary turn. */
function planCardMode(turn: TimelineTurn): GoalPlanCardMode | null {
  return goalPlanCardMode(goal.value, turn.turnId)
}

/** Per-turn heading id: a fixed literal would collide across cards. */
function planHeadingId(turn: TimelineTurn): string {
  return goalPlanHeadingId(turn.turnId)
}

function planApprovalReason(turn: TimelineTurn): string | null {
  return goalPlanApprovalDisabledReason(goal.value, planCardMode(turn), {
    sending: isSending.value,
    turnInFlight: turnInFlight.value,
  })
}

/** Revise may still fix a request that proposed no reviewable plan. */
function planReviseReason(turn: TimelineTurn): string | null {
  return goalPlanReviseDisabledReason(goal.value, planCardMode(turn), {
    sending: isSending.value,
    turnInFlight: turnInFlight.value,
  })
}

/** Approving is the user's next message, which resumes the parked Goal. */
function approvePlan(turn: TimelineTurn) {
  if (planApprovalReason(turn)) return
  void submit('steer', GOAL_PLAN_APPROVAL_MESSAGE)
}

/** Revising only prepares the composer; the user still sends it. */
function revisePlan() {
  const draft = draftMessage.value
  draftMessage.value = draft.startsWith(GOAL_PLAN_REVISE_PREFIX)
    ? draft
    : GOAL_PLAN_REVISE_PREFIX + draft
  void nextTick(() => {
    const el = composerTextareaEl.value
    if (!el) return
    el.focus()
    el.setSelectionRange(el.value.length, el.value.length)
    syncComposerTextareaHeight()
  })
}

const props = defineProps<{
  turn: TimelineTurn & { awaitingAgentActivity?: boolean }
  ordinal: number
}>()

/** Fork needs a conversation-wide turn position.
 *
 *  ``ordinal`` is the index inside the loaded slice, which only equals the
 *  conversation-wide ordinal once the whole transcript is hydrated. A named
 *  provider turn is resolved by the Hub from the durable stream, so it stays
 *  exact either way; without one, a partially hydrated transcript has to keep
 *  the action closed rather than fork the wrong turn. */
const canForkFromTurn = computed(() => !hasOlderHistory.value || Boolean(props.turn.turnId))
</script>

<style scoped>
.turn-cancelled-marker {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 6px 0 2px;
  font-size: var(--ch-font-xs, 11px);
  color: var(--ch-color-text-muted);
}

.turn-cancelled-dot {
  font-size: 9px;
  color: var(--ch-color-text-subtle);
}

.structured-turn {
  margin-bottom: 16px;
  position: relative;
}
.turn-actions {
  display: flex;
  align-items: center;
  gap: 14px;
  min-height: 20px;
  margin: 0 4px 6px;
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.15s ease;
}

.turn-actions--message,

.turn-actions--turn {
  justify-content: flex-end;
}

.structured-turn:hover .turn-actions,

.turn-actions:focus-within {
  opacity: 1;
  pointer-events: auto;
}
/* Fork and plan actions describe a finished answer; while it streams they
   are noise (touch shows action rows permanently). Copy stays, so a partial
   answer can still be taken. */
.turn-actions--live > :not(.turn-copy-button) {
  display: none;
}

.turn-time {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--ch-color-text-muted, var(--ch-color-text-subtle, currentColor));
  white-space: nowrap;
}

.turn-usage-pill {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, currentColor 18%, transparent);
  background: var(--ch-color-bg-elevated, canvas);
  color: var(--ch-color-text-muted, var(--ch-color-text-subtle, currentColor));
  white-space: nowrap;
  cursor: help;
}

.turn-fork-button {
  font-size: 11px;
  font-weight: 600;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, currentColor 22%, transparent);
  background: var(--ch-color-bg-elevated, canvas);
  color: var(--ch-color-text-subtle, currentColor);
  cursor: pointer;
}

.turn-fork-button:hover:not(:disabled) {
  border-color: var(--ch-color-accent);
  color: var(--ch-color-accent);
}

.turn-fork-button:disabled {
  opacity: 0.6;
  cursor: default;
}

.turn-copy-button {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 7px;
}

.turn-copy-button svg {
  width: 12px;
  height: 12px;
  fill: currentColor;
  flex: 0 0 auto;
}

.turn-copy-result {
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}

.turn-copy-button--feedback {
  border-color: currentColor;
}
@media (hover: none), (pointer: coarse) {
  .structured-turn .turn-actions {
    opacity: 1;
    pointer-events: auto;
  }
}

.structured-turn {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-bottom: 26px;
}

/* Hover actions hug the message they belong to instead of reserving a full
   row of empty space between the question and the answer. */
.turn-actions--message {
  margin-top: -6px;
  margin-bottom: -4px;
}

.conversation-row {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  min-width: 0;
}
.edit-resend-hover-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px;
  border: 1px solid color-mix(in srgb, currentColor 22%, transparent);
  border-radius: 999px;
  background: var(--ch-color-bg-elevated, canvas);
  color: var(--ch-color-text-subtle, currentColor);
  font: inherit;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.6;
  cursor: pointer;
}

.edit-resend-hover-btn:hover:not(:disabled) {
  border-color: var(--ch-color-accent);
  color: var(--ch-color-accent);
}
.edit-resend-hover-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}


.turn-copy-result--copied { color: var(--ch-color-accent); }
.turn-copy-result--error { color: var(--ch-color-danger, var(--ch-color-accent)); }
</style>
