<template>
  <div
    v-if="isVisible"
    class="chat-efficiency-banner"
    :class="`chat-efficiency-banner--${banner?.severity || 'warning'}`"
    role="status"
    aria-live="polite"
    data-testid="chat-efficiency-banner"
  >
    <span
      class="efficiency-dot"
      :data-severity="banner?.severity || 'warning'"
      aria-hidden="true"
    />
    <span
      class="efficiency-headline"
      :title="banner?.detail || banner?.headline"
    >
      {{ banner?.headline }}
    </span>
    <span
      v-if="metricsBadge"
      class="efficiency-pill"
    >
      {{ metricsBadge }}
    </span>
    <span
      v-if="handoffError"
      class="efficiency-error"
      role="alert"
    >
      {{ handoffError }}
    </span>
    <div class="efficiency-actions">
      <button
        type="button"
        class="efficiency-cta-btn"
        :disabled="isHandingOff"
        data-testid="chat-efficiency-handoff-btn"
        @click="handleHandoff"
      >
        {{ isHandingOff ? '正在开新窗…' : (banner?.cta_label || '开新窗接力') }}
      </button>
      <button
        type="button"
        class="efficiency-dismiss-btn"
        title="本轮不再提示"
        aria-label="本轮关闭提示"
        data-testid="chat-efficiency-dismiss-btn"
        @click="dismissForCurrentRound"
      >
        ×
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { getActivePinia } from 'pinia'
import { useTerminalStore } from '@/stores/terminalStore'
import {
  bannerDismissMemberKey,
  computeIdleCacheRefreshDelayMs,
  formatEfficiencyMetricsBadge,
  shouldDisplayEfficiencyBanner,
  type EfficiencyDismissScope,
  type TabEfficiencyPayload,
} from '../presentation/chatEfficiency'

const props = defineProps<{
  tabId: string
  active: boolean
  turnCount: number
  turnInFlight: boolean
}>()

const payload = ref<TabEfficiencyPayload | null>(null)
const dismissedScope = ref<EfficiencyDismissScope>({
  turnKey: '',
  dismissedKeys: new Set<string>(),
})
const isHandingOff = ref(false)
const handoffError = ref<string | null>(null)

const currentTurnKey = computed(() => `${props.tabId}:${props.turnCount}`)
const banner = computed(() => payload.value?.banner ?? null)
const metricsBadge = computed(() => formatEfficiencyMetricsBadge(payload.value?.snapshot))
const isVisible = computed(() =>
  shouldDisplayEfficiencyBanner(banner.value, dismissedScope.value, currentTurnKey.value),
)

let fetchGeneration = 0
let idleRefreshTimer: ReturnType<typeof setTimeout> | null = null

function clearIdleRefreshTimer() {
  if (idleRefreshTimer !== null) {
    clearTimeout(idleRefreshTimer)
    idleRefreshTimer = null
  }
}

function scheduleIdleRefresh() {
  clearIdleRefreshTimer()
  const delayMs = computeIdleCacheRefreshDelayMs(payload.value?.snapshot, {
    active: props.active,
    turnInFlight: props.turnInFlight,
  })
  if (delayMs === null) return
  idleRefreshTimer = setTimeout(() => {
    idleRefreshTimer = null
    if (props.active && !props.turnInFlight) {
      void refreshEfficiency()
    }
  }, delayMs)
}

async function refreshEfficiency() {
  if (!props.tabId || !props.active || typeof fetch !== 'function') return
  const gen = ++fetchGeneration
  try {
    const res = await fetch(`/api/tabs/${encodeURIComponent(props.tabId)}/efficiency`)
    if (!res.ok) return
    const data = await res.json() as TabEfficiencyPayload
    if (gen === fetchGeneration && data && data.tab_id === props.tabId) {
      payload.value = data
      scheduleIdleRefresh()
    }
  } catch {
    // Fail silent on transient network glitches; never block chat input.
  }
}

function dismissForCurrentRound() {
  const memberKey = bannerDismissMemberKey(banner.value)
  const turnKey = currentTurnKey.value
  const nextKeys =
    dismissedScope.value.turnKey === turnKey
      ? new Set(dismissedScope.value.dismissedKeys)
      : new Set<string>()
  if (memberKey !== null) {
    nextKeys.add(memberKey)
  }
  dismissedScope.value = {
    turnKey,
    dismissedKeys: nextKeys,
  }
  handoffError.value = null
}

