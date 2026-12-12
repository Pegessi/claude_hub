<template>
  <div
    v-if="visible"
    class="subagent-waiting"
    data-testid="chat-subagent-waiting"
    role="status"
  >
    <div
      v-if="notice.running.length"
      class="waiting-line"
    >
      <span
        class="waiting-orb"
        aria-hidden="true"
      />
      <span>Waiting on {{ notice.running.length }} sub-agent{{ notice.running.length === 1 ? '' : 's' }}</span>
      <button
        v-for="chip in notice.running"
        :key="chip.key"
        type="button"
        @click="open(chip, $event)"
      >
        {{ subagentDisplayName(chip.name) }}
      </button>
      <time class="waiting-clock">{{ elapsed }}</time>
    </div>
    <div
      v-if="notice.running.length"
      class="waiting-hint"
    >
      {{ waitingHint }}
    </div>
    <div
      v-else-if="notice.showPendingDeliveryPill"
      class="waiting-line waiting-pill"
    >
      <span
        class="waiting-orb waiting-orb--ready"
        aria-hidden="true"
      />
      <span>Sub-agent result ready</span>
      <span class="waiting-clock">{{ pendingDeliveryText }}</span>
    </div>
    <div
      v-for="chip in visibleFailedDeliveries"
      :key="chip.key"
      class="waiting-line waiting-failure"
    >
      <span aria-hidden="true">⚠</span>
      <span>Could not deliver {{ subagentDisplayName(chip.name) }}<template v-if="chip.lastStatus === 'failed' || chip.lastStatus === 'timeout'"> ({{ chip.lastStatus === 'timeout' ? 'timed out' : 'failed' }})</template> result<span v-if="chip.parentNotifyError"> · {{ chip.parentNotifyError }}</span><span v-if="errors[chip.subagentId] && errors[chip.subagentId] !== chip.parentNotifyError"> · {{ errors[chip.subagentId] }}</span></span>
      <button
        type="button"
        data-testid="subagent-deliver-btn"
        :disabled="dock?.deliveringIds.value.has(chip.subagentId)"
        @click="deliver(chip)"
      >
        Deliver to chat
      </button>
      <button
        type="button"
        data-testid="subagent-dismiss-btn"
        @click="dismiss(chip)"
      >
        Dismiss
      </button>
    </div>
  </div>
</template>
<script setup lang="ts">
import { computed, inject, onUnmounted, ref, watch } from 'vue'
import { formatStopwatch } from '@/utils/duration'
import { chatDeliveryKey, chatGoalKey, chatIdentityKey, chatInboxKey, requireChatOwner } from '../owners'
import { useSubagentDock } from '../controllers/subagentDock'
import { useNativeSubagentDock } from '../controllers/nativeSubagentDock'
import { subagentDisplayName, subagentWaitingNotice, type SubagentJumpChip } from '../presentation/subagentJump'
import { goalSubagentDeliveryHoldReason } from '@/utils/chatGoalPolicy'

