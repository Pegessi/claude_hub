<template>
  <div
    v-if="counts.total > 0"
    ref="rootRef"
    class="subagent-dock unified-work-dock"
    :class="{ 'is-rail': railMode, 'is-popover': showPopover }"
    data-testid="subagent-dock"
  >
    <button
      ref="triggerRef"
      type="button"
      class="work-dock-pill"
      :class="{
        'is-running': runningCount > 0,
        'is-attention': attentionTotal > 0 && runningCount === 0,
        'is-open': railFits ? railMode : open,
      }"
      data-testid="subagent-dock-pill"
      :aria-haspopup="railFits ? undefined : 'dialog'"
      :aria-expanded="railFits ? railMode : open"
      :aria-controls="railMode ? railId : (open ? revealId : undefined)"
      :title="pillTitle"
      @click="toggle"
      @keydown.esc="onEscape"
    >
      <span
        class="work-dock-dot"
        :class="{
          'is-running': runningCount > 0,
          'is-attention': attentionTotal > 0 && runningCount === 0,
        }"
        aria-hidden="true"
      />
      <span class="work-dock-label">{{ pillLabel }}</span>
      <span
        v-if="!isMobile"
        class="work-dock-chevron"
        :class="{ 'is-open': railFits ? railMode : open }"
        aria-hidden="true"
      />
    </button>

    <!-- Desktop / Tablet Popover. While it is open the dock drops its own
         positioning (`.is-popover`), so the panel anchors to .pane-chrome's
         right edge — 8px inside the pane — instead of the dock's, which sits
         left of the session-name pill and would push the panel past a narrow
         pane's left edge. -->
    <div
      v-if="showPopover"
      :id="popoverId"
      class="work-dock-popover"
      :style="popoverStyle"
      role="dialog"
      aria-label="Subagents"
      data-testid="subagent-popover"
      @click.stop
    >
      <header class="work-dock-popover-head">
        <strong>Subagents</strong>
        <span class="work-dock-popover-count">{{ unifiedChips.length }}</span>
      </header>
      <div class="work-dock-popover-body">
        <ChatSubagentList
          :chips="unifiedChips"
          :now-ms="now"
          @jump="onSubagentJump"
          @open="onNativeOpen"
        />
      </div>
    </div>

    <!-- Wide-screen Right Gutter Rail. Teleported into .terminal-pane so
         top/right resolve against the pane box (never the 24px .pane-chrome).
         Height hugs content as a compact floating glass card and caps above
         the bottom efficiency banner / composer stack. -->
    <Teleport
      v-if="railMode"
      :to="paneEl ?? 'body'"
      :disabled="!paneEl"
    >
      <aside
        :id="railId"
        class="subagent-rail work-dock-rail"
        :style="railStyle"
        aria-label="Subagents"
        data-testid="subagent-rail"
      >
        <ChatSubagentList
          :chips="unifiedChips"
          :now-ms="now"
          @jump="onSubagentJump"
          @open="onNativeOpen"
        />
      </aside>
    </Teleport>

    <!-- Mobile Bottom Sheet -->
    <ChatSubagentSheet
      v-if="open && isMobile"
      :id="sheetId"
      :chips="unifiedChips"
      :now-ms="now"
      @close="closeAndFocusPill"
      @jump="onSubagentJump"
      @open="onNativeOpen"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue'
import { useViewport } from '@/composables/useViewport'
import { useAppStore } from '@/stores/appStore'
import type { TerminalTab } from '@/types'
import { useNativeSubagentDock } from '../controllers/nativeSubagentDock'
import { useTabDelegatedWork } from '../controllers/useTabDelegatedWork'
import { useWorkInspector } from '../controllers/workInspector'
import {
  mergeTaskCardsIntoSubagentChips,
  subagentWorkDockBreakdown,
  type SubagentDockRow,
  type SubagentJumpChip,
} from '../presentation/subagentJump'
import {
  CHAT_COLUMN_PX,
  RAIL_GUTTER_INSET_PX,
  RAIL_MIN_PX,
  RAIL_MIN_VISIBLE_HEIGHT_PX,
  computePopoverMaxHeight,
  computePopoverMaxWidth,
  computeRailMaxHeight,
  computeRailWidth,
} from '../presentation/workDockLayout'
import ChatSubagentList from './ChatSubagentList.vue'
import ChatSubagentSheet from './ChatSubagentSheet.vue'

