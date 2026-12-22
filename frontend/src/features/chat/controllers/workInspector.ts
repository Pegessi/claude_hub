import { computed, ref } from 'vue'
import { getActivePinia } from 'pinia'
import { bumpBackgroundTasksRevision } from '@/composables/usePendingApprovals'
import { useAppStore } from '@/stores/appStore'
import { useTerminalStore } from '@/stores/terminalStore'
import { useWorkspaceStore } from '@/stores/workspaceStore'

export interface InspectedWorkspaceTaskTarget {
  taskId: string
  workspaceId: string
  workspaceName?: string | null
  title: string
  status: string
  pendingApproval?: boolean
  needsAttention?: boolean
  worktreeBranch?: string | null
  cwd?: string | null
  summary?: string
  sessionId?: string | null
  reviewSessionId?: string | null
  subagentId?: string | null
  subagentTabId?: string | null
  originTabId?: string | null
  agentType?: string | null
  model?: string | null
}

const inspectedTask = ref<InspectedWorkspaceTaskTarget | null>(null)
const parentTaskBreadcrumb = ref<InspectedWorkspaceTaskTarget | null>(null)

export function formatTaskShortCode(taskId: string, title?: string): string {
  if (title) {
    const mr =
      title.match(/(?:MR|PR)\s*[!#]?\s*(\d{2,6})/i) ||
      title.match(/merge_requests\/(\d{2,6})/) ||
      title.match(/\/pull\/(\d{2,6})/)
    if (mr) return `MR-${mr[1]}`
  }
  const clean = taskId.replace(/[^a-zA-Z0-9]/g, '').slice(0, 6).toUpperCase()
  return `#${clean || 'TASK'}`
}

export function clearParentTaskBreadcrumb(): void {
  parentTaskBreadcrumb.value = null
}

export function notifyWorkDockTabs(...tabIds: Array<string | null | undefined>): void {
  const seen = new Set<string>()
  for (const id of tabIds) {
    if (!id || seen.has(id)) continue
    seen.add(id)
    bumpBackgroundTasksRevision(id)
  }
}

export function openWorkspaceTaskInspector(target: InspectedWorkspaceTaskTarget): void {
  parentTaskBreadcrumb.value = null
  inspectedTask.value = { ...target }
  if (getActivePinia()) {
    const terminalStore = useTerminalStore()
    if (terminalStore.inspectedSubagentTabId) {
      terminalStore.closeSubagentInspection()
    }
  }
}

export function drillIntoChildSubagent(tabId: string): void {
  if (!tabId || !getActivePinia()) return
  if (inspectedTask.value) {
    parentTaskBreadcrumb.value = { ...inspectedTask.value }
    inspectedTask.value = null
  }
  const terminalStore = useTerminalStore()
  terminalStore.inspectSubagentTab(tabId)
}

export function returnToParentTaskInspector(): void {
  const parent = parentTaskBreadcrumb.value
  if (!parent) return
  parentTaskBreadcrumb.value = null
  if (getActivePinia()) {
    const terminalStore = useTerminalStore()
    terminalStore.closeSubagentInspection()
  }
  inspectedTask.value = parent
}

export function closeWorkInspector(): void {
  inspectedTask.value = null
  parentTaskBreadcrumb.value = null
  if (getActivePinia()) {
    const terminalStore = useTerminalStore()
    if (terminalStore.inspectedSubagentTabId) {
      terminalStore.closeSubagentInspection()
    }
  }
}

export function jumpToFullWorkspaceBoard(workspaceId: string, taskId: string): void {
  closeWorkInspector()
  if (!getActivePinia()) return
  const appStore = useAppStore()
  const workspaceStore = useWorkspaceStore()
  workspaceStore.setPendingDeepLinkTask(taskId)
  workspaceStore.setActiveWorkspace(workspaceId)
  appStore.setMode('workspace')
  void workspaceStore.fetchBoard(workspaceId, { reset: true })
}

export function useWorkInspector() {
  const isOpen = computed(() => Boolean(inspectedTask.value))
  return {
    inspectedTask,
    parentTaskBreadcrumb,
    isOpen,
    openWorkspaceTask: openWorkspaceTaskInspector,
    drillIntoChildSubagent,
    returnToParentTask: returnToParentTaskInspector,
    clearParentTaskBreadcrumb,
    closeWorkInspector,
    jumpToFullWorkspaceBoard,
  }
}
