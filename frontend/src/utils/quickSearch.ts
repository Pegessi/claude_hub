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
  source_title?: string | null
  link_ref?: string | null
  repo?: string | null
  mr_iid?: string | null
  mr_state?: string | null
  mr_ci_status?: string | null
  context_snippet?: string | null
  related_sources_count?: number
  updated_at?: string | null
  match_tier?: number
  match_reason?: 'direct' | 'context' | 'source_title' | string
}

export interface QuickSearchGroup {
  kind: 'chat' | 'task' | 'link'
  label: string
  rows: QuickSearchHit[]
}

export interface HighlightSegment {
  text: string
  match: boolean
}

export interface QuickSearchBadge {
  label: string
  tone: 'active' | 'dormant' | 'archived' | 'pending' | 'merged' | 'neutral'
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

export function quickSearchMrStateBadge(mrState?: string | null): QuickSearchBadge | null {
  const norm = (mrState || '').trim().toLowerCase()
  if (!norm || norm === 'unknown') return null
  if (norm === 'open' || norm === 'opened') {
    return { label: 'Open', tone: 'active' }
  }
  if (norm === 'merged') {
    return { label: 'Merged', tone: 'merged' }
  }
  if (norm === 'closed') {
    return { label: 'Closed', tone: 'archived' }
  }
  return { label: mrState!.trim(), tone: 'neutral' }
}

export function quickSearchMatchReasonLabel(reason?: string | null): string | null {
  if (reason === 'direct') return '链接/标题命中'
  if (reason === 'context') return '上下文命中'
  if (reason === 'source_title') return '来源标题命中'
  return null
}

const LEADING_LIST_MARKER_RE = /^(?:[-*+•]|\d+[.)])\s+/

function stripListMarker(value: string): string {
  return value.trim().replace(LEADING_LIST_MARKER_RE, '').trim()
}

/** Return non-duplicate local context text for a link hit (empty when identical to title/source). */
export function quickSearchLinkContextSnippet(
  hit: Pick<QuickSearchHit, 'title' | 'context_snippet' | 'snippet' | 'source_title'>,
): string {
  const titleNorm = stripListMarker(hit.title || '')
  const sourceNorm = stripListMarker(hit.source_title || '')
  const primaryRaw = (hit.context_snippet || '').trim()
  const primaryNorm = stripListMarker(primaryRaw)
  if (primaryNorm && primaryNorm !== titleNorm && primaryNorm !== sourceNorm) {
    return primaryRaw
  }
  const fallbackRaw = (hit.snippet || '').trim()
  const fallbackNorm = stripListMarker(fallbackRaw)
  if (fallbackNorm && fallbackNorm !== titleNorm && fallbackNorm !== sourceNorm) {
    return fallbackRaw
  }
  return ''
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/** Split text into XSS-safe highlight segments matching the full query or any whitespace token. */
export function splitHighlightSegments(text: string, query: string): HighlightSegment[] {
  if (!text) return []
  const trimmed = (query || '').trim()
  if (!trimmed) return [{ text, match: false }]

  const rawTokens = trimmed.split(/\s+/).filter(Boolean)
  const candidates = rawTokens.length > 1 ? [trimmed, ...rawTokens] : rawTokens
  const uniqueTokens = Array.from(
    new Set(candidates.map(tok => tok.toLowerCase())),
  ).sort((a, b) => b.length - a.length)
  if (uniqueTokens.length === 0) return [{ text, match: false }]

  const pattern = new RegExp(uniqueTokens.map(escapeRegExp).join('|'), 'gi')
  const segments: HighlightSegment[] = []
  let lastIndex = 0
  for (const match of text.matchAll(pattern)) {
    const start = match.index ?? 0
    const matchedText = match[0]
    if (!matchedText) continue
    if (start > lastIndex) {
      segments.push({ text: text.slice(lastIndex, start), match: false })
    }
    segments.push({ text: matchedText, match: true })
    lastIndex = start + matchedText.length
  }
  if (lastIndex < text.length) {
    segments.push({ text: text.slice(lastIndex), match: false })
  }
  return segments.length > 0 ? segments : [{ text, match: false }]
}

/** Compact URL preview for secondary hint lines (keeps full URL for tooltips and clipboard). */
export function formatCompactUrl(url?: string | null, maxLen = 76): string {
  const clean = (url || '').trim().replace(/^https?:\/\//i, '').replace(/\/+$/, '')
  if (!clean || clean.length <= maxLen) return clean
  const tailLen = Math.min(28, Math.floor(maxLen * 0.42))
  const headLen = Math.max(12, maxLen - tailLen - 1)
  return `${clean.slice(0, headLen)}…${clean.slice(-tailLen)}`
}

/** Format an ISO timestamp as a compact relative label for search result metadata. */
export function formatSearchUpdatedAt(iso?: string | null, nowMs: number = Date.now()): string {
  if (!iso) return ''
  const parsedMs = Date.parse(iso)
  if (Number.isNaN(parsedMs)) return ''
  const diffSeconds = Math.max(0, Math.floor((nowMs - parsedMs) / 1000))
  if (diffSeconds < 60) return '刚刚'
  if (diffSeconds < 3600) return `${Math.floor(diffSeconds / 60)}m`
  if (diffSeconds < 86400) return `${Math.floor(diffSeconds / 3600)}h`
  if (diffSeconds < 86400 * 14) return `${Math.floor(diffSeconds / 86400)}d`
  const dt = new Date(parsedMs)
  const nowDt = new Date(nowMs)
  const month = String(dt.getMonth() + 1).padStart(2, '0')
  const day = String(dt.getDate()).padStart(2, '0')
  if (dt.getFullYear() === nowDt.getFullYear()) {
    return `${month}-${day}`
  }
  return `${dt.getFullYear()}-${month}-${day}`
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