const COLLAPSED_KEY = 'claude-hub:subagent-rail-collapsed'

function readCollapsed(): boolean {
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}

function writeCollapsed(value: boolean) {
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(COLLAPSED_KEY, value ? '1' : '0')
    }
  } catch {
    // Storage is optional; the choice still holds for this page view.
  }
}

const props = defineProps<{
  tabId: string
  tab?: TerminalTab | null
  managedChat?: boolean
  chips?: readonly SubagentDockRow[]
}>()

const emit = defineEmits<{
  (event: 'jump', chip: SubagentJumpChip): void
}>()

const appStore = useAppStore()
const nativeDock = useNativeSubagentDock()
const { isMobile } = useViewport()
const { inspectedTask } = useWorkInspector()

const tabIdRef = computed(() => props.tabId)
const isActiveRef = computed(() => Boolean(props.tabId) && !props.managedChat && !props.tab?.archived)
const { cards: taskCards } = useTabDelegatedWork(tabIdRef, isActiveRef)

const rootRef = ref<HTMLElement | null>(null)
const triggerRef = ref<HTMLButtonElement | null>(null)
/** The .terminal-pane box this dock belongs to; the wide-screen rail anchors
 *  to it, never to the 24px-high .pane-chrome flex row. */
const paneEl = ref<HTMLElement | null>(null)
const open = ref(false)
const userCollapsed = ref(readCollapsed())
const paneWidth = ref(0)
const paneHeight = ref(0)
const bottomInset = ref<number | null>(null)
const now = ref(Date.now())

const uid = useId()
const popoverId = `work-dock-popover-${uid}`
const sheetId = `work-dock-sheet-${uid}`
const railId = `work-dock-rail-${uid}`
const revealId = computed(() => (isMobile.value ? sheetId : popoverId))

const baseSubagentChips = computed<readonly SubagentDockRow[]>(
  () => props.chips ?? nativeDock?.rows.value ?? [],
)

const unifiedChips = computed(() =>
  mergeTaskCardsIntoSubagentChips(baseSubagentChips.value, taskCards.value),
)

const counts = computed(() => subagentWorkDockBreakdown(unifiedChips.value))

const runningCount = computed(() => counts.value.running)
const pendingCount = computed(() => counts.value.pendingApproval)
const failCount = computed(() => counts.value.needsAttention)
const attentionTotal = computed(() => pendingCount.value + failCount.value)

const pillLabel = computed(() => {
  const parts: string[] = []
  if (runningCount.value > 0) parts.push(`${runningCount.value} 运行中`)
  if (pendingCount.value > 0) parts.push(`${pendingCount.value} 待验收`)
  if (failCount.value > 0) parts.push(`${failCount.value} 需介入`)
  if (parts.length > 0) {
    if (isMobile.value && parts.length > 1) return `${parts[0]} +${parts.length - 1}`
    return parts.join(' · ')
  }
  return `Subagents (${counts.value.total})`
})

const pillTitle = computed(() => {
  return `Subagents：共 ${counts.value.total} 个（${runningCount.value} 运行中，${pendingCount.value} 待验收，${failCount.value} 需介入）`
})

const gutter = computed(() => (paneWidth.value - CHAT_COLUMN_PX) / 2 - RAIL_GUTTER_INSET_PX)
const railFits = computed(() => !isMobile.value && gutter.value >= RAIL_MIN_PX)
const railMode = computed(() => railFits.value && !userCollapsed.value)
const railStyle = computed(() => {
  const style: Record<string, string> = {
    width: `${computeRailWidth(gutter.value)}px`,
  }
  const maxHeight = computeRailMaxHeight(paneHeight.value, bottomInset.value)
  if (maxHeight !== null) {
    style.maxHeight = `${maxHeight}px`
    if (maxHeight < RAIL_MIN_VISIBLE_HEIGHT_PX) {
      // Timeline is squeezed below a single row; suppress the passive rail's
      // border/shadow so it never touches the bottom banner or composer.
      style.visibility = 'hidden'
      style.pointerEvents = 'none'
    }
  }
  return style
})

