import { computed, onMounted, onUnmounted, ref, watch, type Ref } from 'vue'
import { getActivePinia } from 'pinia'
import { useBackgroundTasksRevision, usePendingApprovals } from '@/composables/usePendingApprovals'
import { filterActiveAttemptReports } from '@/features/workspace/presentation/evidence'
import type { AgentReport, WorkspaceTask } from '@/types'
import { formatTaskShortCode, type InspectedWorkspaceTaskTarget } from './workInspector'

export interface LinkedBackgroundTaskRaw {
  id: string
  workspace_id: string
  workspace_name?: string | null
  title: string
  status: string
  pending_approval?: boolean
  worktree_branch?: string | null
  cwd?: string | null
  summary?: string
  updated_at?: string
  execution_control?: string | null
}

export interface DelegatedWorkspaceTaskCard extends InspectedWorkspaceTaskTarget {
  code: string
  statusLabel: string
  stageLabel: string
  actorLabel: string
  tone: 'working' | 'review' | 'attention' | 'done'
  updatedAt: string
  executionControl: string
  needsAttention: boolean
}

interface HydratedTaskMeta {
  cacheKey: string
  executionControl: string
  sessionId: string | null
  reviewSessionId: string | null
  reviewAttempts: number
  agentType: string | null
  model: string | null
  cleanSummary: string | null
  needsAttention: boolean
  status: string
  pendingApproval: boolean
}

const hydrationCache = new Map<string, HydratedTaskMeta>()

function deriveCleanSummary(
  task: WorkspaceTask,
  reports: readonly AgentReport[],
  fallbackSummary: string,
): string {
  if (task.status === 'failed' && task.failure_reason) {
    return task.failure_reason.replace(/\s+/g, ' ').trim().slice(0, 220)
  }
  const progressText = task.latest_progress?.summary?.replace(/\s+/g, ' ').trim()
  if (progressText) return progressText.slice(0, 220)

  const activeReports = filterActiveAttemptReports(task, reports)
  for (let i = activeReports.length - 1; i >= 0; i -= 1) {
    const r = activeReports[i]
    const text = (r.summary_zh || r.message_zh || r.message || '').replace(/\s+/g, ' ').trim()
    if (text) return text.slice(0, 220)
  }
  if (!task.manual_aborted_at && fallbackSummary.includes('手动终止')) {
    return task.status === 'working' ? '正在隔离分支执行中…' : ''
  }
  return fallbackSummary.replace(/\s+/g, ' ').trim().slice(0, 220)
}

function compactModelName(agentType: string | null, model: string | null): string {
  if (model) {
    const shortModel = model
      .replace(/^claude-/, '')
      .replace(/_reasoning_high$/, '-high')
      .replace(/_reasoning_max$/, '-max')
      .slice(0, 20)
    return shortModel
  }
  return agentType || 'Agent'
}

export function describeTaskPipeline(
  status: string,
  pendingApproval: boolean,
  needsAttention: boolean,
  hasReviewer: boolean,
  reviewAttempts: number,
  agentType: string | null,
  model: string | null,
): { stageLabel: string; actorLabel: string } {
  const actor = compactModelName(agentType, model)
  if (pendingApproval) {
    return {
      stageLabel: '3/3 等你验收',
      actorLabel: '盲审已通过 · 由你决定是否通过',
    }
  }
  if (status === 'failed' || needsAttention) {
    return {
      stageLabel: '需你介入',
      actorLabel: `${actor} · 点击查看原因或重启/干预`,
    }
  }
  if (status === 'review' || (status === 'working' && hasReviewer)) {
    const round = Math.max(1, reviewAttempts || 1)
    return {
      stageLabel: `2/3 自动盲审 R${round}`,
      actorLabel: '独立 Reviewer 审查中 · 随时可干预',
    }
  }
  if (status === 'working') {
    return {
      stageLabel: '1/3 Worker 执行中',
      actorLabel: `${actor} 自动推进 · 点击可纠偏/终止`,
    }
  }
  if (status === 'queued' || status === 'todo') {
    return {
      stageLabel: '排队待跑',
      actorLabel: '等待调度器分配会话 · 点击可启动/终止',
    }
  }
  if (status === 'done') {
    return {
      stageLabel: '已验收完成',
      actorLabel: actor,
    }
  }
  return {
    stageLabel: status,
    actorLabel: actor,
  }
}

