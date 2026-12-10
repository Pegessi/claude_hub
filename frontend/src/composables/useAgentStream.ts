import { ref, shallowRef, onUnmounted, type Ref, type ShallowRef } from 'vue'
import type {
  AgentStreamEvent,
  AgentStreamEventPage,
  AgentStreamHistoryDetail,
  StreamCapabilities,
} from '@/types'
import { validateImageAttachment, fileToDataUrl, generatePreviewDataUrl } from '@/utils/agentStreamAttachments'
import { createContiguousEventBuffer } from '@/utils/agentStreamSequence'
import { AgentStreamBatcher } from '@/utils/agentStreamBatcher'
import { StreamConnectionStateMachine } from '@/utils/streamConnectionStateMachine'
import { agentStreamCapabilitiesCache } from '@/utils/agentStreamCapabilitiesCache'
import {
  agentStreamHistoryCache,
  type AgentStreamHistoryDetailEntry,
  type AgentStreamHistorySnapshot,
} from '@/utils/agentStreamHistoryCache'

export { validateImageAttachment, fileToDataUrl, generatePreviewDataUrl }

const API_BASE = '/api'

/**
 * Connection lifecycle for the structured observation plane.
 *
 * - `idle`: not started.
 * - `hydrating`: fetching capabilities + initial event page.
 * - `reconciling`: cached history is visible while missed events are fetched.
 * - `live`: long-poll reconciliation is active; SSE may accelerate delivery.
 * - `failed`: hard failure — Chat surface stays visible and offers retry.
 */
export type StreamConnectionState = 'idle' | 'hydrating' | 'reconciling' | 'live' | 'failed'
export type StreamSource = 'managed-session' | 'terminal-tab'

/**
 * Hard upper bound on a single hydration fetch (capabilities or one events
 * page). If the backend does not respond within this window the request is
 * aborted and the stream fails closed rather than hanging on ``hydrating``.
 */
const HYDRATION_FETCH_TIMEOUT_MS = 15_000
/** Large enough to avoid hundreds of serial round trips for delta-heavy history. */
const HYDRATION_PAGE_LIMIT = 5_000
const HYDRATION_TAIL_LIMIT = 800
const OLDER_PAGE_LIMIT = 800
/**
 * The authoritative ``/wait`` long-poll tolerates transient transport blips
 * (a proxy 502, a brief backend reload during a long queue) instead of failing
 * closed on the first error: it retries with capped exponential backoff while
 * staying ``live`` (so Stop/Send stay armed and no reconnect banner flashes).
 * Only after the budget is exhausted does it surface ``failed``. A genuine
 * session loss therefore still fails, but a single dropped poll never does.
 */
// A planned service restart can outlast a short network blip. These retries
// only observe the existing session; they never replace or resend a provider turn.
const LONG_POLL_MAX_RETRIES = 60
const LONG_POLL_RETRY_BASE_MS = 1_000
const LONG_POLL_RETRY_MAX_MS = 5_000
const HYDRATION_MAX_RETRIES = 4
const HYDRATION_RETRY_BASE_MS = 1_000
const HYDRATION_RETRY_MAX_MS = 8_000
const SSE_RECONNECT_MAX_ATTEMPTS = 8
/** A connection that survived this long earns a fresh reconnect budget. */
const SSE_STABLE_CONNECTION_MS = 10_000
/** Bounded recovery when the newest page holds only hidden rows. */
const HYDRATION_TAIL_RECOVERY_LIMIT = 3
const SSE_RECONNECT_BASE_MS = 1_000
const SSE_RECONNECT_MAX_MS = 15_000

class StreamWaitError extends Error {
  constructor(readonly status: number, detail?: string) {
    super(`wait HTTP ${status}${detail ? `: ${detail}` : ''}`)
  }
}

class StreamHydrationError extends Error {
  constructor(kind: 'capabilities' | 'events', readonly status: number) {
    super(`${kind} HTTP ${status}`)
  }
}

class StreamUnavailableError extends Error {}

function isRetryableHydrationError(err: unknown): boolean {
  if (err instanceof StreamUnavailableError) return false
  if (err instanceof StreamHydrationError) {
    return err.status === 408 || err.status === 429 || err.status >= 500
  }
  return true
}

export interface UseAgentStreamApi {
  capabilities: ShallowRef<StreamCapabilities | null>
  events: ShallowRef<AgentStreamEvent[]>
  historyDetails: ShallowRef<Record<string, AgentStreamHistoryDetailEntry>>
  attributedToolIds: ShallowRef<ReadonlySet<string>>
  historyDetailRevision: Ref<number>
  connectionState: Ref<StreamConnectionState>
  errorMessage: Ref<string | null>
  /** Durable history can be shown before runtime controls are ready. */
  historyReady: Ref<boolean>
  /** True when older conversation pages remain before the hydrated tail window. */
  hasOlderHistory: Ref<boolean>
  /** Start (or restart) a managed-session or direct Chat-tab stream. */
  start: (sourceId: string, source?: StreamSource) => Promise<void>
  /** Prepend one older conversation page before the oldest known sequence. */
  loadOlderHistory: () => Promise<boolean>
  /** Fetch a folded historical turn's full process without advancing the live cursor. */
  loadHistoryDetail: (turnId: string) => Promise<void>
  /** Recover failed observation without preempting hydration or replacing the provider. */
  reconnect: (sourceId: string, source?: StreamSource) => Promise<void>
  /** Replace a failed provider transport, then hydrate its resumed stream. */
  retry: (sourceId: string, source?: StreamSource) => Promise<void>
  /** Refresh active-session capabilities without restarting timeline delivery. */
  refreshCapabilities: () => Promise<void>
  /** Update the active provider mode; the new mode applies to the next turn. */
  setMode: (mode: string) => Promise<void>
  /** Tear down the stream (SSE / long-poll). Safe to call repeatedly. */
  stop: () => void
  /** Re-issue the in-flight /wait immediately (e.g. right after Stop). */
  nudge: () => void
  /** Clear in-memory state and optionally restore a cached history snapshot. */
  reset: (snapshot?: AgentStreamHistorySnapshot) => void
}

