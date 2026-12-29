import { computed, onMounted, onUnmounted, ref, watch, type Ref } from 'vue'
import { getActivePinia } from 'pinia'
import { useBackgroundTasksRevision, usePendingApprovals } from '@/composables/usePendingApprovals'
import {
  filterActiveAttemptReports,
  newestActiveReport,
} from '@/features/workspace/presentation/evidence'
import { useAppStore } from '@/stores/appStore'
import type { AgentReport, WorkspaceTask } from '@/types'
import { canMarkDoneTask } from '@/utils/taskAcceptance'
import {
  phaseToLegacyStatus,
  resolvePhaseAttention,
  resolvePhaseApproval,
} from '../presentation/childWorkPhase'
import { useChildWorkRevision } from './useChildWorkRevision'
import { formatTaskShortCode, type InspectedWorkspaceTaskTarget } from './workInspector'

export interface LinkedBackgroundTaskRaw {
  id: string
  workspace_id: string
  workspace_name?: string | null
  title: string
  status: string
  /** Live lifecycle phase from the unified child-work query. */
  phase?: string | null
  phase_reason?: string | null
  phase_reason_text?: string | null
  lifecycle_attention?: boolean
  pending_approval?: boolean
  worktree_branch?: string | null
  cwd?: string | null
  summary?: string
  updated_at?: string
  execution_control?: string | null
  subagent_id?: string | null
  session_id?: string | null
  session_status?: string | null
  review_cycle?: number
}

export interface DelegatedWorkspaceTaskCard extends InspectedWorkspaceTaskTarget {
  code: string
  /** Live lifecycle phase; the coarse board status is only a fallback. */
  phase: string | null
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
  subagentId: string | null
  reviewAttempts: number
  agentType: string | null
  model: string | null
  cleanSummary: string | null
  phase: string | null
  needsAttention: boolean
  status: string
  pendingApproval: boolean
}

const hydrationCache = new Map<string, HydratedTaskMeta>()

export function invalidateTaskHydration(taskId?: string | null): void {
  if (taskId) hydrationCache.delete(taskId)
  else hydrationCache.clear()
}

export function isSyntheticReviewerSession(sessionId: string | null | undefined): boolean {
  return Boolean(sessionId && sessionId.startsWith('subagent-reviewer:'))
}

export function extractReviewerSubagentId(sessionId: string | null | undefined): string | null {
  if (!sessionId || !sessionId.startsWith('subagent-reviewer:')) return null
  const suffix = sessionId.slice('subagent-reviewer:'.length).trim()
  return suffix && suffix !== 'error' ? suffix : null
}

export function deriveCleanSummary(
  task: WorkspaceTask,
  reports: readonly AgentReport[],
  fallbackSummary: string,
): string {
  if (task.status === 'failed' && task.failure_reason) {
    return task.failure_reason.replace(/\s+/g, ' ').trim().slice(0, 220)
  }
  if (task.manual_aborted_at) {
    if (task.manual_abort_reason) {
      return task.manual_abort_reason.replace(/\s+/g, ' ').trim().slice(0, 220)
    }
    const newest = newestActiveReport(reports)
    const abortText = (newest?.summary_zh || newest?.message_zh || newest?.message || '')
      .replace(/\s+/g, ' ')
      .trim()
    if (abortText) return abortText.slice(0, 220)
  }

  const progressText = task.latest_progress?.summary?.replace(/\s+/g, ' ').trim()
  if (progressText) return progressText.slice(0, 220)

  const activeReports = filterActiveAttemptReports(task, reports)
  const newest = newestActiveReport(activeReports)
  if (newest) {
    const text = (newest.summary_zh || newest.message_zh || newest.message || '')
      .replace(/\s+/g, ' ')
      .trim()
    if (text) return text.slice(0, 220)
  }
  if (!task.manual_aborted_at && fallbackSummary.includes('手动终止')) {
    return task.status === 'working' ? '正在隔离分支执行中…' : ''
  }
  return fallbackSummary.replace(/\s+/g, ' ').trim().slice(0, 220)
}

function compactModelName(agentType: string | null, model: string | null): string {
  if (model) {
    return model
      .replace(/^claude-/, '')
      .replace(/_reasoning_high$/, '-high')
      .replace(/_reasoning_max$/, '-max')
      .slice(0, 20)
  }
  return agentType || 'Agent'
}

