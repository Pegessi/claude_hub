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
        @keydown="handlePanelKeydown"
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
          <span v-if="errorMessage">{{ errorMessage }}</span>
          <span v-else-if="!query.trim()">输入关键词（会话标题、任务、分支名、MR 编号或关键词），回车平滑直达</span>
          <span
            v-else-if="isPending && orderedHits.length === 0"
            class="quick-search-status-loading"
          >搜索中…</span>
          <span v-else-if="orderedHits.length === 0">未找到匹配结果</span>
          <span
            v-else
            class="quick-search-status-summary"
          >
            <span>
              找到 {{ orderedHits.length }} 条结果<template v-if="elapsedMs !== null"> · {{ formatLatency(elapsedMs) }}</template>（↑↓ 选择，Enter 直达）
            </span>
            <span
              v-if="isPending"
              class="quick-search-status-updating"
            >更新中…</span>
          </span>
        </div>

        <div
          v-if="groups.length > 0"
          ref="resultsRef"
          :class="['quick-search-results', { 'is-refreshing': isPending }]"
          role="listbox"
          aria-label="搜索结果"
        >
          <section
            v-for="group in groups"
            :key="group.kind"
            role="group"
            :aria-label="group.label"
            class="quick-search-group"
          >
            <h3 class="quick-search-group-title">
              {{ group.label }} ({{ group.rows.length }})
            </h3>

            <div
              v-for="hit in group.rows"
              :key="`${hit.kind}:${hit.id}`"
              class="quick-search-row-shell"
              :class="{
                selected: isSelected(hit),
                'quick-search-row-shell--link': hit.kind === 'link',
              }"
              @mouseenter="selectHit(hit)"
            >
              <div
                role="option"
                tabindex="-1"
                class="quick-search-row"
                :class="{ 'quick-search-row--link': hit.kind === 'link' }"
                :data-search-kind="hit.kind"
                :data-search-id="hit.id"
                :aria-selected="isSelected(hit)"
                @click="openHit(hit)"
              >
                <!-- Layered MR / Eval Link Result -->
                <template v-if="hit.kind === 'link'">
                  <div class="quick-search-row-top">
                    <div class="quick-search-link-heading">
                      <span
                        v-if="hit.link_ref && hit.link_ref !== hit.title"
                        class="quick-search-link-ref"
                        :title="hit.link_ref"
                      >
                        <template
                          v-for="(seg, idx) in splitHighlightSegments(hit.link_ref, highlightQuery)"
                          :key="`ref-${idx}`"
                        >
                          <mark
                            v-if="seg.match"
                            class="quick-search-hl"
                          >{{ seg.text }}</mark>
                          <template v-else>
                            {{ seg.text }}
                          </template>
                        </template>
                      </span>
                      <span
                        class="quick-search-row-title"
                        :title="hit.title"
                      >
                        <template
                          v-for="(seg, idx) in splitHighlightSegments(hit.title, highlightQuery)"
                          :key="`ltitle-${idx}`"
                        >
                          <mark
                            v-if="seg.match"
                            class="quick-search-hl"
                          >{{ seg.text }}</mark>
                          <template v-else>
                            {{ seg.text }}
                          </template>
                        </template>
                      </span>
                    </div>

                    <div class="quick-search-row-badges">
                      <span
                        v-if="quickSearchMrStateBadge(hit.mr_state)"
                        class="quick-search-badge"
                        :data-tone="quickSearchMrStateBadge(hit.mr_state)?.tone"
                      >
                        {{ quickSearchMrStateBadge(hit.mr_state)?.label }}
                      </span>
                      <span
                        class="quick-search-badge"
                        :data-tone="quickSearchStatusBadge(hit).tone"
                      >
                        {{ quickSearchStatusBadge(hit).label }}
                      </span>
                    </div>
                  </div>

                  <div
                    v-if="quickSearchLinkContextSnippet(hit)"
                    class="quick-search-link-context"
                  >
                    <template
                      v-for="(seg, idx) in splitHighlightSegments(quickSearchLinkContextSnippet(hit), highlightQuery)"
                      :key="`lctx-${idx}`"
                    >
                      <mark
                        v-if="seg.match"
                        class="quick-search-hl"
                      >{{ seg.text }}</mark>
                      <template v-else>
                        {{ seg.text }}
                      </template>
                    </template>
                  </div>

                  <div class="quick-search-row-meta quick-search-row-meta--wrap">
                    <span
                      v-if="hit.source_title"
                      class="quick-search-meta-chip quick-search-meta-chip--source"
                      :title="hit.source_title"
                    >
                      {{ hit.source_kind === 'chat' ? '会话' : '任务' }} · {{ hit.source_title }}
                    </span>
                    <span
                      v-if="(hit.related_sources_count ?? 0) > 1"
                      class="quick-search-meta-chip"
                      :title="`共被 ${hit.related_sources_count} 个任务/会话引用`"
                    >
                      +{{ (hit.related_sources_count ?? 1) - 1 }} 来源
                    </span>
                    <span
                      v-if="hit.workspace_name"
                      class="quick-search-meta-chip"
                    >{{ hit.workspace_name }}</span>
                    <span
                      v-if="hit.branch"
                      class="quick-search-meta-chip quick-search-meta-chip--mono"
                    >{{ hit.branch }}</span>
                    <span
                      v-if="quickSearchMatchReasonLabel(hit.match_reason)"
                      class="quick-search-match-tag"
                    >{{ quickSearchMatchReasonLabel(hit.match_reason) }}</span>
                    <span
                      v-if="formatSearchUpdatedAt(hit.updated_at)"
                      class="quick-search-time"
                    >{{ formatSearchUpdatedAt(hit.updated_at) }}</span>
                  </div>

                  <div
                    v-if="hit.url"
                    class="quick-search-link-url"
                    :title="hit.url"
                  >
                    {{ formatCompactUrl(hit.url) }}
                  </div>
                </template>

                <!-- Chat / Task Result -->
                <template v-else>
                  <div class="quick-search-row-top">
                    <span class="quick-search-row-title">
                      <template
                        v-for="(seg, idx) in splitHighlightSegments(hit.title, highlightQuery)"
                        :key="`title-${idx}`"
                      >
                        <mark
                          v-if="seg.match"
                          class="quick-search-hl"
                        >{{ seg.text }}</mark>
                        <template v-else>
                          {{ seg.text }}
                        </template>
                      </template>
                    </span>
                    <div class="quick-search-row-badges">
                      <span
                        v-if="formatSearchUpdatedAt(hit.updated_at)"
                        class="quick-search-time"
                      >{{ formatSearchUpdatedAt(hit.updated_at) }}</span>
                      <span
                        class="quick-search-badge"
                        :data-tone="quickSearchStatusBadge(hit).tone"
                      >
                        {{ quickSearchStatusBadge(hit).label }}
                      </span>
                    </div>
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
                    >
                      <template
                        v-for="(seg, idx) in splitHighlightSegments(hit.snippet, highlightQuery)"
                        :key="`snip-${idx}`"
                      >
                        <mark
                          v-if="seg.match"
                          class="quick-search-hl"
                        >{{ seg.text }}</mark>
                        <template v-else>
                          {{ seg.text }}
                        </template>
                      </template>
                    </span>
                  </div>
                </template>
              </div>

              <!-- Secondary link actions kept as siblings of role="option" for valid WAI-ARIA -->
              <div
                v-if="hit.kind === 'link' && (hit.url || (hit.source_id && (hit.source_kind === 'task' || hit.source_kind === 'chat')))"
                class="quick-search-row-actions"
              >
                <button
                  v-if="hit.url"
                  type="button"
                  class="quick-search-action-btn"
                  :title="copiedUrl === hit.url ? '已复制链接' : `复制链接：${hit.url}`"
                  @click.stop="copyLink(hit.url)"
                >
                  {{ copiedUrl === hit.url ? '已复制' : '复制' }}
                </button>
                <button
                  v-if="hit.source_id && (hit.source_kind === 'task' || hit.source_kind === 'chat')"
                  type="button"
                  class="quick-search-action-btn"
                  :title="hit.source_kind === 'task' ? '跳转到所属任务' : '跳转到所属会话'"
                  @click.stop="openLinkSource(hit)"
                >
                  {{ hit.source_kind === 'task' ? '来源任务' : '来源会话' }}
                </button>
              </div>
            </div>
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
import { writeClipboard } from '@/utils/clipboard'
import {
  formatCompactUrl,
  formatSearchUpdatedAt,
  groupQuickSearchHits,
  quickSearchLinkContextSnippet,
  quickSearchMatchReasonLabel,
  quickSearchMrStateBadge,
  quickSearchStatusBadge,
  splitHighlightSegments,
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
const resultsRef = ref<HTMLElement | null>(null)
const query = ref('')
const displayedQuery = ref('')
const scope = ref<QuickSearchScope>('all')
const workspaceFilter = ref('')
const includeArchived = ref(true)
const loading = ref(false)
const debouncePending = ref(false)
const errorMessage = ref('')
const elapsedMs = ref<number | null>(null)
const hits = ref<QuickSearchHit[]>([])
const selectedIndex = ref(0)
const copiedUrl = ref<string | null>(null)

let debounceTimer: ReturnType<typeof setTimeout> | null = null
let copyResetTimer: ReturnType<typeof setTimeout> | null = null
let activeController: AbortController | null = null
let requestSeq = 0

const groups = computed(() => groupQuickSearchHits(hits.value))
const orderedHits = computed(() => groups.value.flatMap(g => g.rows))
const selectedHit = computed(() => orderedHits.value[selectedIndex.value] ?? null)
const highlightQuery = computed(() => displayedQuery.value || query.value.trim())
const isPending = computed(() => {
  const trimmed = query.value.trim()
  if (!trimmed) return false
  return loading.value || debouncePending.value || (!errorMessage.value && trimmed !== displayedQuery.value)
})

function isSelected(hit: QuickSearchHit): boolean {
  return selectedHit.value?.kind === hit.kind && selectedHit.value?.id === hit.id
}

function formatLatency(ms: number): string {
  if (ms < 1) return '<1 ms'
  return `${Math.round(ms)} ms`
}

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
  nextTick(() => {
    const selectedEl = resultsRef.value?.querySelector<HTMLElement>(
      '.quick-search-row-shell.selected',
    )
    selectedEl?.scrollIntoView({ block: 'nearest' })
  })
}

