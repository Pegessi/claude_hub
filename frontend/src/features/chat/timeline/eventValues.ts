import type { AgentStreamEvent } from '@/types'
import type { TimelineTurnOrigin, TimelineFeishuProvenance, TimelineHubMessageProvenance, TimelineTurn } from './types'

export function payloadString(event: AgentStreamEvent, key: string): string {
  const value = event.payload[key]
  return typeof value === 'string' ? value : ''
}

export function payloadRecord(event: AgentStreamEvent, key: string): Record<string, unknown> {
  const value = event.payload[key]
  return value && typeof value === 'object' ? value as Record<string, unknown> : {}
}

function extractStructuredStreams(record: Record<string, unknown>): string {
  const parts: string[] = []
  for (const key of ['stdout', 'stderr', 'content', 'output']) {
    const val = record[key]
    if (typeof val === 'string' && val.trim().length > 0) {
      parts.push(val.trimEnd())
    }
  }
  return parts.join('\n')
}

/** Extract readable tool output when a provider stores a structured result dict
 *  (e.g. Cursor stream-json ``{success: {stdout, stderr}}`` or ``{error: {message}}``). */
export function toolResultText(raw: unknown): string {
  if (typeof raw === 'string') return raw
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return ''
  const record = raw as Record<string, unknown>
  const direct = extractStructuredStreams(record)
  if (direct) return direct
  const success = record.success
  if (success && typeof success === 'object' && !Array.isArray(success)) {
    const nested = extractStructuredStreams(success as Record<string, unknown>)
    if (nested) return nested
  }
  for (const key of ['error', 'failure', 'rejected']) {
    const detail = record[key]
    if (typeof detail === 'string' && detail.trim()) return detail
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
      const msg = (detail as Record<string, unknown>).message
      if (typeof msg === 'string' && msg.trim()) return msg
      const nestedErr = extractStructuredStreams(detail as Record<string, unknown>)
      if (nestedErr) return nestedErr
    }
  }
  return ''
}

type ExplicitTimelineTurnOrigin = Exclude<TimelineTurnOrigin, 'unknown'>

export function turnProvenance(event: AgentStreamEvent): {
  origin: ExplicitTimelineTurnOrigin
  feishu: TimelineFeishuProvenance | null
  hubMessage: TimelineHubMessageProvenance | null
} | null {
  const metadata = payloadRecord(event, 'metadata')
  const origin = metadata.origin
  if (origin === 'hub_message') {
    const raw = metadata.hub_message
    const value = raw && typeof raw === 'object' && !Array.isArray(raw)
      ? raw as Record<string, unknown> : {}
    const valid = typeof value.message_id === 'string' && value.message_id.trim() &&
      typeof value.actor === 'string' && value.actor.trim()
    return {
      origin, feishu: null,
      hubMessage: valid ? {
        messageId: (value.message_id as string).trim(),
        actor: (value.actor as string).trim(),
        sourceTabId: typeof value.source_tab_id === 'string' && value.source_tab_id.trim()
          ? value.source_tab_id.trim() : null,
      } : null,
    }
  }
  if (origin !== 'feishu' && origin !== 'web') return null
  if (origin === 'web') return { origin, feishu: null, hubMessage: null }

  const rawFeishu = metadata.feishu
  if (!rawFeishu || typeof rawFeishu !== 'object' || Array.isArray(rawFeishu)) {
    return { origin, feishu: null, hubMessage: null }
  }
  const value = rawFeishu as Record<string, unknown>
  const appId = value.app_id
  const botName = typeof value.bot_name === 'string' && value.bot_name.trim()
    ? value.bot_name.trim() : null
  const rawBotAvatarUrl = typeof value.bot_avatar_url === 'string'
    ? value.bot_avatar_url.trim() : ''
  const botAvatarUrl = /^https:\/\//.test(rawBotAvatarUrl) ? rawBotAvatarUrl : null
  const chatId = value.chat_id
  const messageId = value.message_id
  const senderOpenId = value.sender_open_id
  if (
    typeof appId !== 'string' || !appId ||
    typeof chatId !== 'string' || !chatId ||
    typeof messageId !== 'string' || !messageId ||
    typeof senderOpenId !== 'string' || !senderOpenId
  ) {
    return { origin, feishu: null, hubMessage: null }
  }
  // Group provenance is additive: a message recorded before group binding
  // shipped carries neither field and stays a private conversation.
  const chatType = value.chat_type === 'group' ? 'group' as const : 'p2p' as const
  const threadId = typeof value.thread_id === 'string' && value.thread_id.trim()
    ? value.thread_id.trim() : null
  return {
    origin,
    hubMessage: null,
    feishu: { appId, botName, botAvatarUrl, chatId, messageId, senderOpenId, chatType, threadId },
  }
}

export function statusText(event: AgentStreamEvent): string {
  return payloadString(event, 'text') || payloadString(event, 'message') ||
    payloadString(event, 'status')
}

export function createTurn(key: string, turnId: string | null): TimelineTurn {
  return {
    key,
    turnId,
    userText: '',
    origin: 'unknown',
    providerOrigin: null,
    storedTextIncomplete: false,
    feishu: null,
    hubMessage: null,
    mode: null,
    yieldsToUser: false,
    attachments: [],
    parts: [],
    assistantText: '',
    thinkingText: '',
    tools: [],
    approvals: [],
    completed: false,
    completionStatus: null,
    steered: false,
    usage: null,
    startedAt: null,
    completedAt: null,
    errors: [],
    statuses: [],
    renderRevision: 0,
  }
}

