import type { TerminalAgentStatus, TerminalTab } from '@/types'

export type ChatStatusBucket = 'needs_you' | 'working' | 'review' | 'done'

const STATUS_BUCKET_META: readonly { key: ChatStatusBucket; label: string }[] = [
  { key: 'needs_you', label: 'Needs you' },
  { key: 'working', label: 'Working' },
  { key: 'review', label: 'Review' },
  { key: 'done', label: 'Done' },
]

export interface ChatCwdGroup {
  /** Raw cwd path; the empty-cwd sentinel is the literal 'No directory'. */
  cwd: string
  tabs: TerminalTab[]
}

function cwdKey(tab: Pick<TerminalTab, 'cwd'>): string {
  return tab.cwd || 'No directory'
}

/**
 * Group chat tabs by their working directory.
 *
 * Preserve the server's persisted order, both within each directory and for
 * the first appearance of each directory. Sorting by creation time here would
 * undo every user reorder as soon as the computed runs.
 */
export function groupChatsByCwd(
  tabs: TerminalTab[],
  preferredCwds: readonly string[] = [],
): ChatCwdGroup[] {
  const byCwd = new Map<string, TerminalTab[]>()
  for (const tab of tabs) {
    const cwd = cwdKey(tab)
    const bucket = byCwd.get(cwd)
    if (bucket) {
      bucket.push(tab)
    } else {
      byCwd.set(cwd, [tab])
    }
  }

  const orderedCwds: string[] = []
  for (const cwd of preferredCwds) {
    if (byCwd.has(cwd) && !orderedCwds.includes(cwd)) orderedCwds.push(cwd)
  }
  for (const cwd of byCwd.keys()) {
    if (!orderedCwds.includes(cwd)) orderedCwds.push(cwd)
  }
  return orderedCwds.map(cwd => ({ cwd, tabs: byCwd.get(cwd)! }))
}

export const CHAT_GROUP_PREVIEW_SIZE = 6
export const CHAT_RECENT_REVIEW_WINDOW_MS = 4 * 60 * 60 * 1000
export const DEFAULT_HOT_WINDOW_HOURS = 48
export const MAX_TOP_BAR_HOT_TABS = 15
export const FEISHU_TRIAGE_IDLE_HOURS = 2

const FEISHU_TRIAGE_NAME_PREFIXES = ['feishu /ai', 'feishu realtime triage:', '飞书 /ai']

export interface ChatSidebarGroup extends ChatCwdGroup {
  key: string
  label?: string
  workspaceId?: string | null
  statusBucket?: ChatStatusBucket
  pinned: boolean
  collapsed: boolean
  expanded: boolean
  visibleTabs: TerminalTab[]
  hiddenCount: number
  dormantTabs?: TerminalTab[]
  dormantExpanded?: boolean
}

function isFeishuTriageName(name?: string | null): boolean {
  const lower = (name || '').trim().toLowerCase()
  return FEISHU_TRIAGE_NAME_PREFIXES.some(prefix => lower.startsWith(prefix))
}

export function tabHotActivityTimestampMs(
  tab: TerminalTab,
  status?: TerminalAgentStatus,
): number {
  const candidates = [
    status?.last_activity_at,
    status?.last_reply_at,
    status?.activity_since,
    status?.last_changed_at,
    tab.last_viewed_at,
    tab.created_at,
  ]
  let best = 0
  for (const raw of candidates) {
    if (!raw) continue
    const parsed = Date.parse(raw)
    if (!Number.isNaN(parsed) && parsed > best) {
      best = parsed
    }
  }
  return best
}

export function isTabHot(
  tab: TerminalTab,
  options: {
    pinnedIds: ReadonlySet<string>
    status?: TerminalAgentStatus
    activeTabId?: string | null
    hotWindowHours?: number
    nowMs?: number
  },
): boolean {
  if (options.pinnedIds.has(tab.id)) return true
  if (options.activeTabId && tab.id === options.activeTabId) return true
  const status = options.status
  if (
    status?.pending_question
    || status?.status === 'working'
    || status?.status === 'attention'
    || tab.is_unread
  ) {
    return true
  }
  const hotHours = options.hotWindowHours ?? DEFAULT_HOT_WINDOW_HOURS
  if (hotHours <= 0) return true
  const effectiveHours = isFeishuTriageName(tab.name)
    ? Math.min(hotHours, FEISHU_TRIAGE_IDLE_HOURS)
    : hotHours
  const nowMs = options.nowMs ?? Date.now()
  const lastMs = tabHotActivityTimestampMs(tab, status)
  if (lastMs <= 0) return false
  return nowMs - lastMs <= effectiveHours * 60 * 60 * 1000
}

