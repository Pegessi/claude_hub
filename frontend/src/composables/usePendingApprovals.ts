import { computed, ref } from 'vue'
import type { AgentReport, NotificationType, Workspace, WorkspaceTask } from '@/types'

export interface PendingApprovalCard {
  id: string
  workspaceId: string
  workspaceName: string
  title: string
  repoBranchLabel: string
  changedSummary: string
  reviewVerdictTone: 'passed' | 'attention' | 'reviewing'
  reviewVerdictLabel: string
  reviewSummary: string
  linkUrl: string | null
  linkLabel: string | null
  updatedAt: string
}

export interface BulkCleanupReviewItem {
  id: string
  workspace_id: string
  title: string
  reason: string
}

export interface BulkCleanupReviewResult {
  ok: boolean
  dry_run: boolean
  matched_count: number
  closed_count: number
  items?: BulkCleanupReviewItem[]
  status?: number
  errorReason?: 'timeout' | 'http_error' | 'network_error'
  errorMessage?: string
}

export interface BulkCleanupNotificationSpec {
  type: NotificationType
  message: string
  autoDismissMs: number
}

export const BULK_CLEANUP_TIMEOUT_MS = 30_000
export const PENDING_APPROVALS_STALE_MS = 30_000
export const PENDING_APPROVALS_TIMEOUT_MS = 15_000

