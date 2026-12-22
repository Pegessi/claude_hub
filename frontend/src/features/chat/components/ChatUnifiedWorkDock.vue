<template>
  <div
    v-if="counts.total > 0"
    ref="rootRef"
    class="work-dock"
    :class="{ 'is-rail': railMode }"
    data-testid="unified-work-dock"
    @keydown.esc="onEscape"
  >
    <button
      ref="triggerRef"
      type="button"
      class="work-dock-pill"
      :class="{
        'is-running': counts.running > 0,
        'is-attention': attentionCount > 0 && counts.running === 0,
        'is-open': open || railMode,
      }"
      data-testid="subagent-dock-pill"
      :aria-haspopup="railFits ? undefined : 'dialog'"
      :aria-expanded="railFits ? railMode : open"
      :aria-controls="railMode ? railId : (open ? revealId : undefined)"
      :aria-label="`Subagents: ${pillLabel}`"
      :title="pillTooltip"
      @click.stop="toggle"
    >
      <span
        class="work-dock-dot"
        :class="{
          'is-running': counts.running > 0,
          'is-attention': attentionCount > 0 && counts.running === 0,
        }"
        aria-hidden="true"
      />
      <span class="work-dock-label">{{ pillLabel }}</span>
      <span
        v-if="railFits || !isMobile"
        class="work-dock-chevron"
        :class="{ 'is-open': railFits ? railMode : open }"
        aria-hidden="true"
      />
    </button>

    <!-- Wide panes: unified Subagents right-gutter rail (Task-backed rows
         simply carry a compact Task stage badge & open live Steer/Approve). -->
    <section
      v-if="railMode"
      :id="railId"
      class="work-rail"
      data-testid="subagent-rail"
      aria-label="Subagents"
      :style="{ width: `${railWidth}px` }"
      @click.stop
    >
      <ul class="subagent-rail-rows">
        <li
          v-for="chip in railChips"
          :key="chip.key"
          :class="{ 'is-history': chip.group === 'earlier' }"
        >
          <ChatSubagentRow
            :chip="chip"
            :now-ms="nowMs"
            @jump="emit('jump', $event)"
            @open="onNativeOpen"
          />
        </li>
      </ul>
      <button
        v-if="hiddenCount > 0 || showAll"
        type="button"
        class="subagent-rail-more"
        data-testid="subagent-rail-more"
        @click="showAll = !showAll"
      >
        {{ showAll ? 'Show less' : `${hiddenCount} more` }}
      </button>
    </section>

    <!-- Narrow/Collapsed Desktop Unified Subagents Popover -->
    <div
      v-if="open && !isMobile"
      :id="popoverId"
      class="work-popover"
      data-testid="unified-work-popover"
      role="dialog"
      aria-label="Subagents"
      @click.stop
    >
      <header class="work-popover-head">
        <strong>Subagents</strong>
        <span class="work-popover-count">{{ counts.total }}</span>
      </header>

      <div class="work-popover-body">
        <ChatSubagentList
          :chips="unifiedChips"
          :now-ms="nowMs"
          @jump="onJump"
          @open="onNativeOpen"
        />
      </div>
    </div>

    <!-- Mobile bottom sheet -->
    <ChatSubagentSheet
      v-if="open && isMobile"
      :id="sheetId"
      :chips="unifiedChips"
      :now-ms="nowMs"
      @close="close(true)"
      @jump="onJump"
      @open="onNativeOpen"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, toRef, watch } from 'vue'
import { useViewport } from '@/composables/useViewport'
import type { TerminalTab } from '@/types'
import {
  mergeTaskCardsIntoSubagentChips,
  subagentDockCounts,
  type SubagentDockRow,
  type SubagentJumpChip,
} from '../presentation/subagentJump'
import { useNativeSubagentDock } from '../controllers/nativeSubagentDock'
import { useTabDelegatedWork } from '../controllers/useTabDelegatedWork'
import ChatSubagentList from './ChatSubagentList.vue'
import ChatSubagentRow from './ChatSubagentRow.vue'
import ChatSubagentSheet from './ChatSubagentSheet.vue'

const props = defineProps<{
  tabId: string
  tab?: TerminalTab
  managedChat?: boolean
  chips: SubagentDockRow[]
}>()

const emit = defineEmits<{
  (event: 'jump', chip: SubagentJumpChip): void
}>()

const CHAT_COLUMN_PX = 900
const RAIL_MIN_PX = 230
const RAIL_MAX_PX = 300
const RAIL_LIMIT = 5
const COLLAPSED_KEY = 'claude-hub:subagent-rail-collapsed'

const uid = Math.random().toString(36).slice(2, 8)
const popoverId = `subagent-popover-${uid}`
const railId = `subagent-rail-${uid}`
const sheetId = `subagent-sheet-${uid}`

const { isMobile } = useViewport()
const nativeDock = useNativeSubagentDock()

