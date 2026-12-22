<template>
  <Teleport to="body">
    <div
      v-if="inspectedTabId"
      class="hub-subagent-inspector-backdrop"
      data-testid="hub-subagent-inspector"
      @click.self="close"
    >
      <section
        ref="windowRef"
        class="hub-subagent-inspector-window"
        role="dialog"
        aria-modal="true"
        :aria-label="`Sub-agent ${displayName}`"
      >
        <header class="inspector-head">
          <button
            v-if="parentTaskBreadcrumb"
            type="button"
            class="inspector-btn"
            @click="returnToParentTaskInspector"
          >
            ← 返回后台任务
          </button>
          <span class="inspector-badge">Hub sub-agent</span>
          <strong
            class="inspector-name"
            :title="displayName"
          >{{ displayName }}</strong>
          <span
            v-if="chip?.agentType"
            class="inspector-type"
          >{{ chip.agentType }}</span>
          <span
            class="tool-status"
            :class="statusClass"
          >{{ statusLabel }}</span>
          <button
            ref="closeRef"
            type="button"
            class="inspector-close"
            data-testid="hub-subagent-inspector-close"
            aria-label="Close sub-agent details"
            @click="close"
          >
            Done
          </button>
        </header>

        <p class="inspector-meta">
          <span v-if="lookup">{{ lookup.ordinal }} {{ lookup.ordinal === 1 ? 'turn' : 'turns' }}</span>
          <span
            v-if="chip?.subagentId"
            class="inspector-id"
            :title="chip.subagentId"
          >{{ chip.shortId }}</span>
          <span
            v-if="resolvedTab?.workspace_name || resolvedTab?.cwd"
            class="inspector-cwd"
            :title="resolvedTab?.cwd || ''"
          >{{ resolvedTab?.workspace_name || resolvedTab?.cwd }}</span>
          <span class="inspector-readonly">Read-only</span>
        </p>

        <div class="inspector-body">
          <div
            v-if="loading && !lookup"
            class="inspector-empty"
          >
            Loading sub-agent transcript…
          </div>
          <div
            v-else-if="lookup"
            class="subthread-body"
          >
            <div
              v-if="lookup.thread.launchTool"
              class="subthread-instruction subthread-launch"
            >
              <div class="subthread-instruction-head">
                <span class="subthread-instruction-arrow">→ Original task</span>
                <span
                  class="tool-status"
                  :class="lookup.thread.launchTool.status"
                >{{ subagentDispatchLabel(lookup.thread.launchTool.status) }}</span>
              </div>
              <pre class="subthread-instruction-prompt">{{ lookup.thread.launchTool.argsText }}</pre>
            </div>

            <template
              v-for="sub in lookup.thread.parts"
              :key="sub.key"
            >
              <div
                v-if="sub.kind === 'instruction'"
                class="subthread-instruction"
              >
                <div class="subthread-instruction-head">
                  <span class="subthread-instruction-arrow">→ Instruction</span>
                  <span
                    class="tool-status"
                    :class="sub.tool.status"
                  >{{ subagentDispatchLabel(sub.tool.status) }}</span>
                </div>
                <pre class="subthread-instruction-prompt">{{ sub.tool.argsText }}</pre>
              </div>

              <details
                v-else-if="sub.kind === 'thinking'"
                class="inspector-fold"
              >
                <summary class="inspector-fold-summary">
                  Thinking
                </summary>
                <pre class="inspector-fold-pre">{{ sub.text }}</pre>
              </details>

              <div
                v-else-if="sub.kind === 'text'"
                class="subthread-message"
              >
                <MarkdownContent
                  :text="renderAgentDirectives(sub.text, { complete: isTerminal })"
                  :tab-id="inspectedTabId"
                  compact
                  :complete="isTerminal"
                />
              </div>

              <div
                v-else-if="sub.kind === 'status'"
                class="subthread-status"
                :class="{ 'is-error': sub.isError }"
              >
                <span>{{ sub.text }}</span>
              </div>

              <div
                v-else-if="sub.kind === 'tool_group'"
                class="inspector-tool-group"
              >
                <details
                  v-for="tool in sub.tools"
                  :key="tool.key"
                  class="inspector-fold"
                >
                  <summary class="inspector-fold-summary">
                    <span class="inspector-tool-name">{{ tool.name }}</span>
                    <span
                      class="tool-status"
                      :class="tool.status"
                    >{{ tool.status }}</span>
                  </summary>
                  <pre
                    v-if="tool.argsText"
                    class="inspector-fold-pre"
                  >{{ tool.argsText }}</pre>
                  <pre
                    v-if="tool.resultText"
                    class="inspector-fold-pre inspector-fold-result"
                  >{{ tool.resultText }}</pre>
                </details>
              </div>

              <div
                v-else-if="sub.kind === 'agent_image'"
                class="inspector-image-note"
                :title="sub.path"
              >
                Image: {{ sub.path }}
              </div>
            </template>
          </div>
          <p
            v-else
            class="inspector-empty"
          >
            No transcript recorded for this sub-agent.
          </p>
        </div>

        <footer class="inspector-foot">
          <span
            v-if="deliveryError"
            class="delivery-error"
            role="alert"
          >{{ deliveryError }}</span>
          <button
            v-if="chip && chip.canDeliverToParent && resolvedTab?.parent_tab_id"
            type="button"
            class="inspector-btn"
            data-testid="hub-subagent-inspector-deliver"
            :disabled="delivering"
            @click="deliverToParent"
          >
            {{ delivering ? 'Delivering…' : 'Deliver to chat' }}
          </button>
          <button
            type="button"
            class="inspector-done"
            @click="close"
          >
            Close
          </button>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { storeToRefs } from 'pinia'
