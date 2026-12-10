import type { AgentStreamEvent, AgentStreamHistoryDetail, StreamCapabilities } from '@/types'

export interface AgentStreamHistoryDetailEntry {
  descriptor: AgentStreamHistoryDetail
  status: 'idle' | 'loading' | 'loaded' | 'error'
  errorMessage?: string
}

export interface AgentStreamHistorySnapshot {
  capabilities: StreamCapabilities | null
  events: AgentStreamEvent[]
  cursor: number
  hasOlderHistory: boolean
  oldestSequence: number
  historyDetails?: Record<string, AgentStreamHistoryDetailEntry>
  attributedToolIds?: ReadonlySet<string>
  detailRevision?: number
}

export interface AgentStreamHistoryCache {
  get: (key: string) => AgentStreamHistorySnapshot | undefined
  set: (key: string, snapshot: AgentStreamHistorySnapshot) => void
  delete: (key: string) => void
  clear: () => void
  readonly size: number
}

/**
 * Small process-local LRU for completed Chat hydration snapshots.
 *
 * Event arrays are immutable-by-convention in ``useAgentStream``: live
 * batches replace the array instead of mutating it. Keeping the array by
 * reference therefore makes a tab switch O(1) without duplicating a long
 * conversation in browser memory.
 */
export function createAgentStreamHistoryCache(maxEntries: number): AgentStreamHistoryCache {
  const entries = new Map<string, AgentStreamHistorySnapshot>()
  const capacity = Math.max(0, Math.floor(maxEntries))

  return {
    get(key) {
      const snapshot = entries.get(key)
      if (!snapshot) return undefined
      // Map insertion order doubles as LRU order. A hit becomes MRU without
      // copying the potentially large event array.
      entries.delete(key)
      entries.set(key, snapshot)
      return snapshot
    },
    set(key, snapshot) {
      if (capacity === 0) return
      entries.delete(key)
      entries.set(key, snapshot)
      while (entries.size > capacity) {
        const oldest = entries.keys().next().value as string | undefined
        if (oldest === undefined) break
        entries.delete(oldest)
      }
    },
    delete(key) {
      entries.delete(key)
    },
    clear() {
      entries.clear()
    },
    get size() {
      return entries.size
    },
  }
}

// Global safety net for Chat history, keyed by stream path. KeepAlive
// (MAX_CACHED_CHAT_PANES in TerminalPane) preserves the full pane state — DOM,
// scroll, draft — for the most recently visited chat tabs. This LRU is the
// layer beneath it: a pane evicted from KeepAlive (or destroyed by a
// Chat→Terminal switch) still restores its transcript from here in O(1)
// instead of a full network reload. Sized above the KeepAlive bound so an
// evicted pane's history stays warm.
export const agentStreamHistoryCache = createAgentStreamHistoryCache(12)