/** The desktop popover renders only in this state; `.is-popover` hands its
 *  containing block to `.pane-chrome` for exactly as long as it is on screen. */
const showPopover = computed(() => open.value && !railFits.value && !isMobile.value)

const popoverStyle = computed(() => {
  const style: Record<string, string> = {}
  // Anchored to the pane's right edge (see `.subagent-dock.is-popover`); keep
  // the panel inside the pane so `overflow: hidden` never cuts its left column
  // (status dots, row titles) on a narrow desktop pane or a split pane.
  const maxWidth = computePopoverMaxWidth(paneWidth.value)
  if (maxWidth !== null) {
    style.maxWidth = `${maxWidth}px`
  }
  // Bound height above the bottom efficiency banner / Goal bar / inbox /
  // composer stack (and always within the pane box) so scrolling rows never
  // cover the input area or clip outside `.terminal-pane`.
  const maxHeight = computePopoverMaxHeight(paneHeight.value, bottomInset.value)
  if (maxHeight !== null) {
    style.maxHeight = `${maxHeight}px`
  }
  return style
})

let resizeObserver: ResizeObserver | null = null
let paneStructureObserver: MutationObserver | null = null
let observedPane: HTMLElement | null = null
let observedTimeline: HTMLElement | null = null
let observedStructureHost: HTMLElement | null = null
let observedStructuredPane: HTMLElement | null = null
let clockTimer: ReturnType<typeof setInterval> | null = null

function startClock() {
  if (clockTimer !== null) return
  clockTimer = setInterval(() => {
    if (typeof document === 'undefined' || !document.hidden) {
      now.value = Date.now()
    }
  }, 30_000)
}

function stopClock() {
  if (clockTimer !== null) {
    clearInterval(clockTimer)
    clockTimer = null
  }
}

function measureBottomInset(pane: HTMLElement) {
  const timeline = pane.querySelector<HTMLElement>('.structured-timeline')
  if (!timeline) {
    bottomInset.value = null
    return
  }
  const paneRect = pane.getBoundingClientRect()
  const timelineRect = timeline.getBoundingClientRect()
  if (
    paneRect.height <= 0 ||
    (timelineRect.width <= 0 && timelineRect.height <= 0 && timelineRect.bottom <= 0)
  ) {
    bottomInset.value = null
    return
  }
  const timelineBottom = Math.floor(timelineRect.bottom - (paneRect.top + pane.clientTop))
  bottomInset.value = Math.max(0, pane.clientHeight - timelineBottom)
}

function syncTimelineObserver(pane: HTMLElement) {
  const nextTimeline = pane.querySelector<HTMLElement>('.structured-timeline')
  if (nextTimeline === observedTimeline) return
  if (observedTimeline) {
    resizeObserver?.unobserve(observedTimeline)
  }
  observedTimeline = nextTimeline
  if (observedTimeline) {
    resizeObserver?.observe(observedTimeline)
  }
}

function syncStructureObserver(pane: HTMLElement) {
  if (typeof MutationObserver === 'undefined') return
  const nextHost = pane.querySelector<HTMLElement>('.pane-structured') ?? pane
  const nextStructuredPane = pane.querySelector<HTMLElement>('.structured-pane')
  if (
    nextHost === observedStructureHost &&
    nextStructuredPane === observedStructuredPane &&
    paneStructureObserver
  ) {
    return
  }
  paneStructureObserver?.disconnect()
  observedStructureHost = nextHost
  observedStructuredPane = nextStructuredPane
  paneStructureObserver = new MutationObserver(() => {
    syncStructureObserver(pane)
    syncTimelineObserver(pane)
    measureBottomInset(pane)
  })
  paneStructureObserver.observe(nextHost, { childList: true })
  if (nextStructuredPane && nextStructuredPane !== nextHost) {
    paneStructureObserver.observe(nextStructuredPane, { childList: true })
  }
}

function disconnectPaneObservers() {
  resizeObserver?.disconnect()
  resizeObserver = null
  paneStructureObserver?.disconnect()
  paneStructureObserver = null
  observedPane = null
  observedTimeline = null
  observedStructureHost = null
  observedStructuredPane = null
}