function handlePanelKeydown(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return
  if (event.key === 'Escape') {
    event.stopPropagation()
    event.preventDefault()
    close()
    return
  }
  const target = event.target as HTMLElement | null
  const isSelect = target?.tagName === 'SELECT'
  if (isSelect) return

  if (event.key === 'ArrowDown') {
    event.preventDefault()
    moveSelection(1)
    return
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault()
    moveSelection(-1)
    return
  }
  if (event.key === 'Enter') {
    // Allow explicitly focused action/filter buttons to activate natively on Enter.
    if (target?.tagName === 'BUTTON' || (target?.tagName === 'INPUT' && (target as HTMLInputElement).type === 'checkbox')) {
      return
    }
    event.preventDefault()
    void openSelected()
  }
}

async function copyLink(url: string) {
  try {
    await writeClipboard(url)
    copiedUrl.value = url
    if (copyResetTimer !== null) clearTimeout(copyResetTimer)
    copyResetTimer = setTimeout(() => {
      copiedUrl.value = null
      copyResetTimer = null
    }, 1800)
  } catch {
    terminalStore.pushNotification({
      type: 'warning',
      message: '复制链接失败，请手动复制',
      autoDismissMs: 2500,
    })
  }
}

async function runSearch() {
  if (debounceTimer !== null) {
    clearTimeout(debounceTimer)
    debounceTimer = null
  }
  debouncePending.value = false

  const trimmed = query.value.trim()
  const seq = ++requestSeq
  if (activeController) {
    activeController.abort()
    activeController = null
  }
  if (!trimmed) {
    hits.value = []
    displayedQuery.value = ''
    elapsedMs.value = null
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
    const payload = await response.json() as {
      results?: QuickSearchHit[]
      elapsed_ms?: number
    }
    if (controller.signal.aborted || seq !== requestSeq) return
    hits.value = Array.isArray(payload.results) ? payload.results : []
    displayedQuery.value = trimmed
    elapsedMs.value = typeof payload.elapsed_ms === 'number' ? payload.elapsed_ms : null
    selectedIndex.value = 0
    nextTick(() => {
      if (resultsRef.value) resultsRef.value.scrollTop = 0
    })
  } catch (err) {
    if (controller.signal.aborted || seq !== requestSeq) return
    if (err instanceof Error && err.name === 'AbortError') return
    hits.value = []
    displayedQuery.value = ''
    elapsedMs.value = null
    selectedIndex.value = 0
    errorMessage.value = err instanceof Error ? err.message : '搜索失败'
  } finally {
    if (activeController === controller && seq === requestSeq) {
      activeController = null
      loading.value = false
    }
  }
}

