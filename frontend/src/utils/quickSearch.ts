export type QuickSearchScope = 'all' | 'chats' | 'tasks' | 'links'

export interface QuickSearchHit {
  kind: 'chat' | 'task' | 'link'
  id: string
  title: string
  workspace_id?: string | null
  workspace_name?: string | null
  status: string
  archived?: boolean
  is_managed?: boolean
  workspace_role?: string | null
  branch?: string | null
  cwd?: string | null
  snippet?: string
  url?: string
  urls?: string[]
  link_kind?: 'mr' | 'arena'
  source_kind?: string
  source_id?: string
}

export interface QuickSearchGroup {
  kind: 'chat' | 'task' | 'link'
  label: string
  rows: QuickSearchHit[]
}

/** True on Cmd+K (macOS) or Ctrl+K (Linux/Windows) without Alt/Shift/IME. */
export function isQuickSearchShortcut(event: {
  key?: string
  metaKey?: boolean
  ctrlKey?: boolean
  altKey?: boolean
  shiftKey?: boolean
  isComposing?: boolean
}): boolean {
  if (event.isComposing || event.altKey || event.shiftKey) return false
  if (!(event.metaKey || event.ctrlKey)) return false
  return (event.key || '').toLowerCase() === 'k'
}

export function quickSearchStatusBadge(hit: Pick<QuickSearchHit, 'kind' | 'status' | 'archived'>): {
  label: string
  tone: 'active' | 'dormant' | 'archived' | 'pending' | 'neutral'
} {
  if (hit.kind === 'chat') {
    if (hit.archived || hit.status === 'archived') {
      return { label: '已归档', tone: 'archived' }
    }
    if (hit.status === 'dormant') {
      return { label: '休眠', tone: 'dormant' }
    }
    return { label: '活跃', tone: 'active' }
  }
  if (hit.kind === 'task') {
    if (hit.status === 'pending_approval') {
      return { label: '待拍板', tone: 'pending' }
    }
    if (hit.status === 'working' || hit.status === 'queued') {
      return { label: '运行中', tone: 'active' }
    }
    if (hit.status === 'review') {
      return { label: '盲审中', tone: 'pending' }
    }
    if (hit.status === 'done') {
      return { label: '已完成', tone: 'archived' }
    }
    if (hit.status === 'failed') {
      return { label: '失败', tone: 'pending' }
    }
    return { label: hit.status || '任务', tone: 'neutral' }
  }
  return hit.status === 'mr'
    ? { label: 'MR', tone: 'active' }
    : { label: '评测', tone: 'pending' }
}

const GROUP_LABELS: Record<'chat' | 'task' | 'link', string> = {
  chat: '会话',
  task: '任务',
  link: 'MR / 评测链接',
}

export function groupQuickSearchHits(hits: readonly QuickSearchHit[]): QuickSearchGroup[] {
  const buckets: Record<'chat' | 'task' | 'link', QuickSearchHit[]> = {
    chat: [],
    task: [],
    link: [],
  }
  for (const hit of hits) {
    if (hit.kind === 'chat' || hit.kind === 'task' || hit.kind === 'link') {
      buckets[hit.kind].push(hit)
    }
  }
  const order: ('chat' | 'task' | 'link')[] = ['chat', 'task', 'link']
  return order
    .filter(kind => buckets[kind].length > 0)
    .map(kind => ({ kind, label: GROUP_LABELS[kind], rows: buckets[kind] }))
}