function attachPaneObservers() {
  const pane = rootRef.value?.closest<HTMLElement>('.terminal-pane') ?? null
  if (!pane) return
  paneEl.value = pane
  if (pane !== observedPane) {
    disconnectPaneObservers()
    observedPane = pane
    paneWidth.value = pane.clientWidth
    paneHeight.value = pane.clientHeight
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(entries => {
        const paneEntry = entries.find(entry => entry.target === pane)
        const rect = paneEntry?.contentRect
        paneWidth.value = rect?.width ?? pane.clientWidth
        paneHeight.value = rect?.height ?? pane.clientHeight
        syncStructureObserver(pane)
        syncTimelineObserver(pane)
        measureBottomInset(pane)
      })
      resizeObserver.observe(pane)
    }
  }
  syncStructureObserver(pane)
  syncTimelineObserver(pane)
  measureBottomInset(pane)
}

onMounted(() => {
  attachPaneObservers()
  if (counts.value.total > 0) startClock()
})

watch(
  () => counts.value.total > 0,
  present => {
    if (!present) {
      open.value = false
      stopClock()
      return
    }
    startClock()
    void nextTick(attachPaneObservers)
  },
)

watch(
  () => props.tabId,
  () => {
    void nextTick(() => {
      if (observedPane) {
        syncStructureObserver(observedPane)
        syncTimelineObserver(observedPane)
        measureBottomInset(observedPane)
      } else {
        attachPaneObservers()
      }
    })
  },
)

watch(railFits, fits => {
  if (fits) open.value = false
})

watch(isMobile, () => {
  if (open.value) closeAndFocusPill()
})

watch(inspectedTask, target => {
  if (target) open.value = false
})

function toggle() {
  now.value = Date.now()
  if (observedPane) {
    syncTimelineObserver(observedPane)
    measureBottomInset(observedPane)
  }
  if (railFits.value) {
    const nextCollapsed = !userCollapsed.value
    userCollapsed.value = nextCollapsed
    writeCollapsed(nextCollapsed)
    return
  }
  open.value = !open.value
}

function close() {
  open.value = false
}

function closeAndFocusPill() {
  open.value = false
  triggerRef.value?.focus()
}

function onEscape(event: KeyboardEvent) {
  if (!open.value) return
  event.stopPropagation()
  closeAndFocusPill()
}

function onSubagentJump(chip: SubagentJumpChip) {
  close()
  emit('jump', chip)
}

function onNativeOpen(chip: SubagentDockRow, source: HTMLElement | null) {
  open.value = false
  nativeDock?.open(chip, source, triggerRef.value)
}

function onOutsidePointer(event: PointerEvent) {
  if (!open.value || isMobile.value) return
  const root = rootRef.value
  const target = event.target as Node | null
  if (root && target && !root.contains(target)) {
    open.value = false
  }
}

function onDismissKey(event: KeyboardEvent) {
  if (event.key !== 'Escape' || !open.value || event.isComposing) return
  if (appStore?.quickSearchVisible) return
  if (typeof document !== 'undefined' && document.querySelector('dialog[open]') !== null) return
  event.stopPropagation()
  closeAndFocusPill()
}

watch(open, isOpen => {
  if (typeof document === 'undefined') return
  if (isOpen) {
    document.addEventListener('keydown', onDismissKey, true)
    document.addEventListener('pointerdown', onOutsidePointer, true)
  } else {
    document.removeEventListener('keydown', onDismissKey, true)
    document.removeEventListener('pointerdown', onOutsidePointer, true)
  }
})

onBeforeUnmount(() => {
  disconnectPaneObservers()
  stopClock()
  if (typeof document !== 'undefined') {
    document.removeEventListener('keydown', onDismissKey, true)
    document.removeEventListener('pointerdown', onOutsidePointer, true)
  }
})
</script>

<style scoped>
.subagent-dock {
  position: relative;
  display: flex;
  align-items: center;
  flex: none;
}

.subagent-dock.is-rail {
  position: static;
}