/**
 * Structured Chat-stream client.
 *
 * Hydration contract (sequence-safe):
 *   1. GET persisted history and prepare capabilities concurrently.
 *   2. Reveal history independently; enable live controls only with valid capabilities.
 *   3. POST /stream/wait — authoritative live reconciliation loop.
 *   4. GET /stream/live (SSE) — optional low-latency accelerator.
 *
 * Both live paths are sequence-deduplicated. Keeping long-poll active even
 * when EventSource exists prevents a proxy-buffered or silently stale SSE
 * connection from freezing the visible timeline.
 *
 * Generation ownership
 * --------------------
 * Every ``start`` (and ``stop``) advances an internal generation counter on
 * the connection state machine. State transitions (``hydrating`` /
 * ``reconciling`` → ``live`` / ``failed``) are only honoured when the
 * caller's generation id matches the current one. This prevents a superseded
 * hydration that resolves late from flipping a newer generation's
 * ``hydrating`` to ``live`` — the root cause of the permanent "Loading
 * structured view" stall when switching tabs.
 *
 * Stale in-flight hydration fetches are cancelled via an ``AbortController``
 * owned by the current generation, and ``applyPage`` is guarded by generation
 * so a stale page cannot advance the shared sequence cursor.
 *
 * Chat sessions never silently fall back to raw; the composable reports an
 * explicit retryable failure to StructuredPane.
 */