import MarkdownContent from '@/components/MarkdownContent.vue'
import { API_BASE } from '@/stores/terminal/helpers'
import { useTerminalStore } from '@/stores/terminalStore'
import type { AgentStreamEvent, TerminalAgentStatus, TerminalTab } from '@/types'
import { renderAgentDirectives } from '@/utils/agentDirectives'
import {
  subagentDispatchLabel,
  subthreadStatusClass,
  subthreadStatusLabel,
  subthreadTerminal,
} from '../presentation/chatSubagentPresentation'
import { buildHubSubagentLookup } from '../presentation/hubSubagentThread'
import {
  subagentDisplayName,
  toSubagentJumpChip,
  type SubagentJumpChip,
  type SubagentSummary,
} from '../presentation/subagentJump'
import { clearParentTaskBreadcrumb, returnToParentTaskInspector, useWorkInspector } from '../controllers/workInspector'

const { parentTaskBreadcrumb } = useWorkInspector()

interface SubagentTurnPayload {
  turn_id: string
  status: SubagentSummary['last_status']
  final_text?: string | null
  error?: string | null
  caller_collected?: boolean
  parent_notify_status?: SubagentSummary['parent_notify_status']
  parent_notify_error?: string | null
}

interface SubagentRecordPayload {
  id: string
  tab_id: string | null
  parent_tab_id: string | null
  agent_type: string
  name: string
  keep: boolean
  closed: boolean
  close_reason: string | null
  created_at: string
  notify_parent?: SubagentSummary['notify_parent']
  turns?: SubagentTurnPayload[]
}

const terminalStore = useTerminalStore()
const { tabs, archivedTabs, agentStatuses, inspectedSubagentTabId } = storeToRefs(terminalStore)

const inspectedTabId = computed(() => inspectedSubagentTabId.value)
const fetchedTab = ref<TerminalTab | null>(null)
const subagentRecord = ref<SubagentRecordPayload | null>(null)
const events = shallowRef<AgentStreamEvent[]>([])
const loading = ref(false)
const delivering = ref(false)
const deliveryError = ref('')

const windowRef = ref<HTMLElement | null>(null)
const closeRef = ref<HTMLButtonElement | null>(null)
let openerEl: HTMLElement | null = null
let previousBodyOverflow = ''
let fetchToken = 0
let pollTimer: ReturnType<typeof setInterval> | null = null