async function hydrateLinkedTask(raw: LinkedBackgroundTaskRaw): Promise<HydratedTaskMeta | null> {
  const cacheKey = `${raw.id}:${raw.updated_at || raw.status}:${raw.summary || ''}`
  const cached = hydrationCache.get(raw.id)
  if (cached && cached.cacheKey === cacheKey) {
    return cached
  }
  try {
    const res = await fetch(
      `/api/workspaces/tasks/${encodeURIComponent(raw.id)}/status?reports_limit=6`,
      { credentials: 'same-origin' },
    )
    if (!res.ok) return null
    const payload = (await res.json()) as {
      task?: WorkspaceTask & { lifecycle?: { attention?: boolean; phase?: string } }
      reports?: AgentReport[]
    }
    const task = payload.task
    if (!task) return null
    const reports = Array.isArray(payload.reports) ? payload.reports : []
    const executionControl = task.execution_control || raw.execution_control || 'workspace'
    const pendingApproval =
      task.status === 'review' &&
      Boolean(task.review_completed_at || task.human_acceptance_requested_at)
    const needsAttention =
      task.status === 'failed' ||
      Boolean(task.lifecycle?.attention) ||
      task.latest_progress?.state === 'needs_input' ||
      task.latest_progress?.state === 'blocked'

    const meta: HydratedTaskMeta = {
      cacheKey,
      executionControl,
      sessionId: task.session_id ?? null,
      reviewSessionId: task.review_session_id ?? null,
      reviewAttempts: task.review_attempts ?? 0,
      agentType: task.agent_type ?? null,
      model: task.model ?? null,
      cleanSummary: deriveCleanSummary(task, reports, raw.summary || ''),
      needsAttention,
      status: task.status,
      pendingApproval,
    }
    if (hydrationCache.size > 200) {
      const oldest = hydrationCache.keys().next().value
      if (oldest) hydrationCache.delete(oldest)
    }
    hydrationCache.set(raw.id, meta)
    return meta
  } catch {
    return cached ?? null
  }
}

export function statusBadgeForTask(
  status: string,
  pendingApproval: boolean,
  needsAttention: boolean,
  hasReviewer: boolean,
): { label: string; tone: 'working' | 'review' | 'attention' | 'done' } {
  if (pendingApproval) return { label: '待你验收', tone: 'review' }
  if (status === 'failed') return { label: '执行失败', tone: 'attention' }
  if (needsAttention) return { label: '需你介入', tone: 'attention' }
  if (status === 'review' || (status === 'working' && hasReviewer)) {
    return { label: '盲审中', tone: 'review' }
  }
  if (status === 'working') return { label: '运行中', tone: 'working' }
  if (status === 'queued') return { label: '排队中', tone: 'working' }
  if (status === 'todo') return { label: '待启动', tone: 'working' }
  if (status === 'done') return { label: '已完成', tone: 'done' }
  return { label: status, tone: 'working' }
}

const POLL_MS = 6_000

