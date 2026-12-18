import { computed, ref } from 'vue'
import type { AgentReport, Workspace, WorkspaceTask } from '@/types'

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

// Shared module-level cache so every workspace group in ChatSidebar shares one overview fetch.
const overviewLoaded = ref(false)
const overviewLoading = ref(false)
const pendingCards = ref<PendingApprovalCard[]>([])
const backgroundTasksRevision = ref<Record<string, number>>({})
let inflightFetch: Promise<void> | null = null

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
    const run = async () => {
      overviewLoading.value = true
      try {
        const res = await fetch('/api/workspaces/board-overview?done_per_workspace=1')
        if (!res.ok) return
        const data = await res.json() as {
          workspaces?: Workspace[]
          tasks?: WorkspaceTask[]
          reports?: AgentReport[]
        }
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
      } catch {
        // Best-effort sidebar projection; do not interrupt Chat usage.
      } finally {
        overviewLoading.value = false
      }
    }
    const promise = run()
    inflightFetch = promise.finally(() => {
      if (inflightFetch === promise) inflightFetch = null
    })
    return inflightFetch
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
    options: { dryRun?: boolean; olderThanHours?: number } = {},
  ): Promise<{ matched_count: number; closed_count: number } | null> {
    try {
      const res = await fetch('/api/workspaces/tasks/bulk-cleanup-review', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          workspace_id: workspaceId,
          older_than_hours: options.olderThanHours ?? 72,
          include_readonly: true,
          include_merged: true,
          dry_run: Boolean(options.dryRun),
        }),
      })
      if (!res.ok) return null
      const data = await res.json() as { matched_count: number; closed_count: number }
      if (!options.dryRun && data.closed_count > 0) {
        await fetchPendingApprovals(true)
      }
      return data
    } catch {
      return null
    }
  }

  return {
    pendingCards,
    byWorkspaceId,
    overviewLoading,
    fetchPendingApprovals,
    approveTask,
    rejectTask,
    bulkCleanupWorkspace,
  }
}