const resolvedTab = computed<TerminalTab | null>(() => {
  const id = inspectedTabId.value
  if (!id) return null
  return (
    tabs.value.find(tab => tab.id === id) ??
    archivedTabs.value.find(tab => tab.id === id) ??
    (fetchedTab.value?.id === id ? fetchedTab.value : null)
  )
})

const statusByTabId = computed<Record<string, TerminalAgentStatus>>(() => {
  const map: Record<string, TerminalAgentStatus> = {}
  for (const status of agentStatuses.value) map[status.tab_id] = status
  return map
})

const chip = computed<SubagentJumpChip | null>(() => {
  const id = inspectedTabId.value
  if (!id) return null
  const tab = resolvedTab.value
  const record = subagentRecord.value
  const liveTabIds = new Set(tabs.value.filter(t => !t.archived).map(t => t.id))
  const archivedTabIds = new Set(archivedTabs.value.map(t => t.id))
  if (tab?.archived) archivedTabIds.add(tab.id)
  else if (tab && !tab.archived) liveTabIds.add(tab.id)

  if (record && (record.tab_id === id || tab?.subagent_id === record.id)) {
    const turns = Array.isArray(record.turns) ? record.turns : []
    const lastTurn = turns.length > 0 ? turns[turns.length - 1] : null
    const summary: SubagentSummary = {
      id: record.id,
      tab_id: record.tab_id ?? id,
      parent_tab_id: record.parent_tab_id ?? tab?.parent_tab_id ?? null,
      agent_type: record.agent_type || tab?.agent_type || 'claude',
      name: record.name || tab?.name || id,
      keep: Boolean(record.keep),
      closed: Boolean(record.closed),
      close_reason: record.close_reason ?? null,
      created_at: record.created_at || tab?.created_at || new Date().toISOString(),
      turn_count: turns.length,
      last_turn_id: lastTurn?.turn_id ?? null,
      last_status: lastTurn?.status ?? (record.closed ? 'completed' : 'running'),
      last_summary: lastTurn?.final_text ?? null,
      last_error: lastTurn?.error ?? null,
      notify_parent: record.notify_parent ?? 'auto',
      last_caller_collected: Boolean(lastTurn?.caller_collected),
      parent_notify_status: lastTurn?.parent_notify_status ?? null,
      parent_notify_error: lastTurn?.parent_notify_error ?? null,
    }
    return toSubagentJumpChip(summary, {
      liveTabIds,
      archivedTabIds,
      statusByTabId: statusByTabId.value,
    })
  }

  if (!tab) return null
  const runtimeStatus = statusByTabId.value[tab.id]?.status
  const isArchived = Boolean(tab.archived)
  const inferredStatus: SubagentSummary['last_status'] =
    !isArchived && runtimeStatus === 'working' ? 'running' : 'completed'
  const fallbackSummary: SubagentSummary = {
    id: tab.subagent_id || tab.id,
    tab_id: tab.id,
    parent_tab_id: tab.parent_tab_id ?? null,
    agent_type: tab.agent_type || 'claude',
    name: tab.name || tab.id,
    keep: false,
    closed: isArchived,
    close_reason: null,
    created_at: tab.created_at || new Date().toISOString(),
    turn_count: 1,
    last_turn_id: null,
    last_status: inferredStatus,
    last_summary: statusByTabId.value[tab.id]?.last_reply_excerpt ?? null,
  }
  return toSubagentJumpChip(fallbackSummary, {
    liveTabIds,
    archivedTabIds,
    statusByTabId: statusByTabId.value,
  })
})

const displayName = computed(() => {
  if (chip.value) return subagentDisplayName(chip.value.name)
  return resolvedTab.value?.name ? subagentDisplayName(resolvedTab.value.name) : 'Sub-agent'
})

const lookup = computed(() => {
  if (!chip.value) return null
  return buildHubSubagentLookup(chip.value, events.value)
})

const isTerminal = computed(() => (lookup.value ? subthreadTerminal(lookup.value.thread) : true))

const statusClass = computed(() => {
  if (lookup.value) return subthreadStatusClass(lookup.value.thread)
  return chip.value?.state ?? 'unknown'
})