function scheduleSearch(immediate = false) {
  if (debounceTimer !== null) {
    clearTimeout(debounceTimer)
    debounceTimer = null
  }
  if (immediate || !query.value.trim()) {
    debouncePending.value = false
    void runSearch()
    return
  }
  debouncePending.value = true
  debounceTimer = setTimeout(() => {
    debounceTimer = null
    debouncePending.value = false
    void runSearch()
  }, 110)
}

async function openSelected() {
  const trimmed = query.value.trim()
  if (!trimmed) return
  // Flush stale debounced/in-flight queries so fast Cmd+K -> type -> Enter never opens stale hits.
  if (debouncePending.value || loading.value || trimmed !== displayedQuery.value) {
    await runSearch()
    if (!props.visible || query.value.trim() !== displayedQuery.value) return
  }
  if (!selectedHit.value) return
  await openHit(selectedHit.value)
}

async function openLinkSource(hit: QuickSearchHit) {
  if (!hit.source_id) return
  close()
  if (hit.source_kind === 'task') {
    if (hit.workspace_id) {
      workspaceStore.setPendingDeepLinkTask(hit.source_id)
      workspaceStore.setActiveWorkspace(hit.workspace_id)
      appStore.setMode('workspace')
      void workspaceStore.fetchBoard(hit.workspace_id, { reset: true })
    } else {
      appStore.setMode('workspace')
    }
    return
  }
  if (hit.source_kind === 'chat') {
    const opened = await terminalStore.openOrWakeTab(hit.source_id)
    if (opened) {
      appStore.setMode('terminal')
    } else {
      terminalStore.pushNotification({
        type: 'warning',
        message: `未找到来源会话：${hit.source_title || hit.source_id}`,
        autoDismissMs: 3000,
      })
    }
  }
}

