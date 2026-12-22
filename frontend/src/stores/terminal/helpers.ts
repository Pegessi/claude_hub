import type { LayoutType, TerminalAgentStatus, TerminalTab } from '@/types'

export const API_BASE = '/api'
export const STORAGE_KEY_LAYOUT = 'claude_hub_layout_type'
export const STORAGE_KEY_SIDEBAR = 'claude_hub_sidebar_collapsed'
export const STORAGE_KEY_PINNED_CHATS = 'claude_hub_pinned_chat_ids'
export const STORAGE_KEY_CACHED_TABS = 'claude_hub_cached_manual_tabs_v1'
export const MAX_CACHED_MANUAL_TABS = 120
export const STATUS_POLL_INTERVAL_MS = 5000

function isManualSurfaceTab(tab: Partial<TerminalTab> | Record<string, unknown>): boolean {
  return Boolean(
    !tab.workspace_role
    && !tab.managed_session_id
    && !tab.subagent_id
    && !tab.parent_tab_id,
  )
}

export function loadCachedManualTabs(): TerminalTab[] {
  try {
    if (typeof localStorage === 'undefined') return []
    const raw = localStorage.getItem(STORAGE_KEY_CACHED_TABS)
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    const result: TerminalTab[] = []
    for (const item of parsed) {
      if (!item || typeof item !== 'object') continue
      const candidate = item as Record<string, unknown>
      if (!isManualSurfaceTab(candidate)) continue
      if (typeof candidate.id !== 'string' || !candidate.id.trim()) continue
      if (typeof candidate.name !== 'string') continue
      if (typeof candidate.created_at !== 'string') continue
      const tab: TerminalTab = {
        id: candidate.id,
        name: candidate.name,
        port: typeof candidate.port === 'number' ? candidate.port : 0,
        agent_type: (typeof candidate.agent_type === 'string' ? candidate.agent_type : 'claude') as TerminalTab['agent_type'],
        session_kind: (candidate.session_kind === 'chat' ? 'chat' : 'terminal') as TerminalTab['session_kind'],
        target: (candidate.target === 'remote' ? 'remote' : 'local') as TerminalTab['target'],
        cwd: typeof candidate.cwd === 'string' ? candidate.cwd : undefined,
        created_at: candidate.created_at,
        is_active: candidate.is_active !== false,
        last_viewed_at: typeof candidate.last_viewed_at === 'string' ? candidate.last_viewed_at : null,
        is_unread: Boolean(candidate.is_unread),
        workspace_id: typeof candidate.workspace_id === 'string' ? candidate.workspace_id : null,
        display_workspace_id: typeof candidate.display_workspace_id === 'string' ? candidate.display_workspace_id : null,
        display_workspace_name: typeof candidate.display_workspace_name === 'string' ? candidate.display_workspace_name : null,
      }
      result.push(tab)
      if (result.length >= MAX_CACHED_MANUAL_TABS) break
    }
    return result
  } catch {
    return []
  }
}

export function saveCachedManualTabs(tabs: TerminalTab[]): TerminalTab[] {
  const summaries: TerminalTab[] = []
  for (const tab of tabs) {
    if (!tab || !isManualSurfaceTab(tab)) continue
    summaries.push({
      id: tab.id,
      name: tab.name,
      port: tab.port || 0,
      agent_type: tab.agent_type,
      session_kind: tab.session_kind,
      target: tab.target,
      cwd: tab.cwd,
      created_at: tab.created_at,
      is_active: tab.is_active !== false,
      last_viewed_at: tab.last_viewed_at ?? null,
      is_unread: Boolean(tab.is_unread),
      workspace_id: tab.workspace_id ?? null,
      display_workspace_id: tab.display_workspace_id ?? null,
      display_workspace_name: tab.display_workspace_name ?? null,
    })
    if (summaries.length >= MAX_CACHED_MANUAL_TABS) break
  }
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(STORAGE_KEY_CACHED_TABS, JSON.stringify(summaries))
    }
  } catch {
    // Ignore storage quota or private-browsing errors.
  }
  return summaries
}

export const LAYOUT_CONFIGS: Record<LayoutType, { rows: number; cols: number }> = {
  '1x1': { rows: 1, cols: 1 },
  '2x1': { rows: 1, cols: 2 },
  '1x2': { rows: 2, cols: 1 },
  '3x1': { rows: 1, cols: 3 },
  '1x3': { rows: 3, cols: 1 },
  '2x2': { rows: 2, cols: 2 },
  '3x3': { rows: 3, cols: 3 },
}

export async function tabRequestError(response: Response, fallback: string): Promise<Error> {
  try {
    const detail = (await response.json())?.detail
    if (typeof detail === 'string' && detail) return new Error(`${fallback}: ${detail}`)
  } catch {
    // Non-JSON error bodies keep the generic message.
  }
  return new Error(fallback)
}

export function generatePaneId(): string {
  return 'pane-' + Math.random().toString(36).substring(2, 11)
}

export function statusesEqual(a: TerminalAgentStatus[], b: TerminalAgentStatus[]): boolean {
  if (a.length !== b.length) return false
  for (let i = 0; i < a.length; i++) {
    const x = a[i]
    const y = b[i]
    if (
      x.tab_id !== y.tab_id ||
      x.tab_name !== y.tab_name ||
      x.agent_type !== y.agent_type ||
      x.status !== y.status ||
      x.status_text !== y.status_text ||
      x.detail !== y.detail ||
      x.tmux_session !== y.tmux_session ||
      x.last_changed_at !== y.last_changed_at ||
      x.sampled_at !== y.sampled_at ||
      // Row state that the poll can change without changing the provider's
      // status: a card opening or resolving, and the activity/reply lines the
      // inbox and sidebar print. Dropping these made the row stale for a whole
      // turn when the status code itself stayed the same.
      Boolean(x.pending_question) !== Boolean(y.pending_question) ||
      x.activity !== y.activity ||
      x.activity_since !== y.activity_since ||
      x.last_reply_excerpt !== y.last_reply_excerpt ||
      x.last_reply_at !== y.last_reply_at
    ) {
      return false
    }
  }
  return true
}
