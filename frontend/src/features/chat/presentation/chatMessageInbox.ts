export type PendingReceiptState = 'queued' | 'waiting' | 'dispatching' | 'uncertain'

export interface PendingMessageReceipt {
  message_id: string
  state: PendingReceiptState
  label: string | null
  waiting_reason: string | null
  /** A background child result/advisory is shown as a titled pill, not a queue row. */
  kind: 'message' | 'question_answer' | 'subagent_result' | 'subagent_advisory'
  subagent_id: string | null
  subagent_name: string | null
  /** An ambiguous card that no longer owns the tab's queue; still actionable. */
  queue_released: boolean
}

export type DeliveryTone = 'active' | 'ready' | 'queued' | 'warning'

export interface DeliveryPresentation {
  title: string
  status: string
  tone: DeliveryTone
}

/**
 * Dismiss releases this card's queue ownership without replaying it: the user
 * accepts that an uncertain intent may already have reached the provider.
 * Question answers and background child results are owned by their own cards:
 * the receipt API cannot settle them without corrupting that ownership.
 */
export function canDismissReceipt(receipt: PendingMessageReceipt): boolean {
  if (receipt.kind !== 'message') return false
  return receipt.state === 'queued' || receipt.state === 'waiting' || receipt.state === 'uncertain'
}

/** Retry replays only an ambiguous card; queued and waiting cards already are. */
export function canRetryReceipt(receipt: PendingMessageReceipt): boolean {
  return receipt.kind === 'message' && receipt.state === 'uncertain'
}

export function messageInboxReadError(status: number | undefined, timedOut: boolean): string {
  if (timedOut) return 'The message status request timed out after 10 seconds.'
  if (status === 401) return 'Sign-in is required (HTTP 401). Refresh the page to check your session.'
  if (status === 403) return 'Access was denied (HTTP 403). Check your sign-in and permissions.'
  if (status !== undefined) {
    if (status >= 200 && status < 300) return 'Hub returned an unreadable message status response.'
    return `The message status request failed (HTTP ${status}).`
  }
  return 'Could not reach Hub. Check your network connection.'
}

function text(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

/** Receipts are operational status, never synthetic transcript turns. */
export function pendingMessageReceipts(value: unknown): PendingMessageReceipt[] {
  if (!value || typeof value !== 'object' || Array.isArray(value) || !('messages' in value) || !Array.isArray(value.messages)) {
    throw new Error('Invalid message inbox response')
  }
  return value.messages.flatMap((row: unknown): PendingMessageReceipt[] => {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return []
    const receipt = row as Record<string, unknown>
    const state = receipt.state
    if (typeof receipt.message_id !== 'string' || !receipt.message_id ||
      (state !== 'queued' && state !== 'waiting' && state !== 'dispatching' && state !== 'uncertain')) return []
    const kind = receipt.kind === 'subagent_result'
      ? 'subagent_result' as const
      : receipt.kind === 'subagent_advisory'
        ? 'subagent_advisory' as const
        : receipt.kind === 'question_answer' ? 'question_answer' as const : 'message' as const
    const isSubagent = kind === 'subagent_result' || kind === 'subagent_advisory'
    return [{
      message_id: receipt.message_id,
      state,
      label: text(receipt.label),
      waiting_reason: typeof receipt.waiting_reason === 'string' ? receipt.waiting_reason : null,
      kind,
      subagent_id: isSubagent ? text(receipt.subagent_id) : null,
      subagent_name: isSubagent ? text(receipt.subagent_name) : null,
      queue_released: receipt.queue_released === true,
    }]
  }).slice(0, 100)
}

/**
 * Clean status line for one pending delivery.
 *
 * A steerable parent absorbs the result inside its current turn, so the pill
 * says "Delivering…". A provider that cannot steer in place keeps the result
 * ready and hands it over at the next turn boundary, which is what the second
 * wording promises — no queue jargon.
 */
export function deliveryPresentation(receipt: PendingMessageReceipt): DeliveryPresentation {
  const isSubagent = receipt.kind === 'subagent_result' || receipt.kind === 'subagent_advisory'
  const title = (isSubagent && (receipt.subagent_name || receipt.label)) ||
    receipt.label || `Hub message ${receipt.message_id.slice(0, 8)}`
  const reason = (receipt.waiting_reason ?? '').trim()
  if (receipt.state === 'dispatching') {
    return { title, status: 'Delivering to active turn…', tone: 'active' }
  }
  if (receipt.state === 'uncertain') {
    return {
      title,
      status: receipt.queue_released
        ? 'Delivery uncertain · later messages continue'
        : 'Delivery uncertain · open to dismiss or retry',
      tone: 'warning',
    }
  }
  if (receipt.state === 'queued') {
    return { title, status: 'Queued', tone: 'queued' }
  }
  if (!reason || /current Chat turn/i.test(reason)) {
    return { title, status: 'Ready · delivers after current step', tone: 'ready' }
  }
  if (/question answer/i.test(reason)) {
    return { title, status: 'Ready · delivers after the open question', tone: 'ready' }
  }
  if (/runtime/i.test(reason)) {
    return { title, status: 'Ready · waiting for this Chat to start', tone: 'ready' }
  }
  return { title, status: `Waiting · ${reason.replace(/^Waiting for /i, '')}`, tone: 'ready' }
}
