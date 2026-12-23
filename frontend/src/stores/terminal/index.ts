import { defineStore } from 'pinia'
import { ref, computed, watch } from 'vue'
import type {
  TerminalAgentStatus,
  TerminalTab,
  TerminalTabCreate,
  TerminalTabUpdate,
  SwitchEnvRequest,
  LayoutType,
  Pane,
} from '@/types'
import {
  DEFAULT_HOT_WINDOW_HOURS,
  MAX_TOP_BAR_HOT_TABS,
  groupChatsByCwd,
  moveCwdGroup,
  moveTabById,
  selectTopBarHotTabs,
} from '@/utils/chatGroups'
import {
  isBackgroundTab,
  isManagedChatTab,
  isSubagentTab,
  resolveTabDeletePath,
  resolveTabUnarchivePath,
} from '@/utils/managedChatSurface'
import {
  API_BASE,
  LAYOUT_CONFIGS,
  STORAGE_KEY_LAYOUT,
  STORAGE_KEY_SIDEBAR,
  generatePaneId,
  generateRequestId,
  loadCachedManualTabs,
  saveCachedManualTabs,
  tabRequestError,
} from './helpers'
import { createAgentStatusPolling } from './agentStatusPolling'
import { createMobileDrawer } from './mobileDrawer'
import { createPaneReconnectRuntime } from './paneReconnect'
import { createQueuedChatRuntime } from './queuedChatRuntime'
import { createSidebarPreferences } from './sidebarPreferences'
import { createStoreNotifications } from '../notifications'
import type { QueuedChatActivationRequest, QueuedChatState } from './types'

