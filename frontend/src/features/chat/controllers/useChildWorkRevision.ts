import { onUnmounted, ref, watch, type Ref } from 'vue'

import { API_BASE } from '@/stores/terminal/helpers'

/**
 * One live child-work revision stream per Chat tab.
 *
 * A Chat that dispatches work with `claude-hub task run` (or `agent run
 * --create-task`) owns child records the Hub mutates asynchronously in another
 * session. Both dock data sources — the Hub subagent list and the dispatched
 * Task list — read the same revision: an SSE `child-work` frame means "the
 * unified payload for this tab changed", so they re-query immediately instead
 * of waiting out their poll interval. Polling stays as the fallback for a
 * stream that cannot open (older Hub, proxy buffering, offline).
 *
 * Only one EventSource is opened per tab, however many dock consumers exist:
 * the registry below ref-counts subscribers, so a pane with both the subagent
 * list and the delegated-work list still holds exactly one connection.
 */

interface SharedStream {
  source: EventSource
  revision: Ref<number>
  listeners: Set<() => void>
  closeTimer: ReturnType<typeof setTimeout> | null
  failures: number
}

const streams = new Map<string, SharedStream>()
/** A stream the browser keeps failing to open is retired; polling still owns
 *  correctness, so a permanently failing endpoint must not retry forever. */
const MAX_OPEN_FAILURES = 5

function streamPath(tabId: string, afterRevision: number): string {
  const query = afterRevision > 0 ? `?after_revision=${afterRevision}` : ''
  return `${API_BASE}/tabs/${encodeURIComponent(tabId)}/child-work/events${query}`
}

function acquire(tabId: string): SharedStream | null {
  const existing = streams.get(tabId)
  if (existing) return existing
  if (typeof EventSource === 'undefined') return null
  let source: EventSource
  try {
    source = new EventSource(streamPath(tabId, 0))
  } catch {
    // No stream is not an error: the pollers still own correctness.
    return null
  }
  const shared: SharedStream = {
    source,
    revision: ref(0),
    listeners: new Set(),
    closeTimer: null,
    failures: 0,
  }
  source.addEventListener('hello', (event: MessageEvent) => {
    shared.failures = 0
    try {
      const payload = JSON.parse(event.data) as { revision?: number }
      const current = Number(payload.revision || 0)
      // Nothing was missed while the client was away: reset the local revision
      // to the server's so a stale local counter cannot loop on real changes.
      if (current >= shared.revision.value) shared.revision.value = current
    } catch {
      // A malformed hello must not stop the stream.
    }
  })
  source.addEventListener('child-work', (event: MessageEvent) => {
    let current = shared.revision.value + 1
    try {
      const payload = JSON.parse(event.data) as { revision?: number }
      current = Number(payload.revision || current)
    } catch {
      // Fall back to "something changed" rather than dropping the refresh.
    }
    if (current >= shared.revision.value) shared.revision.value = current
    for (const listener of shared.listeners) listener()
  })
  source.addEventListener('error', () => {
    // Browser-level reconnect is automatic; a greeting that never arrives is
    // not. After a few consecutive failures retire this connection (the pollers
    // keep the dock correct) and let a later subscribe try again.
    shared.failures += 1
    if (shared.failures < MAX_OPEN_FAILURES) return
    source.close()
    if (streams.get(tabId) === shared) streams.delete(tabId)
  })
  streams.set(tabId, shared)
  return shared
}

function release(tabId: string): void {
  const shared = streams.get(tabId)
  if (!shared || shared.listeners.size > 0) return
  if (shared.closeTimer !== null) clearTimeout(shared.closeTimer)
  shared.closeTimer = setTimeout(() => {
    const latest = streams.get(tabId)
    if (!latest || latest.listeners.size > 0) return
    latest.source.close()
    streams.delete(tabId)
  }, 5000)
}

export function resetChildWorkStreamsForTest(): void {
  for (const shared of streams.values()) {
    if (shared.closeTimer !== null) clearTimeout(shared.closeTimer)
    shared.source.close()
  }
  streams.clear()
}

/**
 * Subscribe the calling composable to this tab's child-work revisions.
 *
 * `onChange` runs once per announced revision (and once when a subscription
 * replaces a tab after the pane switched tabs, so a stale dock cannot survive a
 * switch). The hook is a plain watcher: callers keep their own polling cadence.
 */
export function useChildWorkRevision(tabId: Ref<string>, onChange: () => void): void {
  let current: SharedStream | null = null
  let boundTabId = ''

  function unbind(): void {
    if (!current) return
    current.listeners.delete(onChange)
    release(boundTabId)
    current = null
    boundTabId = ''
  }

  function bind(id: string): void {
    unbind()
    if (!id) return
    const shared = acquire(id)
    if (!shared) return
    // Coming back to a tab that is still within its close grace period reuses
    // the open connection instead of reconnecting.
    if (shared.closeTimer !== null) {
      clearTimeout(shared.closeTimer)
      shared.closeTimer = null
    }
    shared.listeners.add(onChange)
    current = shared
    boundTabId = id
  }

  watch(tabId, id => bind(id), { immediate: true })
  onUnmounted(unbind)
}