const statusLabel = computed(() => {
  const current = chip.value
  if (current) {
    if (current.state === 'closed' && current.lastStatus && current.lastStatus !== 'running') {
      const labels: Record<string, string> = {
        completed: 'Completed',
        failed: 'Failed',
        timeout: 'Timeout',
        cancelled: 'Cancelled',
      }
      if (labels[current.lastStatus]) return labels[current.lastStatus]
    }
    return current.stateLabel
  }
  return lookup.value ? subthreadStatusLabel(lookup.value.thread) : 'Closed'
})

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

async function loadTabIfMissing(tabId: string, token: number): Promise<TerminalTab | null> {
  const cached =
    tabs.value.find(tab => tab.id === tabId) ??
    archivedTabs.value.find(tab => tab.id === tabId) ??
    null
  if (cached) return cached
  try {
    const response = await fetch(`${API_BASE}/tabs/${encodeURIComponent(tabId)}`)
    if (!response.ok) return null
    const data = (await response.json()) as TerminalTab
    if (token === fetchToken) fetchedTab.value = data
    return data
  } catch {
    return null
  }
}

async function fetchSubagentRecord(subagentId: string, token: number) {
  try {
    const response = await fetch(`${API_BASE}/subagents/${encodeURIComponent(subagentId)}`)
    if (!response.ok) return
    const data = (await response.json()) as SubagentRecordPayload
    if (token === fetchToken && data && typeof data.id === 'string') {
      subagentRecord.value = data
    }
  } catch {
    // Pruned or synthetic subagent records fall back to tab + stream events.
  }
}

async function fetchStreamEvents(tabId: string, token: number) {
  try {
    const response = await fetch(
      `${API_BASE}/workspaces/tabs/${encodeURIComponent(tabId)}/stream/events?since_sequence=-1&limit=2000&compact=true&persisted_only=true`,
    )
    if (!response.ok) return
    const page = (await response.json()) as { events?: AgentStreamEvent[] }
    if (token === fetchToken && Array.isArray(page.events)) {
      events.value = page.events
    }
  } catch {
    // Keep summary fallback when stream cannot be fetched.
  }
}

async function refreshSnapshot(tabId: string, token: number) {
  const tab = await loadTabIfMissing(tabId, token)
  if (token !== fetchToken) return
  const subagentId = tab?.subagent_id ?? subagentRecord.value?.id ?? null
  await Promise.all([
    fetchStreamEvents(tabId, token),
    subagentId ? fetchSubagentRecord(subagentId, token) : Promise.resolve(),
  ])
}

watch(
  inspectedTabId,
  async nextId => {
    stopPolling()
    fetchToken += 1
    const token = fetchToken
    fetchedTab.value = null
    subagentRecord.value = null
    events.value = []
    deliveryError.value = ''
    if (!nextId) {
      loading.value = false
      return
    }
    if (typeof document !== 'undefined' && document.activeElement instanceof HTMLElement) {
      openerEl = document.activeElement
    }
    loading.value = true
    await refreshSnapshot(nextId, token)
    if (token !== fetchToken) return
    loading.value = false
    if (chip.value?.state === 'running' || !isTerminal.value) {
      pollTimer = setInterval(() => {
        void refreshSnapshot(nextId, token)
      }, 2500)
    }
  },
  { immediate: true },
)

watch(
  () => chip.value?.state,
  (state, previous) => {
    const id = inspectedTabId.value
    if (!id) return
    if (state && state !== 'running' && isTerminal.value) {
      stopPolling()
      if (previous === 'running') {
        void refreshSnapshot(id, fetchToken)
      }
    }
  },
)

async function deliverToParent() {
  const current = chip.value
  if (!current || delivering.value) return
  delivering.value = true
  deliveryError.value = ''
  try {
    const query = current.lastTurnId ? `?turn_id=${encodeURIComponent(current.lastTurnId)}` : ''
    const response = await fetch(
      `${API_BASE}/subagents/${encodeURIComponent(current.subagentId)}/notify-parent${query}`,
      { method: 'POST', credentials: 'same-origin' },
    )
    if (!response.ok) {
      const body = (await response.json().catch(() => null)) as { detail?: unknown } | null
      throw new Error(
        typeof body?.detail === 'string' ? body.detail : `Delivery failed (HTTP ${response.status})`,
      )
    }
    await fetchSubagentRecord(current.subagentId, fetchToken)
  } catch (error) {
    deliveryError.value = error instanceof Error ? error.message : 'Could not deliver result'
  } finally {
    delivering.value = false
  }
}

