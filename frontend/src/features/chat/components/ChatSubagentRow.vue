<template>
  <button
    ref="btnRef"
    type="button"
    class="subagent-row"
    :class="{ 'has-aside': hasAside }"
    :data-testid="`subagent-row-${chip.key}`"
    :data-kind="chip.kind"
    :data-state="chip.state"
    :disabled="!chip.canJump && !chip.canOpen"
    :title="rowTitle"
    @click="onSelect"
  >
    <span
      class="subagent-dot"
      :data-state="chip.state"
      aria-hidden="true"
    />
    <span
      class="subagent-line"
      :class="{ 'span-aside': !age }"
    >
      <span class="subagent-name">{{ displayName }}</span>
      <span
        v-if="linkedTask"
        class="subagent-task-badge"
        :data-tone="linkedTask.tone"
      >Task · {{ linkedTask.stageLabel }}</span>
      <span
        v-else
        class="subagent-agent"
      >{{ chip.agentType }}</span>
    </span>
    <span
      v-if="age"
      class="subagent-time"
    >{{ age }}</span>
    <span
      class="subagent-summary"
      :class="{ 'span-aside': !actionLabel }"
    >{{ chip.summary }}</span>
    <span
      v-if="actionLabel"
      class="subagent-action"
      :class="{ 'is-task-action': Boolean(linkedTask) }"
      aria-hidden="true"
    >{{ actionLabel }} ›</span>
  </button>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useNativeSubagentDock } from '../controllers/nativeSubagentDock'
import { openWorkspaceTaskInspector } from '../controllers/workInspector'
import {
  isAwaitingAcceptance,
  relativeSubagentTime,
  subagentDisplayName,
  type SubagentDockRow,
  type SubagentJumpChip,
} from '../presentation/subagentJump'

const props = defineProps<{
  chip: SubagentDockRow
  nowMs?: number
}>()

const emit = defineEmits<{
  (event: 'jump', chip: SubagentJumpChip): void
  (event: 'open', chip: SubagentDockRow, source: HTMLElement | null): void
}>()

const nativeDock = useNativeSubagentDock()
const btnRef = ref<HTMLButtonElement | null>(null)

const linkedTask = computed(() => (props.chip.kind === 'hub' ? props.chip.linkedTask : undefined))
const displayName = computed(() => subagentDisplayName(props.chip.name))
const age = computed(() => relativeSubagentTime(props.chip.createdAt, props.nowMs))

const actionLabel = computed(() => {
  if (linkedTask.value) {
    if (isAwaitingAcceptance(linkedTask.value)) return '验收'
    if (linkedTask.value.status === 'done') return 'View'
    return '操控'
  }
  if (props.chip.canOpen) return 'View'
  if (props.chip.canJump) return 'Open'
  return ''
})

const hasAside = computed(() => Boolean(age.value || actionLabel.value))

const rowTitle = computed(() => {
  if (linkedTask.value) {
    return `${props.chip.name} — 关联 Task ${linkedTask.value.code}（${linkedTask.value.stageLabel}）`
  }
  return `${props.chip.name} — ${props.chip.stateLabel}`
})

function onSelect() {
  if (linkedTask.value) {
    nativeDock?.close()
    openWorkspaceTaskInspector(linkedTask.value)
    return
  }
  if (props.chip.canOpen) {
    emit('open', props.chip, btnRef.value)
    return
  }
  if (props.chip.kind !== 'hub' || !props.chip.canJump) return
  emit('jump', props.chip)
}
</script>

<style scoped>
.subagent-row {
  display: grid;
  grid-template-columns: 7px minmax(0, 1fr);
  column-gap: 9px;
  row-gap: 2px;
  align-items: center;
  width: 100%;
  min-height: 36px;
  padding: 7px 10px;
  border: 0;
  border-radius: var(--ch-radius-md);
  background: none;
  color: var(--ch-color-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.subagent-row.has-aside {
  grid-template-columns: 7px minmax(0, 1fr) auto;
}

.subagent-row:hover:not(:disabled) {
  background-color: var(--ch-color-surface-hover);
}

.subagent-row:focus-visible {
  outline: 2px solid var(--ch-color-accent);
  outline-offset: -2px;
}

.subagent-row:disabled {
  cursor: default;
}

.subagent-dot {
  grid-column: 1;
  grid-row: 1;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background-color: var(--ch-color-text-subtle);
}

.subagent-dot[data-state='running'] {
  background-color: var(--ch-color-accent);
  animation: subagent-pulse 1.5s ease-in-out infinite;
}

.subagent-dot[data-state='completed'] {
  background-color: var(--ch-color-success);
}

.subagent-dot[data-state='failed'],
.subagent-dot[data-state='timeout'] {
  background-color: var(--ch-color-danger);
}

.subagent-line {
  grid-column: 2;
  grid-row: 1;
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.subagent-line.span-aside {
  grid-column: 2 / -1;
}

.subagent-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  font-weight: 600;
  color: var(--ch-color-text-strong);
}

.subagent-agent {
  flex: none;
  font-size: 10.5px;
  color: var(--ch-color-text-subtle);
}

.subagent-task-badge {
  flex: none;
  font-size: 9.5px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.subagent-task-badge[data-tone='working'] {
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-accent);
}

.subagent-task-badge[data-tone='review'] {
  background: var(--ch-color-success-bg);
  color: var(--ch-color-success);
}

.subagent-task-badge[data-tone='attention'] {
  background: var(--ch-color-warning-bg);
  color: var(--ch-color-warning);
}

.subagent-time {
  grid-column: 3;
  grid-row: 1;
  justify-self: end;
  font-size: 10px;
  color: var(--ch-color-text-subtle);
  white-space: nowrap;
}

.subagent-summary {
  grid-column: 2;
  grid-row: 2;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.subagent-summary.span-aside {
  grid-column: 2 / -1;
}

.subagent-action {
  grid-column: 3;
  grid-row: 2;
  justify-self: end;
  font-size: 10.5px;
  font-weight: 500;
  color: var(--ch-color-accent);
  opacity: 0.78;
  white-space: nowrap;
}

.subagent-action.is-task-action {
  font-weight: 600;
  opacity: 1;
}

.subagent-row:hover:not(:disabled) .subagent-action,
.subagent-row:focus-visible:not(:disabled) .subagent-action {
  opacity: 1;
}

@keyframes subagent-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}

@media (prefers-reduced-motion: reduce) {
  .subagent-dot[data-state='running'] {
    animation: none;
  }
}

@media (pointer: coarse) {
  .subagent-row {
    min-height: 44px;
    padding: 9px 10px;
  }
}
</style>
