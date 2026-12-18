<template>
  <Teleport to="body">
    <div
      v-if="visible"
      class="quick-search-overlay"
      data-testid="quick-search-modal"
      role="dialog"
      aria-modal="true"
      aria-label="全局快速搜索"
      @click.self="close"
    >
      <div
        class="quick-search-panel"
        @keydown.esc.stop.prevent="close"
      >
        <div class="quick-search-header">
          <span
            class="quick-search-icon"
            aria-hidden="true"
          >⌕</span>
          <input
            ref="inputRef"
            v-model="query"
            type="search"
            class="quick-search-input"
            data-testid="quick-search-input"
            placeholder="搜索活跃 / 休眠 / 已归档会话、任务、分支或 MR / Arena 链接…"
            aria-label="全局搜索关键词"
            maxlength="256"
            @keydown.down.prevent="moveSelection(1)"
            @keydown.up.prevent="moveSelection(-1)"
            @keydown.enter.prevent="openSelected"
          >
          <kbd class="quick-search-kbd">ESC</kbd>
        </div>

        <div class="quick-search-filters">
          <div
            class="quick-search-scopes"
            role="group"
            aria-label="搜索范围"
          >
            <button
              v-for="item in SCOPE_OPTIONS"
              :key="item.value"
              type="button"
              :class="['quick-search-scope-btn', { active: scope === item.value }]"
              @click="scope = item.value"
            >
              {{ item.label }}
            </button>
          </div>
          <select
            v-model="workspaceFilter"
            class="quick-search-ws-select"
            aria-label="限定工作区"
          >
            <option value="">
              全部工作区
            </option>
            <option
              v-for="ws in workspaceStore.workspaces"
              :key="ws.id"
              :value="ws.id"
            >
              {{ ws.name }}
            </option>
          </select>
          <label class="quick-search-archived-toggle">
            <input
              v-model="includeArchived"
              type="checkbox"
            >
            <span>含已归档</span>
          </label>
        </div>

        <div
          class="quick-search-status"
          role="status"
          aria-live="polite"
        >
          <span v-if="loading">搜索中…</span>
          <span v-else-if="errorMessage">{{ errorMessage }}</span>
          <span v-else-if="!query.trim()">输入关键词（会话标题、任务、分支名或 MR 编号），回车 SPA 平滑直达</span>
          <span v-else-if="orderedHits.length === 0">未找到匹配结果</span>
          <span v-else>找到 {{ orderedHits.length }} 条结果（↑↓ 选择，Enter 直达）</span>
        </div>

        <div
          v-if="groups.length > 0"
          class="quick-search-results"
          role="listbox"
          aria-label="搜索结果"
        >
          <section
            v-for="group in groups"
            :key="group.kind"
            class="quick-search-group"
          >
            <h3 class="quick-search-group-title">
              {{ group.label }} ({{ group.rows.length }})
            </h3>
            <button
              v-for="hit in group.rows"
              :key="`${hit.kind}:${hit.id}`"
              type="button"
              class="quick-search-row"
              :class="{ selected: selectedHit?.kind === hit.kind && selectedHit?.id === hit.id }"
              :data-search-kind="hit.kind"
              :data-search-id="hit.id"
              role="option"
              :aria-selected="selectedHit?.kind === hit.kind && selectedHit?.id === hit.id"
              @mouseenter="selectHit(hit)"
              @click="openHit(hit)"
            >
              <div class="quick-search-row-top">
                <span class="quick-search-row-title">{{ hit.title }}</span>
                <span
                  class="quick-search-badge"
                  :data-tone="quickSearchStatusBadge(hit).tone"
                >
                  {{ quickSearchStatusBadge(hit).label }}
                </span>
              </div>
              <div class="quick-search-row-meta">
                <span
                  v-if="hit.workspace_name"
                  class="quick-search-meta-chip"
                >{{ hit.workspace_name }}</span>
                <span
                  v-if="hit.branch"
                  class="quick-search-meta-chip quick-search-meta-chip--mono"
                >{{ hit.branch }}</span>
                <span
                  v-if="hit.snippet"
                  class="quick-search-snippet"
                >{{ hit.snippet }}</span>
              </div>
            </button>
          </section>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { useAppStore } from '@/stores/appStore'