export function messageSourceLabel(turn: TimelineTurn): string | null {
  if (turn.origin === 'hub_message') return turn.hubMessage?.actor
    ? `Hub message · ${turn.hubMessage.actor}` : 'Hub message'
  if (turn.origin !== 'feishu') return null
  return turn.feishu?.botName || 'Feishu'
}

/**
 * Compact scope suffix for a Feishu source badge: ``group`` for a group chat,
 * ``group topic`` inside a topic thread, ``null`` for a private conversation so
 * the historical p2p badge keeps its exact look.
 */
export function messageSourceScope(turn: TimelineTurn): string | null {
  const feishu = turn.origin === 'feishu' ? turn.feishu : null
  if (!feishu || feishu.chatType !== 'group') return null
  return feishu.threadId ? 'group topic' : 'group'
}

export function messageSourceAvatarUrl(turn: TimelineTurn): string | null {
  return turn.origin === 'feishu' ? turn.feishu?.botAvatarUrl || null : null
}

/** Append or extend the last part of the given kind with more text. */
export function appendTextPart(
  turn: TimelineTurn,
  kind: 'thinking' | 'text',
  text: string,
  sequence: number,
  at: string,
  fromPlan = false,
): void {
  if (!text) return
  const last = turn.parts[turn.parts.length - 1]
  // A plan segment and an answer segment are both prose but are different
  // kinds of thing; merging them would produce one part that is half work and
  // half answer, which the fold could then only classify wrongly.
  const samePart =
    last !== undefined &&
    last.kind === kind &&
    (kind !== 'text' || (last.kind === 'text' && Boolean(last.fromPlan) === fromPlan))
  if (samePart) {
    // Extending a message keeps its original ``at``: that is when the message
    // started, which is what a transcript reports, not when it grew last.
    last.text += text
  } else if (kind === 'text') {
    turn.parts.push(
      fromPlan
        ? { kind, key: `plan-${sequence}`, text, at, fromPlan: true }
        : { kind, key: `text-${sequence}`, text, at },
    )
  } else {
    turn.parts.push({ kind, key: `thinking-${sequence}`, text })
  }
  if (kind === 'thinking') turn.thinkingText += text
  else turn.assistantText += text
}

export function isExactMultiChunkReplay(
  accumulatedText: string,
  priorChunks: { text: string; count: number }[],
  candidate: string,
): boolean {
  if (!candidate || !accumulatedText.endsWith(candidate)) return false

  let remaining = candidate.length
  let matchedChunks = 0
  for (let index = priorChunks.length - 1; index >= 0; index -= 1) {
    remaining -= priorChunks[index].text.length
    matchedChunks += priorChunks[index].count
    if (remaining === 0) return matchedChunks >= 2
    if (remaining < 0) return false
  }
  return false
}

/**
 * Strip a trailing full-snapshot replay from ``candidate``.
 *
 * Returns ``''`` when ``candidate`` is a multi-chunk replay of prior chunks,
 * the un-duplicated leading tail ``T2`` when ``AgentStreamCoalescer`` merged a
 * trailing delta ``T2`` with a replayed full snapshot ``T1 + T2`` into a
 * single ``T2 + T1 + T2`` event, or ``candidate`` unchanged otherwise.
 */
export function trimSnapshotReplay(
  accumulatedText: string,
  priorChunks: { text: string; count: number }[],
  candidate: string,
  candidateChunkCount = 1,
): string {
  if (!candidate) return candidate
  const normalizedCandidateCount =
    typeof candidateChunkCount === 'number' && candidateChunkCount > 1
      ? Math.floor(candidateChunkCount)
      : 1
  let working = candidate
  if (
    normalizedCandidateCount >= 2 &&
    working.length >= 16 &&
    working.length % 2 === 0
  ) {
    const halfLen = working.length / 2
    if (working.slice(0, halfLen) === working.slice(halfLen)) {
      working = working.slice(0, halfLen)
    }
  }
  if (!accumulatedText) return working
  if (isExactMultiChunkReplay(accumulatedText, priorChunks, working)) return ''

  let prefixLen = 0
  let matchedChunks = 0
  for (let index = priorChunks.length - 1; index >= 0; index -= 1) {
    prefixLen += priorChunks[index].text.length
    matchedChunks += priorChunks[index].count
    if (prefixLen >= working.length) break

    const totalLen = prefixLen + working.length
    if (
      totalLen % 2 === 0 &&
      (matchedChunks >= 2 ||
        prefixLen >= 8 ||
        (normalizedCandidateCount >= 2 && totalLen >= 16))
    ) {
      const fullLen = totalLen / 2
      const tailLen = fullLen - prefixLen
      if (tailLen <= 0) continue
      const tail = working.slice(0, tailLen)
      const replayed = working.slice(tailLen)
      if (
        replayed.endsWith(tail) &&
        accumulatedText.endsWith(replayed.slice(0, prefixLen))
      ) {
        return tail
      }
    }
  }
  return working
}