/* While the desktop popover is open the dock must not stay its containing
   block. Anchored to the dock (the left-most .pane-chrome child, with the
   session-name pill and Feishu trigger to its right) a 376px panel starts left
   of a narrow pane's edge and .terminal-pane's overflow: hidden cuts its left
   column. Static hands the anchor to .pane-chrome, whose right edge sits 8px
   inside the pane; the panel stays a DOM child of the dock, so outside-pointer
   dismissal keeps working. */
.subagent-dock.is-popover {
  position: static;
}

/* Matches .pane-session-name and FeishuBindingPanel .trigger (24px raised chrome pill). */
.work-dock-pill {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  box-sizing: border-box;
  height: var(--pane-chrome-control-size, 24px);
  margin: 0;
  padding: 0 9px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 999px;
  background: var(--ch-color-surface-raised);
  box-shadow: 0 1px 4px var(--ch-shadow-color-soft);
  color: var(--ch-color-text-muted);
  font: inherit;
  font-size: 11px;
  font-weight: 500;
  line-height: 1.5;
  white-space: nowrap;
  cursor: pointer;
  transition:
    color var(--ch-motion-fast),
    border-color var(--ch-motion-fast),
    background-color var(--ch-motion-fast);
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
  border-color: color-mix(in srgb, var(--ch-color-warning) 50%, var(--ch-color-border-muted));
}

.work-dock-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background-color: var(--ch-color-text-subtle);
  flex-shrink: 0;
}

.work-dock-dot.is-running {
  background-color: var(--ch-color-accent);
  animation: dock-pulse 1.5s ease-in-out infinite;
}

.work-dock-dot.is-attention {
  background-color: var(--ch-color-warning);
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

.work-dock-popover {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 45;
  width: min(376px, calc(100vw - 24px));
  max-height: min(440px, 68vh);
  display: flex;
  flex-direction: column;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-lg);
  background-color: var(--ch-color-surface-raised);
  box-shadow: var(--ch-shadow-popover);
  overflow: hidden;
}

.work-dock-popover-head {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 12px 6px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  font-size: 12px;
  color: var(--ch-color-text-strong);
}

.work-dock-popover-count {
  font-size: 11px;
  color: var(--ch-color-text-subtle);
  font-variant-numeric: tabular-nums;
}

.work-dock-popover-body {
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 6px;
}

/* Teleported into .terminal-pane: top/right align with .pane-chrome
   (top 6px + height 24px + 8px gap, right 8px), and z-index sits above
   .pane-structured (2) while staying below .pane-chrome (5). Height hugs
   content as a compact frosted-glass card, with dynamic inline max-height
   keeping it strictly above the bottom efficiency banner and composer. */
.work-dock-rail {
  position: absolute;
  top: 38px;
  right: 8px;
  z-index: 3;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  gap: 2px;
  max-height: min(70vh, 560px);
  padding: 4px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-lg);
  background: color-mix(in srgb, var(--ch-color-surface-raised) 88%, transparent);
  -webkit-backdrop-filter: blur(8px);
  backdrop-filter: blur(8px);
  box-shadow: 0 4px 16px var(--ch-shadow-color-soft);
  overflow-y: auto;
  overscroll-behavior: contain;
  animation: subagent-rail-in var(--ch-motion-standard, 160ms) ease-out;
}

.subagent-rail :deep(.subagent-action:not(.is-task-action)) {
  opacity: 0;
  transition: opacity 0.14s ease;
}

.subagent-rail :deep(.subagent-row:hover .subagent-action),
.subagent-rail :deep(.subagent-row:focus-visible .subagent-action) {
  opacity: 1;
}

@keyframes subagent-rail-in {
  from {
    opacity: 0;
    transform: translateY(-4px);
  }
}

@keyframes dock-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

@media (max-width: 767px) {
  .work-dock-pill {
    gap: 5px;
    padding: 0 8px;
  }
}

/* Invisible touch-target expansion so coarse pointers get a comfortable 36px
   tap zone while keeping the visual pill strictly aligned to 24px siblings. */
@media (pointer: coarse) {
  .work-dock-pill::after {
    content: '';
    position: absolute;
    inset: -6px -2px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .work-dock-pill,
  .work-dock-chevron,
  .subagent-rail :deep(.subagent-action) {
    transition: none;
  }

  .work-dock-dot.is-running,
  .work-dock-rail {
    animation: none;
  }
}
</style>
