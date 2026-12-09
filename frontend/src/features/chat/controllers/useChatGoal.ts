import { type Ref, computed, ref, toRef, watch } from 'vue'
import { type StreamCapabilities, type AgentStreamEvent, type StrictReviewOptions } from '@/types'
import { type ChatPaneProps, type DraftAttachment } from './types'
import { type useTerminalStore } from '@/stores/terminalStore'
import { toStreamSendAttachment } from '@/utils/agentStreamAttachments'
import { useChatGoal as useGoalResource } from '@/composables/useChatGoal'
import { goalBlocksPlan, goalPlanLockReason, isGoalTerminal } from '@/utils/chatGoalPolicy'
import { hasChatStatusRefreshBoundary } from '@/utils/chatTurnLifecycle'
import { goalObservationVersion, goalTurnCompletionReflected, latestNativeGoalNotification, nativeGoalNotificationReflected } from '@/utils/chatGoalObservation'
import {
  browserStorage,
  planFirstChoice,
  readPlanFirstPreference,
  readStrictReviewPreference,
  writePlanFirstPreference,
  writeStrictReviewPreference,
} from '../goal-plan/planPreference'

interface Dependencies {
  attachments: Ref<DraftAttachment[]>
  capabilities: Ref<StreamCapabilities | null>
  connectionState: Ref<'idle' | 'hydrating' | 'live' | 'reconciling' | 'failed'>
  currentModeId: Ref<string | null>
  events: Ref<AgentStreamEvent[]>
  isManagedChat: Ref<boolean>
  isUpdatingMode: Ref<boolean>
  isUpdatingModel: Ref<boolean>
  isUpdatingReasoningEffort: Ref<boolean>
  modeInteractionLocked: Ref<boolean>
  props: ChatPaneProps
  terminalStore: ReturnType<typeof useTerminalStore>
  timelineDisposed: boolean
}

