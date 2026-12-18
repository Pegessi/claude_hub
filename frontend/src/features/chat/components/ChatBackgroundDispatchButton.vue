<template>
  <div
    ref="rootRef"
    class="bg-dispatch-wrap"
  >
    <button
      type="button"
      class="bg-dispatch-trigger"
      data-testid="chat-dispatch-bg-btn"
      title="无需填表：直接带入当前会话上下文与工作区，在后台启动隔离任务"
      @click.stop="toggleOpen"
    >
      派去后台跑
    </button>
    <div
      v-if="open"
      class="bg-dispatch-popover"
      data-testid="chat-dispatch-bg-popover"
      @click.stop
    >
      <div class="bg-dispatch-popover__title">
        派去后台跑
      </div>
      <div class="bg-dispatch-popover__meta">
        <span>工作区：<strong>{{ workspaceLabel }}</strong></span>
        <span
          v-if="tab?.cwd"
          class="bg-dispatch-popover__cwd"
          :title="tab.cwd"
        >{{ tab.cwd }}</span>
      </div>
      <input
        v-model="titleInput"
        type="text"
        class="bg-dispatch-popover__input"
        placeholder="任务标题（默认沿用当前会话名）"
        maxlength="200"
      >
      <textarea
        v-model="promptInput"
        rows="3"
        class="bg-dispatch-popover__textarea"
        placeholder="补充要求（可选，默认自动附带当前聊天近期上下文摘要）"
      />
      <div
        v-if="errorMsg"
        class="bg-dispatch-popover__error"
      >
        {{ errorMsg }}
      </div>
      <div class="bg-dispatch-popover__actions">
        <button
          type="button"
          class="bg-dispatch-popover__cancel"
          @click="open = false"
        >
          取消
        </button>
        <button
          type="button"
          class="bg-dispatch-popover__submit"
          data-testid="chat-dispatch-bg-submit"
          :disabled="submitting"
          @click="submit"
        >
          {{ submitting ? '启动中…' : '启动后台任务' }}
        </button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useTerminalStore } from '@/stores/terminalStore'
import { bumpBackgroundTasksRevision } from '@/composables/usePendingApprovals'
import type { TerminalTab } from '@/types'

const props = defineProps<{
  tabId: string
  tab?: TerminalTab
}>()

const terminalStore = useTerminalStore()
const rootRef = ref<HTMLElement | null>(null)
const open = ref(false)
const titleInput = ref('')
const promptInput = ref('')
const submitting = ref(false)
const errorMsg = ref('')

const workspaceLabel = computed(
  () => props.tab?.display_workspace_name || props.tab?.workspace_name || '按目录自动匹配',
)

function toggleOpen() {
  open.value = !open.value
  if (open.value) {
    titleInput.value = props.tab?.name || ''
    promptInput.value = ''
    errorMsg.value = ''
  }
}

async function submit() {
  submitting.value = true
  errorMsg.value = ''
  try {
    const res = await fetch(`/api/tabs/${encodeURIComponent(props.tabId)}/dispatch-background`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        title: titleInput.value.trim() || undefined,
        prompt: promptInput.value.trim() || undefined,
        workspace_id: props.tab?.display_workspace_id || props.tab?.workspace_id || undefined,
        cwd: props.tab?.cwd || undefined,
      }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({})) as { detail?: string }
      throw new Error(err.detail || `派发失败 (${res.status})`)
    }
    const data = await res.json() as {
      task?: { title?: string }
      workspace_name?: string
      started?: boolean
    }
    open.value = false
    bumpBackgroundTasksRevision(props.tabId)
    terminalStore.pushNotification({
      type: 'success',
      message: `已派至「${data.workspace_name || '工作区'}」后台${data.started ? '执行' : '排队'}：${data.task?.title || titleInput.value}`,
      autoDismissMs: 4000,
    })
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : '派发失败'
  } finally {
    submitting.value = false
  }
}

function onOutsideClick(event: PointerEvent) {
  if (!open.value) return
  if (rootRef.value && event.target instanceof Node && !rootRef.value.contains(event.target)) {
    open.value = false
  }
}

onMounted(() => document.addEventListener('pointerdown', onOutsideClick))
onUnmounted(() => document.removeEventListener('pointerdown', onOutsideClick))
</script>

<style scoped>
.bg-dispatch-wrap {
  position: relative;
  pointer-events: auto;
}

.bg-dispatch-trigger {
  height: 22px;
  padding: 0 8px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 999px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}

.bg-dispatch-trigger:hover {
  border-color: var(--ch-color-accent);
  color: var(--ch-color-text);
  background: var(--ch-color-accent-soft);
}

.bg-dispatch-popover {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 900;
  width: 300px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-md);
  background: var(--ch-color-surface);
  color: var(--ch-color-text);
  box-shadow: var(--ch-shadow-dialog);
}

.bg-dispatch-popover__title {
  font-size: 12px;
  font-weight: 700;
}

.bg-dispatch-popover__meta {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.bg-dispatch-popover__cwd {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 10px;
  color: var(--ch-color-text-subtle);
}

.bg-dispatch-popover__input,
.bg-dispatch-popover__textarea {
  width: 100%;
  box-sizing: border-box;
  padding: 6px 8px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: 12px;
  font-family: inherit;
}

.bg-dispatch-popover__error {
  font-size: 11px;
  color: var(--ch-color-danger-text, #f87171);
}

.bg-dispatch-popover__actions {
  display: flex;
  justify-content: flex-end;
  gap: 6px;
}

.bg-dispatch-popover__cancel,
.bg-dispatch-popover__submit {
  height: 26px;
  padding: 0 10px;
  border-radius: var(--ch-radius-sm);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}

.bg-dispatch-popover__cancel {
  border: 1px solid var(--ch-color-border-muted);
  background: transparent;
  color: var(--ch-color-text-muted);
}

.bg-dispatch-popover__submit {
  border: 1px solid var(--ch-color-accent-strong);
  background: var(--ch-color-accent-strong);
  color: var(--ch-color-on-accent, #fff);
}

.bg-dispatch-popover__submit:disabled {
  opacity: 0.6;
  cursor: wait;
}
</style>