function close() {
  clearParentTaskBreadcrumb()
  terminalStore.closeSubagentInspection()
  const target = openerEl
  openerEl = null
  if (target && target.isConnected) {
    void nextTick(() => target.focus())
  }
}

function topLayerOwnsKeys(): boolean {
  return typeof document !== 'undefined' && document.querySelector('dialog[open]') !== null
}

function onDocumentKey(event: KeyboardEvent) {
  if (!inspectedTabId.value || topLayerOwnsKeys()) return
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    close()
    return
  }
  if (event.key !== 'Tab') return
  const root = windowRef.value
  if (!root) return
  const focusables = [
    ...root.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), summary, [tabindex]:not([tabindex="-1"])',
    ),
  ].filter(element => element.getClientRects().length > 0)
  if (focusables.length === 0) return
  const first = focusables[0]
  const last = focusables[focusables.length - 1]
  const active = document.activeElement
  if (!root.contains(active)) {
    event.preventDefault()
    ;(event.shiftKey ? last : first).focus()
    return
  }
  if (event.shiftKey && active === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && active === last) {
    event.preventDefault()
    first.focus()
  }
}

function syncBodyLock(open: boolean) {
  if (typeof document === 'undefined' || !document.body) return
  if (open) {
    previousBodyOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    void nextTick(() => closeRef.value?.focus())
    return
  }
  document.body.style.overflow = previousBodyOverflow
}

watch(() => Boolean(inspectedTabId.value), syncBodyLock, { immediate: true })

if (typeof document?.addEventListener === 'function') {
  document.addEventListener('keydown', onDocumentKey, true)
}

onBeforeUnmount(() => {
  stopPolling()
  if (typeof document?.removeEventListener === 'function') {
    document.removeEventListener('keydown', onDocumentKey, true)
  }
  if (document?.body) document.body.style.overflow = previousBodyOverflow
})
</script>

<style scoped>
.hub-subagent-inspector-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1050;
  display: flex;
  justify-content: flex-end;
  background: var(--ch-color-backdrop, var(--ch-color-overlay));
  backdrop-filter: blur(var(--ch-backdrop-blur, 0));
}

.hub-subagent-inspector-window {
  width: min(580px, 100%);
  height: 100%;
  display: flex;
  flex-direction: column;
  min-height: 0;
  border-left: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
  box-shadow: var(--ch-shadow-dialog);
  animation: inspector-slide-in var(--ch-motion-base, 160ms) ease-out;
}

@keyframes inspector-slide-in {
  from {
    transform: translateX(16px);
    opacity: 0;
  }
}

.inspector-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px 9px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  font-size: 13px;
  color: var(--ch-color-text-strong);
}

.inspector-badge {
  flex: 0 0 auto;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-accent);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.02em;
  white-space: nowrap;
}

.inspector-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
}

.inspector-type {
  flex: none;
  font-size: 10px;
  color: var(--ch-color-text-subtle);
}

.inspector-close {
  margin-left: auto;
  min-height: 32px;
  padding: 0 10px;
  border: 0;
  border-radius: var(--ch-radius-md);
  background: none;
  color: var(--ch-color-accent);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}

.inspector-close:focus-visible,
.inspector-btn:focus-visible,
.inspector-done:focus-visible {
  outline: 2px solid var(--ch-color-accent);
}

.inspector-meta {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0;
  padding: 8px 14px 0;
  color: var(--ch-color-text-subtle);
  font-size: 11px;
}