import { useTerminalStore } from '@/stores/terminalStore'
import { useWorkspaceStore } from '@/stores/workspaceStore'
import {
  groupQuickSearchHits,
  quickSearchStatusBadge,
  type QuickSearchHit,
  type QuickSearchScope,
} from '@/utils/quickSearch'

const props = defineProps<{
  visible: boolean
}>()

const emit = defineEmits<{
  close: []
}>()

const SCOPE_OPTIONS: { value: QuickSearchScope; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'chats', label: '会话' },
  { value: 'tasks', label: '任务' },
  { value: 'links', label: 'MR · 评测' },
]

const appStore = useAppStore()
const terminalStore = useTerminalStore()
const workspaceStore = useWorkspaceStore()

const inputRef = ref<HTMLInputElement | null>(null)
const query = ref('')
const scope = ref<QuickSearchScope>('all')
const workspaceFilter = ref('')
const includeArchived = ref(true)
const loading = ref(false)
const errorMessage = ref('')
const hits = ref<QuickSearchHit[]>([])
const selectedIndex = ref(0)

let debounceTimer: ReturnType<typeof setTimeout> | null = null
let activeController: AbortController | null = null

const groups = computed(() => groupQuickSearchHits(hits.value))
const orderedHits = computed(() => groups.value.flatMap(g => g.rows))
const selectedHit = computed(() => orderedHits.value[selectedIndex.value] ?? null)

function close() {
  emit('close')
}

function selectHit(hit: QuickSearchHit) {
  const idx = orderedHits.value.findIndex(item => item.kind === hit.kind && item.id === hit.id)
  if (idx >= 0) selectedIndex.value = idx
}

function moveSelection(delta: number) {
  const count = orderedHits.value.length
  if (count === 0) return
  selectedIndex.value = (selectedIndex.value + delta + count) % count
}

async function runSearch() {
  const trimmed = query.value.trim()
  if (activeController) {
    activeController.abort()
    activeController = null
  }
  if (!trimmed) {
    hits.value = []
    errorMessage.value = ''
    loading.value = false
    selectedIndex.value = 0
    return
  }

  const controller = new AbortController()
  activeController = controller
  loading.value = true
  errorMessage.value = ''
  try {
    const params = new URLSearchParams({
      q: trimmed,
      scope: scope.value,
      include_archived: includeArchived.value ? 'true' : 'false',
      hot_hours: String(terminalStore.hotWindowHours),
      limit: '40',
    })
    if (workspaceFilter.value) {
      params.set('workspace_id', workspaceFilter.value)
    }
    const response = await fetch(`/api/search?${params.toString()}`, {
      signal: controller.signal,
    })
    if (!response.ok) {
      throw new Error(`Search failed (${response.status})`)
    }
    const payload = await response.json() as { results?: QuickSearchHit[] }
    if (controller.signal.aborted) return
    hits.value = Array.isArray(payload.results) ? payload.results : []
    selectedIndex.value = 0
  } catch (err) {
    if (err instanceof Error && err.name === 'AbortError') return
    errorMessage.value = err instanceof Error ? err.message : '搜索失败'
  } finally {
    if (activeController === controller) {
      activeController = null
      loading.value = false
    }
  }
}

function scheduleSearch() {
  if (debounceTimer !== null) clearTimeout(debounceTimer)
  debounceTimer = setTimeout(() => {
    debounceTimer = null
    void runSearch()
  }, 110)
}

async function openSelected() {
  if (!selectedHit.value) return
  await openHit(selectedHit.value)
}

async function openHit(hit: QuickSearchHit) {
  close()
  if (hit.kind === 'link' && hit.url) {
    window.open(hit.url, '_blank', 'noopener,noreferrer')
    return
  }
  if (hit.kind === 'task') {
    if (hit.workspace_id) {
      workspaceStore.setPendingDeepLinkTask(hit.id)
      workspaceStore.setActiveWorkspace(hit.workspace_id)
      appStore.setMode('workspace')
      void workspaceStore.fetchBoard(hit.workspace_id, { reset: true })
    } else {
      appStore.setMode('workspace')
    }
    return
  }
  // Chat hit: pure SPA navigation — wake dormant or restore archived smoothly without page reload.
  if (hit.archived) {
    const restored = await terminalStore.unarchiveTab(hit.id)
    if (restored) {
      appStore.setMode('terminal')
      terminalStore.pushNotification({
        type: 'success',
        message: `已唤醒归档会话：${hit.title}`,
        autoDismissMs: 3500,
      })
    }
    return
  }
  appStore.setMode('terminal')
  await terminalStore.openOrWakeTab(hit.id)
  if (hit.status === 'dormant') {
    terminalStore.pushNotification({
      type: 'success',
      message: `已唤醒休眠窗口：${hit.title}`,
      autoDismissMs: 3000,
    })
  }
}