export function selectTopBarHotTabs(
  manualTabs: TerminalTab[],
  options: {
    pinnedIds: ReadonlySet<string>
    statusesByTabId: Readonly<Record<string, TerminalAgentStatus | undefined>>
    activeTabId?: string | null
    hotWindowHours?: number
    maxTabs?: number
    nowMs?: number
  },
): {
  visibleTabs: TerminalTab[]
  hotTabs: TerminalTab[]
  dormantTabs: TerminalTab[]
  overflowHotCount: number
} {
  const nowMs = options.nowMs ?? Date.now()
  const hotWindowHours = options.hotWindowHours ?? DEFAULT_HOT_WINDOW_HOURS
  const maxTabs = options.maxTabs ?? MAX_TOP_BAR_HOT_TABS

  const hotTabs: TerminalTab[] = []
  const dormantTabs: TerminalTab[] = []
  for (const tab of manualTabs) {
    if (
      isTabHot(tab, {
        pinnedIds: options.pinnedIds,
        status: options.statusesByTabId[tab.id],
        activeTabId: options.activeTabId,
        hotWindowHours,
        nowMs,
      })
    ) {
      hotTabs.push(tab)
    } else {
      dormantTabs.push(tab)
    }
  }

  if (hotTabs.length <= maxTabs) {
    return { visibleTabs: hotTabs, hotTabs, dormantTabs, overflowHotCount: 0 }
  }

  // Always retain pinned, actively running/waiting, unread, and current active tab,
  // then fill remaining slots up to maxTabs with the most recently interacted tabs.
  const priorityIds = new Set<string>()
  for (const tab of hotTabs) {
    const status = options.statusesByTabId[tab.id]
    if (
      options.pinnedIds.has(tab.id)
      || tab.id === options.activeTabId
      || status?.pending_question
      || status?.status === 'working'
      || status?.status === 'attention'
      || tab.is_unread
    ) {
      priorityIds.add(tab.id)
    }
  }
  const rest = hotTabs
    .filter(tab => !priorityIds.has(tab.id))
    .sort(
      (a, b) =>
        tabHotActivityTimestampMs(b, options.statusesByTabId[b.id])
        - tabHotActivityTimestampMs(a, options.statusesByTabId[a.id]),
    )
  const remainingSlots = Math.max(0, maxTabs - priorityIds.size)
  const keptIds = new Set<string>([
    ...priorityIds,
    ...rest.slice(0, remainingSlots).map(tab => tab.id),
  ])
  const visibleTabs = hotTabs.filter(tab => keptIds.has(tab.id))
  return {
    visibleTabs,
    hotTabs,
    dormantTabs,
    overflowHotCount: Math.max(0, hotTabs.length - visibleTabs.length),
  }
}