export function useAgentStream(configuration: () => string = () => ''): UseAgentStreamApi {
  const capabilities = shallowRef<StreamCapabilities | null>(null)
  // Batches replace the array; event payloads are immutable. Deep proxies
  // make replaying a long transcript substantially more expensive.
  const events = shallowRef<AgentStreamEvent[]>([])
  const historyDetails = shallowRef<Record<string, AgentStreamHistoryDetailEntry>>({})
  const attributedToolIds = shallowRef<ReadonlySet<string>>(new Set())
  const historyDetailRevision = ref(0)
  const connectionState = ref<StreamConnectionState>('idle')
  const errorMessage = ref<string | null>(null)
  const historyReady = ref(false)
  const hasOlderHistory = ref(false)
  let oldestSequence = -1
  let capabilitiesRevision = 0

  const stateMachine = new StreamConnectionStateMachine()

  let currentSessionId: string | null = null
  let currentStreamPath: string | null = null
  let eventSource: EventSource | null = null
  let sseReconnectTimer: ReturnType<typeof setTimeout> | null = null
  let sseReconnectAttempts = 0
  let longPollAbort: AbortController | null = null
  /**
   * Aborts ONLY the in-flight ``/wait`` request without stopping the loop, so
   * an explicit nudge (e.g. after Stop) makes the loop re-issue immediately
   * and fetch the just-persisted terminal edge in one RTT, instead of waiting
   * for the previous 30s long-poll to time out. ``longPollAbort`` above is the
   * generation-level signal: aborting it tears the whole loop down.
   */
  let waitRequestAbort: AbortController | null = null
  /** Aborts the in-flight capabilities / events hydration fetches. */
  let hydrationAbort: AbortController | null = null
  let hydrationRetryTimer: ReturnType<typeof setTimeout> | null = null
  /** Latest-wins owner for requests that replace active capabilities. */
  let capabilitiesUpdateAbort: AbortController | null = null
  let pendingCapabilitiesUpdate: Promise<void> | null = null
  let olderHistoryAbort: AbortController | null = null
  let nextHistoryDetailRequestId = 1
  const historyDetailRequests = new Map<
    string,
    { id: number; descriptor: AgentStreamHistoryDetail; abort: AbortController }
  >()
  // Stream sequences are zero-based and cursors are exclusive. SSE is only an
  // accelerator: future events stay buffered until long-poll fills every gap.
  const sequenceBuffer = createContiguousEventBuffer<AgentStreamEvent>()
  let stopped = false

  // ── event micro-batching ───────────────────────────────────────────────
  // Incoming committed events are accumulated and flushed to `events.value`
  // on a rAF / 48ms timer (whichever fires first). This caps the number of
  // reactive timeline re-renders during high-throughput streams (long
  // Thinking bursts) without increasing end-to-end latency beyond one
  // frame. Terminal events bypass the window and flush immediately.
  const batcher = new AgentStreamBatcher((batch) => {
    events.value = [...events.value, ...batch]
  })

  function normalizeHistoryDetailsForCache(
    details: Record<string, AgentStreamHistoryDetailEntry>,
  ): Record<string, AgentStreamHistoryDetailEntry> {
    const normalized: Record<string, AgentStreamHistoryDetailEntry> = {}
    for (const [turnId, entry] of Object.entries(details)) {
      normalized[turnId] = entry.status === 'loading'
        ? { descriptor: entry.descriptor, status: 'idle' }
        : entry
    }
    return normalized
  }

  function enqueueEvents(committed: AgentStreamEvent[]) {
    batcher.enqueue(committed)
  }

  function inferOldestSequence(list: readonly AgentStreamEvent[]): number {
    for (const event of list) {
      if (event.stream_sequence >= 0) return event.stream_sequence
    }
    return -1
  }

  function abortOlderHistory() {
    if (olderHistoryAbort) {
      olderHistoryAbort.abort()
      olderHistoryAbort = null
    }
  }

  function abortHistoryDetailRequests() {
    for (const request of historyDetailRequests.values()) request.abort.abort()
    historyDetailRequests.clear()
  }

  function reset(snapshot?: AgentStreamHistorySnapshot) {
    // Flush any pending events before clearing so they are not lost.
    batcher.flushAndCancel()
    if (!snapshot && currentStreamPath) agentStreamHistoryCache.delete(currentStreamPath)
    abortOlderHistory()
    abortHistoryDetailRequests()
    abortCapabilitiesUpdate()
    capabilitiesRevision += 1
    historyReady.value = Boolean(snapshot)
    hasOlderHistory.value = snapshot?.hasOlderHistory ?? false
    oldestSequence = snapshot
      ? (typeof snapshot.oldestSequence === 'number'
        ? snapshot.oldestSequence
        : inferOldestSequence(snapshot.events))
      : -1
    capabilities.value = snapshot?.capabilities ?? null
    events.value = snapshot?.events ?? []
    historyDetails.value = snapshot?.historyDetails
      ? normalizeHistoryDetailsForCache(snapshot.historyDetails)
      : {}
    attributedToolIds.value = snapshot?.attributedToolIds ? new Set(snapshot.attributedToolIds) : new Set()
    historyDetailRevision.value = snapshot?.detailRevision ?? 0
    errorMessage.value = null
    sequenceBuffer.reset(snapshot?.cursor ?? -1)
  }

  function currentHistorySnapshot(): AgentStreamHistorySnapshot {
    batcher.flushAndCancel()
    return {
      capabilities: capabilities.value,
      events: events.value,
      cursor: sequenceBuffer.cursor,
      hasOlderHistory: hasOlderHistory.value,
      oldestSequence,
      historyDetails: normalizeHistoryDetailsForCache(historyDetails.value),
      attributedToolIds: new Set(attributedToolIds.value),
      detailRevision: historyDetailRevision.value,
    }
  }

  function cacheCurrentHistory() {
    const snapshot = currentHistorySnapshot()
    if (!currentStreamPath || !capabilities.value?.structured) return
    agentStreamHistoryCache.set(currentStreamPath, snapshot)
  }

  function clearSseReconnectTimer() {
    if (sseReconnectTimer !== null) {
      clearTimeout(sseReconnectTimer)
      sseReconnectTimer = null
    }
  }

  function closeSse() {
    clearSseReconnectTimer()
    if (eventSource) {
      eventSource.close()
      eventSource = null
    }
  }

  function abortLongPoll() {
    if (longPollAbort) {
      longPollAbort.abort()
      longPollAbort = null
    }
    waitRequestAbort = null
  }

  /**
   * Re-issue the in-flight ``/wait`` immediately (coalesced; abort is
   * idempotent). Used after a successful Stop so the cancelled terminal edge
   * arrives in one RTT even while the surface is off-live and the previous
   * long-poll still has up to 30s left on the server.
   */
  function nudge() {
    waitRequestAbort?.abort()
  }

  function abortHydration() {
    if (hydrationRetryTimer !== null) {
      clearTimeout(hydrationRetryTimer)
      hydrationRetryTimer = null
    }
    if (hydrationAbort) {
      hydrationAbort.abort()
      hydrationAbort = null
    }
  }

  function abortCapabilitiesUpdate() {
    pendingCapabilitiesUpdate = null
    if (capabilitiesUpdateAbort) {
      capabilitiesUpdateAbort.abort()
      capabilitiesUpdateAbort = null
    }
  }

  function replayIdentity(event: AgentStreamEvent): string | null {
    if (![
      'tool_call_started',
      'tool_call_completed',
      'approval_required',
      'approval_resolved',
    ].includes(event.type)) return null
    const fromPayload = event.payload.tool_call_id
    if (typeof fromPayload === 'string' && fromPayload) return fromPayload
    return typeof event.call_id === 'string' && event.call_id ? event.call_id : null
  }

  function filterLiveCommittedEvents(committed: AgentStreamEvent[]): AgentStreamEvent[] {
    const nextIds = new Set(attributedToolIds.value)
    const accepted: AgentStreamEvent[] = []
    let changedIds = false
    for (const event of committed) {
      const identity = replayIdentity(event)
      if (!identity) {
        accepted.push(event)
        continue
      }
      if (!event.turn_id && nextIds.has(identity)) {
        changedIds = true
        continue
      }
      accepted.push(event)
      if (event.turn_id && !nextIds.has(identity)) {
        nextIds.add(identity)
        changedIds = true
      }
    }
    if (changedIds) attributedToolIds.value = nextIds
    return accepted
  }

  function applyPage(page: AgentStreamEventPage, generationId: number) {
    // A stale page (from a superseded generation) must not advance the shared
    // sequence cursor; otherwise the current generation's events would be
    // skipped because their stream_sequence is <= the stale cursor.
    if (!stateMachine.isCurrent(generationId)) return
    // A page that carries descriptors describes the turns it touches. Hydration
    // pages (`view=conversation`) always do; the long-poll's raw page does not
    // today, so this is future-proofing rather than a live path.
    recordHistoryDetails(page.history_details)
    const committed = sequenceBuffer.push(page.events)
    if (committed.length) enqueueEvents(filterLiveCommittedEvents(committed))
  }

  function detailChanged(previous: AgentStreamHistoryDetail, next: AgentStreamHistoryDetail): boolean {
    return previous.first_sequence !== next.first_sequence ||
      previous.last_sequence !== next.last_sequence ||
      previous.event_count !== next.event_count
  }

  function sameHistoryDetailDescriptor(
    previous: AgentStreamHistoryDetail,
    next: AgentStreamHistoryDetail,
  ): boolean {
    return previous.turn_id === next.turn_id && !detailChanged(previous, next)
  }

  function currentHistoryDetailMatches(turnId: string, descriptor: AgentStreamHistoryDetail): boolean {
    const current = historyDetails.value[turnId]
    return Boolean(current && sameHistoryDetailDescriptor(current.descriptor, descriptor))
  }

  function recordHistoryDetails(details: AgentStreamHistoryDetail[] | undefined) {
    if (!details || details.length === 0) return
    const next = { ...historyDetails.value }
    let changed = false
    for (const descriptor of details) {
      const existing = next[descriptor.turn_id]
      if (!existing) {
        next[descriptor.turn_id] = { descriptor, status: 'idle' }
        changed = true
      } else if (detailChanged(existing.descriptor, descriptor)) {
        // A grown descriptor means the fetched detail no longer covers the whole
        // range, so it is retired and read again. Keeping a loaded detail across
        // growth was tried and is wrong: hydration pages are the only pages that
        // carry descriptors, and they strip process events, so the suffix's steps
        // would be fetched by nobody — not by the pane's own backfill, not by a
        // manual expand.
        const request = historyDetailRequests.get(descriptor.turn_id)
        request?.abort.abort()
        historyDetailRequests.delete(descriptor.turn_id)
        next[descriptor.turn_id] = { descriptor, status: 'idle' }
        changed = true
      }
    }
    if (changed) historyDetails.value = next
  }

  function markHistoryDetail(
    turnId: string,
    patch: Partial<AgentStreamHistoryDetailEntry>,
    expectedDescriptor?: AgentStreamHistoryDetail,
  ) {
    const existing = historyDetails.value[turnId]
    if (!existing) return
    if (expectedDescriptor && !sameHistoryDetailDescriptor(existing.descriptor, expectedDescriptor)) return
    historyDetails.value = {
      ...historyDetails.value,
      [turnId]: { ...existing, ...patch },
    }
  }

  function replaceHistoryDetailEvents(turnId: string, descriptor: AgentStreamHistoryDetail, detailEvents: AgentStreamEvent[]) {
    const lower = descriptor.first_sequence
    const upper = descriptor.last_sequence
    const retained = events.value.filter(event => {
      if (event.turn_id !== turnId) return true
      return event.stream_sequence < lower || event.stream_sequence > upper
    })
    const orderedDetail = [...detailEvents].sort((a, b) => a.stream_sequence - b.stream_sequence)
    events.value = [...retained, ...orderedDetail].sort((a, b) => a.stream_sequence - b.stream_sequence)
    historyDetailRevision.value += 1
  }

  /**
   * Record descriptors from a bounded backward page.
   *
   * The server bounds a descriptor by the stream tail at *its* read time, which
   * can reach above the sequences this client has scanned. Trusting that would
   * make ``loadHistoryDetail`` fetch sequences ``/wait`` is about to deliver and
   * show them twice, so a newly discovered turn is clamped to the scanned
   * cursor. A turn the pane already knows keeps its range widened rather than
   * retired: a bounded page only reveals older rows, and retiring there would
   * collapse an expanded process into a lazy fold.
   */
  function recordBackwardHistoryDetails(
    details: AgentStreamHistoryDetail[] | undefined,
    scannedCursor: number,
  ) {
    if (!details || details.length === 0) return
    const next = { ...historyDetails.value }
    let changed = false
    for (const descriptor of details) {
      const upper = scannedCursor >= 0
        ? Math.min(descriptor.last_sequence, scannedCursor)
        : descriptor.last_sequence
      if (upper < descriptor.first_sequence) continue
      const bounded = upper === descriptor.last_sequence
        ? descriptor
        : { ...descriptor, last_sequence: upper, event_count: Math.min(descriptor.event_count, upper - descriptor.first_sequence + 1) }
      const existing = next[descriptor.turn_id]
      if (!existing) {
        next[descriptor.turn_id] = { descriptor: bounded, status: 'idle' }
        changed = true
        continue
      }
      const first = Math.min(existing.descriptor.first_sequence, bounded.first_sequence)
      const last = Math.max(existing.descriptor.last_sequence, bounded.last_sequence)
      if (first === existing.descriptor.first_sequence && last === existing.descriptor.last_sequence) {
        continue
      }
      next[descriptor.turn_id] = {
        ...existing,
        descriptor: {
          ...existing.descriptor,
          first_sequence: first,
          last_sequence: last,
          event_count: Math.max(existing.descriptor.event_count, bounded.event_count),
        },
      }
      changed = true
    }
    if (changed) historyDetails.value = next
  }

  function recordAttributedToolIds(ids: string[] | undefined) {
    if (!ids || ids.length === 0) return
    const next = new Set(attributedToolIds.value)
    let changed = false
    for (const id of ids) {
      if (!next.has(id)) {
        next.add(id)
        changed = true
      }
    }
    if (changed) attributedToolIds.value = next
  }

  function loadedDetailRanges(): { turnId: string; first: number; last: number }[] {
    const ranges: { turnId: string; first: number; last: number }[] = []
    for (const entry of Object.values(historyDetails.value)) {
      if (entry.status !== 'loaded') continue
      const { turn_id: turnId, first_sequence: first, last_sequence: last } = entry.descriptor
      if (turnId && typeof first === 'number' && typeof last === 'number') {
        ranges.push({ turnId, first, last })
      }
    }
    return ranges
  }

  /** Whether an expanded turn's detail already owns this row.
   *
   *  A detail read returns only rows of the turn it names, so the span it covers
   *  says nothing about other turns that interleaved inside it — those rows (and
   *  turn-less rows) still belong to the older page. */
  function insideDetailRange(
    sequence: number,
    turnId: string | null | undefined,
    ranges: { turnId: string; first: number; last: number }[],
  ): boolean {
    if (!turnId) return false
    return ranges.some(
      range => range.turnId === turnId && sequence >= range.first && sequence <= range.last,
    )
  }

  function applyBackwardPaginationBounds(page: AgentStreamEventPage) {
    const firstSeq = inferOldestSequence(page.events)
    if (typeof page.previous_sequence === 'number') {
      oldestSequence = page.previous_sequence
    } else if (firstSeq >= 0) {
      oldestSequence = oldestSequence >= 0 ? Math.min(oldestSequence, firstSeq) : firstSeq
    }
    const nextHasOlder = typeof page.has_older === 'boolean'
      ? page.has_older
      : Boolean(page.has_more)
    hasOlderHistory.value = nextHasOlder && oldestSequence >= 0
  }

  function applyCompactedHistoryPage(page: AgentStreamEventPage, generationId: number) {
    if (!stateMachine.isCurrent(generationId)) return
    recordHistoryDetails(page.history_details)
    recordAttributedToolIds(page.attributed_tool_ids)
    // Compacted history intentionally has sequence gaps: adjacent durable
    // deltas are represented by one event.  Commit those presentation events
    // directly, then advance the correctness cursor to the raw page cursor so
    // long-poll/SSE resume after every durable row covered by the response.
    if (page.events.length) enqueueEvents(page.events)
    sequenceBuffer.reset(page.next_sequence)
  }

  function streamBasePath(sourceId: string, source: StreamSource): string {
    return source === 'terminal-tab'
      ? `${API_BASE}/workspaces/tabs/${sourceId}/stream`
      : `${API_BASE}/workspaces/sessions/${sourceId}/stream`
  }

  /**
   * Fetch with a hard timeout. The request is aborted if it does not resolve
   * within ``timeoutMs`` so hydration can never hang indefinitely.
   */
  async function fetchWithTimeout(
    input: string,
    init: RequestInit & { signal?: AbortSignal } = {},
    timeoutMs: number,
  ): Promise<Response> {
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    // Chain the caller's signal (if any) so an explicit abort also cancels.
    const upstreamSignal = init.signal
    const onUpstreamAbort = () => controller.abort()
    if (upstreamSignal) {
      if (upstreamSignal.aborted) controller.abort()
      else upstreamSignal.addEventListener('abort', onUpstreamAbort, { once: true })
    }
    try {
      return await fetch(input, { ...init, signal: controller.signal })
    } finally {
      clearTimeout(timer)
      if (upstreamSignal) upstreamSignal.removeEventListener('abort', onUpstreamAbort)
    }
  }

  async function fetchCapabilities(
    streamPath: string,
    signal: AbortSignal,
    refresh = false,
  ): Promise<StreamCapabilities> {
    const suffix = refresh ? '?refresh=true' : ''
    const res = await fetchWithTimeout(`${streamPath}/capabilities${suffix}`, { signal }, HYDRATION_FETCH_TIMEOUT_MS)
    if (!res.ok) throw new StreamHydrationError('capabilities', res.status)
    return (await res.json()) as StreamCapabilities
  }

  async function fetchEvents(
    streamPath: string,
    since: number,
    signal: AbortSignal,
    options: { view?: 'conversation'; turnId?: string; throughSequence?: number } = {},
  ): Promise<AgentStreamEventPage> {
    const params = new URLSearchParams({
      since_sequence: String(since),
      limit: String(HYDRATION_PAGE_LIMIT),
      compact: 'true',
      persisted_only: 'true',
    })
    if (options.view) params.set('view', options.view)
    if (options.turnId) params.set('turn_id', options.turnId)
    if (options.throughSequence !== undefined) params.set('through_sequence', String(options.throughSequence))
    const res = await fetchWithTimeout(
      `${streamPath}/events?${params.toString()}`,
      { signal },
      HYDRATION_FETCH_TIMEOUT_MS,
    )
    if (!res.ok) throw new StreamHydrationError('events', res.status)
    return (await res.json()) as AgentStreamEventPage
  }

  async function fetchBackwardEvents(
    streamPath: string,
    signal: AbortSignal,
    options: { limit: number; beforeSequence?: number },
  ): Promise<AgentStreamEventPage> {
    const params = new URLSearchParams({
      view: 'conversation',
      direction: 'backward',
      limit: String(options.limit),
      compact: 'true',
      persisted_only: 'true',
    })
    if (options.beforeSequence !== undefined) {
      params.set('before_sequence', String(options.beforeSequence))
    }
    const res = await fetchWithTimeout(
      `${streamPath}/events?${params.toString()}`,
      { signal },
      HYDRATION_FETCH_TIMEOUT_MS,
    )
    if (!res.ok) throw new StreamHydrationError('events', res.status)
    return (await res.json()) as AgentStreamEventPage
  }

  async function waitEvents(streamPath: string, since: number, signal?: AbortSignal): Promise<AgentStreamEventPage> {
    const res = await fetch(`${streamPath}/wait`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ since_sequence: since, timeout_seconds: 30 }),
      signal: signal ?? longPollAbort?.signal,
    })
    if (!res.ok) {
      let detail: string | undefined
      try {
        const body: unknown = await res.json()
        if (body && typeof body === 'object' && 'detail' in body && typeof body.detail === 'string') {
          detail = body.detail.trim()
        }
      } catch {
        // Proxy error pages are not provider diagnostics; keep the HTTP status.
      }
      throw new StreamWaitError(res.status, detail)
    }
    return (await res.json()) as AgentStreamEventPage
  }

  /** Authoritative live reconciliation loop; SSE is only an accelerator. */
  async function longPollLoop(sourceId: string, streamPath: string, generationId: number) {
    let consecutiveFailures = 0
    while (!stopped && currentSessionId === sourceId && stateMachine.isCurrent(generationId)) {
      // One short-lived controller per request lets an explicit nudge abort
      // just this /wait (so it re-issues immediately) while the generation's
      // longPollAbort still tears the whole loop down.
      const reqController = new AbortController()
      waitRequestAbort = reqController
      const parentSignal = longPollAbort?.signal
      const onParentAbort = () => reqController.abort()
      if (parentSignal) {
        if (parentSignal.aborted) reqController.abort()
        else parentSignal.addEventListener('abort', onParentAbort, { once: true })
      }
      try {
        const page = await waitEvents(streamPath, sequenceBuffer.cursor, reqController.signal)
        applyPage(page, generationId)
        consecutiveFailures = 0
      } catch (err) {
        if (stopped || currentSessionId !== sourceId || !stateMachine.isCurrent(generationId)) return
        if (longPollAbort?.signal.aborted) return
        // An explicit nudge (e.g. right after Stop): re-issue /wait at once so
        // the just-persisted terminal edge lands in one RTT instead of waiting
        // out the previous 30s poll. Not counted as a transport failure.
        if (reqController.signal.aborted) {
          continue
        }
        // Transient blip: stay live and retry with capped backoff rather than
        // failing on one dropped poll (which used to disable Stop and flash a
        // reconnect banner during a long provider queue).
        const retryable = !(err instanceof StreamWaitError) || err.status === 408 || err.status === 429 || err.status >= 500
        if (retryable && consecutiveFailures < LONG_POLL_MAX_RETRIES) {
          consecutiveFailures += 1
          const delay = Math.min(
            LONG_POLL_RETRY_BASE_MS * 2 ** (consecutiveFailures - 1),
            LONG_POLL_RETRY_MAX_MS,
          )
          await new Promise<void>(resolve => {
            const timer = setTimeout(resolve, delay)
            reqController.signal.addEventListener(
              'abort',
              () => {
                clearTimeout(timer)
                resolve()
              },
              { once: true },
            )
          })
          continue
        }
        // Budget exhausted — surface the failure and stop; fail closed.
        agentStreamCapabilitiesCache.delete(streamPath)
        const message = err instanceof Error ? err.message : 'stream wait failed'
        if (stateMachine.fail(generationId, message)) {
          errorMessage.value = message
          connectionState.value = 'failed'
        }
        return
      } finally {
        parentSignal?.removeEventListener('abort', onParentAbort)
        if (waitRequestAbort === reqController) waitRequestAbort = null
      }
    }
  }

  function startSse(sourceId: string, streamPath: string, generationId: number) {
    closeSse()
    const url = `${streamPath}/live?since_sequence=${sequenceBuffer.cursor}`
    const source = new EventSource(url)
    eventSource = source
    const openedAt = Date.now()
    const helloRevision = capabilitiesRevision
    const helloConfiguration = configuration()

    eventSource.addEventListener('hello', (ev: MessageEvent) => {
      if (eventSource !== source || !stateMachine.isCurrent(generationId)) return
      if (capabilitiesRevision !== helloRevision) return
      if (configuration() !== helloConfiguration) return
      try {
        const caps = JSON.parse(ev.data) as StreamCapabilities
        capabilities.value = caps
        agentStreamCapabilitiesCache.set(streamPath, helloConfiguration, caps)
        if (caps.structured && historyReady.value) cacheCurrentHistory()
        if (!caps.structured) {
          const message = caps.unavailable_reason || 'structured observation unavailable for this session'
          if (stateMachine.fail(generationId, message)) {
            errorMessage.value = message
            connectionState.value = 'failed'
          }
          stop()
          // stop() retires delivery ownership; retain the failure and readable
          // history rather than replacing the error with an idle loading banner.
          connectionState.value = 'failed'
        }
      } catch {
        // ignore malformed hello
      }
    })

    eventSource.addEventListener('agent-stream', (ev: MessageEvent) => {
      if (eventSource !== source || !stateMachine.isCurrent(generationId)) return
      try {
        const evt = JSON.parse(ev.data) as AgentStreamEvent
        const committed = sequenceBuffer.push([evt])
        if (committed.length) enqueueEvents(filterLiveCommittedEvents(committed))
      } catch {
        // ignore malformed event
      }
    })

    eventSource.addEventListener('error', (ev: MessageEvent) => {
      if (eventSource !== source || stopped || currentSessionId !== sourceId || !stateMachine.isCurrent(generationId)) return
      // Long-poll remains authoritative. Retire a broken SSE connection and
      // reopen from the current sequence cursor with bounded backoff.
      const data = (ev as MessageEvent).data
      if (data) {
        try {
          const parsed = JSON.parse(data) as { message?: string }
          errorMessage.value = parsed.message || 'structured stream error'
        } catch {
          errorMessage.value = 'structured stream error'
        }
      }
      closeSse()
      // Only a connection that actually stayed up earns a fresh budget. A server
      // that greets and closes (restart, or a proxy dropping after the first
      // frame) would otherwise retry every second forever.
      if (Date.now() - openedAt >= SSE_STABLE_CONNECTION_MS) sseReconnectAttempts = 0
      if (sseReconnectAttempts >= SSE_RECONNECT_MAX_ATTEMPTS || typeof EventSource === 'undefined') return
      const delay = Math.min(
        SSE_RECONNECT_BASE_MS * 2 ** sseReconnectAttempts,
        SSE_RECONNECT_MAX_MS,
      )
      sseReconnectAttempts += 1
      sseReconnectTimer = setTimeout(() => {
        sseReconnectTimer = null
        if (
          stopped ||
          currentSessionId !== sourceId ||
          currentStreamPath !== streamPath ||
          !stateMachine.isCurrent(generationId) ||
          connectionState.value !== 'live' ||
          typeof EventSource === 'undefined'
        ) return
        startSse(sourceId, streamPath, generationId)
      }, delay)
    })
  }

  async function start(sourceId: string, source: StreamSource = 'managed-session', retryAttempt = 0) {
    const streamPath = streamBasePath(sourceId, source)
    const retainedHistory = currentStreamPath === streamPath && historyReady.value
      ? currentHistorySnapshot()
      : undefined
    const previousError = retryAttempt > 0 ? errorMessage.value : null
    stop()
    stopped = false
    currentSessionId = sourceId
    currentStreamPath = streamPath
    const cached = retainedHistory ?? agentStreamHistoryCache.get(streamPath)
    reset(cached)
    if (previousError) errorMessage.value = previousError

    const generationId = stateMachine.start()
    sseReconnectAttempts = 0
    // Cached history is immediately renderable. Keep input disabled while a
    // background capabilities check and incremental catch-up reconcile it.
    connectionState.value = cached ? 'reconciling' : 'hydrating'

    // Abort controller for the current generation's hydration fetches. A newer
    // start() (or stop()) will abort these, so a stale fetch cannot resolve
    // against the current generation's state.
    hydrationAbort = new AbortController()
    const signal = hydrationAbort.signal

    const requestConfiguration = configuration()
    const requestRevision = capabilitiesRevision
    const cachedCapabilities = agentStreamCapabilitiesCache.get(streamPath, requestConfiguration)
    if (cachedCapabilities?.structured) {
      capabilities.value = cachedCapabilities
    }
    // Handle rejection immediately: history may finish after a failed capability
    // request, and remains useful even when the execution backend is unavailable.
    const prepared = (cachedCapabilities
      ? Promise.resolve(cachedCapabilities)
      : fetchCapabilities(streamPath, signal)
    ).then(value => ({ value }), error => ({ error }))

    let supersededBySettings = false
    try {
      // A cold mount pulls the newest tail page in one backward request. A
      // remount resumes at the cached contiguous cursor and fetches only
      // events published while hidden.
      let since = sequenceBuffer.cursor

      if (since < 0) {
        if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return
        let latest = await fetchBackwardEvents(streamPath, signal, { limit: HYDRATION_TAIL_LIMIT })
        if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return
        applyCompactedHistoryPage(latest, generationId)
        applyBackwardPaginationBounds(latest)
        // Only the unbounded tail page reports a cursor the client has actually
        // scanned up to. A bounded recovery page below it reports the stream tail
        // at its own read time, which can sit above events appended since; taking
        // that as the live cursor would make /wait and SSE skip them for good.
        const tailCursor = latest.next_sequence
        // A subagent-heavy newest turn can fill a whole page with hidden rows
        // and return no conversation events at all. Walk back a bounded number
        // of times so the pane never opens on an empty transcript that has one.
        for (let attempt = 0; attempt < HYDRATION_TAIL_RECOVERY_LIMIT; attempt += 1) {
          if (latest.events.length > 0 || !hasOlderHistory.value || oldestSequence < 0) break
          const before = oldestSequence
          const older = await fetchBackwardEvents(streamPath, signal, {
            limit: HYDRATION_TAIL_LIMIT,
            beforeSequence: before,
          })
          if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return
          recordBackwardHistoryDetails(older.history_details, tailCursor)
          recordAttributedToolIds(older.attributed_tool_ids)
          if (older.events.length) enqueueEvents(older.events)
          applyBackwardPaginationBounds(older)
          if (older.events.length === 0 && oldestSequence >= before) {
            hasOlderHistory.value = false
            break
          }
          latest = older
        }
        since = tailCursor
      } else {
        while (true) {
          if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return
          const page = await fetchEvents(streamPath, since, signal, { view: 'conversation' })
          if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return
          applyCompactedHistoryPage(page, generationId)
          since = page.next_sequence
          if (!page.has_more) break
        }
      }

      if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return

      // The activation gate may reveal immediately on live. Commit the final
      // delta-only page before that transition, even with rAF suspended.
      batcher.flushAndCancel()
      if (oldestSequence < 0 && events.value.length > 0) {
        oldestSequence = inferOldestSequence(events.value)
      }
      historyReady.value = true
      connectionState.value = 'reconciling'
      const result = await prepared
      if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return
      if (configuration() !== requestConfiguration) {
        await start(sourceId, source)
        return
      }
      // A settings request may supersede preparation while history is loading.
      // Wait for its result rather than admitting input with the older snapshot.
      let pending = pendingCapabilitiesUpdate
      while (pending) {
        supersededBySettings = true
        try {
          await pending
        } catch (error) {
          if (pending === pendingCapabilitiesUpdate) throw error
        }
        if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return
        if (pending === pendingCapabilitiesUpdate) break
        pending = pendingCapabilitiesUpdate
      }
      // A settings response in this generation takes precedence over the older
      // hydration response, even when a mocked/remote fetch ignores cancellation.
      if (capabilitiesRevision === requestRevision) {
        if ('error' in result) throw result.error
        capabilities.value = result.value
        if (!cachedCapabilities) agentStreamCapabilitiesCache.set(streamPath, requestConfiguration, result.value)
      }
      const caps = capabilities.value
      if (!caps?.structured) {
        agentStreamCapabilitiesCache.delete(streamPath)
        throw new StreamUnavailableError(caps?.unavailable_reason || 'structured observation unavailable for this session')
      }
      // A legacy transcript can be imported during first-time preparation.
      // Preserve summary/detail folding instead of replaying that whole import
      // through the raw live path when the initial durable view was empty.
      if (!cachedCapabilities && events.value.length === 0) {
        while (true) {
          const page = await fetchEvents(streamPath, since, signal, { view: 'conversation' })
          if (stopped || signal.aborted || !stateMachine.isCurrent(generationId)) return
          applyCompactedHistoryPage(page, generationId)
          since = page.next_sequence
          if (!page.has_more) break
        }
        batcher.flushAndCancel()
        if (oldestSequence < 0 && events.value.length > 0) {
          oldestSequence = inferOldestSequence(events.value)
        }
      }
      if (!stateMachine.success(generationId)) return
      errorMessage.value = null
      connectionState.value = 'live'
      cacheCurrentHistory()

      // Long-poll is the correctness path and wakes as soon as the backend
      // tailer publishes an event. SSE runs alongside it when available for
      // lower latency; applyPage/sequence checks deduplicate both paths.
      longPollAbort = new AbortController()
      void longPollLoop(sourceId, streamPath, generationId)

      if (typeof EventSource !== 'undefined') {
        startSse(sourceId, streamPath, generationId)
      }
    } catch (err) {
      if (stopped || !stateMachine.isCurrent(generationId)) return
      agentStreamCapabilitiesCache.delete(streamPath)
      const message = err instanceof Error ? err.message : 'stream start failed'
      if (stateMachine.fail(generationId, message)) {
        errorMessage.value = message
        connectionState.value = 'failed'
        if (!supersededBySettings && !signal.aborted && isRetryableHydrationError(err) && retryAttempt < HYDRATION_MAX_RETRIES) {
          const delay = Math.min(HYDRATION_RETRY_BASE_MS * 2 ** retryAttempt, HYDRATION_RETRY_MAX_MS)
          hydrationRetryTimer = setTimeout(() => {
            hydrationRetryTimer = null
            if (!stopped && currentSessionId === sourceId && currentStreamPath === streamPath && stateMachine.isCurrent(generationId)) {
              void start(sourceId, source, retryAttempt + 1)
            }
          }, delay)
        }
      }
    }
  }

  async function loadOlderHistory(): Promise<boolean> {
    const sourceId = currentSessionId
    const streamPath = currentStreamPath
    if (
      stopped ||
      !sourceId ||
      !streamPath ||
      olderHistoryAbort !== null ||
      !hasOlderHistory.value ||
      oldestSequence < 0
    ) {
      return false
    }

    const generationId = stateMachine.getGeneration()
    const controller = new AbortController()
    olderHistoryAbort = controller
    try {
      // Recover once if a backward window contains only non-conversation rows
      // (empty events with has_older still true and an older cursor).
      for (let attempt = 0; attempt < 2; attempt += 1) {
        if (
          stopped ||
          currentSessionId !== sourceId ||
          currentStreamPath !== streamPath ||
          !stateMachine.isCurrent(generationId) ||
          olderHistoryAbort !== controller ||
          controller.signal.aborted ||
          !hasOlderHistory.value ||
          oldestSequence < 0
        ) {
          return false
        }
        const beforeSequence = oldestSequence
        const page = await fetchBackwardEvents(streamPath, controller.signal, {
          limit: OLDER_PAGE_LIMIT,
          beforeSequence,
        })
        if (
          stopped ||
          currentSessionId !== sourceId ||
          currentStreamPath !== streamPath ||
          !stateMachine.isCurrent(generationId) ||
          olderHistoryAbort !== controller ||
          controller.signal.aborted
        ) {
          return false
        }
        recordBackwardHistoryDetails(page.history_details, sequenceBuffer.cursor)
        recordAttributedToolIds(page.attributed_tool_ids)
        applyBackwardPaginationBounds(page)

        const existingSequences = new Set(events.value.map(event => event.stream_sequence))
        const detailRanges = loadedDetailRanges()
        const prepended: AgentStreamEvent[] = []
        for (const event of page.events) {
          if (existingSequences.has(event.stream_sequence)) continue
          // An expanded turn's detail already owns its whole sequence range,
          // including rows below the backward cursor. Re-adding a compacted
          // delta from inside that range would duplicate text and break order.
          if (insideDetailRange(event.stream_sequence, event.turn_id, detailRanges)) continue
          existingSequences.add(event.stream_sequence)
          prepended.push(event)
        }
        if (prepended.length > 0) {
          // Older pages and expanded details can interleave, so the merged
          // transcript is ordered as a whole rather than by batch.
          events.value = [...prepended, ...events.value]
            .sort((left, right) => left.stream_sequence - right.stream_sequence)
          if (capabilities.value?.structured && historyReady.value) cacheCurrentHistory()
          return true
        }
        if (!hasOlderHistory.value || oldestSequence < 0 || oldestSequence >= beforeSequence) {
          hasOlderHistory.value = false
          break
        }
      }
      if (capabilities.value?.structured && historyReady.value) cacheCurrentHistory()
      return false
    } catch {
      return false
    } finally {
      if (olderHistoryAbort === controller) olderHistoryAbort = null
    }
  }

  async function loadHistoryDetail(turnId: string, options: { force?: boolean } = {}) {
    const sourceId = currentSessionId
    const streamPath = currentStreamPath
    const entry = historyDetails.value[turnId]
    // ``force`` exists for one caller: a repair after a dropped stream has to
    // read a range again because the detail it holds was fetched before the gap.
    const loaded = entry?.status === 'loaded' && !options.force
    if (stopped || !sourceId || !streamPath || !entry || loaded || entry.status === 'loading') return

    const requestId = nextHistoryDetailRequestId++
    const descriptor = entry.descriptor
    const controller = new AbortController()
    historyDetailRequests.set(turnId, { id: requestId, descriptor, abort: controller })
    markHistoryDetail(turnId, { status: 'loading', errorMessage: undefined }, descriptor)

    const detailGeneration = stateMachine.getGeneration()
    const since = Math.max(-1, descriptor.first_sequence - 1)
    const through = descriptor.last_sequence
    const detailEvents: AgentStreamEvent[] = []
    try {
      let cursor = since
      while (true) {
        if (
          stopped ||
          currentSessionId !== sourceId ||
          currentStreamPath !== streamPath ||
          !stateMachine.isCurrent(detailGeneration)
        ) return
        const page = await fetchEvents(streamPath, cursor, controller.signal, {
          turnId,
          throughSequence: through,
        })
        if (
          stopped ||
          currentSessionId !== sourceId ||
          currentStreamPath !== streamPath ||
          !stateMachine.isCurrent(detailGeneration) ||
          historyDetailRequests.get(turnId)?.id !== requestId ||
          !currentHistoryDetailMatches(turnId, descriptor)
        ) return
        detailEvents.push(...page.events)
        cursor = page.next_sequence
        if (!page.has_more) break
      }
      if (historyDetailRequests.get(turnId)?.id !== requestId || !currentHistoryDetailMatches(turnId, descriptor)) return
      replaceHistoryDetailEvents(turnId, descriptor, detailEvents)
      markHistoryDetail(turnId, { status: 'loaded', errorMessage: undefined }, descriptor)
    } catch (err) {
      if (
        stopped ||
        currentSessionId !== sourceId ||
        currentStreamPath !== streamPath ||
        !stateMachine.isCurrent(detailGeneration)
      ) return
      if (historyDetailRequests.get(turnId)?.id !== requestId || !currentHistoryDetailMatches(turnId, descriptor)) return
      markHistoryDetail(turnId, {
        status: 'error',
        errorMessage: err instanceof Error ? err.message : 'Failed to load execution details',
      }, descriptor)
    } finally {
      if (historyDetailRequests.get(turnId)?.id === requestId) historyDetailRequests.delete(turnId)
    }
  }

  async function reconnect(sourceId: string, source: StreamSource = 'managed-session') {
    // Inbox status recovery is observation-only. Let an existing retry chain
    // keep its generation and bounded budget, including while it backs off.
    if (connectionState.value !== 'failed' || hydrationRetryTimer !== null) return
    await start(sourceId, source)
  }

  async function retry(sourceId: string, source: StreamSource = 'managed-session') {
    const streamPath = streamBasePath(sourceId, source)
    agentStreamCapabilitiesCache.delete(streamPath)
    const retryHistory = currentStreamPath === streamPath && historyReady.value
      ? currentHistorySnapshot()
      : undefined
    stop()
    stopped = false
    currentSessionId = sourceId
    currentStreamPath = streamPath
    reset(retryHistory)

    const generationId = stateMachine.start()
    connectionState.value = 'hydrating'

    hydrationAbort = new AbortController()
    const signal = hydrationAbort.signal

    try {
      const res = await fetchWithTimeout(
        `${streamPath}/retry`,
        { method: 'POST', credentials: 'same-origin', signal },
        HYDRATION_FETCH_TIMEOUT_MS,
      )
      if (!res.ok) {
        let detail = `retry HTTP ${res.status}`
        try {
          const body = await res.json() as { detail?: string }
          if (body.detail) detail = body.detail
        } catch {
          // Keep the bounded HTTP fallback for non-JSON failures.
        }
        throw new Error(detail)
      }
      // The retry request can outlive a KeepAlive deactivation. If this
      // instance has since stopped or started a newer generation, its late 200
      // must not restart a hidden stream or replace the reactivated one.
      if (
        stopped
        || !stateMachine.isCurrent(generationId)
        || currentSessionId !== sourceId
        || currentStreamPath !== streamPath
      ) return
      if (retryHistory) agentStreamHistoryCache.set(streamPath, currentHistorySnapshot())
      await start(sourceId, source)
    } catch (err) {
      if (stopped || !stateMachine.isCurrent(generationId)) return
      const message = err instanceof Error ? err.message : 'stream retry failed'
      if (stateMachine.fail(generationId, message)) {
        errorMessage.value = message
        connectionState.value = 'failed'
      }
    }
  }

  async function updateCapabilities(
    request: (streamPath: string, signal: AbortSignal) => Promise<StreamCapabilities>,
  ) {
    const sourceId = currentSessionId
    const streamPath = currentStreamPath
    if (stopped || !sourceId || !streamPath) throw new Error('Structured source is unavailable.')

    abortCapabilitiesUpdate()
    capabilitiesRevision += 1
    const requestRevision = capabilitiesRevision
    agentStreamCapabilitiesCache.delete(streamPath)
    const generationId = stateMachine.getGeneration()
    const requestConfiguration = configuration()
    const controller = new AbortController()
    capabilitiesUpdateAbort = controller
    const pending = (async () => {
      const nextCapabilities = await request(streamPath, controller.signal)
      if (
        stopped || currentSessionId !== sourceId || currentStreamPath !== streamPath
        || !stateMachine.isCurrent(generationId) || capabilitiesUpdateAbort !== controller
        || capabilitiesRevision !== requestRevision
        || controller.signal.aborted || configuration() !== requestConfiguration
      ) return
      capabilities.value = nextCapabilities
      agentStreamCapabilitiesCache.set(streamPath, requestConfiguration, nextCapabilities)
      if (nextCapabilities.structured && historyReady.value) cacheCurrentHistory()
      if (!nextCapabilities.structured) {
        const message = nextCapabilities.unavailable_reason || 'structured observation unavailable for this session'
        if (stateMachine.fail(generationId, message)) {
          errorMessage.value = message
          connectionState.value = 'failed'
          closeSse()
          abortLongPoll()
        }
        throw new Error(message)
      }
    })()
    pendingCapabilitiesUpdate = pending
    try {
      await pending
    } finally {
      if (capabilitiesUpdateAbort === controller) capabilitiesUpdateAbort = null
      // Retain the settled result until replaced/reset, so hydration can observe
      // a failure even if its original capability response finishes later.
    }
  }

  async function refreshCapabilities() {
    await updateCapabilities((streamPath, signal) => fetchCapabilities(streamPath, signal, true))
  }

  async function setMode(mode: string) {
    await updateCapabilities(async (streamPath, signal) => {
      const res = await fetchWithTimeout(
        `${streamPath}/mode`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify({ mode }),
          signal,
        },
        HYDRATION_FETCH_TIMEOUT_MS,
      )
      if (!res.ok) {
        let detail = `mode update HTTP ${res.status}`
        try {
          const body = await res.json() as { detail?: string }
          if (body.detail) detail = body.detail
        } catch {
          // Keep the bounded HTTP fallback for non-JSON failures.
        }
        throw new Error(detail)
      }
      return (await res.json()) as StreamCapabilities
    })
  }

  function stop() {
    // Caching an unhydrated surface would make the next visit paint an empty
    // conversation as if it were cached history.
    if (historyReady.value) cacheCurrentHistory()
    stopped = true
    currentSessionId = null
    currentStreamPath = null
    closeSse()
    abortLongPoll()
    abortHydration()
    abortCapabilitiesUpdate()
    abortOlderHistory()
    abortHistoryDetailRequests()
    stateMachine.stop()
    connectionState.value = 'idle'
  }

  onUnmounted(() => {
    stop()
  })

  return {
    capabilities,
    events,
    historyDetails,
    attributedToolIds,
    historyDetailRevision,
    connectionState,
    errorMessage,
    historyReady,
    hasOlderHistory,
    start,
    loadOlderHistory,
    loadHistoryDetail,
    reconnect,
    retry,
    refreshCapabilities,
    setMode,
    stop,
    nudge,
    reset,
  }
}