const tabIdRef = toRef(props, 'tabId')
const isActiveRef = computed(() => Boolean(props.tabId) && !props.managedChat && !props.tab?.archived)
const {
  cards: taskCards,
  attentionCount,
  refresh: refreshTasks,
} = useTabDelegatedWork(tabIdRef, isActiveRef)

// Single unified Subagents list: plain subagents + Task-linked subagents merged seamlessly.
const unifiedChips = computed(() => mergeTaskCardsIntoSubagentChips(props.chips, taskCards.value))
const counts = computed(() => subagentDockCounts(unifiedChips.value))

const pillLabel = computed(() => {
  const parts: string[] = []
  if (counts.value.running > 0) parts.push(`${counts.value.running} 运行中`)
  if (attentionCount.value > 0) parts.push(`${attentionCount.value} 待验收`)
  if (parts.length > 0) return parts.join(' · ')
  return `${counts.value.total} Subagent${counts.value.total > 1 ? 's' : ''}`
})

const open = ref(false)
const showAll = ref(false)
const nowMs = ref(Date.now())
const rootRef = ref<HTMLElement | null>(null)
const triggerRef = ref<HTMLButtonElement | null>(null)
const paneWidth = ref(0)
const userCollapsed = ref(readCollapsed())

const revealId = computed(() => (isMobile.value ? sheetId : popoverId))
const gutter = computed(() => (paneWidth.value - CHAT_COLUMN_PX) / 2 - 24)
const railFits = computed(() => !isMobile.value && gutter.value >= RAIL_MIN_PX && counts.value.total > 0)
const railMode = computed(() => railFits.value && !userCollapsed.value)
const railWidth = computed(() => Math.min(RAIL_MAX_PX, Math.floor(gutter.value)))

const pillTooltip = computed(() => {
  if (railFits.value) {
    return railMode.value ? 'Collapse Subagents' : 'Show Subagents'
  }
  return 'Subagents'
})

const orderedChips = computed(() => [
  ...unifiedChips.value.filter(chip => chip.group === 'active'),
  ...unifiedChips.value.filter(chip => chip.group === 'earlier'),
])
const railChips = computed(() =>
  showAll.value ? orderedChips.value : orderedChips.value.slice(0, RAIL_LIMIT),
)
const hiddenCount = computed(() => orderedChips.value.length - railChips.value.length)

function readCollapsed(): boolean {
  try {
    return localStorage.getItem(COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}

function setCollapsed(value: boolean) {
  userCollapsed.value = value
  try {
    localStorage.setItem(COLLAPSED_KEY, value ? '1' : '0')
  } catch {
    // Ignore storage quota / privacy errors.
  }
}

function toggle() {
  nowMs.value = Date.now()
  if (railFits.value) {
    open.value = false
    setCollapsed(!userCollapsed.value)
    return
  }
  if (open.value) {
    close(false)
    return
  }
  open.value = true
  void refreshTasks()
}

function close(restoreFocus: boolean) {
  if (!open.value) return
  open.value = false
  if (restoreFocus) void nextTick(() => triggerRef.value?.focus())
}

function onEscape(event: KeyboardEvent) {
  if (!open.value) return
  event.stopPropagation()
  close(true)
}

function onJump(chip: SubagentJumpChip) {
  close(false)
  emit('jump', chip)
}

function onNativeOpen(chip: SubagentDockRow, source: HTMLElement | null) {
  close(false)
  nativeDock?.open(chip, source, triggerRef.value)
}

function onOutsidePointer(event: PointerEvent) {
  if (rootRef.value && !rootRef.value.contains(event.target as Node)) close(false)
}

function onDismissKey(event: KeyboardEvent) {
  if (event.key !== 'Escape' || !open.value) return
  event.preventDefault()
  event.stopPropagation()
  close(true)
}

function syncDismissListeners() {
  if (open.value && !isMobile.value) {
    document.addEventListener('pointerdown', onOutsidePointer, true)
  } else {
    document.removeEventListener('pointerdown', onOutsidePointer, true)
  }
  if (open.value) {
    document.addEventListener('keydown', onDismissKey, true)
  } else {
    document.removeEventListener('keydown', onDismissKey, true)
  }
}

watch(open, syncDismissListeners)

watch(railFits, fits => {
  if (fits) open.value = false
})

watch(() => counts.value.total, total => {
  if (total === 0) open.value = false
})

watch(isMobile, () => {
  if (open.value) close(true)
  syncDismissListeners()
})

const clock = setInterval(() => {
  nowMs.value = Date.now()
}, 30_000)

let observer: ResizeObserver | null = null
let observedPane: Element | null = null

function observePane() {
  const pane = rootRef.value?.closest('.terminal-pane') ?? null
  if (!pane || pane === observedPane) return
  observer?.disconnect()
  observedPane = pane
  paneWidth.value = pane.clientWidth
  observer = new ResizeObserver(entries => {
    for (const entry of entries) paneWidth.value = entry.contentRect.width
  })
  observer.observe(pane)
}

onMounted(observePane)
watch(rootRef, () => void nextTick(observePane))

onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onOutsidePointer, true)
  document.removeEventListener('keydown', onDismissKey, true)
  observer?.disconnect()
  clearInterval(clock)
})
</script>