const MR_URL_RE = /https?:\/\/[^\s<>()[\]"']+\/(?:merge_requests|pull)\/(\d+)[^\s<>()[\]"']*/i
const ARENA_URL_RE = /https?:\/\/[^\s<>()[\]"']*(?:arena|evals?|evaluation|insight)[^\s<>()[\]"']*/i

function extractPrimaryLink(texts: (string | null | undefined)[]): { url: string | null; label: string | null } {
  for (const raw of texts) {
    if (!raw) continue
    const mr = raw.match(MR_URL_RE)
    if (mr) {
      const cleaned = mr[0].replace(/[.,;:!?)'"`>]+$/, '')
      return { url: cleaned, label: `MR !${mr[1]}` }
    }
  }
  for (const raw of texts) {
    if (!raw) continue
    const arena = raw.match(ARENA_URL_RE)
    if (arena) {
      const cleaned = arena[0].replace(/[.,;:!?)'"`>]+$/, '')
      return { url: cleaned, label: 'Arena / 评测' }
    }
  }
  return { url: null, label: null }
}

function branchOrRepoName(task: WorkspaceTask, ws?: Workspace): string {
  const anyTask = task as WorkspaceTask & { worktree_branch?: string | null; worktree_path?: string | null; cwd?: string | null }
  if (anyTask.worktree_branch) return anyTask.worktree_branch
  const dir = anyTask.worktree_path || anyTask.cwd || ws?.path || ''
  const seg = dir.replace(/\/+$/, '').split('/').pop()
  return seg || ws?.name || 'repo'
}

export function buildBulkCleanupNotification(
  result: BulkCleanupReviewResult | null | undefined,
  surface: 'sidebar' | 'header' = 'sidebar',
): BulkCleanupNotificationSpec {
  if (!result || !result.ok) {
    if (result?.errorReason === 'timeout') {
      return {
        type: 'warning',
        message: '清理请求超时，后台可能仍在处理，已刷新待拍板列表',
        autoDismissMs: 5000,
      }
    }
    const detail = result?.errorMessage ? `（${result.errorMessage}）` : ''
    return {
      type: 'error',
      message: `清理历史评审单失败${detail}，已刷新待拍板列表`,
      autoDismissMs: 5000,
    }
  }

  if (result.closed_count > 0) {
    return {
      type: 'success',
      message: surface === 'header'
        ? `已归档 ${result.closed_count} 单历史 / 已合入 / 只读评审单`
        : `已清理 ${result.closed_count} 单历史/已合入/只读评审单`,
      autoDismissMs: 4000,
    }
  }

  return {
    type: 'info',
    message: surface === 'header'
      ? '当前没有符合条件的可清理历史评审单'
      : '暂无可自动清理的超期 / 已合入 / 只读评审单',
    autoDismissMs: 3000,
  }
}

// Shared module-level cache so every workspace group in ChatSidebar shares one overview fetch.
const overviewLoaded = ref(false)
const overviewLoading = ref(false)
const lastFetchedAt = ref(0)
const pendingCards = ref<PendingApprovalCard[]>([])
const backgroundTasksRevision = ref<Record<string, number>>({})
let inflightFetch: Promise<void> | null = null
let fetchGeneration = 0
const inflightCleanupByWorkspace = new Map<string, Promise<BulkCleanupReviewResult>>()

export function resetPendingApprovalsStateForTest() {
  overviewLoaded.value = false
  overviewLoading.value = false
  lastFetchedAt.value = 0
  pendingCards.value = []
  backgroundTasksRevision.value = {}
  inflightFetch = null
  fetchGeneration = 0
  inflightCleanupByWorkspace.clear()
}

export function bumpBackgroundTasksRevision(tabId: string) {
  backgroundTasksRevision.value = {
    ...backgroundTasksRevision.value,
    [tabId]: (backgroundTasksRevision.value[tabId] || 0) + 1,
  }
}

export function useBackgroundTasksRevision() {
  return backgroundTasksRevision
}

export function usePendingApprovals() {
  async function fetchPendingApprovals(force = false): Promise<void> {
    if (typeof fetch !== 'function') return
    if (inflightFetch && !force) return inflightFetch
    if (overviewLoaded.value && !force) return
    const gen = ++fetchGeneration
    const run = async () => {
      overviewLoading.value = true
      // The overview must never outlive a hung gateway: a stale `overviewLoading` keeps the
      // sidebar spinner up forever and pins `inflightFetch`, so every later refresh is a no-op.
      const controller = typeof AbortController === 'function' ? new AbortController() : null
      const timer = controller
        ? setTimeout(() => controller.abort(), PENDING_APPROVALS_TIMEOUT_MS)
        : null
      try {
        const res = await fetch(
          '/api/workspaces/board-overview?done_per_workspace=1',
          controller ? { signal: controller.signal } : undefined,
        )
        if (!res.ok || gen !== fetchGeneration) return
        const data = await res.json() as {
          workspaces?: Workspace[]
          tasks?: WorkspaceTask[]
          reports?: AgentReport[]
        }
        if (gen !== fetchGeneration) return
        const wsById = new Map<string, Workspace>()
        for (const ws of data.workspaces || []) {
          wsById.set(ws.id, ws)
        }
        const latestReportByTask = new Map<string, AgentReport>()
        for (const rep of data.reports || []) {
          if (rep.task_id) latestReportByTask.set(rep.task_id, rep)
        }
        const cards: PendingApprovalCard[] = []
        for (const task of data.tasks || []) {
          if (task.status !== 'review') continue
          const ws = wsById.get(task.workspace_id)
          const rep = latestReportByTask.get(task.id)
          const changedFiles = rep?.changed_files || []
          const changedSummary = changedFiles.length > 0
            ? `${changedFiles.length} 个文件`
            : (task.review_attempts > 0 ? '无代码变更' : '待核验')
          let reviewVerdictTone: 'passed' | 'attention' | 'reviewing' = 'reviewing'
          let reviewVerdictLabel = '盲审中'
          if (rep?.state === 'review_passed' || task.human_acceptance_requested_at) {
            reviewVerdictTone = 'passed'
            reviewVerdictLabel = '✓ 盲审通过'
          } else if (rep?.state === 'review_failed' || rep?.state === 'review_needs_input' || rep?.state === 'needs_input') {
            reviewVerdictTone = 'attention'
            reviewVerdictLabel = '⚠ 需关注'
          } else if (task.review_completed_at) {
            reviewVerdictTone = 'passed'
            reviewVerdictLabel = '✓ 待拍板'
          }
          const rawSummary = rep?.summary_zh || rep?.message_zh || rep?.message || task.latest_progress?.summary || ''
          const cleanSummary = rawSummary.replace(/\s+/g, ' ').trim().slice(0, 90)
          const link = extractPrimaryLink([
            rep?.message,
            rep?.message_zh,
            ...(rep?.artifact_refs || []),
            task.latest_progress?.summary,
            task.prompt,
          ])
          cards.push({
            id: task.id,
            workspaceId: task.workspace_id,
            workspaceName: ws?.name || '',
            title: task.title,
            repoBranchLabel: branchOrRepoName(task, ws),
            changedSummary,
            reviewVerdictTone,
            reviewVerdictLabel,
            reviewSummary: cleanSummary || task.title,
            linkUrl: link.url,
            linkLabel: link.label,
            updatedAt: task.updated_at,
          })
        }
        cards.sort((a, b) => Date.parse(b.updatedAt) - Date.parse(a.updatedAt))
        pendingCards.value = cards
        overviewLoaded.value = true
        lastFetchedAt.value = Date.now()
      } catch {
        // Best-effort sidebar projection; do not interrupt Chat usage.
      } finally {
        if (timer !== null) clearTimeout(timer)
        if (gen === fetchGeneration) {
          overviewLoading.value = false
        }
      }
    }
    const promise = run()
    // Track the wrapped promise, not `promise`: comparing `inflightFetch === promise` can never
    // match after `.finally()` returns a new promise, which would pin a failed first fetch forever.
    const tracked: Promise<void> = promise.finally(() => {
      if (inflightFetch === tracked) inflightFetch = null
    })
    inflightFetch = tracked
    return tracked
  }

  async function refreshPendingApprovalsIfStale(maxAgeMs = PENDING_APPROVALS_STALE_MS): Promise<void> {
    // `focus` and `visibilitychange` fire back-to-back when a tab regains attention; both land here
    // before `lastFetchedAt` moves, so reuse the in-flight request instead of starting a second one.
    if (inflightFetch) return inflightFetch
    if (!overviewLoaded.value || Date.now() - lastFetchedAt.value >= maxAgeMs) {
      return fetchPendingApprovals(true)
    }
  }

  const byWorkspaceId = computed(() => {
    const map = new Map<string, PendingApprovalCard[]>()
    for (const card of pendingCards.value) {
      const list = map.get(card.workspaceId)
      if (list) list.push(card)
      else map.set(card.workspaceId, [card])
    }
    return map
  })

  async function approveTask(taskId: string): Promise<boolean> {
    try {
      const res = await fetch(`/api/workspaces/tasks/${encodeURIComponent(taskId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: 'done' }),
      })
      if (!res.ok) return false
      pendingCards.value = pendingCards.value.filter(card => card.id !== taskId)
      void fetch(`/api/workspaces/tasks/${encodeURIComponent(taskId)}/cleanup-session`, {
        method: 'POST',
      }).catch(() => undefined)
      return true
    } catch {
      return false
    }
  }

  async function rejectTask(taskId: string, reason: string): Promise<boolean> {
    try {
      const res = await fetch(`/api/workspaces/tasks/${encodeURIComponent(taskId)}/continue`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message: reason.trim() || '请根据评审意见继续修改并重新提交。' }),
      })
      if (!res.ok) return false
      pendingCards.value = pendingCards.value.filter(card => card.id !== taskId)
      return true
    } catch {
      return false
    }
  }

  async function bulkCleanupWorkspace(
    workspaceId: string | null,
    options: { dryRun?: boolean; olderThanHours?: number; timeoutMs?: number } = {},
  ): Promise<BulkCleanupReviewResult> {
    const dryRun = Boolean(options.dryRun)
    const cleanupKey = `${workspaceId ?? '__all__'}:${dryRun ? 'dry' : 'apply'}`
    const existing = inflightCleanupByWorkspace.get(cleanupKey)
    if (existing) return existing

    const run = async (): Promise<BulkCleanupReviewResult> => {
      const controller = new AbortController()
      let timedOut = false
      const timeoutMs = options.timeoutMs ?? BULK_CLEANUP_TIMEOUT_MS
      const timer = setTimeout(() => {
        timedOut = true
        controller.abort()
      }, timeoutMs)

      try {
        const res = await fetch('/api/workspaces/tasks/bulk-cleanup-review', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            workspace_id: workspaceId,
            older_than_hours: options.olderThanHours ?? 72,
            include_readonly: true,
            include_merged: true,
            dry_run: dryRun,
          }),
          signal: controller.signal,
        })
        if (!res.ok) {
          let detail = ''
          try {
            const errJson = await res.json() as { detail?: string }
            if (typeof errJson?.detail === 'string') detail = errJson.detail
          } catch {
            // Ignore non-JSON error body.
          }
          return {
            ok: false,
            dry_run: dryRun,
            matched_count: 0,
            closed_count: 0,
            status: res.status,
            errorReason: res.status === 408 || res.status === 504 ? 'timeout' : 'http_error',
            errorMessage: detail || `HTTP ${res.status}`,
          }
        }
        const data = await res.json() as {
          dry_run?: boolean
          matched_count?: number
          closed_count?: number
          items?: BulkCleanupReviewItem[]
        }
        return {
          ok: true,
          dry_run: Boolean(data.dry_run ?? dryRun),
          matched_count: Number(data.matched_count ?? 0),
          closed_count: Number(data.closed_count ?? 0),
          items: Array.isArray(data.items) ? data.items : [],
          status: res.status,
        }
      } catch (err) {
        const isTimeout = timedOut
          || (err instanceof Error && (
            err.name === 'AbortError'
            || err.name === 'TimeoutError'
            || /timed?\s*out/i.test(err.message)
          ))
        return {
          ok: false,
          dry_run: dryRun,
          matched_count: 0,
          closed_count: 0,
          errorReason: isTimeout ? 'timeout' : 'network_error',
          errorMessage: err instanceof Error ? err.message : String(err),
        }
      } finally {
        clearTimeout(timer)
        if (!dryRun) {
          // Deliberately not awaited: the cleanup already spent its budget, and a hung overview
          // request would otherwise keep the caller's spinner and toast waiting past the timeout.
          void fetchPendingApprovals(true)
        }
      }
    }

    const promise = run().finally(() => {
      if (inflightCleanupByWorkspace.get(cleanupKey) === promise) {
        inflightCleanupByWorkspace.delete(cleanupKey)
      }
    })
    inflightCleanupByWorkspace.set(cleanupKey, promise)
    return promise
  }

  return {
    pendingCards,
    byWorkspaceId,
    overviewLoading,
    lastFetchedAt,
    fetchPendingApprovals,
    refreshPendingApprovalsIfStale,
    approveTask,
    rejectTask,
    bulkCleanupWorkspace,
  }
}