export const useTerminalStore = defineStore('terminal', () => {
  const tabs = ref<TerminalTab[]>([])
  const cachedManualTabs = ref<TerminalTab[]>(loadCachedManualTabs())
  const cachedChatTabs = computed(() =>
    cachedManualTabs.value.filter(tab => tab.session_kind === 'chat')
  )
  const hasLoadedTabs = ref(false)
  const isFetchingTabs = ref(false)
  const tabsLoadError = ref<string | null>(null)
  const agentStatuses = ref<TerminalAgentStatus[]>([])
  const activeTabId = ref<string | null>(null)
  const isLoading = ref(false)
  const isStatusLoading = ref(false)
  const {
    notifications,
    pushNotification,
    dismissNotification,
    notifyError,
    error,
  } = createStoreNotifications('n', 8000)
  // Layout and panes
  const layoutType = ref<LayoutType>(
    (localStorage.getItem(STORAGE_KEY_LAYOUT) as LayoutType) || '1x1'
  )
  const panes = ref<Pane[]>([])
  const activePaneId = ref<string | null>(null)
  // Queue state outlives the bounded StructuredPane KeepAlive cache. Hidden
  // completion observers and recreated panes share this small durable browser
  // record; full transcript DOM and stream state remain component-local.
  const queuedChatStates = ref<QueuedChatState[]>([])
  const chatPaneCacheEpochs = ref<Record<string, number>>({})
  const queuedChatActivationRequests = ref<QueuedChatActivationRequest[]>([])

  // Left chat sidebar collapse state, persisted across reloads.
  const sidebarCollapsed = ref<boolean>(
    localStorage.getItem(STORAGE_KEY_SIDEBAR) === '1'
  )
  const STORAGE_KEY_HOT_HOURS = 'claude_hub_hot_window_hours'
  const rawStoredHotHours = localStorage.getItem(STORAGE_KEY_HOT_HOURS)
  const storedHotHours =
    rawStoredHotHours !== null && rawStoredHotHours.trim() !== ''
      ? Number(rawStoredHotHours)
      : Number.NaN
  const hotWindowHours = ref<number>(
    Number.isFinite(storedHotHours) && storedHotHours >= 0
      ? storedHotHours
      : DEFAULT_HOT_WINDOW_HOURS
  )
  function setHotWindowHours(hours: number) {
    const normalized = Number.isFinite(hours) && hours >= 0 ? hours : DEFAULT_HOT_WINDOW_HOURS
    hotWindowHours.value = normalized
    try {
      localStorage.setItem(STORAGE_KEY_HOT_HOURS, String(normalized))
    } catch {
      // Ignore storage errors in private browsing.
    }
  }
  const pinnedChatIds = ref<Set<string>>(new Set())
  const {
    mobileDrawerOpen,
    openMobileDrawer,
    closeMobileDrawer,
    toggleMobileDrawer,
    selectMobileTab,
  } = createMobileDrawer(setActiveTab)
  // Soft-deleted tabs. Kept separately from `tabs` (which only holds active
  // tabs) so the archive browser can list them without polluting the grid.
  const archivedTabs = ref<TerminalTab[]>([])
  const archivedManualTabs = computed(() =>
    archivedTabs.value.filter(
      tab => !isManagedChatTab(tab) && !tab.workspace_role && !isSubagentTab(tab),
    )
  )
  const archivedManagedTabs = computed(() =>
    archivedTabs.value.filter(
      tab => (isManagedChatTab(tab) || Boolean(tab.workspace_role)) && !isSubagentTab(tab),
    )
  )
  const isLoadingArchived = ref(false)
  // Ephemeral read-only inspection target for Hub sub-agents opened outside
  // their parent Chat dock (Workspace Subagents view, Needs-you inbox, deep link).
  const inspectedSubagentTabId = ref<string | null>(null)

  function inspectSubagentTab(tabId: string) {
    const trimmed = tabId.trim()
    if (!trimmed) return
    inspectedSubagentTabId.value = trimmed
  }

  function closeSubagentInspection() {
    inspectedSubagentTabId.value = null
  }

  const activeTab = computed(
    () => tabs.value.find(tab => tab.id === activeTabId.value && !isSubagentTab(tab)) || null,
  )
  const manualTabs = computed(() =>
    tabs.value.filter(tab => !isBackgroundTab(tab)),
  )
  const managedTabs = computed(() =>
    tabs.value.filter(tab => isBackgroundTab(tab)),
  )
  const statusesByTabId = computed<Record<string, TerminalAgentStatus | undefined>>(() => {
    const map: Record<string, TerminalAgentStatus | undefined> = {}
    for (const item of agentStatuses.value) {
      if (item && item.tab_id) map[item.tab_id] = item
    }
    return map
  })
  const topBarSelection = computed(() =>
    selectTopBarHotTabs(manualTabs.value, {
      pinnedIds: pinnedChatIds.value,
      statusesByTabId: statusesByTabId.value,
      activeTabId: activeTabId.value,
      hotWindowHours: hotWindowHours.value,
      maxTabs: MAX_TOP_BAR_HOT_TABS,
    }),
  )
  const topBarHotTabs = computed(() => topBarSelection.value.visibleTabs)
  const hotManualTabs = computed(() => topBarSelection.value.hotTabs)
  const dormantManualTabs = computed(() => topBarSelection.value.dormantTabs)
  const topBarOverflowHotCount = computed(() => topBarSelection.value.overflowHotCount)
  // Chat sessions only (excludes raw terminal tabs and Hub sub-agents), for the sidebar.
  const chatTabs = computed(() =>
    manualTabs.value.filter(tab => tab.session_kind === 'chat')
  )
  const chatTabsByCwd = computed(() => groupChatsByCwd(chatTabs.value))
  const { setChatPinned, sync: syncChatSidebarPreferences } = createSidebarPreferences({
    chatTabs,
    pinnedChatIds,
    pushNotification,
  })

  function initializePanes() {
    const config = LAYOUT_CONFIGS[layoutType.value]
    const paneCount = config.rows * config.cols
    const newPanes: Pane[] = []
    const assignedTabIds = new Set<string>()

    let foundActive = false
    for (let i = 0; i < paneCount; i++) {
      const existingPane = panes.value[i]
      const id = existingPane?.id || generatePaneId()
      let tabId = existingPane?.tabId || null
      if (tabId && assignedTabIds.has(tabId)) {
        tabId = null
      }
      if (tabId) {
        assignedTabIds.add(tabId)
      }
      const isActive = existingPane?.isActive && !foundActive ? true : i === 0
      if (isActive) foundActive = true

      newPanes.push({
        id,
        tabId,
        isActive,
      })
    }

    panes.value = newPanes

    const activePane = newPanes.find(p => p.isActive)
    if (activePane) {
      activePaneId.value = activePane.id
      if (activePane.tabId) {
        activeTabId.value = activePane.tabId
      }
    }
  }

  function setLayout(type: LayoutType) {
    const nextConfig = LAYOUT_CONFIGS[type]
    const retainedPaneIds = new Set(
      panes.value.slice(0, nextConfig.rows * nextConfig.cols).map(pane => pane.id)
    )
    if (queuedChatStates.value.some(state =>
      queuedChatStateIsProtected(state) && !retainedPaneIds.has(state.paneId)
    )) {
      pushNotification({
        type: 'warning',
        message: 'Wait for queued Chat messages before reducing the pane layout.',
        autoDismissMs: 6000,
      })
      return
    }
    layoutType.value = type
    localStorage.setItem(STORAGE_KEY_LAYOUT, type)
    initializePanes()
  }

  function setActivePane(paneId: string) {
    // Mutate pane state in-place instead of replacing the whole array.
    // Creating a brand new array caused every TerminalPane and its TerminalView
    // to fully re-render whenever the user switched panes.
    let changed = false
    for (const pane of panes.value) {
      const shouldBeActive = pane.id === paneId
      if (pane.isActive !== shouldBeActive) {
        pane.isActive = shouldBeActive
        changed = true
      }
    }
    if (!changed && activePaneId.value === paneId) {
      return
    }
    activePaneId.value = paneId

    // If the pane has a tab, make it the active tab too
    const pane = panes.value.find(p => p.id === paneId)
    if (pane?.tabId) {
      activeTabId.value = pane.tabId
    }
  }

  const queuedChat = createQueuedChatRuntime({
    tabs,
    panes,
    activePaneId,
    activeTabId,
    states: queuedChatStates,
    cacheEpochs: chatPaneCacheEpochs,
    requests: queuedChatActivationRequests,
    setActivePane,
    setActiveTab,
  })
  const {
    owner: queuedChatActivationOwner,
    stateIsProtected: queuedChatStateIsProtected,
    getState: getQueuedChatState,
    moveToPane: moveQueuedChatToPane,
    paneHasProtected: paneHasProtectedQueuedChat,
    protectedIds: protectedQueuedChatIds,
    cacheKey: chatPaneCacheKey,
    observedIds: observedQueuedChatIds,
    discard: discardQueuedChat,
    prune: pruneQueuedChatState,
    isOwner: isQueuedChatActivationOwner,
    hasRequest: hasQueuedChatActivationRequest,
    requestId: queuedChatActivationRequestId,
    requestActivation: requestQueuedChatActivation,
    releaseActivation: releaseQueuedChatActivation,
    settleActivation: settleQueuedChatActivation,
  } = queuedChat

  watch(
    [activePaneId, activeTabId, queuedChatActivationOwner],
    queuedChat.ensureActivation,
    { flush: 'post' },
  )

  function findKnownTab(tabId: string): TerminalTab | undefined {
    return tabs.value.find(tab => tab.id === tabId) ?? archivedTabs.value.find(tab => tab.id === tabId)
  }

  function assignTabToPane(tabId: string, paneId?: string) {
    const known = findKnownTab(tabId)
    if (known && isSubagentTab(known)) {
      inspectSubagentTab(tabId)
      return
    }
    const targetPaneId = paneId || activePaneId.value
    if (!targetPaneId) return

    let assigned = false
    for (const pane of panes.value) {
      if (pane.id === targetPaneId) {
        if (pane.tabId !== tabId) {
          pane.tabId = tabId
        }
        assigned = true
      } else if (pane.tabId === tabId) {
        // Avoid assigning the same tab to two panes simultaneously
        pane.tabId = null
      }
    }

    if (assigned) {
      // Moving a tab can reactivate an existing KeepAlive instance whose setup
      // will not rerun. Migrate store-owned queue/request ownership at the
      // assignment boundary so a completion cannot pull the Chat back to its
      // previous pane.
      moveQueuedChatToPane(tabId, targetPaneId)
      activeTabId.value = tabId
    }
  }

  function getPaneCountForTab(tabId: string): number {
    return panes.value.filter(p => p.tabId === tabId).length
  }

  // Get the active pane (for mobile controls to know which terminal to send keys to)
  const activePane = computed(() => panes.value.find(p => p.id === activePaneId.value) || null)

  // True when the active pane hosts a structured Chat session rather than a
  // raw PTY terminal. Managed Chat requires the managed session identity used
  // by its canonical stream endpoint; ordinary Chat remains tab-scoped.
  const activePaneIsChat = computed(() => {
    const pane = activePane.value
    if (!pane || !pane.tabId) return false
    const tab = tabs.value.find(t => t.id === pane.tabId)
    if (!tab) return false
    return tab.session_kind === 'chat'
  })

  const {
    paneReconnectStatus,
    requestPaneReconnect,
    settlePaneReconnect,
    clearPaneReconnect,
  } = createPaneReconnectRuntime(tabs)

  // Background refresh of the tab list. This must NOT drive ``isLoading``:
  // it runs every status-poll cycle (and on every mounted status panel), and
  // sharing that flag with the launcher makes the sidebar + button blink
  // into a disabled "..." every few seconds. ``isLoading`` is reserved for
  // explicit mutations (create / close / archive / ...). Overlapping calls
  // (the two floating panels mount at once, poll-driven refreshes overlap)
  // coalesce onto one in-flight request and share its result.
  let tabsFetchPromise: Promise<void> | null = null
  let tabSnapshotGeneration = 0
  function invalidateTabSnapshots(): number {
    tabSnapshotGeneration += 1
    return tabSnapshotGeneration
  }

  function syncCachedManualTabs(sourceTabs: TerminalTab[] = tabs.value) {
    cachedManualTabs.value = saveCachedManualTabs(sourceTabs)
  }

  function fetchTabs(options: {
    force?: boolean
    activeTabReplacement?: { from: string, to: string }
  } = {}): Promise<void> {
    // Mutation callers (restore, switch-env, create agent, ...) rely on the
    // awaited refresh reflecting the change they just made, so they bypass
    // coalescing — a poll-started fetch could have raced the server.
    if (tabsFetchPromise && !options.force && !options.activeTabReplacement) return tabsFetchPromise
    const generation = invalidateTabSnapshots()
    isFetchingTabs.value = true
    const run = async () => {
      try {
        const response = await fetch(`${API_BASE}/tabs`)
        if (!response.ok) throw new Error('Failed to fetch tabs')
        const snapshot: unknown = await response.json()
        if (!Array.isArray(snapshot)) throw new Error('Invalid full tab snapshot')
        // A newer fetch or a successful local mutation owns the current list.
        // Never let this older full snapshot erase a newly created/restored tab,
        // its pane assignment, or a protected queued draft.
        if (generation !== tabSnapshotGeneration) return
        const nextTabs = snapshot as TerminalTab[]
        hasLoadedTabs.value = true
        tabsLoadError.value = null
        const nextIds = new Set(nextTabs.map(tab => tab.id))
        const subagentIds = new Set(nextTabs.filter(tab => isSubagentTab(tab)).map(tab => tab.id))
        // Decide at snapshot application, not before the request: a later user
        // selection must win, while our own removed-tab fallback is not navigation.
        const replacement = options.activeTabReplacement
        const activePane = panes.value.find(pane => pane.id === activePaneId.value)
        // Empty-pane selection retains activeTabId, but must not receive the replacement.
        const replacementId = replacement
          && activeTabId.value === replacement.from
          && (!activePane || activePane.tabId === replacement.from)
          && nextIds.has(replacement.to)
          && !subagentIds.has(replacement.to)
          ? replacement.to
          : null
        const removedIds = tabs.value
          .map(tab => tab.id)
          .filter(tabId => !nextIds.has(tabId))
        tabs.value = nextTabs
        syncCachedManualTabs(nextTabs)
        if (removedIds.length > 0 || subagentIds.size > 0) {
          const evicted = new Set([...removedIds, ...subagentIds])
          for (const pane of panes.value) {
            if (pane.tabId && evicted.has(pane.tabId)) pane.tabId = null
          }
          for (const tabId of evicted) discardQueuedChat(tabId)
          if (activeTabId.value && evicted.has(activeTabId.value)) activeTabId.value = null
        }
        if (manualTabs.value.length && !activeTabId.value) {
          activeTabId.value = (topBarHotTabs.value[0] ?? manualTabs.value[0]).id
        }
        // Initialize panes after fetching tabs
        if (panes.value.length === 0) {
          initializePanes()
        }
        // Auto-assign first hot tab to first pane if available
        if (manualTabs.value.length > 0 && panes.value.length > 0) {
          const firstPane = panes.value[0]
          if (!firstPane.tabId) {
            firstPane.tabId = (topBarHotTabs.value[0] ?? manualTabs.value[0]).id
          }
        }
        if (replacementId) setActiveTab(replacementId)
        await syncChatSidebarPreferences()
      } catch (e) {
        const message = e instanceof Error ? e.message : 'Unknown error'
        tabsLoadError.value = message
        notifyError(message)
      }
    }
    const promise = run()
    const tracked = promise.finally(() => {
      if (tabsFetchPromise === tracked) {
        tabsFetchPromise = null
        isFetchingTabs.value = false
      }
    })
    // A forced request supersedes an older coalesced request. Its identity
    // check in finally prevents the older request from clearing this promise.
    tabsFetchPromise = tracked
    return tracked
  }

  const {
    fetchAgentStatuses,
    startAgentStatusPolling,
    stopAgentStatusPolling,
  } = createAgentStatusPolling({
    tabs,
    statuses: agentStatuses,
    isLoading: isStatusLoading,
    fetchTabs,
  })

  // New sessions are prepended under a tab id, never appended blindly. A
  // create/duplicate/fork response can land *after* a full ``GET /api/tabs``
  // snapshot already contains that session (a poll-started refresh that
  // resolved first), and prepending then listed the same session twice.
  function upsertTabAtTop(tab: TerminalTab) {
    const index = tabs.value.findIndex(existing => existing.id === tab.id)
    if (index === -1) {
      tabs.value.unshift(tab)
      return
    }
    // Keep the snapshot's row and the user's order; only refresh its fields.
    const next = tabs.value.slice()
    next[index] = { ...next[index], ...tab }
    tabs.value = next
  }

  async function createTab(data: TerminalTabCreate) {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/tabs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to create tab')
      const newTab = await response.json()
      invalidateTabSnapshots()
      upsertTabAtTop(newTab)
      syncCachedManualTabs()
      activeTabId.value = newTab.id
      // Auto-assign new tab to active pane
      if (activePaneId.value) {
        assignTabToPane(newTab.id, activePaneId.value)
      }
      return newTab
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Unknown error')
    } finally {
      isLoading.value = false
    }
  }

  async function duplicateTab(tabId: string) {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/tabs/${tabId}/duplicate`, {
        method: 'POST',
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to duplicate tab')
      const newTab = await response.json()
      invalidateTabSnapshots()
      upsertTabAtTop(newTab)
      syncCachedManualTabs()
      activeTabId.value = newTab.id
      if (activePaneId.value) {
        assignTabToPane(newTab.id, activePaneId.value)
      }
      return newTab
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Unknown error')
    } finally {
      isLoading.value = false
    }
  }

  const FORK_TIMEOUT_MS = 30000
  // How long a fork idempotency key stays replayable after an attempt that
  // ended without a confirmed tab. The Hub keeps its own record
  // (``settings.fork_idempotency_ttl_seconds``) for the same window.
  const FORK_RETRY_KEY_TTL_MS = 15 * 60 * 1000

  // In-flight forks, keyed by the fork point. The pane-local ordinal lock dies
  // with the pane (KeepAlive eviction, layout change, a remount) while the
  // request keeps running, so the store — not a component — owns mutual
  // exclusion: a second delivery of the same fork point joins the running
  // request instead of sending a second POST.
  const forkPending = new Map<string, Promise<TerminalTab | undefined>>()
  // Idempotency keys of forks that ended without a confirmed tab (timeout,
  // dropped response). The retry reuses the key so the Hub replays the tab it
  // may already have finished building instead of creating a second session.
  const forkRetryKeys = new Map<string, { requestId: string; expiresAt: number }>()
  // Reactive count per source tab: every pane — including one remounted from
  // KeepAlive with a fresh local state — disables its Fork buttons while a fork
  // for that Chat tab is running.
  const forkInFlightCounts = ref<Record<string, number>>({})

  function forkPointKey(tabId: string, ordinal: number, turnId?: string | null): string {
    return `${tabId}\u0000${ordinal}\u0000${turnId ?? ''}`
  }

  /** Whether this Chat tab has a fork request running right now. */
  function isForkInFlight(tabId: string): boolean {
    return (forkInFlightCounts.value[tabId] ?? 0) > 0
  }

  function forkRequestIdFor(key: string): string {
    const now = Date.now()
    for (const [pendingKey, record] of forkRetryKeys) {
      if (record.expiresAt <= now) forkRetryKeys.delete(pendingKey)
    }
    const retry = forkRetryKeys.get(key)
    if (retry) {
      forkRetryKeys.delete(key)
      return retry.requestId
    }
    return generateRequestId()
  }

  function markForkNeedsRetry(key: string, requestId: string) {
    forkRetryKeys.set(key, {
      requestId,
      expiresAt: Date.now() + FORK_RETRY_KEY_TTL_MS,
    })
  }

  function countForkInFlight(sourceTabId: string, delta: number) {
    const current = forkInFlightCounts.value[sourceTabId] ?? 0
    const next = { ...forkInFlightCounts.value }
    const remaining = current + delta
    if (remaining > 0) next[sourceTabId] = remaining
    else delete next[sourceTabId]
    forkInFlightCounts.value = next
  }

  /** Run one fork. ``key`` identifies the logical action for retry bookkeeping. */
  async function performFork(
    key: string,
    tabId: string,
    ordinal: number,
    turnId: string | null | undefined,
    requestId: string,
  ): Promise<TerminalTab | undefined> {
    isLoading.value = true
    // Capture the source tab BEFORE the await. The fork is a background job:
    // if the user switches to another tab/pane while it is in flight, we must
    // not yank them back to the fork when it resolves (their explicit switch
    // would be silently overridden).
    const sourceTabId = tabId
    // Bound the request so forkingOrdinal (and the fork buttons) cannot stay
    // stuck forever on a hung connection.
    const controller = new AbortController()
    const timer = window.setTimeout(() => controller.abort(), FORK_TIMEOUT_MS)
    countForkInFlight(sourceTabId, 1)
    try {
      const response = await fetch(`${API_BASE}/tabs/${tabId}/fork`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // ``turn_id`` lets the Hub resolve the conversation-wide turn position.
        // A pane that hydrated only the newest slice of a long transcript knows
        // the turn, not its absolute ordinal. ``request_id`` makes the one user
        // action idempotent: a replay returns the tab the first delivery made.
        body: JSON.stringify(
          turnId
            ? { ordinal, turn_id: turnId, request_id: requestId }
            : { ordinal, request_id: requestId },
        ),
        signal: controller.signal,
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to fork tab')
      const newTab = await response.json()
      invalidateTabSnapshots()
      // A full snapshot that already contains this fork may have landed while
      // the request was in flight; upsert keeps one row per tab id.
      upsertTabAtTop(newTab)
      syncCachedManualTabs()
      // Is the user still looking at the source tab? The active pane's tab is
      // the ground truth for what is on screen right now. If yes → auto-switch
      // to the fork (legacy behavior). If they switched away → leave them
      // where they are and just notify.
      const activePane = panes.value.find(p => p.id === activePaneId.value)
      const stillOnSource = activePane?.tabId === sourceTabId
      if (stillOnSource) {
        activeTabId.value = newTab.id
        if (activePaneId.value) {
          assignTabToPane(newTab.id, activePaneId.value)
        }
      } else {
        pushNotification({
          type: 'success',
          message: `Fork created: ${newTab.name ?? 'new fork'}`,
          autoDismissMs: 5000,
        })
      }
      return newTab
    } catch (e) {
      // We only abort from the timeout timer above, so an AbortError here is a
      // timeout — surface a clearer message than the generic abort text.
      if (e instanceof Error && e.name === 'AbortError') {
        notifyError('Fork timed out — please try again')
      } else {
        notifyError(e instanceof Error ? e.message : 'Unknown error')
      }
      // The Hub may still finish the fork this client stopped waiting for.
      // Reusing the key on the retry replays that tab instead of creating a
      // second session.
      markForkNeedsRetry(key, requestId)
      return undefined
    } finally {
      window.clearTimeout(timer)
      countForkInFlight(sourceTabId, -1)
      isLoading.value = false
    }
  }

  async function forkTab(tabId: string, ordinal: number, turnId?: string | null) {
    const key = forkPointKey(tabId, ordinal, turnId)
    const pending = forkPending.get(key)
    // One logical fork, one POST: a duplicate delivery (a second pane that lost
    // its local lock, a double click after a remount) joins the running one.
    if (pending) return pending
    const requestId = forkRequestIdFor(key)
    const started = performFork(key, tabId, ordinal, turnId, requestId)
    forkPending.set(key, started)
    try {
      return await started
    } finally {
      if (forkPending.get(key) === started) forkPending.delete(key)
    }
  }

  const pendingTabDrafts = ref<Record<string, string>>({})

  function setPendingTabDraft(tabId: string, draft: string) {
    if (!tabId || !draft) return
    pendingTabDrafts.value = { ...pendingTabDrafts.value, [tabId]: draft }
  }

  function consumePendingTabDraft(tabId: string): string | null {
    const draft = pendingTabDrafts.value[tabId]
    if (typeof draft !== 'string' || !draft) return null
    const next = { ...pendingTabDrafts.value }
    delete next[tabId]
    pendingTabDrafts.value = next
    return draft
  }

  const HANDOFF_TIMEOUT_MS = 10000

  async function handoffTabToNewTab(
    tabId: string,
    options: { extraInstruction?: string; name?: string } = {},
  ) {
    const sourceTabId = tabId
    const { buildTabShareText } = await import('@/utils/deepLink')
    const shareText = typeof window !== 'undefined' && window.location
      ? buildTabShareText(tabId)
      : undefined
    const controller = new AbortController()
    const timer = window.setTimeout(() => controller.abort(), HANDOFF_TIMEOUT_MS)
    try {
      const response = await fetch(`${API_BASE}/tabs/${encodeURIComponent(tabId)}/handoff-new-tab`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...(shareText ? { share_text: shareText } : {}),
          ...(options.extraInstruction ? { extra_instruction: options.extraInstruction } : {}),
          ...(options.name ? { name: options.name } : {}),
        }),
        signal: controller.signal,
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to create handoff tab')
      const result = await response.json() as {
        tab: TerminalTab
        draft_text?: string
        summary_mode?: string
      }
      const newTab = result.tab
      invalidateTabSnapshots()
      upsertTabAtTop(newTab)
      syncCachedManualTabs()
      if (typeof result.draft_text === 'string' && result.draft_text.trim()) {
        setPendingTabDraft(newTab.id, result.draft_text)
      }
      const activePane = panes.value.find(p => p.id === activePaneId.value)
      const stillOnSource = activePane?.tabId === sourceTabId
      if (stillOnSource) {
        activeTabId.value = newTab.id
        if (activePaneId.value) {
          assignTabToPane(newTab.id, activePaneId.value)
        }
      } else {
        pushNotification({
          type: 'success',
          message: `已创建交接新窗：${newTab.name ?? '新会话'}`,
          autoDismissMs: 5000,
        })
      }
      return result
    } catch (e) {
      if (e instanceof Error && e.name === 'AbortError') {
        throw new Error('生成交接摘要超时，请重试', { cause: e })
      }
      throw e
    } finally {
      window.clearTimeout(timer)
    }
  }

  async function updateTab(tabId: string, data: TerminalTabUpdate) {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/tabs/${tabId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to update tab')
      const updatedTab = await response.json()
      invalidateTabSnapshots()
      const index = tabs.value.findIndex(tab => tab.id === tabId)
      if (index !== -1) {
        tabs.value[index] = updatedTab
        syncCachedManualTabs()
      }
      return updatedTab
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Unknown error')
    } finally {
      isLoading.value = false
    }
  }

  async function findTabMetadata(tabId: string, preferArchived = false): Promise<TerminalTab | undefined> {
    const lookup = () =>
      preferArchived
        ? archivedTabs.value.find(tab => tab.id === tabId) ?? tabs.value.find(tab => tab.id === tabId)
        : tabs.value.find(tab => tab.id === tabId) ?? archivedTabs.value.find(tab => tab.id === tabId)
    const cached = lookup()
    if (cached) return cached
    await fetchArchivedTabs()
    return lookup()
  }

  async function deleteTab(tabId: string) {
    isLoading.value = true
    try {
      const targetTab = await findTabMetadata(tabId)
      const url = resolveTabDeletePath(API_BASE, tabId, targetTab)
      const response = await fetch(url, {
        method: 'DELETE',
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to delete tab')
      invalidateTabSnapshots()
      tabs.value = tabs.value.filter(tab => tab.id !== tabId)
      syncCachedManualTabs()
      discardQueuedChat(tabId)
      // Remove tab from all panes
      panes.value.forEach(pane => {
        if (pane.tabId === tabId) {
          pane.tabId = null
        }
      })
      if (activeTabId.value === tabId) {
        activeTabId.value = manualTabs.value.length ? manualTabs.value[0].id : null
      }
      const nextPinned = new Set(pinnedChatIds.value)
      nextPinned.delete(tabId)
      pinnedChatIds.value = nextPinned
      return true
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Unknown error')
      return false
    } finally {
      isLoading.value = false
    }
  }

  function toggleSidebar() {
    sidebarCollapsed.value = !sidebarCollapsed.value
    localStorage.setItem(STORAGE_KEY_SIDEBAR, sidebarCollapsed.value ? '1' : '0')
  }

  async function fetchArchivedTabs() {
    isLoadingArchived.value = true
    try {
      const response = await fetch(`${API_BASE}/tabs/archived`)
      if (!response.ok) throw new Error('Failed to fetch archived tabs')
      archivedTabs.value = await response.json()
    } catch (e) {
      console.error('Error fetching archived tabs:', e)
    } finally {
      isLoadingArchived.value = false
    }
  }

  // Archive (soft-delete) a tab: release its runtime but keep its JSONL history.
  // Mirrors deleteTab's pane/active cleanup, then refreshes the archived list.
  async function archiveTab(tabId: string) {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/tabs/${tabId}/archive`, {
        method: 'POST',
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to archive tab')
      invalidateTabSnapshots()
      tabs.value = tabs.value.filter(tab => tab.id !== tabId)
      syncCachedManualTabs()
      discardQueuedChat(tabId)
      // Remove tab from all panes, remembering the first pane that lost it so
      // the fallback tab can take its slot.
      let orphanedPaneId: string | null = null
      for (const pane of panes.value) {
        if (pane.tabId === tabId) {
          pane.tabId = null
          if (!orphanedPaneId) orphanedPaneId = pane.id
        }
      }
      if (activeTabId.value === tabId) {
        const fallback = topBarHotTabs.value[0] ?? manualTabs.value[0]
        if (fallback) {
          if (orphanedPaneId) {
            assignTabToPane(fallback.id, orphanedPaneId)
          } else {
            activeTabId.value = fallback.id
          }
        } else {
          activeTabId.value = null
        }
      }
      void fetchArchivedTabs()
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Unknown error')
    } finally {
      isLoading.value = false
    }
  }

  async function bulkArchiveTabs(tabIds: string[]): Promise<number> {
    const cleanIds = [...new Set(tabIds.map(id => id.trim()).filter(Boolean))]
    if (!cleanIds.length) return 0
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/tabs/bulk-archive`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tab_ids: cleanIds }),
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to archive tabs')
      const data = await response.json() as { archived_ids?: string[] }
      const archivedSet = new Set(data.archived_ids || [])
      if (archivedSet.size > 0) {
        invalidateTabSnapshots()
        tabs.value = tabs.value.filter(tab => !archivedSet.has(tab.id))
        syncCachedManualTabs()
        for (const id of archivedSet) discardQueuedChat(id)
        for (const pane of panes.value) {
          if (pane.tabId && archivedSet.has(pane.tabId)) pane.tabId = null
        }
        if (activeTabId.value && archivedSet.has(activeTabId.value)) {
          const fallback = topBarHotTabs.value[0] ?? manualTabs.value[0]
          activeTabId.value = fallback ? fallback.id : null
          if (fallback && panes.value[0] && !panes.value[0].tabId) {
            panes.value[0].tabId = fallback.id
          }
        }
        void fetchArchivedTabs()
      }
      return archivedSet.size
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Unknown error')
      return 0
    } finally {
      isLoading.value = false
    }
  }

  // Restore an archived tab and load it into the active pane. Returns true on
  // success, false on failure (callers can gate success feedback on it).
  async function unarchiveTab(tabId: string): Promise<boolean> {
    isLoading.value = true
    try {
      const targetTab = await findTabMetadata(tabId, true)
      if (isSubagentTab(targetTab)) {
        inspectSubagentTab(tabId)
        notifyError('Hub sub-agent sessions are read-only and cannot be restored into manual tabs')
        return false
      }
      const url = resolveTabUnarchivePath(API_BASE, tabId, targetTab)
      const response = await fetch(url, {
        method: 'POST',
      })
      if (!response.ok) throw await tabRequestError(response, 'Failed to unarchive tab')
      await fetchTabs({ force: true })
      setActiveTab(tabId)
      void fetchArchivedTabs()
      return true
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Unknown error')
      return false
    } finally {
      isLoading.value = false
    }
  }

  // Permanently delete an archived tab (reuses the hard-delete path, then
  // refreshes the archived list so the row disappears).
  async function permanentDeleteTab(tabId: string) {
    const deleted = await deleteTab(tabId)
    if (deleted) void fetchArchivedTabs()
    return deleted
  }

  async function switchEnv(tabId: string, data: SwitchEnvRequest) {
    const index = tabs.value.findIndex(t => t.id === tabId)
    const previousTab = index !== -1 ? tabs.value[index] : undefined
    if (index !== -1 && previousTab) {
      tabs.value[index] = {
        ...previousTab,
        env: { ...data.env },
        ...(data.solo_mode !== undefined ? { solo_mode: data.solo_mode } : {}),
      }
    }
    try {
      const response = await fetch(`${API_BASE}/tabs/${tabId}/switch-env`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      })
      if (!response.ok) {
        const errText = await response.text().catch(() => '')
        throw new Error(errText || `Failed to switch env (${response.status})`)
      }
      const updatedTab = await response.json()
      invalidateTabSnapshots()
      const latestIndex = tabs.value.findIndex(t => t.id === tabId)
      if (latestIndex !== -1) {
        tabs.value[latestIndex] = updatedTab
      }
      return updatedTab
    } catch (e) {
      if (previousTab) {
        const rollbackIndex = tabs.value.findIndex(t => t.id === tabId)
        if (rollbackIndex !== -1) {
          tabs.value[rollbackIndex] = previousTab
        }
      }
      notifyError(e instanceof Error ? e.message : 'Unknown error')
      throw e
    }
  }

  // Best-effort: tell the backend the user opened this tab so its unread flag
  // clears and its last_viewed_at updates (waking dormant chats back to hot).
  async function markTabViewed(tabId: string) {
    const tab = tabs.value.find(t => t.id === tabId)
    if (tab) {
      tab.is_unread = false
      tab.last_viewed_at = new Date().toISOString()
    }
    try {
      await fetch(`${API_BASE}/tabs/${tabId}/view`, { method: 'POST' })
    } catch {
      // transient; the unread state re-syncs on the next tab-list poll
    }
  }

  async function openOrWakeTab(tabId: string): Promise<boolean> {
    const active = tabs.value.find(tab => tab.id === tabId)
    if (active) {
      if (isSubagentTab(active)) {
        inspectSubagentTab(tabId)
        return true
      }
      setActiveTab(tabId)
      return true
    }
    if (!archivedTabs.value.some(tab => tab.id === tabId)) {
      await fetchArchivedTabs()
    }
    const archived = archivedTabs.value.find(tab => tab.id === tabId)
    if (archived) {
      return await unarchiveTab(tabId)
    }
    await fetchTabs({ force: true })
    if (tabs.value.some(tab => tab.id === tabId)) {
      setActiveTab(tabId)
      return true
    }
    return false
  }

  function setActiveTab(tabId: string) {
    const known = findKnownTab(tabId)
    if (known && isSubagentTab(known)) {
      inspectSubagentTab(tabId)
      return
    }
    if (tabs.value.some(tab => tab.id === tabId)) {
      activeTabId.value = tabId
      // Also assign to active pane
      assignTabToPane(tabId)
      markTabViewed(tabId)
    }
  }

  let tabOrderSave: Promise<void> = Promise.resolve()

  function saveTabOrder(): Promise<void> {
    const tabIds = tabs.value.map(tab => tab.id)
    // Serialize writes: a slower earlier drag must not overwrite a later one.
    tabOrderSave = tabOrderSave.then(() => persistTabOrder(tabIds))
    return tabOrderSave
  }

  async function persistTabOrder(tabIds: string[]) {
    try {
      const response = await fetch(`${API_BASE}/tabs/order`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tab_ids: tabIds }),
      })
      if (!response.ok) {
        const errText = await response.text()
        console.error('Failed to save tab order:', response.status, errText)
        throw new Error(`Failed to save tab order: ${response.status}`)
      }
    } catch (e) {
      console.error('Error saving tab order:', e)
      // (F5) Re-enabled — use pushNotification so transient tab-order save
      // failures surface without overwriting other concurrent errors.
      pushNotification({
        type: 'warning',
        message: e instanceof Error ? `保存标签页顺序失败：${e.message}` : '保存标签页顺序失败',
        autoDismissMs: 6000,
      })
    }
  }

  function reorderTabs(fromIndex: number, toIndex: number) {
    const visibleTabs = manualTabs.value
    if (fromIndex < 0 || fromIndex >= visibleTabs.length) return
    if (toIndex < 0 || toIndex >= visibleTabs.length) return
    if (fromIndex === toIndex) return

    const reorderedManualTabs = [...visibleTabs]
    const [removed] = reorderedManualTabs.splice(fromIndex, 1)
    reorderedManualTabs.splice(toIndex, 0, removed)
    invalidateTabSnapshots()
    tabs.value = [...reorderedManualTabs, ...managedTabs.value]
    syncCachedManualTabs()
    // Save the new order to backend
    saveTabOrder()
  }

  function reorderTabById(sourceId: string, targetId: string, position: 'before' | 'after') {
    const source = manualTabs.value.find(tab => tab.id === sourceId)
    const target = manualTabs.value.find(tab => tab.id === targetId)
    if (!source || !target) return
    const next = moveTabById(tabs.value, sourceId, targetId, position)
    if (next === tabs.value) return
    invalidateTabSnapshots()
    tabs.value = next
    syncCachedManualTabs()
    void saveTabOrder()
  }

  function reorderChatWorkspace(
    sourceCwd: string, targetCwd: string, position: 'before' | 'after',
  ) {
    const useWorkspaceKeys = sourceCwd.startsWith('ws:') || targetCwd.startsWith('ws:')
    const validGroupKeys = useWorkspaceKeys
      ? new Set(
          chatTabs.value.map(tab =>
            tab.display_workspace_id || tab.workspace_id
              ? `ws:${tab.display_workspace_id || tab.workspace_id}`
              : (tab.cwd || 'No directory'),
          ),
        )
      : new Set(chatTabsByCwd.value.map(group => group.cwd))
    if (!validGroupKeys.has(sourceCwd) || !validGroupKeys.has(targetCwd)) return
    // Move every manual tab in the directory, including raw terminals. This
    // makes the persisted workspace order apply to both Chat and Terminal
    // Status while leaving Workspace-managed agents in their own tail block.
    // Pinned Chats keep their slots because the pinned section follows tab
    // order, which a workspace drag must not rearrange.
    const pinned = pinnedChatIds.value
    const movableTabs = manualTabs.value.filter(tab => !pinned.has(tab.id))
    const movedTabs = moveCwdGroup(movableTabs, sourceCwd, targetCwd, position)
    if (movedTabs === movableTabs) return
    let movedIndex = 0
    const reorderedManualTabs = manualTabs.value.map(
      tab => (pinned.has(tab.id) ? tab : movedTabs[movedIndex++]),
    )
    invalidateTabSnapshots()
    tabs.value = [...reorderedManualTabs, ...managedTabs.value]
    syncCachedManualTabs()
    void saveTabOrder()
  }

  return {
    tabs,
    cachedManualTabs,
    cachedChatTabs,
    hasLoadedTabs,
    isFetchingTabs,
    tabsLoadError,
    manualTabs,
    hotManualTabs,
    topBarHotTabs,
    topBarOverflowHotCount,
    dormantManualTabs,
    hotWindowHours,
    setHotWindowHours,
    statusesByTabId,
    managedTabs,
    chatTabs,
    chatTabsByCwd,
    pinnedChatIds,
    setChatPinned,
    agentStatuses,
    activeTabId,
    activeTab,
    isLoading,
    isStatusLoading,
    error,
    notifications,
    pushNotification,
    dismissNotification,
    layoutType,
    panes,
    activePaneId,
    activePane,
    activePaneIsChat,
    queuedChatActivationOwner,
    sidebarCollapsed,
    mobileDrawerOpen,
    openMobileDrawer,
    closeMobileDrawer,
    toggleMobileDrawer,
    selectMobileTab,
    archivedTabs,
    archivedManualTabs,
    archivedManagedTabs,
    isLoadingArchived,
    inspectedSubagentTabId,
    inspectSubagentTab,
    closeSubagentInspection,
    fetchTabs,
    fetchAgentStatuses,
    startAgentStatusPolling,
    stopAgentStatusPolling,
    createTab,
    duplicateTab,
    forkTab,
    isForkInFlight,
    pendingTabDrafts,
    setPendingTabDraft,
    consumePendingTabDraft,
    handoffTabToNewTab,
    updateTab,
    deleteTab,
    switchEnv,
    setActiveTab,
    openOrWakeTab,
    reorderTabs,
    reorderTabById,
    reorderChatWorkspace,
    setLayout,
    setActivePane,
    getQueuedChatState,
    chatPaneCacheKey,
    paneHasProtectedQueuedChat,
    protectedQueuedChatIds,
    observedQueuedChatIds,
    discardQueuedChat,
    pruneQueuedChatState,
    isQueuedChatActivationOwner,
    hasQueuedChatActivationRequest,
    queuedChatActivationRequestId,
    requestQueuedChatActivation,
    releaseQueuedChatActivation,
    settleQueuedChatActivation,
    assignTabToPane,
    getPaneCountForTab,
    initializePanes,
    paneReconnectStatus,
    requestPaneReconnect,
    settlePaneReconnect,
    clearPaneReconnect,
    saveTabOrder,
    toggleSidebar,
    fetchArchivedTabs,
    archiveTab,
    bulkArchiveTabs,
    unarchiveTab,
    permanentDeleteTab,
  }
})