/** Group manual chats by attributed workspace (display_workspace_id) with hot/dormant tiering. */
export function buildChatSidebarWorkspaceGroups(
  tabs: TerminalTab[],
  pinnedIds: ReadonlySet<string>,
  statusesByTabId: Readonly<Record<string, TerminalAgentStatus | undefined>>,
  options: {
    query: string
    activeTabId: string | null
    collapsed: ReadonlySet<string>
    expanded: ReadonlySet<string>
    dormantExpanded: ReadonlySet<string>
    pinnedCollapsed?: boolean
    hotWindowHours?: number
    nowMs?: number
  },
): ChatSidebarGroup[] {
  const nowMs = options.nowMs ?? Date.now()
  const hotWindowHours = options.hotWindowHours ?? DEFAULT_HOT_WINDOW_HOURS
  const query = options.query.trim().toLowerCase()
  const matches = (tab: TerminalTab) => !query
    || (tab.name || '').toLowerCase().includes(query)
    || (tab.cwd || '').toLowerCase().includes(query)
    || (tab.display_workspace_name || '').toLowerCase().includes(query)

  const groups: ChatSidebarGroup[] = []
  const pinned = tabs.filter(tab => pinnedIds.has(tab.id) && matches(tab))
  if (pinned.length) {
    const collapsed = !query && Boolean(options.pinnedCollapsed)
    const active = pinned.find(tab => tab.id === options.activeTabId)
    const visibleTabs = collapsed ? (active ? [active] : []) : pinned
    groups.push({
      key: 'pinned',
      cwd: '',
      label: 'Pinned',
      pinned: true,
      tabs: pinned,
      visibleTabs,
      collapsed,
      expanded: true,
      hiddenCount: pinned.length - visibleTabs.length,
    })
  }

  const byKey = new Map<string, {
    key: string
    cwd: string
    label: string
    workspaceId: string | null
    tabs: TerminalTab[]
  }>()

  for (const tab of tabs) {
    if (pinnedIds.has(tab.id) || !matches(tab)) continue
    const wsId = tab.display_workspace_id || null
    const key = wsId ? `ws:${wsId}` : `cwd:${cwdKey(tab)}`
    const existing = byKey.get(key)
    if (existing) {
      existing.tabs.push(tab)
    } else {
      byKey.set(key, {
        key,
        cwd: wsId ? key : cwdKey(tab),
        label: tab.display_workspace_name || cwdLabel(cwdKey(tab)),
        workspaceId: wsId,
        tabs: [tab],
      })
    }
  }

  for (const bucket of byKey.values()) {
    const hot: TerminalTab[] = []
    const dormant: TerminalTab[] = []
    for (const tab of bucket.tabs) {
      if (
        Boolean(query)
        || isTabHot(tab, {
          pinnedIds,
          status: statusesByTabId[tab.id],
          activeTabId: options.activeTabId,
          hotWindowHours,
          nowMs,
        })
      ) {
        hot.push(tab)
      } else {
        dormant.push(tab)
      }
    }
    hot.sort(
      (a, b) =>
        tabHotActivityTimestampMs(b, statusesByTabId[b.id])
        - tabHotActivityTimestampMs(a, statusesByTabId[a.id]),
    )
    dormant.sort(
      (a, b) =>
        tabHotActivityTimestampMs(b, statusesByTabId[b.id])
        - tabHotActivityTimestampMs(a, statusesByTabId[a.id]),
    )
    const collapsed = !query && options.collapsed.has(bucket.cwd)
    const expanded = Boolean(query) || options.expanded.has(bucket.cwd)
    const dormantExpanded = Boolean(query) || options.dormantExpanded.has(bucket.key)
    const active = hot.find(tab => tab.id === options.activeTabId)
    let visibleTabs = collapsed
      ? []
      : expanded
        ? hot
        : hot.slice(0, CHAT_GROUP_PREVIEW_SIZE)
    if (active && !visibleTabs.includes(active)) {
      visibleTabs = collapsed
        ? [active]
        : [...visibleTabs.slice(0, CHAT_GROUP_PREVIEW_SIZE - 1), active]
    }
    groups.push({
      key: bucket.key,
      cwd: bucket.cwd,
      label: bucket.label,
      workspaceId: bucket.workspaceId,
      pinned: false,
      tabs: hot,
      visibleTabs,
      collapsed,
      expanded,
      hiddenCount: Math.max(0, hot.length - visibleTabs.length),
      dormantTabs: dormant,
      dormantExpanded,
    })
  }
  return groups
}

export function classifyChatStatusBucket(
  tab: TerminalTab,
  status?: TerminalAgentStatus,
  nowMs: number = Date.now(),
): ChatStatusBucket {
  if (status?.pending_question) return 'needs_you'
  const runtime = status?.status ?? (tab.session_kind === 'chat' ? 'offline' : tab.is_active ? 'idle' : 'offline')
  if (runtime === 'working') return 'working'
  if (tab.is_unread || runtime === 'attention') return 'needs_you'
  if (status?.review_state || status?.review_label) return 'review'
  const activeAt = activityTimestampMs(tab, status)
  if (activeAt > 0 && nowMs - activeAt <= CHAT_RECENT_REVIEW_WINDOW_MS) return 'review'
  return 'done'
}

function activityTimestampMs(tab: TerminalTab, status?: TerminalAgentStatus): number {
  const raw =
    status?.last_activity_at ||
    status?.last_reply_at ||
    status?.activity_since ||
    status?.last_changed_at ||
    tab.created_at
  if (!raw) return 0
  const parsed = Date.parse(raw)
  return Number.isNaN(parsed) ? 0 : parsed
}