<style scoped>
.work-dock {
  position: relative;
  display: flex;
  align-items: center;
  flex: none;
  pointer-events: auto;
}

.work-dock.is-rail {
  position: static;
}

.work-dock-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: var(--pane-chrome-control-size, 24px);
  padding: 0 9px;
  border-radius: 999px;
  background: var(--ch-color-surface-raised);
  border: 1px solid var(--ch-color-border-muted);
  box-shadow: 0 1px 4px var(--ch-shadow-color-soft);
  color: var(--ch-color-text-muted);
  font: inherit;
  font-size: 11px;
  font-weight: 500;
  line-height: 1.5;
  white-space: nowrap;
  cursor: pointer;
  outline: none;
  transition:
    color var(--ch-motion-fast),
    border-color var(--ch-motion-fast);
}

.work-dock-pill:hover,
.work-dock-pill.is-open {
  color: var(--ch-color-text-strong);
  border-color: var(--ch-color-border-strong);
}

.work-dock-pill:focus-visible {
  outline: 2px solid var(--ch-color-accent);
  outline-offset: 1px;
}

.work-dock-pill.is-running {
  color: var(--ch-color-text);
  border-color: var(--ch-color-accent-ring);
}

.work-dock-pill.is-attention {
  color: var(--ch-color-warning);
  border-color: color-mix(in srgb, var(--ch-color-warning) 60%, var(--ch-color-border-muted));
}

.work-dock-dot {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ch-color-text-subtle);
}

.work-dock-dot.is-running {
  background: var(--ch-color-accent);
  box-shadow: 0 0 0 0 var(--ch-color-accent-ring);
  animation: work-pulse 1.8s ease-out infinite;
}

.work-dock-dot.is-attention {
  background: var(--ch-color-warning);
}

@keyframes work-pulse {
  70% {
    box-shadow: 0 0 0 5px transparent;
  }
  100% {
    box-shadow: 0 0 0 0 transparent;
  }
}

.work-dock-chevron {
  width: 5px;
  height: 5px;
  margin: -2px 0 0 1px;
  border-right: 1.5px solid currentColor;
  border-bottom: 1.5px solid currentColor;
  opacity: 0.7;
  transform: rotate(45deg);
  transition: transform var(--ch-motion-fast);
}

.work-dock-chevron.is-open {
  margin-top: 2px;
  transform: rotate(-135deg);
}

.work-popover {
  position: absolute;
  top: calc(100% + 8px);
  right: 0;
  width: 380px;
  max-width: min(380px, calc(100vw - 24px));
  max-height: min(580px, calc(100vh - 80px));
  display: flex;
  flex-direction: column;
  border-radius: var(--ch-radius-lg, 12px);
  border: 1px solid var(--ch-color-border-strong, var(--ch-color-border-muted));
  background: var(--ch-color-surface-overlay, var(--ch-color-surface-raised));
  box-shadow: 0 18px 44px rgba(0, 0, 0, 0.42);
  z-index: 60;
  overflow: hidden;
}

.work-popover-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
  font-size: 12px;
  color: var(--ch-color-text-primary);
}

.work-popover-count {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.work-popover-body {
  overflow-y: auto;
  padding: 6px;
}

.work-rail {
  position: absolute;
  top: calc(100% + 8px);
  right: 0;
  z-index: 4;
  display: flex;
  flex-direction: column;
  gap: 2px;
  max-height: min(70vh, 560px);
  padding: 4px;
  border-radius: var(--ch-radius-lg);
  border: 1px solid var(--ch-color-border-muted);
  background: color-mix(in srgb, var(--ch-color-surface-raised) 88%, transparent);
  backdrop-filter: blur(8px);
  box-shadow: 0 4px 16px var(--ch-shadow-color-soft);
  overflow-y: auto;
}

.subagent-rail-rows {
  list-style: none;
  padding: 0;
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.work-rail :deep(.subagent-action) {
  opacity: 0;
  transition: opacity var(--ch-motion-fast);
}

.work-rail :deep(.subagent-row:hover:not(:disabled) .subagent-action),
.work-rail :deep(.subagent-row:focus-visible .subagent-action) {
  opacity: 1;
}

.work-rail .is-history {
  opacity: 0.72;
}

.work-rail .is-history:hover,
.work-rail .is-history:focus-within {
  opacity: 1;
}

.subagent-rail-more {
  align-self: flex-start;
  margin: 2px 6px 3px;
  padding: 2px 4px;
  border: none;
  background: transparent;
  color: var(--ch-color-text-subtle);
  font: inherit;
  font-size: 11px;
  cursor: pointer;
}

.subagent-rail-more:hover {
  color: var(--ch-color-text);
}
</style>