const dock = useSubagentDock()
const nativeDock = useNativeSubagentDock()
const { turnInFlight } = requireChatOwner(chatDeliveryKey)
const { isManagedChat } = requireChatOwner(chatIdentityKey)
const goalOwner = inject(chatGoalKey, null)
const inboxOwner = inject(chatInboxKey, null)
const goalStrictReviewActive = computed(
  () => Boolean(goalOwner?.goal.value?.status === 'active' && goalOwner.goal.value?.strict_review_in_progress),
)
const goalDeliveryHoldReason = computed(() => goalSubagentDeliveryHoldReason(goalOwner?.goal.value))
const notice = computed(() =>
  subagentWaitingNotice(dock?.chips.value ?? [], {
    goalStrictReviewActive: goalStrictReviewActive.value,
    goalDeliveryHoldReason: goalDeliveryHoldReason.value,
    inboxReceipts: inboxOwner?.receipts.value ?? [],
  }),
)
const pendingDeliveryText = computed(() =>
  notice.value.deliveryHoldReason
    ? `Waiting · ${notice.value.deliveryHoldReason}`
    : 'delivering to this chat…',
)
const waitingHint = computed(() => {
  if (notice.value.goalReviewManaged && !notice.value.running.some(chip => chip.notifyParent !== 'never')) {
    return 'Goal will resume automatically when review finishes'
  }
  if (!notice.value.autoResumeExpected) {
    return 'Auto-resume off · open a sub-agent to deliver its result'
  }
  if (notice.value.deliveryHoldReason) {
    return `Results will wait · ${notice.value.deliveryHoldReason}`
  }
  return 'Will resume automatically when done'
})
const dismissed = ref<Record<string, boolean>>({})
const visibleFailedDeliveries = computed(() =>
  notice.value.failedDeliveries.filter(
    chip => !dismissed.value[`${chip.subagentId}:${chip.lastTurnId ?? ''}`],
  ),
)
const visible = computed(() => !isManagedChat.value && !turnInFlight.value && (notice.value.running.length > 0 || notice.value.showPendingDeliveryPill || visibleFailedDeliveries.value.length > 0))
const clockActive = computed(() => visible.value && notice.value.running.length > 0)
const now = ref(Date.now())
const errors = ref<Record<string, string>>({})
function dismiss(chip: SubagentJumpChip) {
  dismissed.value = {
    ...dismissed.value,
    [`${chip.subagentId}:${chip.lastTurnId ?? ''}`]: true,
  }
}
let timer: ReturnType<typeof setInterval> | undefined
watch(clockActive, active => {
  clearInterval(timer)
  timer = undefined
  if (active) {
    now.value = Date.now()
    timer = setInterval(() => { now.value = Date.now() }, 1000)
  }
}, { immediate: true })
onUnmounted(() => clearInterval(timer))
const elapsed = computed(() => {
  const starts = notice.value.running.map(chip => Date.parse(chip.createdAt)).filter(Number.isFinite)
  return formatStopwatch(starts.length ? Math.max(0, now.value - Math.min(...starts)) : 0)
})
function open(chip: SubagentJumpChip, event: Event) {
  nativeDock?.open(chip, event.currentTarget as HTMLElement, null)
}
async function deliver(chip: SubagentJumpChip) {
  const result = await dock?.deliverToParent(chip)
  errors.value = { ...errors.value, [chip.subagentId]: result?.error ?? '' }
}
</script>
<style scoped>
.subagent-waiting { max-width: 100%; padding: 2px 8px; color: var(--ch-color-text-muted); font-size: 12.5px; }
.waiting-line { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; min-width: 0; line-height: 20px; overflow-wrap: anywhere; }
.waiting-pill { padding: 2px 8px; border: 1px solid var(--ch-color-border); border-radius: 999px; background: var(--ch-color-surface-subtle, var(--ch-color-surface)); font-size: 12px; }
.waiting-orb { flex: none; width: 7px; height: 7px; border-radius: 50%; box-shadow: inset 0 0 0 1px var(--ch-color-text-subtle); }
.waiting-orb--ready { background: var(--ch-color-accent); box-shadow: none; }
.waiting-hint { padding-left: 15px; color: var(--ch-color-text-subtle); font-size: 11.5px; }
.waiting-clock { color: var(--ch-color-text-subtle); font-variant-numeric: tabular-nums; }
.waiting-failure { color: var(--ch-color-warning-strong, var(--ch-color-text)); }
button { min-height: 28px; max-width: 100%; padding: 2px 6px; border: 0; border-radius: var(--ch-radius-sm); color: var(--ch-color-accent); background: transparent; font: inherit; cursor: pointer; overflow-wrap: anywhere; }
button:focus-visible { outline: 2px solid var(--ch-color-accent); }
@media (max-width: 768px), (pointer: coarse) { button { min-height: 44px; min-width: 44px; } }
</style>
