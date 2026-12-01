import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import type {
  AgentReport,
  FeedbackLesson,
  FeedbackLessonCreate,
  FeedbackSummaryRequest,
  FeedbackSummaryRun,
  ManagedSession,
  Workspace,
  WorkspaceBoard,
  WorkspaceCreate,
  WorkspaceTask,
  WorkspaceTaskCapabilities,
  WorkspaceTaskCapabilitiesStatus,
  WorkspaceTaskExecutionControl,
  WorkspaceTaskProgressState,
  WorkspaceUpdate,
} from '@/types'

import {
  applyBoardPayloadState,
  BOARD_TASKS_PAGE_SIZE,
  boardOlderRemainingCount,
  boardTasksLimitForPoll,
  loadedDoneTaskCount,
  isStaleBoardGeneration,
  nextBoardFetchGeneration,
  runBoardLoadMoreAttempt,
  shouldCoalesceBoardFetch,
} from '@/utils/boardPagination'
import { createStoreNotifications } from '../notifications'
import { createWorkspaceActions } from './actions'

const API_BASE = '/api'
const STORAGE_KEY_ACTIVE_WORKSPACE = 'claude_hub_active_workspace_id'

async function readError(response: Response): Promise<string> {
  try {
    const data = await response.json()
    return data.detail || response.statusText
  } catch {
    return response.statusText
  }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

export const useWorkspaceStore = defineStore('workspace', () => {
  const workspaces = ref<Workspace[]>([])
  const activeWorkspaceId = ref<string | null>(localStorage.getItem(STORAGE_KEY_ACTIVE_WORKSPACE))
  const pendingDeepLinkTaskId = ref<string | null>(null)
  function setPendingDeepLinkTask(taskId: string | null) {
    pendingDeepLinkTaskId.value = taskId
  }
  const board = ref<WorkspaceBoard | null>(null)
  const feedbackLessons = ref<FeedbackLesson[]>([])
  let feedbackRequestSequence = 0
  const taskCapabilities = ref<WorkspaceTaskCapabilities | null>(null)
  const taskCapabilitiesWorkspaceId = ref<string | null>(null)
  const taskCapabilitiesStatus = ref<WorkspaceTaskCapabilitiesStatus>('idle')
  const taskCapabilitiesError = ref<string | null>(null)
  let taskCapabilitiesGeneration = 0
  let taskCapabilitiesController: AbortController | null = null
  const visibleTaskCapabilities = computed(() =>
    taskCapabilitiesWorkspaceId.value === activeWorkspaceId.value ? taskCapabilities.value : null
  )
  const isLoading = ref(false)
  const {
    notifications,
    pushNotification,
    dismissNotification,
    notifyError,
    error,
  } = createStoreNotifications('ws', 10000)
  const boardFetches = new Map<string, Promise<void>>()
  const boardFetchControllers = new Map<string, AbortController>()
  const boardFetchGeneration = new Map<string, number>()
  const boardLoadMoreError = ref<string | null>(null)
  const boardLoadMoreLoading = ref(false)
  // Last board ETag per workspace + query signature. Sent back as If-None-Match so
  // an unchanged paginated board resolves to a bodyless 304.
  const boardETags = new Map<string, string>()
  // Full per-task report history, fetched on demand when a task detail panel is
  // opened. The board response only carries the latest report per task, so the
  // detail panel hydrates from here instead of the (trimmed) board payload.
  const taskReports = ref<Record<string, AgentReport[]>>({})
  const taskReportFetches = new Map<string, Promise<void>>()

  const activeWorkspace = computed(() =>
    workspaces.value.find(workspace => workspace.id === activeWorkspaceId.value) || null
  )
  const tasks = computed(() => board.value?.tasks || [])
  const boardTasksPagination = computed(() => board.value?.tasks_pagination ?? null)
  const boardOlderTasksRemaining = computed(() =>
    boardOlderRemainingCount(tasks.value, boardTasksPagination.value),
  )
  const sessions = computed(() => board.value?.sessions || [])
  const reports = computed(() => board.value?.reports || [])
  const activeFeedbackLessons = computed(() =>
    feedbackLessons.value.filter(lesson => lesson.status === 'active')
  )
  const workspaceAgents = computed(() =>
    sessions.value.filter(session => session.role === 'orchestrator' || session.role === 'worker')
  )
  const reviewerAgents = computed(() =>
    sessions.value.filter(session => session.role === 'reviewer' && !session.ephemeral)
  )
  const temporaryReviewers = computed(() =>
    sessions.value.filter(session => session.role === 'reviewer' && session.ephemeral)
  )
  const dispatcherAgent = computed(() =>
    sessions.value.find(session => session.role === 'dispatcher') || null
  )
  const residentAgent = computed(() =>
    sessions.value.find(session => session.role === 'resident') || null
  )
  const workspaceAgent = computed(() =>
    workspaceAgents.value[0] || null
  )

  function sessionForTask(task: WorkspaceTask): ManagedSession | null {
    if (!task.session_id) return null
    return sessions.value.find(session => session.id === task.session_id) || null
  }

  function reportsForTask(task: WorkspaceTask): AgentReport[] {
    return reports.value.filter(report => report.task_id === task.id)
  }

  function latestReportForTask(task: WorkspaceTask): AgentReport | null {
    const taskReports = reportsForTask(task)
    return taskReports.length > 0 ? taskReports[taskReports.length - 1] : null
  }

  // ---- On-demand full report history (detail panel) ----
  function reportsForTaskId(taskId: string): AgentReport[] {
    return taskReports.value[taskId] || []
  }

  function clearTaskReports(taskId?: string) {
    if (!taskId) {
      taskReports.value = {}
      return
    }
    if (taskId in taskReports.value) {
      const next = { ...taskReports.value }
      delete next[taskId]
      taskReports.value = next
    }
  }

  async function fetchWorkspaces() {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/workspaces`)
      if (!response.ok) throw new Error(await readError(response))
      workspaces.value = await response.json()
      if (
        activeWorkspaceId.value &&
        !workspaces.value.some(workspace => workspace.id === activeWorkspaceId.value)
      ) {
        activeWorkspaceId.value = null
        localStorage.removeItem(STORAGE_KEY_ACTIVE_WORKSPACE)
      }
      if (!activeWorkspaceId.value && workspaces.value.length > 0) {
        setActiveWorkspace(workspaces.value[0].id)
      }
      if (activeWorkspaceId.value) {
        await fetchBoard(activeWorkspaceId.value, { reset: true })
      }
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to fetch workspaces')
    } finally {
      isLoading.value = false
    }
  }

  function setActiveWorkspace(workspaceId: string) {
    if (activeWorkspaceId.value !== workspaceId) {
      feedbackRequestSequence += 1
      feedbackLessons.value = []
      taskCapabilitiesGeneration += 1
      taskCapabilitiesController?.abort()
      taskCapabilitiesController = null
      taskCapabilities.value = null
      taskCapabilitiesWorkspaceId.value = null
      taskCapabilitiesStatus.value = 'idle'
      taskCapabilitiesError.value = null
    }
    activeWorkspaceId.value = workspaceId
    localStorage.setItem(STORAGE_KEY_ACTIVE_WORKSPACE, workspaceId)
  }

  function boardEtagKey(workspaceId: string, query: string): string {
    return `${workspaceId}:${query}`
  }

  function beginBoardFetch(workspaceId: string, reset: boolean): {
    generation: number
    signal: AbortSignal
  } {
    if (reset) {
      boardFetchControllers.get(workspaceId)?.abort()
    }
    const generation = boardFetchGeneration.get(workspaceId) ?? 0
    const controller = new AbortController()
    boardFetchControllers.set(workspaceId, controller)
    return { generation, signal: controller.signal }
  }

  function isStaleBoardFetch(workspaceId: string, generation: number): boolean {
    return isStaleBoardGeneration(boardFetchGeneration.get(workspaceId), generation)
  }

  function buildBoardQuery(limit: number, cursor?: string | null): string {
    const params = new URLSearchParams({ tasks_limit: String(limit) })
    if (cursor) {
      params.set('tasks_cursor', cursor)
    }
    return params.toString()
  }

  function applyBoardPayload(
    workspaceId: string,
    payload: WorkspaceBoard,
    append: boolean,
    pollRefresh = false,
  ) {
    const next = applyBoardPayloadState(
      activeWorkspaceId.value,
      workspaceId,
      board.value,
      payload,
      append,
      pollRefresh,
    )
    if (next !== null) {
      board.value = next
    }
  }

  async function fetchBoard(
    workspaceId = activeWorkspaceId.value,
    options?: { reset?: boolean },
  ) {
    if (!workspaceId) return
    const reset = options?.reset ?? false
    const existing = boardFetches.get(workspaceId)
    if (shouldCoalesceBoardFetch(reset, existing !== undefined)) {
      return existing
    }

    if (reset) {
      boardFetchControllers.get(workspaceId)?.abort()
      boardFetchGeneration.set(
        workspaceId,
        nextBoardFetchGeneration(boardFetchGeneration.get(workspaceId), true),
      )
    }

    const request = (async () => {
      const loadedDone =
        board.value?.workspace.id === workspaceId
          ? loadedDoneTaskCount(board.value.tasks)
          : 0
      const limit = reset
        ? BOARD_TASKS_PAGE_SIZE
        : boardTasksLimitForPoll(loadedDone || BOARD_TASKS_PAGE_SIZE)
      const query = buildBoardQuery(limit)
      const { generation, signal } = beginBoardFetch(workspaceId, reset)

      const headers: Record<string, string> = {}
      const etagKey = boardEtagKey(workspaceId, query)
      const knownETag = boardETags.get(etagKey)
      if (knownETag && board.value?.workspace.id === workspaceId && !reset) {
        headers['If-None-Match'] = knownETag
      }

      const response = await fetch(`${API_BASE}/workspaces/${workspaceId}/board?${query}`, {
        headers,
        signal,
      })
      if (isStaleBoardFetch(workspaceId, generation)) {
        return
      }
      if (response.status === 304) {
        await fetchFeedbackLessons(workspaceId)
        return
      }
      if (!response.ok) throw new Error(await readError(response))
      const etag = response.headers.get('ETag')
      if (etag) boardETags.set(etagKey, etag)
      const payload = (await response.json()) as WorkspaceBoard
      if (isStaleBoardFetch(workspaceId, generation)) {
        return
      }
      applyBoardPayload(workspaceId, payload, false, !reset)
      boardLoadMoreError.value = null
      await resolvePendingDeepLinkTask(workspaceId, generation)
      await fetchFeedbackLessons(workspaceId)
    })()

    boardFetches.set(workspaceId, request)
    try {
      await request
    } catch (e) {
      if (e instanceof DOMException && e.name === 'AbortError') {
        return
      }
      notifyError(e instanceof Error ? e.message : 'Failed to fetch workspace board')
      throw e
    } finally {
      if (boardFetches.get(workspaceId) === request) {
        boardFetches.delete(workspaceId)
      }
    }
  }

  async function loadMoreBoardTasks(workspaceId = activeWorkspaceId.value) {
    if (!workspaceId || boardLoadMoreLoading.value) return
    const pagination = board.value?.tasks_pagination
    if (!pagination?.has_more || !pagination.next_cursor) {
      return
    }

    const generation = boardFetchGeneration.get(workspaceId) ?? 0
    const query = buildBoardQuery(BOARD_TASKS_PAGE_SIZE, pagination.next_cursor)
    const loadMoreState = {
      get loading() {
        return boardLoadMoreLoading.value
      },
      set loading(value: boolean) {
        boardLoadMoreLoading.value = value
      },
      get error() {
        return boardLoadMoreError.value
      },
      set error(value: string | null) {
        boardLoadMoreError.value = value
      },
    }

    await runBoardLoadMoreAttempt(
      loadMoreState,
      async () => {
        const response = await fetch(`${API_BASE}/workspaces/${workspaceId}/board?${query}`)
        if (isStaleBoardFetch(workspaceId, generation)) {
          return null
        }
        if (!response.ok) throw new Error(await readError(response))
        const payload = (await response.json()) as WorkspaceBoard
        if (isStaleBoardFetch(workspaceId, generation)) {
          return null
        }
        return payload
      },
      payload => {
        applyBoardPayload(workspaceId, payload, true)
      },
    )
  }

  async function resolvePendingDeepLinkTask(workspaceId: string, generation: number) {
    const targetId = pendingDeepLinkTaskId.value
    if (!targetId || activeWorkspaceId.value !== workspaceId) return
    if (tasks.value.some(task => task.id === targetId)) return

    try {
      const response = await fetch(`${API_BASE}/workspaces/tasks/${encodeURIComponent(targetId)}`)
      if (isStaleBoardFetch(workspaceId, generation) || activeWorkspaceId.value !== workspaceId) {
        return
      }
      if (response.ok) {
        const value: unknown = await response.json()
        if (
          isObject(value) &&
          value.id === targetId &&
          value.workspace_id === workspaceId &&
          board.value &&
          board.value.workspace.id === workspaceId
        ) {
          if (!board.value.tasks.some(task => task.id === targetId)) {
            board.value = {
              ...board.value,
              tasks: [...board.value.tasks, value as unknown as WorkspaceTask],
            }
          }
          return
        }
      }
    } catch {
      // Fall back to paging through older tasks when direct task lookup is unavailable.
    }

    let pages = 0
    while (
      pages < 20 &&
      pendingDeepLinkTaskId.value === targetId &&
      activeWorkspaceId.value === workspaceId &&
      !tasks.value.some(task => task.id === targetId) &&
      board.value?.tasks_pagination?.has_more &&
      board.value?.tasks_pagination?.next_cursor
    ) {
      pages += 1
      await loadMoreBoardTasks(workspaceId)
    }

    if (
      pendingDeepLinkTaskId.value === targetId &&
      activeWorkspaceId.value === workspaceId &&
      !tasks.value.some(task => task.id === targetId)
    ) {
      pendingDeepLinkTaskId.value = null
    }
  }

  async function fetchTaskReports(
    workspaceId = activeWorkspaceId.value,
    taskId?: string,
  ) {
    if (!workspaceId || !taskId) return
    const key = `${workspaceId}:${taskId}`
    const existing = taskReportFetches.get(key)
    if (existing) return existing

    const request = (async () => {
      const response = await fetch(
        `${API_BASE}/workspaces/${workspaceId}/tasks/${taskId}/reports`,
      )
      if (!response.ok) throw new Error(await readError(response))
      // Reassign (spread) so the keyed object is a new reference and Pinia
      // reactivity reliably re-derives selectedReports.
      taskReports.value = { ...taskReports.value, [taskId]: await response.json() }
    })()

    taskReportFetches.set(key, request)
    try {
      await request
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to fetch task reports')
      throw e
    } finally {
      taskReportFetches.delete(key)
    }
  }

  async function fetchFeedbackLessons(workspaceId = activeWorkspaceId.value) {
    if (!workspaceId) {
      feedbackLessons.value = []
      return
    }
    if (workspaceId !== activeWorkspaceId.value) return
    const sequence = ++feedbackRequestSequence
    const response = await fetch(`${API_BASE}/workspaces/${workspaceId}/lessons?limit=50`)
    if (!response.ok) throw new Error(await readError(response))
    const lessons = await response.json()
    if (workspaceId === activeWorkspaceId.value && sequence === feedbackRequestSequence) {
      feedbackLessons.value = lessons
    }
  }

  async function createFeedbackLesson(payload: FeedbackLessonCreate) {
    if (!activeWorkspaceId.value) return
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/workspaces/${activeWorkspaceId.value}/lessons`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      if (!response.ok) throw new Error(await readError(response))
      await fetchFeedbackLessons()
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to create lesson')
      throw e
    } finally {
      isLoading.value = false
    }
  }

  async function deleteFeedbackLesson(lessonId: string) {
    if (!activeWorkspaceId.value) return
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/workspaces/${activeWorkspaceId.value}/lessons/${encodeURIComponent(lessonId)}`, {
        method: 'DELETE',
      })
      if (!response.ok) throw new Error(await readError(response))
      await fetchFeedbackLessons()
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to delete lesson')
      throw e
    } finally {
      isLoading.value = false
    }
  }

  async function summarizeFeedbackLessons(
    payload: FeedbackSummaryRequest = {}
  ): Promise<FeedbackSummaryRun | undefined> {
    if (!activeWorkspaceId.value) return
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/workspaces/${activeWorkspaceId.value}/lessons/summarize`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      if (!response.ok) throw new Error(await readError(response))
      const run = await response.json() as FeedbackSummaryRun
      await fetchBoard()
      await fetchFeedbackLessons()
      return run
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to summarize lessons')
      throw e
    } finally {
      isLoading.value = false
    }
  }

  async function createWorkspace(payload: WorkspaceCreate) {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/workspaces`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      if (!response.ok) throw new Error(await readError(response))
      const workspace: Workspace = await response.json()
      workspaces.value.push(workspace)
      setActiveWorkspace(workspace.id)
      await fetchBoard(workspace.id, { reset: true })
      return workspace
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to create workspace')
    } finally {
      isLoading.value = false
    }
  }

  async function updateWorkspace(workspaceId: string, payload: WorkspaceUpdate) {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/workspaces/${workspaceId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      if (!response.ok) throw new Error(await readError(response))
      const workspace: Workspace = await response.json()
      const index = workspaces.value.findIndex(item => item.id === workspaceId)
      if (index >= 0) {
        workspaces.value[index] = workspace
      } else {
        workspaces.value.push(workspace)
      }
      if (board.value && board.value.workspace.id === workspaceId) {
        board.value = { ...board.value, workspace }
      }
      return workspace
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to update workspace')
    } finally {
      isLoading.value = false
    }
  }

  async function runResidentNow(workspaceId: string) {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/workspaces/${workspaceId}/resident/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      })
      if (!response.ok) throw new Error(await readError(response))
      const workspace: Workspace = await response.json()
      const index = workspaces.value.findIndex(item => item.id === workspaceId)
      if (index >= 0) {
        workspaces.value[index] = workspace
      } else {
        workspaces.value.push(workspace)
      }
      if (board.value && board.value.workspace.id === workspaceId) {
        board.value = { ...board.value, workspace }
      }
      return workspace
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to run resident agent')
    } finally {
      isLoading.value = false
    }
  }

  async function deleteWorkspace(workspaceId: string) {
    isLoading.value = true
    try {
      const response = await fetch(`${API_BASE}/workspaces/${workspaceId}`, {
        method: 'DELETE',
      })
      if (!response.ok) throw new Error(await readError(response))
      const index = workspaces.value.findIndex(item => item.id === workspaceId)
      if (index >= 0) {
        workspaces.value.splice(index, 1)
      }
      if (activeWorkspaceId.value === workspaceId) {
        const next = workspaces.value[0]
        if (next) {
          setActiveWorkspace(next.id)
          await fetchBoard(next.id, { reset: true })
        } else {
          activeWorkspaceId.value = null
          localStorage.removeItem(STORAGE_KEY_ACTIVE_WORKSPACE)
          board.value = null
        }
      }
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to delete workspace')
      throw e
    } finally {
      isLoading.value = false
    }
  }

  const TASK_EXECUTION_CONTROLS = new Set<WorkspaceTaskExecutionControl>([
    'workspace',
    'initiator',
  ])
  const TASK_PROGRESS_STATES = new Set<WorkspaceTaskProgressState>([
    'started',
    'working',
    'blocked',
    'needs_input',
    'completed',
    'failed',
    'released',
  ])

  function parseTaskCapabilities(value: unknown): WorkspaceTaskCapabilities | null {
    if (!isObject(value)) return null
    if (
      !Array.isArray(value.supported_execution_controls) ||
      !value.supported_execution_controls.every(item => typeof item === 'string') ||
      !Array.isArray(value.progress_states) ||
      !value.progress_states.every(item => typeof item === 'string') ||
      typeof value.record_only_requires_reporter_key !== 'boolean' ||
      typeof value.handoff_requires_release !== 'boolean'
    ) {
      return null
    }
    const controls = value.supported_execution_controls.filter(
      (item): item is WorkspaceTaskExecutionControl =>
        TASK_EXECUTION_CONTROLS.has(item as WorkspaceTaskExecutionControl),
    )
    const states = value.progress_states.filter(
      (item): item is WorkspaceTaskProgressState =>
        TASK_PROGRESS_STATES.has(item as WorkspaceTaskProgressState),
    )
    if (!controls.includes('workspace') || states.length === 0) return null
    return {
      supported_execution_controls: controls,
      progress_states: states,
      record_only_requires_reporter_key: value.record_only_requires_reporter_key,
      handoff_requires_release: value.handoff_requires_release,
    }
  }

  async function fetchTaskCapabilities(
    workspaceId: string,
  ): Promise<WorkspaceTaskCapabilities | null> {
    // A stale caller must not abort or replace the active Workspace's request.
    if (activeWorkspaceId.value !== workspaceId) return null

    const generation = ++taskCapabilitiesGeneration
    taskCapabilitiesController?.abort()
    const controller = new AbortController()
    taskCapabilitiesController = controller
    taskCapabilities.value = null
    taskCapabilitiesWorkspaceId.value = workspaceId
    taskCapabilitiesStatus.value = 'loading'
    taskCapabilitiesError.value = null

    const stillCurrent = () =>
      generation === taskCapabilitiesGeneration &&
      !controller.signal.aborted &&
      activeWorkspaceId.value === workspaceId

    try {
      const response = await fetch(
        `${API_BASE}/workspaces/${workspaceId}/task-capabilities`,
        { signal: controller.signal },
      )
      if (!stillCurrent()) return null

      if (response.status === 404) {
        taskCapabilities.value = null
        taskCapabilitiesWorkspaceId.value = workspaceId
        taskCapabilitiesStatus.value = 'unsupported'
        return null
      }
      if (!response.ok) {
        throw new Error('Task execution options could not be loaded.')
      }

      let raw: unknown
      try {
        raw = await response.json()
      } catch {
        throw new Error('Task execution options returned an invalid response.')
      }
      // response.json() yields; an old Workspace must be rejected again here.
      if (!stillCurrent()) return null

      const value = parseTaskCapabilities(raw)
      if (!value) {
        throw new Error('Task execution options returned an invalid response.')
      }
      if (!stillCurrent()) return null

      taskCapabilities.value = value
      taskCapabilitiesWorkspaceId.value = workspaceId
      taskCapabilitiesStatus.value = 'supported'
      return value
    } catch (cause) {
      if (!stillCurrent()) return null
      const message = cause instanceof Error
        ? cause.message
        : 'Task execution options could not be loaded.'
      taskCapabilities.value = null
      taskCapabilitiesWorkspaceId.value = workspaceId
      taskCapabilitiesStatus.value = 'error'
      taskCapabilitiesError.value = message
      throw cause
    } finally {
      if (
        generation === taskCapabilitiesGeneration &&
        taskCapabilitiesController === controller
      ) {
        taskCapabilitiesController = null
      }
    }
  }

  const workspaceActions = createWorkspaceActions({
    activeWorkspaceId,
    isLoading,
    notifyError,
    fetchBoard,
  })
  const {
    createTask,
    reportTaskProgressManually,
    handoffTask,
    updateTask,
    updateTaskStatus,
    cleanupTaskSession,
    deleteTask,
    ensureWorkspaceAgent,
    deleteSession,
    startTask,
    continueTask,
    requestTaskReview,
    abortTask,
    dispatchWorkspace,
    sendMessage,
    createReport,
    fetchArtifactPreview,
  } = workspaceActions

  return {
    workspaces,
    activeWorkspaceId,
    pendingDeepLinkTaskId,
    setPendingDeepLinkTask,
    activeWorkspace,
    board,
    feedbackLessons,
    activeFeedbackLessons,
    boardTasksPagination,
    boardOlderTasksRemaining,
    boardLoadMoreLoading,
    boardLoadMoreError,
    tasks,
    sessions,
    reports,
    workspaceAgents,
    reviewerAgents,
    temporaryReviewers,
    dispatcherAgent,
    residentAgent,
    workspaceAgent,
    isLoading,
    error,
    notifications,
    pushNotification,
    dismissNotification,
    sessionForTask,
    reportsForTask,
    latestReportForTask,
    taskReports,
    reportsForTaskId,
    clearTaskReports,
    fetchTaskReports,
    fetchWorkspaces,
    setActiveWorkspace,
    fetchBoard,
    loadMoreBoardTasks,
    fetchFeedbackLessons,
    createFeedbackLesson,
    deleteFeedbackLesson,
    summarizeFeedbackLessons,
    createWorkspace,
    updateWorkspace,
    runResidentNow,
    deleteWorkspace,
    taskCapabilities: visibleTaskCapabilities,
    taskCapabilitiesWorkspaceId,
    taskCapabilitiesStatus,
    taskCapabilitiesError,
    fetchTaskCapabilities,
    reportTaskProgressManually,
    handoffTask,
    createTask,
    updateTask,
    updateTaskStatus,
    cleanupTaskSession,
    deleteTask,
    ensureWorkspaceAgent,
    deleteSession,
    startTask,
    continueTask,
    requestTaskReview,
    abortTask,
    dispatchWorkspace,
    sendMessage,
    createReport,
    fetchArtifactPreview,
  }
})