export function describeTaskPipeline(
  status: string,
  pendingApproval: boolean,
  needsAttention: boolean,
  inReviewStage: boolean,
  reviewAttempts: number,
  agentType: string | null,
  model: string | null,
): { stageLabel: string; actorLabel: string } {
  const actor = compactModelName(agentType, model)
  if (pendingApproval && !needsAttention) {
    return {
      stageLabel: '3/3 等你验收',
      actorLabel: '盲审已通过 · 由你决定是否通过',
    }
  }
  if (status === 'failed' || needsAttention) {
    return {
      stageLabel: '需你介入',
      actorLabel: `${actor} · 点击查看原因或纠偏/重试`,
    }
  }
  if (status === 'review' || inReviewStage) {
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
  if (status === 'queued') {
    return {
      stageLabel: '排队待跑',
      actorLabel: '等待调度器分配会话 · 点击可终止',
    }
  }
  if (status === 'todo') {
    return {
      stageLabel: '待启动',
      actorLabel: '已暂停或未启动 · 点击可启动',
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

export function extractBackgroundTasksPayload(data: unknown): LinkedBackgroundTaskRaw[] {
  if (Array.isArray(data)) return data as LinkedBackgroundTaskRaw[]
  if (data && typeof data === 'object' && Array.isArray((data as { tasks?: unknown }).tasks)) {
    return (data as { tasks: LinkedBackgroundTaskRaw[] }).tasks
  }
  return []
}

export function resolveTaskPendingApproval(
  task: WorkspaceTask & { lifecycle?: { attention?: boolean; phase?: string } },
  latestReport: AgentReport | null,
  latestReview: AgentReport | null,
): boolean {
  if (task.lifecycle?.phase) {
    return task.lifecycle.phase === 'awaiting_acceptance'
  }
  return canMarkDoneTask(task, latestReport, latestReview)
}

export function resolveTaskNeedsAttention(
  task: WorkspaceTask & { lifecycle?: { attention?: boolean; phase?: string } },
  latestReview: AgentReport | null,
): boolean {
  if (task.status === 'failed') return true
  const phase = task.lifecycle?.phase
  if (phase) {
    return resolvePhaseAttention(phase)
  }
  if (task.status === 'done' || task.status === 'todo') return false
  if (task.latest_progress?.state === 'needs_input' || task.latest_progress?.state === 'blocked') {
    return true
  }
  if (
    task.status === 'review' &&
    !task.review_skipped_at &&
    !task.human_acceptance_requested_at &&
    (latestReview?.state === 'review_failed' || latestReview?.state === 'review_needs_input')
  ) {
    return true
  }
  return Boolean(task.lifecycle?.attention)
}

async function hydrateLinkedTask(
  raw: LinkedBackgroundTaskRaw,
  signal?: AbortSignal,
): Promise<HydratedTaskMeta | null> {
  const cacheKey = `${raw.id}:${raw.updated_at || raw.status}:${raw.summary || ''}`
  const cached = hydrationCache.get(raw.id)
  if (cached && cached.cacheKey === cacheKey) {
    return cached
  }
  try {
    const res = await fetch(
      `/api/workspaces/tasks/${encodeURIComponent(raw.id)}/status?reports_limit=6`,
      { credentials: 'same-origin', signal },
    )
    if (!res.ok) return null
    const payload = (await res.json()) as {
      task?: WorkspaceTask & { lifecycle?: { attention?: boolean; phase?: string } }
      reports?: AgentReport[]
      latest_report?: AgentReport | null
      latest_review?: AgentReport | null
    }
    const task = payload.task
    if (!task) return null
    const reports = Array.isArray(payload.reports) ? payload.reports : []
    const latestReport = payload.latest_report ?? newestActiveReport(reports)
    const latestReview =
      payload.latest_review ??
      newestActiveReport(reports.filter(r => r.state.startsWith('review_')))
    const executionControl = task.execution_control || raw.execution_control || 'workspace'
    const needsAttention = resolveTaskNeedsAttention(task, latestReview)
    const pendingApproval = resolveTaskPendingApproval(task, latestReport, latestReview)

    const meta: HydratedTaskMeta = {
      cacheKey,
      executionControl,
      sessionId: task.session_id || null,
      reviewSessionId: task.review_session_id || null,
      subagentId: task.subagent_id || null,
      reviewAttempts: task.review_attempts || 0,
      agentType: task.agent_type || null,
      model: task.model || null,
      cleanSummary: deriveCleanSummary(task, reports, raw.summary || ''),
      phase: task.lifecycle?.phase || null,
      needsAttention,
      status: task.status,
      pendingApproval,
    }
    hydrationCache.set(raw.id, meta)
    return meta
  } catch {
    return null
  }
}

export function statusBadgeForTask(
  status: string,
  pendingApproval: boolean,
  needsAttention: boolean,
  inReviewStage = false,
): { label: string; tone: DelegatedWorkspaceTaskCard['tone'] } {
  if (pendingApproval && !needsAttention) return { label: '等你验收', tone: 'review' }
  if (status === 'failed' || needsAttention) return { label: '需你介入', tone: 'attention' }
  if (status === 'review' || inReviewStage) return { label: '自动盲审中', tone: 'working' }
  if (status === 'working') return { label: 'Worker 执行中', tone: 'working' }
  if (status === 'queued') return { label: '排队待跑', tone: 'working' }
  if (status === 'todo') return { label: '已暂停/待启动', tone: 'done' }
  if (status === 'done') return { label: '已验收完成', tone: 'done' }
  return { label: status, tone: 'done' }
}

export function useTabDelegatedWork(tabId: Ref<string>, active?: Ref<boolean>) {
  const cards = ref<DelegatedWorkspaceTaskCard[]>([])
  const loading = ref(false)
  const revision = useBackgroundTasksRevision()
  const appStore = getActivePinia() ? useAppStore() : null

  const POLL_MS = 6000
  let timer: ReturnType<typeof setTimeout> | null = null
  let inFlightController: AbortController | null = null
  let fetchSeq = 0
  let disposed = false

  const pageVisible = ref(typeof document === 'undefined' || !document.hidden)
  const shouldPoll = computed(
    () =>
      Boolean(tabId.value) &&
      (active?.value ?? true) &&
      pageVisible.value &&
      (!appStore || appStore.mode === 'terminal'),
  )

  function clearTimer() {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
  }

  function abortInFlight() {
    if (inFlightController) {
      inFlightController.abort()
      inFlightController = null
    }
  }

  function scheduleNext() {
    clearTimer()
    if (disposed || !shouldPoll.value) return
    timer = setTimeout(() => {
      timer = null
      void refresh().finally(() => {
        if (!disposed && shouldPoll.value) scheduleNext()
      })
    }, POLL_MS)
  }

  async function refresh() {
    const id = tabId.value
    if (!id || disposed) {
      cards.value = []
      return
    }
    abortInFlight()
    const controller = new AbortController()
    inFlightController = controller
    const seq = ++fetchSeq
    loading.value = true
    try {
      const res = await fetch(`/api/tabs/${encodeURIComponent(id)}/background-tasks`, {
        credentials: 'same-origin',
        signal: controller.signal,
      })
      if (!res.ok || seq !== fetchSeq || tabId.value !== id) return
      const data: unknown = await res.json()
      if (seq !== fetchSeq || tabId.value !== id) return
      const rawList = extractBackgroundTasksPayload(data)

      const hydratedList = await Promise.all(
        rawList.map(item =>
          item.execution_control === 'initiator'
            ? Promise.resolve(null)
            : hydrateLinkedTask(item, controller.signal),
        ),
      )
      if (seq !== fetchSeq || tabId.value !== id) return

      const nextCards: DelegatedWorkspaceTaskCard[] = []
      for (let i = 0; i < rawList.length; i += 1) {
        const raw = rawList[i]
        const hydrated = hydratedList[i]
        const executionControl =
          hydrated?.executionControl || raw.execution_control || 'workspace'
        if (executionControl === 'initiator') continue

        const effectiveStatus = hydrated?.status || raw.status
        // The list query's phase is authoritative (recomputed on every read);
        // hydration is a cached fallback for the metadata it adds.
        const phase = raw.phase || hydrated?.phase || null
        const phaseStatus = phaseToLegacyStatus(phase)
        const pendingApproval = phase
          ? resolvePhaseApproval(phase)
          : hydrated
            ? hydrated.pendingApproval
            : Boolean(raw.pending_approval)
        const needsAttention = phase
          ? resolvePhaseAttention(phase)
          : Boolean(hydrated?.needsAttention) || effectiveStatus === 'failed'
        const displayStatus = phaseStatus || effectiveStatus
        const hasRealReviewer =
          Boolean(hydrated?.reviewSessionId) &&
          !isSyntheticReviewerSession(hydrated?.reviewSessionId)
        const inReviewStage =
          displayStatus === 'review' || (displayStatus === 'working' && hasRealReviewer)
        const badge = statusBadgeForTask(
          displayStatus,
          pendingApproval,
          needsAttention,
          inReviewStage,
        )
        const pipeline = describeTaskPipeline(
          displayStatus,
          pendingApproval,
          needsAttention,
          inReviewStage,
          hydrated?.reviewAttempts || raw.review_cycle || 0,
          hydrated?.agentType || null,
          hydrated?.model || null,
        )

        nextCards.push({
          taskId: raw.id,
          workspaceId: raw.workspace_id,
          workspaceName: raw.workspace_name ?? null,
          title: raw.title,
          code: formatTaskShortCode(raw.id, raw.title),
          phase,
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
          subagentId: hydrated?.subagentId ?? null,
          originTabId: id,
          agentType: hydrated?.agentType ?? null,
          model: hydrated?.model ?? null,
          updatedAt: raw.updated_at || '',
          executionControl,
        })
      }
      cards.value = nextCards
    } catch {
      // Keep previous snapshot on transient errors or intentional abort.
    } finally {
      if (seq === fetchSeq) loading.value = false
    }
  }

  const activeTasks = computed(() =>
    cards.value.filter(c => c.status !== 'done' && c.status !== 'todo'),
  )
  const completedTasks = computed(() =>
    cards.value.filter(c => c.status === 'done' || c.status === 'todo'),
  )

  const workingCount = computed(
    () =>
      activeTasks.value.filter(
        c =>
          (c.status === 'working' || c.status === 'queued' || c.status === 'review') &&
          !c.pendingApproval &&
          !c.needsAttention,
      ).length,
  )
  const attentionCount = computed(
    () => activeTasks.value.filter(c => c.pendingApproval || c.needsAttention).length,
  )

  function onVisibilityChange() {
    pageVisible.value = typeof document === 'undefined' || !document.hidden
  }

  watch(tabId, () => {
    fetchSeq += 1
    abortInFlight()
    cards.value = []
    if (shouldPoll.value) {
      void refresh().finally(() => scheduleNext())
    }
  })

  watch(
    shouldPoll,
    poll => {
      if (poll) {
        void refresh().finally(() => scheduleNext())
      } else {
        fetchSeq += 1
        abortInFlight()
        clearTimer()
        if (active && !active.value) {
          cards.value = []
        }
      }
    },
    { immediate: true },
  )

  watch(
    () => (tabId.value ? revision.value[tabId.value] || 0 : 0),
    rev => {
      if (rev <= 0) return
      for (const c of cards.value) invalidateTaskHydration(c.taskId)
      if (!shouldPoll.value) return
      void refresh()
    },
  )

  // Live path: a child-work revision means the dispatched Task list changed
  // (queued → working → reviewing → awaiting_acceptance → done/failed), so
  // re-query now instead of waiting out POLL_MS.
  useChildWorkRevision(tabId, () => {
    if (!shouldPoll.value) return
    for (const c of cards.value) invalidateTaskHydration(c.taskId)
    void refresh()
  })

  onMounted(() => {
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange)
    }
  })

  onUnmounted(() => {
    disposed = true
    fetchSeq += 1
    abortInFlight()
    clearTimer()
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  })

  async function approve(taskId: string): Promise<boolean> {
    if (!getActivePinia()) return false
    const { approveTask } = usePendingApprovals()
    const ok = await approveTask(taskId)
    invalidateTaskHydration(taskId)
    await refresh()
    return ok
  }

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