/** Group chats into Pinned + Needs you / Working / Review / Done status buckets. */
export function buildChatSidebarStatusGroups(
  tabs: TerminalTab[],
  pinnedIds: ReadonlySet<string>,
  statusesByTabId: Readonly<Record<string, TerminalAgentStatus | undefined>>,
  options: {
    query: string
    activeTabId: string | null
    collapsed: ReadonlySet<string>
    expanded: ReadonlySet<string>
    pinnedCollapsed?: boolean
    nowMs?: number
  },
): ChatSidebarGroup[] {
  const nowMs = options.nowMs ?? Date.now()
  const query = options.query.trim().toLowerCase()
  const matches = (tab: TerminalTab) => !query ||
    (tab.name || '').toLowerCase().includes(query) ||
    (tab.cwd || '').toLowerCase().includes(query)

  const groups: ChatSidebarGroup[] = []
  const pinned = tabs.filter(tab => pinnedIds.has(tab.id) && matches(tab))
  if (pinned.length) {
    const collapsed = !query && Boolean(options.pinnedCollapsed)
    const active = pinned.find(tab => tab.id === options.activeTabId)
    const visibleTabs = collapsed ? (active ? [active] : []) : pinned
    groups.push({
      key: 'pinned',
      cwd: '',
      label: 'Pinned',
      pinned: true,
      tabs: pinned,
      visibleTabs,
      collapsed,
      expanded: true,
      hiddenCount: pinned.length - visibleTabs.length,
    })
  }

  const buckets: Record<ChatStatusBucket, TerminalTab[]> = {
    needs_you: [],
    working: [],
    review: [],
    done: [],
  }
  for (const tab of tabs) {
    if (pinnedIds.has(tab.id) || !matches(tab)) continue
    const bucket = classifyChatStatusBucket(tab, statusesByTabId[tab.id], nowMs)
    buckets[bucket].push(tab)
  }

  for (const meta of STATUS_BUCKET_META) {
    const bucketTabs = buckets[meta.key]
    if (!bucketTabs.length) continue
    bucketTabs.sort(
      (a, b) =>
        activityTimestampMs(b, statusesByTabId[b.id]) -
        activityTimestampMs(a, statusesByTabId[a.id]),
    )
    const groupId = `status:${meta.key}`
    const collapsed = !query && options.collapsed.has(groupId)
    const expanded = Boolean(query) || meta.key !== 'done' || options.expanded.has(groupId)
    const active = bucketTabs.find(tab => tab.id === options.activeTabId)
    const previewCap = meta.key === 'done' ? CHAT_GROUP_PREVIEW_SIZE : bucketTabs.length
    let visibleTabs = collapsed
      ? []
      : expanded
        ? bucketTabs
        : bucketTabs.slice(0, previewCap)
    if (active && !visibleTabs.includes(active)) {
      visibleTabs = collapsed
        ? [active]
        : [...visibleTabs.slice(0, Math.max(0, previewCap - 1)), active]
    }
    groups.push({
      key: groupId,
      cwd: groupId,
      label: meta.label,
      statusBucket: meta.key,
      pinned: false,
      tabs: bucketTabs,
      visibleTabs,
      collapsed,
      expanded,
      hiddenCount: bucketTabs.length - visibleTabs.length,
    })
  }
  return groups
}

/** Search the full collection before applying directory folds or row limits. */
export function buildChatSidebarGroups(
  tabs: TerminalTab[],
  pinnedIds: ReadonlySet<string>,
  options: {
    query: string
    activeTabId: string | null
    collapsed: ReadonlySet<string>
    expanded: ReadonlySet<string>
    pinnedCollapsed?: boolean
  },
): ChatSidebarGroup[] {
  const query = options.query.trim().toLowerCase()
  const matches = (tab: TerminalTab) => !query ||
    (tab.name || '').toLowerCase().includes(query) ||
    (tab.cwd || '').toLowerCase().includes(query)
  const groups: ChatSidebarGroup[] = []
  const pinned = tabs.filter(tab => pinnedIds.has(tab.id) && matches(tab))
  if (pinned.length) {
    const collapsed = !query && Boolean(options.pinnedCollapsed)
    const active = pinned.find(tab => tab.id === options.activeTabId)
    const visibleTabs = collapsed ? (active ? [active] : []) : pinned
    groups.push({
      key: 'pinned', cwd: '', pinned: true, tabs: pinned, visibleTabs,
      collapsed, expanded: true, hiddenCount: pinned.length - visibleTabs.length,
    })
  }
  for (const group of groupChatsByCwd(tabs.filter(tab => !pinnedIds.has(tab.id)))) {
    const matchingTabs = group.tabs.filter(matches)
    if (!matchingTabs.length) continue
    const collapsed = !query && options.collapsed.has(group.cwd)
    const expanded = Boolean(query) || options.expanded.has(group.cwd)
    const active = matchingTabs.find(tab => tab.id === options.activeTabId)
    let visibleTabs = collapsed ? [] : expanded
      ? matchingTabs
      : matchingTabs.slice(0, CHAT_GROUP_PREVIEW_SIZE)
    // Keep six rows at most, substituting the active row for the last preview
    // row when needed. A manually collapsed active directory retains that row.
    if (active && !visibleTabs.includes(active)) {
      visibleTabs = [...visibleTabs.slice(0, CHAT_GROUP_PREVIEW_SIZE - 1), active]
    }
    groups.push({
      key: `cwd:${group.cwd}`, cwd: group.cwd, tabs: matchingTabs, pinned: false,
      collapsed, expanded, visibleTabs, hiddenCount: matchingTabs.length - visibleTabs.length,
    })
  }
  return groups
}