export function useChatGoal(deps: Dependencies) {
  const {
    goal,
    error: goalError,
    isHydrated: isGoalHydrated,
    isHydrating: isGoalHydrating,
    isMutating: isGoalMutating,
    hydrate: hydrateGoal,
    create: createGoal,
    updateObjective: updateGoalObjective,
    pause: pauseGoal,
    resume: resumeGoal,
    complete: completeGoal,
    clear: clearGoal,
  } = useGoalResource(toRef(deps.props, 'tabId'))

  const isGoalSetupOpen = ref(false)
  const isCrossReviewOpen = ref(false)

  const isGoalEditing = ref(false)

  const goalPlanReason = computed(() => goalPlanLockReason(goal.value))

  const goalEditReason = computed(() => goal.value && (!isGoalTerminal(goal.value.status) || goalBlocksPlan(goal.value))
    ? 'Finish or clear the Goal before editing history'
    : null)

  const goalComposerLocked = computed(() => goalBlocksPlan(goal.value))

  const goalComposerReason = computed(() => goalComposerLocked.value
    ? 'Pause or complete the active Goal before sending messages'
    : null)

  // An active Goal accepts text steers as its next turn; Enter queues instead.
  const goalImageRecovery = computed(() => Boolean(goal.value?.status === 'paused' && goal.value.pending_image_count))

  const goalSteerOnly = computed(() => goal.value?.status === 'active' || goalImageRecovery.value)

  const goalInputBlocked = computed(() => goalComposerLocked.value && !goalSteerOnly.value)

  // ── Plan first ─────────────────────────────────────────────────────────────
  // A remembered preference for new Goals. Provider-native Goals never accept a
  // Hub turn, so they cannot plan first; say so instead of failing on submit.
  const planFirstPreferred = ref(readPlanFirstPreference(browserStorage()))
  const strictReviewPreferred = ref(readStrictReviewPreference(browserStorage()))

  const planFirstDisabledReason = computed(() => deps.capabilities.value?.goal_execution_owner === 'provider_native'
    ? 'This provider runs Goals itself, so it cannot plan a first turn unless Strict cross-review is on.'
    : null)

  async function startGoal(input: { objective: string; planFirst?: boolean; strictReview?: boolean } & StrictReviewOptions) {
    if (isGoalEditing.value) {
      if (await updateGoalObjective(input.objective)) isGoalSetupOpen.value = false
      return
    }
    if (goalSetupDisabledReason.value) {
      goalError.value = goalSetupDisabledReason.value
      return
    }
    const strictEnabled = Boolean(input.strictReview)
    writeStrictReviewPreference(browserStorage(), strictEnabled)
    strictReviewPreferred.value = strictEnabled
    // The request always carries the effective value. When strict_review is on,
    // Hub owns execution so plan_first is also supported.
    const choice = planFirstChoice({
      requested: Boolean(input.planFirst),
      disabledReason: strictEnabled ? null : planFirstDisabledReason.value,
    })
    if (choice.remember !== null) {
      writePlanFirstPreference(browserStorage(), choice.remember)
      planFirstPreferred.value = choice.remember
    }
    const imageSnapshot = [...deps.attachments.value]
    const saved = await createGoal({
      objective: input.objective,
      plan_first: choice.effective,
      strict_review: strictEnabled,
      attachments: imageSnapshot.map(toStreamSendAttachment),
      ...(input.strict_review_preset
        ? {
            strict_review_preset: input.strict_review_preset,
            strict_review_push_branch: input.strict_review_push_branch,
          }
        : {}),
      ...(input.strict_review_reviewer
        ? {
            strict_review_reviewer: input.strict_review_reviewer,
          }
        : {}),
    })
    if (saved) {
      deps.attachments.value = []
      isGoalSetupOpen.value = false
      isCrossReviewOpen.value = false
    } else if (goal.value) {
      // The server may have persisted the Goal before delivery failed. Keep
      // originals in the composer so an explicit image steer can recover it.
      isGoalSetupOpen.value = false
      isCrossReviewOpen.value = false
    }
  }

  const GOAL_REFRESH_DELAYS_MS = [0, 120, 300, 650, 1200] as const

  let goalRefreshEpoch = 0

  function goalSnapshotVersion(): string {
    return goalObservationVersion(goal.value)
  }

  function goalReflectsCompletedTurn(turnId: string | null, baselineVersion: string): boolean {
    return goalTurnCompletionReflected(goal.value, turnId, baselineVersion)
  }

  function waitForGoalRefresh(delayMs: number): Promise<void> {
    return new Promise(resolve => window.setTimeout(resolve, delayMs))
  }

  /**
   * Goal observation runs asynchronously after the transcript commits a
   * turn_completed event. The first GET may therefore still return the prior
   * snapshot. Retry with a short bounded backoff until either the completed turn
   * is visible or the authoritative Goal version advances.
   */
  async function refreshGoalAfterTurn(turnId: string | null, notification: AgentStreamEvent | null = null): Promise<void> {
    const refreshEpoch = ++goalRefreshEpoch
    const baselineVersion = goalSnapshotVersion()
    for (const delayMs of GOAL_REFRESH_DELAYS_MS) {
      if (delayMs > 0) await waitForGoalRefresh(delayMs)
      if (refreshEpoch !== goalRefreshEpoch || deps.timelineDisposed) return
      await hydrateGoal()
      if (refreshEpoch !== goalRefreshEpoch || deps.timelineDisposed) return
      if (notification
        ? nativeGoalNotificationReflected(goal.value, notification, baselineVersion)
        : goalReflectsCompletedTurn(turnId, baselineVersion)) return
    }
  }

  const goalSetupDisabledReason = computed(() => {
    if (goal.value) return 'Clear the current Goal before starting another'
    if (!deps.capabilities.value?.supports_goals) return 'Goals are unavailable for this chat'
    if (!isGoalHydrated.value || isGoalHydrating.value) return 'Loading Goal status…'
    if (goalError.value && !isGoalSetupOpen.value && !isCrossReviewOpen.value) return 'Reload Goal status before starting a Goal'
    if (isGoalMutating.value) return 'Updating Goal…'
    if (deps.connectionState.value !== 'live') return 'Wait for Chat to reconnect'
    if (deps.modeInteractionLocked.value || deps.isUpdatingMode.value || deps.isUpdatingModel.value || deps.isUpdatingReasoningEffort.value) return 'Wait for the current turn or settings change to finish'
    if (deps.currentModeId.value === 'plan') return 'Switch to Agent mode before setting a Goal'
    return null
  })

  let strictReviewPollTimer: ReturnType<typeof setTimeout> | null = null
  function stopStrictReviewPoll() {
    if (strictReviewPollTimer !== null) {
      clearTimeout(strictReviewPollTimer)
      strictReviewPollTimer = null
    }
  }
  function scheduleStrictReviewPoll() {
    stopStrictReviewPoll()
    if (deps.timelineDisposed || deps.isManagedChat.value || !goal.value?.strict_review_in_progress) return
    strictReviewPollTimer = setTimeout(async () => {
      strictReviewPollTimer = null
      if (deps.timelineDisposed || !goal.value?.strict_review_in_progress) return
      await hydrateGoal()
      if (goal.value?.strict_review_in_progress) scheduleStrictReviewPoll()
    }, 2000)
  }

  function cancelGoalRefresh() {
    goalRefreshEpoch++
    stopStrictReviewPoll()
  }

  function registerWatchers() {
    watch(
      () => Boolean(goal.value?.strict_review_in_progress),
      reviewing => {
        if (reviewing) scheduleStrictReviewPoll()
        else stopStrictReviewPoll()
      },
      { immediate: true },
    )
    // Chat lifecycle edges are authoritative status boundaries. Refresh the tab
    // status once per committed boundary. Goal completion gets a bounded poll
    // because its observer updates the separate control plane asynchronously.
    watch(deps.events, (latest, previous) => {
      const lifecycleBoundary = hasChatStatusRefreshBoundary(previous, latest)
      if (lifecycleBoundary) void deps.terminalStore.fetchAgentStatuses()
      if (deps.isManagedChat.value) return
      // Provider Goals also change between turns; do not wait for completion to
      // discover a paused, resumed, limited or cleared native Goal.
      const notification = latestNativeGoalNotification(previous, latest)
      if (notification) {
        void refreshGoalAfterTurn(null, notification)
      } else if (lifecycleBoundary) {
        const previousLength = previous.length <= latest.length ? previous.length : 0
        let completed = null as (typeof latest)[number] | null
        for (let index = latest.length - 1; index >= previousLength; index -= 1) {
          if (latest[index].type === 'turn_completed' && latest[index].payload?.steered !== true) {
            completed = latest[index]
            break
          }
        }
        if (completed) void refreshGoalAfterTurn(completed.turn_id ?? null)
        else void hydrateGoal()
      }
    })
  }

  return {
    goal,
    goalError,
    isGoalHydrated,
    isGoalHydrating,
    isGoalMutating,
    hydrateGoal,
    createGoal,
    updateGoalObjective,
    pauseGoal,
    resumeGoal,
    completeGoal,
    clearGoal,
    isGoalSetupOpen,
    isCrossReviewOpen,
    isGoalEditing,
    goalPlanReason,
    goalEditReason,
    goalComposerLocked,
    goalComposerReason,
    goalImageRecovery,
    goalSteerOnly,
    goalInputBlocked,
    startGoal,
    planFirstPreferred,
    strictReviewPreferred,
    planFirstDisabledReason,
    GOAL_REFRESH_DELAYS_MS,
    goalSnapshotVersion,
    goalReflectsCompletedTurn,
    waitForGoalRefresh,
    refreshGoalAfterTurn,
    goalSetupDisabledReason,
    cancelGoalRefresh,
    registerWatchers,
  }
}
