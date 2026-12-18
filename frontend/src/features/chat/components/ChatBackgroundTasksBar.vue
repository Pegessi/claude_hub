<template>
  <div
    v-if="tasks.length > 0"
    class="chat-bg-tasks-bar"
    data-testid="chat-bg-tasks-bar"
  >
    <div
      v-for="task in tasks.slice(0, 2)"
      :key="task.id"
      class="chat-bg-task-item"
    >
      <span
        class="chat-bg-task-dot"
        :data-status="task.status"
      />
      <span class="chat-bg-task-title">{{ task.title }}</span>
      <span class="chat-bg-task-pill">{{ statusLabel(task) }}</span>
      <span
        v-if="task.summary"
        class="chat-bg-task-summary"
      >{{ task.summary }}</span>
      <button
        v-if="task.pending_approval"
        type="button"
        class="chat-bg-task-btn chat-bg-task-btn--approve"
        @click="handleApprove(task)"
      >
        通过
      </button>
      <button
        type="button"
        class="chat-bg-task-btn"
        @click="openInWorkspace(task)"
      >
        查看
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { getActivePinia } from 'pinia'
import { useAppStore } from '@/stores/appStore'
import { useWorkspaceStore } from '@/stores/workspaceStore'
import { useBackgroundTasksRevision, usePendingApprovals } from '@/composables/usePendingApprovals'

interface LinkedBackgroundTask {
  id: string
  workspace_id: string
  workspace_name?: string | null
  title: string
  status: string
  pending_approval?: boolean
  summary?: string
}

const props = defineProps<{
  tabId: string
  active: boolean
}>()

const revisions = useBackgroundTasksRevision()
const { approveTask } = usePendingApprovals()

const tasks = ref<LinkedBackgroundTask[]>([])
let pollTimer: ReturnType<typeof setInterval> | null = null

function statusLabel(task: LinkedBackgroundTask): string {
  if (task.pending_approval) return '待拍板'
  if (task.status === 'working') return '后台运行中'
  if (task.status === 'queued' || task.status === 'todo') return '排队中'
  if (task.status === 'review') return '盲审中'
  if (task.status === 'done') return '已完成'
  if (task.status === 'failed') return '失败'
  return task.status
}

async function fetchTasks() {
  if (!props.tabId || !getActivePinia() || typeof fetch !== 'function') return
  try {
    const res = await fetch(`/api/tabs/${encodeURIComponent(props.tabId)}/background-tasks`)
    if (!res.ok) return
    const data = await res.json() as LinkedBackgroundTask[]
    tasks.value = Array.isArray(data) ? data : []
  } catch {
    // Ignore transient network errors.
  }
}

function openInWorkspace(task: LinkedBackgroundTask) {
  if (!getActivePinia()) return
  const appStore = useAppStore()
  const workspaceStore = useWorkspaceStore()
  workspaceStore.setPendingDeepLinkTask(task.id)
  workspaceStore.setActiveWorkspace(task.workspace_id)
  appStore.setMode('workspace')
  void workspaceStore.fetchBoard(task.workspace_id, { reset: true })
}

async function handleApprove(task: LinkedBackgroundTask) {
  const ok = await approveTask(task.id)
  if (ok) void fetchTasks()
}

function syncPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  const hasRunning = tasks.value.some(t => ['todo', 'queued', 'working', 'review'].includes(t.status))
  if (props.active && hasRunning) {
    pollTimer = setInterval(() => {
      void fetchTasks()
    }, 15000)
  }
}

watch(() => [props.tabId, props.active, revisions.value[props.tabId] || 0], () => {
  if (props.active) void fetchTasks()
}, { immediate: true })

watch([tasks, () => props.active], syncPolling)

onMounted(() => {
  if (props.active) void fetchTasks()
})
onUnmounted(() => {
  if (pollTimer !== null) clearInterval(pollTimer)
})
</script>

<style scoped>
.chat-bg-tasks-bar {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 6px 12px;
  border-top: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
}

.chat-bg-task-item {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  font-size: 11px;
}

.chat-bg-task-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: 0 0 auto;
  background: var(--ch-color-text-subtle);
}

.chat-bg-task-dot[data-status='working'],
.chat-bg-task-dot[data-status='queued'] {
  background: var(--ch-color-warning);
}

.chat-bg-task-dot[data-status='review'] {
  background: var(--ch-color-accent);
}

.chat-bg-task-dot[data-status='done'] {
  background: var(--ch-color-success);
}

.chat-bg-task-title {
  flex: 0 1 180px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
  color: var(--ch-color-text);
}

.chat-bg-task-pill {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--ch-color-chip-bg);
  color: var(--ch-color-text-muted);
  font-size: 10px;
  font-weight: 600;
}

.chat-bg-task-summary {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ch-color-text-subtle);
}

.chat-bg-task-btn {
  flex: 0 0 auto;
  height: 20px;
  padding: 0 8px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: 10px;
  font-weight: 600;
  cursor: pointer;
}

.chat-bg-task-btn--approve {
  border-color: color-mix(in srgb, var(--ch-color-success) 45%, transparent);
  background: var(--ch-color-success-bg);
  color: var(--ch-color-success);
}
</style>
