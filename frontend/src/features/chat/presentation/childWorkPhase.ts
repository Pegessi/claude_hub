/**
 * One mapping from a Task's live lifecycle phase to the dock's display state.
 *
 * The dock historically keyed every label off the coarse board status
 * (`todo`/`queued`/`working`/`review`/`done`/`failed`), which cannot tell an AI
 * review (`reviewing`) from a finished delivery waiting for a person
 * (`awaiting_acceptance`). Both are `review` on the board, so the parent Chat
 * showed "自动盲审中" for work it had to accept. These pure helpers are the only
 * place that translation happens, so the badge, the stage line and the pill
 * counter cannot drift apart.
 */

/** Phase in, coarse board status out (the vocabulary the dock labels read). */
export function phaseToLegacyStatus(phase: string | null | undefined): string | null {
  switch (phase) {
    case 'draft':
      return 'todo'
    case 'queued':
      return 'queued'
    case 'running':
      return 'working'
    case 'reviewing':
      return 'review'
    case 'needs_user':
    case 'orphaned':
      return 'failed'
    case 'awaiting_acceptance':
      return 'review'
    case 'done':
      return 'done'
    case 'failed':
      return 'failed'
    default:
      return null
  }
}

/** "Finished, waiting for your acceptance" — the only phase that is neither
 *  running nor blocked, and therefore drives the 待验收 counter. */
export function resolvePhaseApproval(phase: string | null | undefined): boolean {
  return phase === 'awaiting_acceptance'
}

/** Phases that need a person: a failure, a question, or a vanished owner. */
export function resolvePhaseAttention(phase: string | null | undefined): boolean {
  return phase === 'failed' || phase === 'needs_user' || phase === 'orphaned'
}
