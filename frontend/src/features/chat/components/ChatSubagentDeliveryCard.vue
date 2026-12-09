<template>
  <div
    class="subagent-delivery"
    data-testid="subagent-delivery-card"
    role="group"
    :aria-label="`Sub-agent result from ${heading}`"
  >
    <div class="subagent-delivery__head">
      <span
        class="subagent-delivery__mark"
        aria-hidden="true"
      >
        <svg
          viewBox="0 0 16 16"
          width="12"
          height="12"
        >
          <path
            d="M8 1.6a2.1 2.1 0 0 1 2.1 2.1v1.4l2.4 1.4a2.1 2.1 0 1 1-1.05 1.82V6.6L8.6 5.0v4.2a2.1 2.1 0 1 1-1.2-.05V5.0l-2.75 1.6v2.15a2.1 2.1 0 1 1-1.05-1.82L6 5.1V3.7A2.1 2.1 0 0 1 8 1.6Z"
            fill="currentColor"
          />
        </svg>
      </span>
      <span class="subagent-delivery__title">{{ heading }}</span>
      <span
        v-if="statusLabel"
        class="subagent-delivery__badge"
        :class="`subagent-delivery__badge--${statusTone}`"
        data-testid="subagent-delivery-status"
      >{{ statusLabel }}</span>
      <span
        v-if="modelLabel"
        class="subagent-delivery__meta"
      >{{ modelLabel }}</span>
      <time
        v-if="clock"
        class="subagent-delivery__clock"
      >{{ clock }}</time>
      <span class="subagent-delivery__actions">
        <button
          v-if="body"
          type="button"
          class="subagent-delivery__toggle"
          data-testid="subagent-delivery-toggle"
          :aria-expanded="expanded"
          @click="expanded = !expanded"
        >
          {{ expanded ? 'Hide result' : 'Show result' }}
        </button>
        <button
          v-if="dockChip"
          type="button"
          class="subagent-delivery__open"
          data-testid="subagent-delivery-open"
          @click="openDrawer($event)"
        >
          Open sub-agent
        </button>
      </span>
    </div>
    <div class="subagent-delivery__detail">
      <p
        v-if="!expanded && summary"
        class="subagent-delivery__summary"
      >
        {{ summary }}
      </p>
      <div
        v-if="expanded"
        class="subagent-delivery__body"
        data-testid="subagent-delivery-body"
        v-text="body"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TimelineTurn } from '../timeline/types'
import { subagentDeliveryBody, subagentDeliveryHeading } from '../timeline/eventValues'
import { findDockChip, useSubagentDock } from '../controllers/subagentDock'
import { useNativeSubagentDock } from '../controllers/nativeSubagentDock'

const props = defineProps<{ turn: TimelineTurn }>()
const expanded = ref(false)
const dock = useSubagentDock()
const nativeDock = useNativeSubagentDock()

const results = computed(() => props.turn.hubMessage?.subagentResults ?? [])
const heading = computed(() => subagentDeliveryHeading(props.turn))
const body = computed(() => subagentDeliveryBody(props.turn.userText))
const summary = computed(() => {
  if (results.value.length > 1) {
    const names = results.value.slice(0, 3).map(result => result.subagentName).join(', ')
    return results.value.length > 3 ? `${names} +${results.value.length - 3} more` : names
  }
  return results.value[0]?.summary ?? ''
})
const statusLabel = computed(() => {
  const status = results.value.length === 1 ? results.value[0].status : null
  if (!status) return ''
  if (status === 'completed') return 'Completed'
  if (status === 'failed') return 'Failed'
  if (status === 'timeout') return 'Timed out'
  if (status === 'cancelled') return 'Cancelled'
  return status
})
const statusTone = computed(() => {
  const status = results.value.length === 1 ? results.value[0].status : null
  if (status === 'failed' || status === 'timeout') return 'warning'
  if (status === 'cancelled') return 'muted'
  return 'ok'
})
const modelLabel = computed(() => {
  const only = results.value.length === 1 ? results.value[0] : null
  if (!only) return ''
  if (only.provider && only.model) return `${only.provider}/${only.model}`
  return only.provider ?? only.model ?? ''
})
const clock = computed(() => {
  const started = props.turn.startedAt
  if (!started) return ''
  const stamp = new Date(started)
  if (Number.isNaN(stamp.getTime())) return ''
  return stamp.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
})
const dockChip = computed(() => {
  const id = results.value[0]?.subagentId ?? null
  return findDockChip(dock, id)
})

function openDrawer(event: Event) {
  const chip = dockChip.value
  if (!chip) return
  nativeDock?.open(chip, event.currentTarget as HTMLElement, null)
}
</script>

<style scoped>
.subagent-delivery {
  max-width: 100%;
  padding: 6px 10px;
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-subtle, var(--ch-color-surface));
  color: var(--ch-color-text-muted);
  font-size: 12.5px;
  line-height: 1.45;
}

.subagent-delivery__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
}

.subagent-delivery__mark {
  display: inline-grid;
  place-items: center;
  width: 16px;
  height: 16px;
  flex: none;
  border-radius: 4px;
  color: var(--ch-color-accent);
  background: color-mix(in srgb, var(--ch-color-accent) 14%, transparent);
}

.subagent-delivery__title {
  color: var(--ch-color-text);
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.subagent-delivery__badge {
  flex: none;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.01em;
  color: var(--ch-color-text);
  background: var(--ch-color-surface-control);
}

.subagent-delivery__badge--ok {
  color: var(--ch-color-accent);
  background: color-mix(in srgb, var(--ch-color-accent) 12%, transparent);
}

.subagent-delivery__badge--warning {
  color: var(--ch-color-warning-strong, var(--ch-color-text));
  background: color-mix(in srgb, var(--ch-color-warning-strong, var(--ch-color-text)) 14%, transparent);
}

.subagent-delivery__badge--muted {
  color: var(--ch-color-text-subtle);
}

.subagent-delivery__meta,
.subagent-delivery__clock {
  flex: none;
  color: var(--ch-color-text-subtle);
  font-variant-numeric: tabular-nums;
}

.subagent-delivery__actions {
  margin-left: auto;
  display: flex;
  gap: 4px;
}

.subagent-delivery__detail {
  margin-top: 4px;
  padding-left: 22px;
}

.subagent-delivery__summary {
  margin: 0;
  color: var(--ch-color-text-muted);
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.subagent-delivery__body {
  max-height: min(24rem, 45dvh);
  overflow: auto;
  padding: 6px 8px;
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface);
  color: var(--ch-color-text);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

button {
  min-height: 24px;
  padding: 2px 8px;
  border: 0;
  border-radius: var(--ch-radius-sm);
  color: var(--ch-color-accent);
  background: transparent;
  font: inherit;
  cursor: pointer;
}

button:focus-visible {
  outline: 2px solid var(--ch-color-accent);
}

@media (max-width: 768px), (pointer: coarse) {
  button {
    min-height: 44px;
    min-width: 44px;
  }
}
</style>