async function handleHandoff() {
  if (isHandingOff.value || !props.tabId || !getActivePinia()) return
  isHandingOff.value = true
  handoffError.value = null
  try {
    const terminalStore = useTerminalStore()
    await terminalStore.handoffTabToNewTab(props.tabId)
  } catch (err) {
    handoffError.value = err instanceof Error ? err.message : '创建新窗口失败，请稍后重试'
  } finally {
    isHandingOff.value = false
  }
}

function handleWindowFocusOrVisible() {
  if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
  if (props.active) {
    void refreshEfficiency()
  }
}

watch(
  () => [props.tabId, props.active] as const,
  ([tabId, active], prev) => {
    if (prev && prev[0] !== tabId) {
      clearIdleRefreshTimer()
      payload.value = null
      dismissedScope.value = {
        turnKey: `${tabId}:${props.turnCount}`,
        dismissedKeys: new Set<string>(),
      }
      handoffError.value = null
    }
    if (active) {
      void refreshEfficiency()
    } else {
      clearIdleRefreshTimer()
    }
  },
  { immediate: true },
)

watch(
  () => [props.turnCount, props.turnInFlight] as const,
  ([count, inFlight], prev) => {
    if (prev && prev[0] !== count) {
      dismissedScope.value = {
        turnKey: `${props.tabId}:${count}`,
        dismissedKeys: new Set<string>(),
      }
    }
    if (inFlight) {
      clearIdleRefreshTimer()
    }
    if (!props.active) return
    if (prev && (prev[0] !== count || (prev[1] && !inFlight))) {
      void refreshEfficiency()
    } else if (!inFlight) {
      scheduleIdleRefresh()
    }
  },
)

onMounted(() => {
  if (typeof window !== 'undefined') {
    window.addEventListener('focus', handleWindowFocusOrVisible)
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', handleWindowFocusOrVisible)
  }
})

onUnmounted(() => {
  clearIdleRefreshTimer()
  if (typeof window !== 'undefined') {
    window.removeEventListener('focus', handleWindowFocusOrVisible)
  }
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', handleWindowFocusOrVisible)
  }
})
</script>

<style scoped>
.chat-efficiency-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 32px;
  padding: 0 12px;
  border-top: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
  font-size: 11px;
  line-height: 1.3;
  color: var(--ch-color-text);
}

.chat-efficiency-banner--high {
  background: color-mix(in srgb, var(--ch-color-warning) 10%, var(--ch-color-surface-raised));
  border-top-color: color-mix(in srgb, var(--ch-color-warning) 40%, var(--ch-color-border-muted));
}

.efficiency-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: 0 0 auto;
  background: var(--ch-color-warning);
}

.efficiency-dot[data-severity='high'] {
  background: var(--ch-color-danger, var(--ch-color-warning));
}

.efficiency-headline {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ch-color-text);
  font-weight: 500;
}

.efficiency-pill {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--ch-color-chip-bg);
  color: var(--ch-color-text-muted);
  font-size: 10px;
  font-weight: 600;
  white-space: nowrap;
}

.efficiency-error {
  flex: 0 1 auto;
  color: var(--ch-color-danger, #dc2626);
  font-size: 10px;
  white-space: nowrap;
}

.efficiency-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 0 0 auto;
}

.efficiency-cta-btn {
  height: 22px;
  padding: 0 8px;
  border: 1px solid color-mix(in srgb, var(--ch-color-accent) 45%, transparent);
  border-radius: var(--ch-radius-sm);
  background: color-mix(in srgb, var(--ch-color-accent) 14%, var(--ch-color-surface-control));
  color: var(--ch-color-text);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}

.efficiency-cta-btn:hover:not(:disabled) {
  background: color-mix(in srgb, var(--ch-color-accent) 24%, var(--ch-color-surface-control));
}

.efficiency-cta-btn:disabled {
  opacity: 0.6;
  cursor: wait;
}

.efficiency-dismiss-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  padding: 0;
  border: none;
  border-radius: var(--ch-radius-sm);
  background: transparent;
  color: var(--ch-color-text-subtle);
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
}

.efficiency-dismiss-btn:hover {
  background: var(--ch-color-chip-bg);
  color: var(--ch-color-text);
}

@media (max-width: 640px) {
  .chat-efficiency-banner {
    flex-wrap: wrap;
    padding: 5px 10px;
    gap: 6px;
  }

  .efficiency-headline {
    white-space: normal;
  }
}
</style>