watch(
  () => props.visible,
  (isVisible) => {
    if (isVisible) {
      if (workspaceStore.workspaces.length === 0) {
        void workspaceStore.fetchWorkspaces()
      }
      nextTick(() => {
        inputRef.value?.focus()
        inputRef.value?.select()
      })
      if (query.value.trim()) {
        void runSearch()
      }
    } else if (activeController) {
      activeController.abort()
      activeController = null
    }
  },
)

watch([query, scope, workspaceFilter, includeArchived], () => {
  if (!props.visible) return
  scheduleSearch()
})

onUnmounted(() => {
  if (debounceTimer !== null) clearTimeout(debounceTimer)
  if (activeController) activeController.abort()
})
</script>

<style scoped>
.quick-search-overlay {
  position: fixed;
  inset: 0;
  z-index: 1600;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: min(12vh, 96px) 16px 24px;
  background: rgba(8, 12, 20, 0.56);
  backdrop-filter: blur(4px);
}

.quick-search-panel {
  width: min(680px, 100%);
  max-height: min(74vh, 620px);
  display: flex;
  flex-direction: column;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-lg);
  background: var(--ch-color-surface);
  color: var(--ch-color-text);
  box-shadow: var(--ch-shadow-dialog);
  overflow: hidden;
}

.quick-search-header {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--ch-color-border-muted);
}

.quick-search-icon {
  font-size: 16px;
  color: var(--ch-color-text-muted);
}

.quick-search-input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  color: var(--ch-color-text);
  font-size: 14px;
  outline: none;
}

.quick-search-input::placeholder {
  color: var(--ch-color-text-subtle);
}

.quick-search-kbd {
  padding: 2px 6px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-subtle);
  font-size: 10px;
  font-family: inherit;
}

.quick-search-filters {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 14px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
}

.quick-search-scopes {
  display: inline-flex;
  gap: 4px;
}

.quick-search-scope-btn {
  height: 24px;
  padding: 0 9px;
  border: 1px solid transparent;
  border-radius: 999px;
  background: transparent;
  color: var(--ch-color-text-muted);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}

.quick-search-scope-btn:hover {
  background: var(--ch-color-surface-control-hover);
  color: var(--ch-color-text);
}

.quick-search-scope-btn.active {
  border-color: var(--ch-color-accent);
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-text-strong);
}

.quick-search-ws-select {
  height: 24px;
  padding: 0 8px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: 11px;
}

.quick-search-archived-toggle {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  color: var(--ch-color-text-muted);
  cursor: pointer;
}

.quick-search-status {
  padding: 6px 14px;
  font-size: 11px;
  color: var(--ch-color-text-subtle);
  border-bottom: 1px solid var(--ch-color-border-muted);
}

.quick-search-results {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 8px;
}

.quick-search-group + .quick-search-group {
  margin-top: 10px;
}

.quick-search-group-title {
  margin: 0 0 4px;
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 700;
  color: var(--ch-color-text-subtle);
  text-transform: uppercase;
  letter-spacing: 0.03em;
}

.quick-search-row {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: var(--ch-radius-md);
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
}

.quick-search-row:hover,
.quick-search-row.selected {
  border-color: var(--ch-color-border-selected);
  background: var(--ch-color-surface-selected);
}

.quick-search-row-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.quick-search-row-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
  font-weight: 600;
  color: var(--ch-color-text);
}

.quick-search-badge {
  flex: 0 0 auto;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 700;
  background: var(--ch-color-chip-bg);
  color: var(--ch-color-text-muted);
}

.quick-search-badge[data-tone='active'] {
  background: var(--ch-color-success-bg);
  color: var(--ch-color-success);
}

.quick-search-badge[data-tone='dormant'] {
  background: var(--ch-color-warning-bg);
  color: var(--ch-color-warning);
}

.quick-search-badge[data-tone='pending'] {
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-accent);
}

.quick-search-row-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.quick-search-meta-chip {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.quick-search-meta-chip--mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.quick-search-snippet {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ch-color-text-subtle);
}
</style>