/** Never interpret a cross-directory or cross-workspace drag as changing a session's cwd. */
export function canDropChatInGroup(
  tab: TerminalTab,
  group: Pick<ChatSidebarGroup, 'pinned' | 'cwd' | 'workspaceId' | 'statusBucket'>,
): boolean {
  if (group.statusBucket && !group.pinned) return false
  if (tab.workspace_id || tab.session_kind !== 'chat') return false
  if (group.pinned) return true
  if (group.workspaceId) {
    return (tab.display_workspace_id || null) === group.workspaceId
  }
  return (tab.cwd || 'No directory') === group.cwd
}

/** Resolve positions at drop time so filtered lists and concurrent inserts are safe. */
export function moveTabById<T extends { id: string }>(
  tabs: T[], sourceId: string, targetId: string, position: 'before' | 'after',
): T[] {
  const source = tabs.find(tab => tab.id === sourceId)
  if (!source || sourceId === targetId || !tabs.some(tab => tab.id === targetId)) return tabs
  const next = tabs.filter(tab => tab.id !== sourceId)
  const targetIndex = next.findIndex(tab => tab.id === targetId)
  next.splice(targetIndex + (position === 'after' ? 1 : 0), 0, source)
  return next.every((tab, index) => tab === tabs[index]) ? tabs : next
}

function sidebarGroupBlockKey(
  tab: Pick<TerminalTab, 'cwd' | 'display_workspace_id' | 'workspace_id'>,
  useWorkspaceKeys: boolean,
): string {
  if (useWorkspaceKeys) {
    const wsId = tab.display_workspace_id || tab.workspace_id || null
    if (wsId) return `ws:${wsId}`
  }
  return cwdKey(tab)
}

/** Move every manual tab in one workspace or cwd group as a block relative to another group. */
export function moveCwdGroup<
  T extends Pick<TerminalTab, 'cwd'> & Partial<Pick<TerminalTab, 'display_workspace_id' | 'workspace_id'>>,
>(
  tabs: T[], sourceCwd: string, targetCwd: string, position: 'before' | 'after',
): T[] {
  if (sourceCwd === targetCwd) return tabs
  const useWorkspaceKeys = sourceCwd.startsWith('ws:') || targetCwd.startsWith('ws:')
  const groups = new Map<string, T[]>()
  for (const tab of tabs) {
    const groupKey = sidebarGroupBlockKey(tab, useWorkspaceKeys)
    const group = groups.get(groupKey)
    if (group) group.push(tab)
    else groups.set(groupKey, [tab])
  }
  if (!groups.has(sourceCwd) || !groups.has(targetCwd)) return tabs

  const orderedKeys = [...groups.keys()].filter(key => key !== sourceCwd)
  const targetIndex = orderedKeys.indexOf(targetCwd)
  orderedKeys.splice(targetIndex + (position === 'after' ? 1 : 0), 0, sourceCwd)
  const next = orderedKeys.flatMap(key => groups.get(key)!)
  return next.every((tab, index) => tab === tabs[index]) ? tabs : next
}

export function parsePinnedChatIds(raw: string | null): Set<string> {
  try {
    const value: unknown = JSON.parse(raw || '[]')
    return new Set(Array.isArray(value)
      ? value.filter((id): id is string => typeof id === 'string' && id.length > 0)
      : [])
  } catch {
    return new Set()
  }
}

/** Short display label for a cwd path: the basename, or the sentinel itself. */
export function cwdLabel(cwd: string): string {
  if (!cwd || cwd === 'No directory') return 'No directory'
  const trimmed = cwd.replace(/\/+$/, '')
  const slash = trimmed.lastIndexOf('/')
  return slash >= 0 ? trimmed.slice(slash + 1) : trimmed
}