async function openHit(hit: QuickSearchHit) {
  close()
  if (hit.kind === 'link') {
    if (hit.url) {
      window.open(hit.url, '_blank', 'noopener,noreferrer')
    }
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
  const opened = await terminalStore.openOrWakeTab(hit.id)
  if (opened) {
    appStore.setMode('terminal')
    if (hit.status === 'dormant') {
      terminalStore.pushNotification({
        type: 'success',
        message: `已唤醒休眠窗口：${hit.title}`,
        autoDismissMs: 3000,
      })
    }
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
    } else {
      ++requestSeq
      if (debounceTimer !== null) {
        clearTimeout(debounceTimer)
        debounceTimer = null
      }
      debouncePending.value = false
      if (activeController) {
        activeController.abort()
        activeController = null
      }
      loading.value = false
    }
  },
)

watch(query, () => {
  if (!props.visible) return
  scheduleSearch(false)
})

watch([scope, workspaceFilter, includeArchived], () => {
  if (!props.visible) return
  scheduleSearch(true)
})

onUnmounted(() => {
  ++requestSeq
  if (debounceTimer !== null) clearTimeout(debounceTimer)
  if (copyResetTimer !== null) clearTimeout(copyResetTimer)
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
  padding: min(10vh, 84px) 16px 24px;
  background: rgba(8, 12, 20, 0.56);
  backdrop-filter: blur(4px);
}

.quick-search-panel {
  width: min(760px, 100%);
  max-height: min(78vh, 680px);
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

.quick-search-status-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.quick-search-status-loading,
.quick-search-status-updating {
  color: var(--ch-color-accent);
  font-weight: 600;
}

.quick-search-results {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 8px;
  transition: opacity 0.12s ease;
}

.quick-search-results.is-refreshing {
  opacity: 0.68;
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

.quick-search-row-shell {
  width: 100%;
  box-sizing: border-box;
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: var(--ch-radius-md);
  background: transparent;
  color: inherit;
}

.quick-search-row-shell--link {
  padding: 9px 10px;
}

.quick-search-row-shell:hover,
.quick-search-row-shell.selected {
  border-color: var(--ch-color-border-selected);
  background: var(--ch-color-surface-selected);
}

.quick-search-row {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
  text-align: left;
  cursor: pointer;
  outline: none;
}

.quick-search-row--link {
  gap: 5px;
}

.quick-search-row-actions {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding-top: 1px;
}

.quick-search-row-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}

.quick-search-link-heading {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
  flex: 1;
}

.quick-search-link-ref {
  flex: 0 0 auto;
  max-width: 210px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 1px 6px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-strong);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  font-weight: 600;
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

.quick-search-row-badges {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  gap: 5px;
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

.quick-search-badge[data-tone='merged'] {
  background: var(--ch-color-attention-bg);
  color: var(--ch-color-attention);
}

.quick-search-action-btn {
  height: 20px;
  padding: 0 6px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-size: 10px;
  font-weight: 600;
  cursor: pointer;
}

.quick-search-action-btn:hover {
  border-color: var(--ch-color-accent);
  color: var(--ch-color-text-strong);
  background: var(--ch-color-surface-control-hover);
}

.quick-search-link-context {
  font-size: 12px;
  line-height: 1.45;
  color: var(--ch-color-text-muted);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
}

.quick-search-row-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.quick-search-row-meta--wrap {
  flex-wrap: wrap;
  row-gap: 4px;
}

.quick-search-meta-chip {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.quick-search-meta-chip--source {
  max-width: 280px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.quick-search-meta-chip--mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.quick-search-match-tag {
  font-size: 10px;
  color: var(--ch-color-text-subtle);
}

.quick-search-time {
  flex: 0 0 auto;
  font-size: 10px;
  color: var(--ch-color-text-subtle);
  font-variant-numeric: tabular-nums;
}

.quick-search-link-url {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 10px;
  color: var(--ch-color-text-subtle);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.quick-search-snippet {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ch-color-text-subtle);
}

.quick-search-hl {
  padding: 0 2px;
  border-radius: 3px;
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-text-strong);
  font-weight: 700;
}

@media (max-width: 640px) {
  .quick-search-row-shell {
    flex-direction: column;
  }

  .quick-search-row-top {
    flex-wrap: wrap;
  }

  .quick-search-link-ref {
    max-width: 150px;
  }
}
</style>
