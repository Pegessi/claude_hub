import {
  computed,
  onMounted,
  onUnmounted,
  ref,
  watch,
  type Ref,
} from 'vue'

import { API_BASE } from '@/stores/terminal/helpers'
import { useTerminalStore } from '@/stores/terminalStore'
import { useBackgroundTasksRevision } from '@/composables/usePendingApprovals'
import { useAppStore } from '@/stores/appStore'
import {
  buildSubagentJumpChips,
  subagentPollIntervalMs,
  subagentActivePollIntervalMs,
  type SubagentJumpChip,
  type SubagentSummary,
} from '../presentation/subagentJump'

import { useChildWorkRevision } from './useChildWorkRevision'

/**
 * Lists Hub subagents (`claude-hub agent run`) attached to a parent Chat tab
 * and exposes the one-click jump used by the pane's Agents dock. Owned by
 * TerminalPane (one poller per pane) and shared via `subagentDockKey`.
 *
 * The stream of a parent Chat never carries the child's Hub tab id, so the
 * source of truth is the durable /api/subagents record (includes archived
 * children). Polling is best-effort: request failures keep the last rows.
 */
export function useParentSubagents(tabId: Ref<string>) {
  const terminalStore = useTerminalStore()
  const appStore = useAppStore()
  const summaries = ref<SubagentSummary[]>([])
  const failed = ref(false)
  const deliveringIds = ref(new Set<string>())
  let timer: ReturnType<typeof setTimeout> | null = null
  let polling = false
  let generation = 0
  let disposed = false

  const chips = computed<SubagentJumpChip[]>(() =>
    buildSubagentJumpChips(
      summaries.value,
      [...terminalStore.tabs, ...terminalStore.archivedTabs],
      terminalStore.agentStatuses,
    ),
  )

  async function refresh(): Promise<void> {
    const requestedTabId = tabId.value
    // An empty id means "this pane has no Chat tab": nothing to list.
    if (!requestedTabId) return
    try {
      const response = await fetch(
        `${API_BASE}/subagents?parent_tab_id=${encodeURIComponent(requestedTabId)}&include_closed=true`,
      )
      if (!response.ok) throw new Error(`subagents list failed: ${response.status}`)
      const rows = (await response.json()) as SubagentSummary[]
      // Drop responses for a tab the pane has since switched away from.
      if (!disposed && tabId.value === requestedTabId) {
        summaries.value = Array.isArray(rows) ? rows : []
        failed.value = false
      }
    } catch {
      // Non-fatal: the card stays useful with the last successful rows.
      if (!disposed && tabId.value === requestedTabId) failed.value = true
    }
  }

  async function jump(chip: SubagentJumpChip): Promise<void> {
    if (!chip.tabId) return
    terminalStore.inspectSubagentTab(chip.tabId)
  }

  async function deliverToParent(chip: SubagentJumpChip): Promise<{ ok: boolean; error?: string }> {
    if (deliveringIds.value.has(chip.subagentId)) return { ok: false, error: 'Delivery already in progress' }
    deliveringIds.value = new Set(deliveringIds.value).add(chip.subagentId)
    try {
      const query = chip.lastTurnId ? `?turn_id=${encodeURIComponent(chip.lastTurnId)}` : ''
      const response = await fetch(`${API_BASE}/subagents/${encodeURIComponent(chip.subagentId)}/notify-parent${query}`, {
        method: 'POST', credentials: 'same-origin',
      })
      if (!response.ok) {
        const body = await response.json().catch(() => null) as { detail?: unknown } | null
        void refresh()
        throw new Error(typeof body?.detail === 'string' ? body.detail : `Delivery failed (HTTP ${response.status})`)
      }
      await refresh()
      return { ok: true }
    } catch (error) {
      return { ok: false, error: error instanceof Error ? error.message : 'Could not deliver result' }
    } finally {
      const next = new Set(deliveringIds.value)
      next.delete(chip.subagentId)
      deliveringIds.value = next
    }
  }

  function schedulePoll() {
    if (!polling) return
    if (timer !== null) clearTimeout(timer)
    const delay = chips.value.some(
      chip =>
        chip.state === 'running' ||
        chip.parentNotifyStatus === 'pending' ||
        chip.parentNotifyStatus === 'queued',
    )
      ? subagentActivePollIntervalMs() : subagentPollIntervalMs()
    const current = generation
    timer = setTimeout(async () => {
      timer = null
      await refresh()
      if (current === generation) schedulePoll()
    }, delay)
  }

  function startPolling() {
    if (polling) return
    polling = true
    const current = ++generation
    void refresh().then(() => { if (current === generation) schedulePoll() })
  }

  function stopPolling() {
    polling = false
    generation++
    if (timer !== null) clearTimeout(timer)
    timer = null
  }

  watch(
    () =>
      chips.value.some(
        chip =>
          chip.state === 'running' ||
          chip.parentNotifyStatus === 'pending' ||
          chip.parentNotifyStatus === 'queued',
      ),
    () => {
      if (timer !== null) schedulePoll()
    },
  )

  // The owner (TerminalPane) is never deactivated: other app modes hide the
  // terminal shell with v-show. Pause while that shell or the page is hidden,
  // and refetch at once on resume so the dock is not a poll interval stale.
  const pageVisible = ref(typeof document === 'undefined' || !document.hidden)
  const shouldPoll = computed(
    () => pageVisible.value && appStore.mode === 'terminal',
  )

  function onVisibilityChange() {
    pageVisible.value = !document.hidden
  }

  watch(shouldPoll, poll => (poll ? startPolling() : stopPolling()))

  onMounted(() => {
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange)
    }
    if (shouldPoll.value) startPolling()
  })

  // The pane component stays mounted while the user switches its tab; a
  // tabId change means this pane is the active one, so refetch immediately.
  const dockRevision = useBackgroundTasksRevision()
  watch(
    () => (tabId.value ? dockRevision.value[tabId.value] || 0 : 0),
    rev => {
      if (rev > 0) void refresh()
    },
  )

  watch(tabId, () => {
    summaries.value = []
    failed.value = false
    void refresh()
  })

  // The same live revision the dispatched-Task list reads. A child Task
  // converging usually also ends the Subagent turn that produced it, so one
  // frame refreshes both halves of the dock together.
  useChildWorkRevision(tabId, () => {
    if (polling) void refresh()
  })

  onUnmounted(() => {
    disposed = true
    stopPolling()
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  })

  return { chips, failed, refresh, jump, deliverToParent, deliveringIds }
}