.inspector-id,
.inspector-cwd {
  min-width: 0;
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.inspector-readonly {
  margin-left: auto;
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.inspector-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 10px 14px 12px;
}

.inspector-empty {
  margin: 0;
  color: var(--ch-color-text-muted);
  font-size: 12px;
}

.subthread-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.subthread-instruction {
  border-left: 2px solid var(--ch-color-accent);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-accent-soft);
  padding: 6px 8px;
}

.subthread-launch {
  background: var(--ch-color-surface-muted, rgba(139, 148, 158, 0.08));
}

.subthread-instruction-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 4px;
}

.subthread-instruction-arrow {
  color: var(--ch-color-accent);
  font-size: 11px;
  font-weight: 600;
}

.subthread-instruction-prompt {
  margin: 0;
  color: var(--ch-color-text-code);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-word;
}

.subthread-message {
  color: var(--ch-color-text-muted);
  font-size: 12px;
}

.subthread-status {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 2px 8px;
  font-size: 12px;
  color: var(--ch-color-text-subtle);
}

.subthread-status.is-error {
  color: var(--ch-color-danger-strong, #f85149);
}

.inspector-tool-group {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.inspector-fold {
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-soft);
  padding: 4px 8px;
}

.inspector-fold-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  cursor: pointer;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.inspector-tool-name {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--ch-color-text);
}

.inspector-fold-pre {
  margin: 6px 0 2px;
  max-height: 220px;
  overflow: auto;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  line-height: 1.4;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--ch-color-text-code);
}

.inspector-fold-result {
  border-top: 1px solid var(--ch-color-border-muted);
  padding-top: 6px;
}

.inspector-image-note {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.inspector-foot {
  flex-wrap: wrap;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 14px max(10px, env(safe-area-inset-bottom, 0px));
  border-top: 1px solid var(--ch-color-border-muted);
}

.inspector-btn,
.inspector-done {
  min-height: 32px;
  padding: 0 12px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md);
  background: none;
  color: var(--ch-color-text);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.inspector-done {
  margin-left: auto;
  color: var(--ch-color-accent);
  border-color: transparent;
}

.tool-status {
  flex: 0 0 auto;
  padding: 2px 8px;
  border-radius: 999px;
  background-color: var(--ch-color-border);
  color: var(--ch-color-text-muted);
  font-size: 10px;
  text-transform: uppercase;
}

.tool-status.completed {
  background-color: var(--ch-color-success-bg, rgba(46, 160, 67, 0.12));
  color: var(--ch-color-success-strong, #2ea043);
}

.tool-status.failed {
  background-color: var(--ch-color-danger-bg, rgba(248, 81, 73, 0.12));
  color: var(--ch-color-danger-strong, #f85149);
}

.tool-status.running {
  background-color: var(--ch-color-warning-bg, rgba(224, 168, 0, 0.12));
  color: var(--ch-color-warning, #e0a800);
}

.tool-status.cancelled {
  background-color: var(--ch-color-surface-muted, rgba(139, 148, 158, 0.12));
  color: var(--ch-color-text-muted, #8b949e);
}

.tool-status.unknown {
  color: var(--ch-color-text-subtle);
}

.delivery-error {
  color: var(--ch-color-danger-strong, var(--ch-color-text));
  overflow-wrap: anywhere;
}

@media (max-width: 640px) {
  .hub-subagent-inspector-backdrop {
    align-items: flex-end;
  }

  .inspector-head {
    flex-wrap: wrap;
  }

  .inspector-name {
    flex: 1 1 100%;
    order: 1;
  }

  .hub-subagent-inspector-window {
    width: 100%;
    height: auto;
    max-height: 80vh;
    border-left: 0;
    border-top: 1px solid var(--ch-color-border-muted);
    border-radius: var(--ch-radius-xl) var(--ch-radius-xl) 0 0;
    animation: inspector-sheet-in var(--ch-motion-standard) ease-out;
  }

  @keyframes inspector-sheet-in {
    from {
      transform: translateY(24px);
      opacity: 0;
    }
  }
}

@media (max-width: 768px), (pointer: coarse) {
  .inspector-close,
  .inspector-btn,
  .inspector-done {
    min-height: 44px;
    min-width: 44px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .hub-subagent-inspector-window {
    animation: none;
  }
}
</style>
