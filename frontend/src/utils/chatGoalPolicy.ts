import type { ChatGoal, ChatGoalStatus } from '@/types'

const TERMINAL_STATUSES = new Set<ChatGoalStatus>(['complete', 'cancelled', 'failed'])

export function isGoalTerminal(status: ChatGoalStatus): boolean {
  return TERMINAL_STATUSES.has(status)
}

export function canCompleteGoal(goal: ChatGoal): boolean {
  if (!isGoalTerminal(goal.status)) return true
  // Historical missing-protocol failures can be corrected explicitly by the
  // user. Do not turn FAILED into a generally resumable/nonterminal state.
  return goal.status === 'failed'
    && goal.execution_owner !== 'provider_native'
    && goal.status_message === 'assistant response omitted a valid trailing goal-status signal'
    && goal.dispatch_state === 'idle'
    && !goal.current_turn_id && !goal.pending_step_id && !goal.strict_review_in_progress
}

export function goalStopRetryAction(goal: ChatGoal): 'pause' | 'clear' {
  // A native Goal can already be complete while its last turn still needs an
  // interrupt acknowledgement. Retrying that interrupt must not delete it.
  if (goal.execution_owner === 'provider_native' && goal.provider_stop_pending) return 'pause'
  return isGoalTerminal(goal.status) ? 'clear' : 'pause'
}

export function goalBlocksPlan(goal: ChatGoal | null | undefined): boolean {
  return goal?.status === 'active' || Boolean(goal && goal.dispatch_state && goal.dispatch_state !== 'idle')
}

export function goalPlanLockReason(goal: ChatGoal | null | undefined): string | null {
  return goalBlocksPlan(goal)
    ? 'Pause or finish the active Goal before switching to Plan mode.'
    : null
}

export function goalStatusLabel(status: ChatGoalStatus): string {
  return {
    active: 'Active',
    paused: 'Paused',
    blocked: 'Blocked',
    usageLimited: 'Usage limited',
    budgetLimited: 'Budget limited',
    complete: 'Complete',
    cancelled: 'Cancelled',
    failed: 'Failed',
  }[status]
}

const STRICT_REVIEW_BLOCK_PREFIX = 'Strict cross-review '
const STRICT_PUSH_BLOCK_PREFIX = 'Automatic branch push could not verify'
const STRICT_REVIEW_HARD_MAX_ROUNDS = 5

function legacyStrictReviewPushBlocked(goal: ChatGoal): boolean {
  const message = goal.status_message ?? ''
  if (message.startsWith(STRICT_PUSH_BLOCK_PREFIX)) return true
  const attempts = (goal as ChatGoal & { strict_review_push_attempts?: number }).strict_review_push_attempts ?? 0
  return Boolean(goal.strict_review_push_branch) && attempts >= STRICT_REVIEW_HARD_MAX_ROUNDS
}

/**
 * Human-facing reason when a Goal currently holds background sub-agent result
 * delivery (mirrors backend ``_background_result_goal_block``). Returns null
 * when sub-agent results are free to deliver or auto-resume the Goal.
 */
export function goalSubagentDeliveryHoldReason(goal: ChatGoal | null | undefined): string | null {
  if (!goal) return null
  if (goal.execution_owner === 'provider_native') {
    if (goal.provider_stop_pending || goal.dispatch_state === 'uncertain') {
      return 'Waiting for the provider Goal stop to confirm'
    }
    if (goal.status === 'blocked') {
      return 'Waiting for the provider Goal to release ownership'
    }
    return null
  }
  if (goal.strict_review_in_progress) {
    return 'Waiting for strict Goal review to finish'
  }
  if (goal.status !== 'active' && goal.status !== 'blocked') {
    return goal.dispatch_state && goal.dispatch_state !== 'idle'
      ? 'Waiting for the Goal stop to confirm'
      : null
  }
  if (goal.dispatch_state === 'uncertain') {
    return 'Waiting for the Goal stop to confirm'
  }
  if (goal.resume_after_turn) {
    return "Waiting for the Goal's continuation turn"
  }
  const blockedReason = goal.blocked_reason ?? null
  if (
    blockedReason === 'plan_approval'
    || (goal.plan_first && (goal.plan_pending || (Boolean(goal.plan) && !goal.plan_answered)))
  ) {
    return 'Waiting for Goal plan approval'
  }
  if (goal.status === 'blocked') {
    if (blockedReason === 'strict_review_push') {
      return "Waiting for the Goal's branch push decision"
    }
    if (blockedReason === 'strict_review') {
      return "Waiting for the Goal's review decision"
    }
    if (blockedReason === null && goal.strict_review) {
      if (legacyStrictReviewPushBlocked(goal)) {
        return "Waiting for the Goal's branch push decision"
      }
      const message = goal.status_message ?? ''
      const rounds = goal.strict_review_rounds ?? 0
      const maxRounds = goal.strict_review_max_rounds ?? 0
      if (
        message.startsWith(STRICT_REVIEW_BLOCK_PREFIX)
        || (rounds > 0 && maxRounds > 0 && rounds >= maxRounds)
      ) {
        return "Waiting for the Goal's review decision"
      }
    }
  }
  return null
}