export function useTabDelegatedWork(tabId: Ref<string>, active?: Ref<boolean | undefined>) {
  const cards = ref<DelegatedWorkspaceTaskCard[]>([])
  const loading = ref(false)
  const revision = useBackgroundTasksRevision()
  let timer: ReturnType<typeof setInterval> | null = null
  let fetchSeq = 0

  async function refresh() {
    const id = tabId.value
    if (!id) {
      cards.value = []
      return
    }
    const seq = ++fetchSeq
    loading.value = true
    try {
      const res = await fetch(`/api/tabs/${encodeURIComponent(id)}/background-tasks`, {
        credentials: 'same-origin',
      })
      if (!res.ok) return
      const data = (await res.json()) as LinkedBackgroundTaskRaw[]
      if (!Array.isArray(data) || seq !== fetchSeq) return

      const hydratedList = await Promise.all(data.map(item => hydrateLinkedTask(item)))
      if (seq !== fetchSeq) return

      const nextCards: DelegatedWorkspaceTaskCard[] = []
      for (let i = 0; i < data.length; i += 1) {
        const raw = data[i]
        const hydrated = hydratedList[i]
        const executionControl = hydrated?.executionControl || raw.execution_control || 'workspace'
        // Exclude chat-local initiator bookkeeping rows: they have no background worker.
        if (executionControl === 'initiator') continue

        const effectiveStatus = hydrated?.status || raw.status
        const pendingApproval = hydrated?.pendingApproval ?? Boolean(raw.pending_approval)
        const needsAttention = hydrated?.needsAttention ?? effectiveStatus === 'failed'
        const hasReviewer = Boolean(hydrated?.reviewSessionId)
        const badge = statusBadgeForTask(
          effectiveStatus,
          pendingApproval,
          needsAttention,
          hasReviewer,
        )
        const pipeline = describeTaskPipeline(
          effectiveStatus,
          pendingApproval,
          needsAttention,
          hasReviewer,
          hydrated?.reviewAttempts ?? 0,
          hydrated?.agentType ?? null,
          hydrated?.model ?? null,
        )

        nextCards.push({
          taskId: raw.id,
          workspaceId: raw.workspace_id,
          workspaceName: raw.workspace_name ?? null,
          title: raw.title,
          code: formatTaskShortCode(raw.id, raw.title),
          status: effectiveStatus,
          statusLabel: badge.label,
          stageLabel: pipeline.stageLabel,
          actorLabel: pipeline.actorLabel,
          tone: badge.tone,
          pendingApproval,
          needsAttention,
          worktreeBranch: raw.worktree_branch ?? null,
          cwd: raw.cwd ?? null,
          summary: hydrated?.cleanSummary ?? raw.summary ?? '',
          sessionId: hydrated?.sessionId ?? null,
          reviewSessionId: hydrated?.reviewSessionId ?? null,
          agentType: hydrated?.agentType ?? null,
          model: hydrated?.model ?? null,
          updatedAt: raw.updated_at || '',
          executionControl,
        })
      }
      cards.value = nextCards
    } catch {
      // Non-critical chrome enhancement; keep previous snapshot on transient errors.
    } finally {
      if (seq === fetchSeq) loading.value = false
    }
  }

  const activeTasks = computed(() => cards.value.filter(c => c.status !== 'done'))
  const completedTasks = computed(() => cards.value.filter(c => c.status === 'done'))

  const workingCount = computed(
    () => activeTasks.value.filter(c => c.status === 'working' || c.status === 'queued').length,
  )
  const attentionCount = computed(
    () =>
      activeTasks.value.filter(c => c.pendingApproval || c.needsAttention || c.status === 'review')
        .length,
  )

  function syncPolling() {
    const shouldPoll = Boolean(tabId.value) && (active?.value ?? true)
    if (shouldPoll && timer === null) {
      void refresh()
      timer = setInterval(() => {
        if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
        void refresh()
      }, POLL_MS)
    } else if (!shouldPoll && timer !== null) {
      clearInterval(timer)
      timer = null
    }
  }

  async function approve(taskId: string): Promise<boolean> {
    if (!getActivePinia()) return false
    const { approveTask } = usePendingApprovals()
    const ok = await approveTask(taskId)
    hydrationCache.delete(taskId)
    await refresh()
    return ok
  }

  watch([tabId, () => active?.value], syncPolling, { immediate: true })
  watch(
    () => (tabId.value ? revision.value[tabId.value] || 0 : 0),
    () => {
      hydrationCache.clear()
      void refresh()
    },
  )

  onMounted(syncPolling)
  onUnmounted(() => {
    if (timer !== null) {
      clearInterval(timer)
      timer = null
    }
  })

  return {
    cards,
    activeTasks,
    completedTasks,
    workingCount,
    attentionCount,
    loading,
    refresh,
    approve,
  }
}
