<template>
  <aside
    v-if="receipts.length || error"
    class="message-inbox"
    :class="{ 'message-inbox--error': error }"
    aria-label="Hub message inbox"
  >
    <div
      v-if="error"
      class="message-inbox__error"
    >
      <p role="status">
        Could not refresh Hub message status. Retrying automatically.
      </p>
      <p class="message-inbox__hint">
        Check status before resending. If this continues, save unsent text and
        attachments, then refresh the page.
      </p>
      <button
        type="button"
        data-testid="inbox-retry"
        @click="retry"
      >
        Retry status
      </button>
      <details>
        <summary>Error details</summary>
        <p>{{ error }}</p>
      </details>
      <p
        v-if="receipts.length"
        class="message-inbox__hint"
      >
        Last known status (may be out of date):
      </p>
    </div>
    <ul
      v-if="receipts.length"
      class="message-inbox__list"
    >
      <li
        v-for="receipt in receipts"
        :key="receipt.message_id"
        class="message-inbox__pill"
        :class="[
          `message-inbox__pill--${deliveryPresentation(receipt).tone}`,
          { 'message-inbox__pill--open': expanded[receipt.message_id] },
        ]"
        :data-receipt-kind="receipt.kind"
        :data-testid="receipt.kind === 'subagent_result' || receipt.kind === 'subagent_advisory' ? 'inbox-subagent-pill' : 'inbox-message-pill'"
      >
        <button
          type="button"
          class="message-inbox__main"
          :aria-expanded="Boolean(expanded[receipt.message_id])"
          @click="toggle(receipt)"
        >
          <span
            class="message-inbox__dot"
            aria-hidden="true"
          />
          <span class="message-inbox__title">{{ deliveryPresentation(receipt).title }}</span>
          <span class="message-inbox__state">{{ deliveryPresentation(receipt).status }}</span>
        </button>
        <button
          v-if="dockChip(receipt)"
          type="button"
          class="message-inbox__open"
          :aria-label="`Open ${deliveryPresentation(receipt).title}`"
          @click="openSubagent(receipt, $event)"
        >
          Open sub-agent
        </button>
        <div
          v-if="expanded[receipt.message_id]"
          class="message-inbox__detail"
          data-testid="inbox-receipt-detail"
        >
          <p v-if="receipt.label">
            {{ receipt.label }}
          </p>
          <p v-if="receipt.waiting_reason">
            {{ receipt.waiting_reason }}
          </p>
          <p v-if="receipt.state === 'uncertain'">
            <template v-if="receipt.queue_released">
              Delivery uncertain: this message may already have reached the provider. It no
              longer blocks later Hub messages; dismiss it or retry to send it again.
            </template>
            <template v-else>
              Delivery uncertain: this message may already have reached the provider. Dismiss it
              to release this Chat's queue, or retry to send it again.
            </template>
          </p>
          <div
            v-if="canDismissReceipt(receipt) || canRetryReceipt(receipt)"
            class="message-inbox__actions"
          >
            <button
              v-if="canDismissReceipt(receipt)"
              type="button"
              data-testid="inbox-dismiss"
              @click="dismiss(receipt)"
            >
              {{ receipt.state === 'uncertain' ? 'Dismiss uncertainty' : 'Cancel message' }}
            </button>
            <button
              v-if="canRetryReceipt(receipt)"
              type="button"
              data-testid="inbox-retry-message"
              @click="resend(receipt)"
            >
              Retry delivery
            </button>
          </div>
          <p
            v-if="actionError[receipt.message_id]"
            role="alert"
            class="message-inbox__action-error"
          >
            {{ actionError[receipt.message_id] }}
          </p>
        </div>
      </li>
    </ul>
  </aside>
</template>

<script setup lang="ts">
import { inject, onActivated, onDeactivated, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { chatInboxKey } from '../owners'
import {
  canDismissReceipt,
  canRetryReceipt,
  deliveryPresentation,
  messageInboxReadError,
  pendingMessageReceipts,
  type PendingMessageReceipt,
} from '../presentation/chatMessageInbox'
import { findDockChip, useSubagentDock } from '../controllers/subagentDock'
import { useNativeSubagentDock } from '../controllers/nativeSubagentDock'

const props = withDefaults(defineProps<{ tabId: string; active?: boolean }>(), { active: true })
const emit = defineEmits<{ retry: []; recovered: [] }>()
const sharedInbox = inject(chatInboxKey, null)
const receipts = sharedInbox ? sharedInbox.receipts : ref<PendingMessageReceipt[]>([])
const error = ref('')
const expanded = reactive<Record<string, boolean>>({})
const actionError = reactive<Record<string, string>>({})
const acting = reactive<Record<string, boolean>>({})
const dock = useSubagentDock()
const nativeDock = useNativeSubagentDock()
let timer: ReturnType<typeof setTimeout> | undefined
let request: AbortController | undefined
let polling = false
let generation = 0
let consecutiveFailures = 0

function dockChip(receipt: PendingMessageReceipt) {
  return (receipt.kind === 'subagent_result' || receipt.kind === 'subagent_advisory')
    ? findDockChip(dock, receipt.subagent_id)
    : null
}

function toggle(receipt: PendingMessageReceipt) {
  expanded[receipt.message_id] = !expanded[receipt.message_id]
}

/** One owner per card action: a second click waits for the first receipt. */
async function actOnReceipt(
  receipt: PendingMessageReceipt,
  path: string,
  init: { method: 'DELETE' | 'POST' },
  failure: string,
) {
  if (acting[receipt.message_id]) return
  const tabId = props.tabId
  acting[receipt.message_id] = true
  actionError[receipt.message_id] = ''
  try {
    const response = await fetch(
      `/api/workspaces/tabs/${encodeURIComponent(tabId)}/messages/${encodeURIComponent(receipt.message_id)}${path}`,
      { credentials: 'same-origin', ...init },
    )
    if (tabId !== props.tabId) return
    if (!response.ok) {
      // The server explains refusals (a live turn, a finished delivery) and that
      // reason is the only thing the user can act on.
      let detail = ''
      try {
        const body = (await response.json()) as { detail?: unknown }
        if (typeof body?.detail === 'string') detail = body.detail.trim()
      } catch {
        detail = ''
      }
      actionError[receipt.message_id] = detail
        ? `${detail} (HTTP ${response.status}).`
        : `${failure} (HTTP ${response.status}).`
      return
    }
    if (polling) await refresh()
  } catch {
    if (tabId !== props.tabId) return
    actionError[receipt.message_id] =
      `${failure}. Check the connection, then refresh this page.`
  } finally {
    acting[receipt.message_id] = false
  }
}

function dismiss(receipt: PendingMessageReceipt) {
  // A submitted intent cannot be cancelled through the public DELETE; an
  // ambiguous card is acknowledged explicitly through its dismiss endpoint.
  if (receipt.state === 'uncertain') {
    void actOnReceipt(
      receipt,
      '/dismiss',
      { method: 'POST' },
      'Dismissing the uncertain message failed',
    )
    return
  }
  void actOnReceipt(receipt, '', { method: 'DELETE' }, 'Cancelling the message failed')
}

function resend(receipt: PendingMessageReceipt) {
  void actOnReceipt(receipt, '/retry', { method: 'POST' }, 'Retrying the message failed')
}

function openSubagent(receipt: PendingMessageReceipt, event: Event) {
  const chip = dockChip(receipt)
  if (!chip) return
  nativeDock?.open(chip, event.currentTarget as HTMLElement, null)
}

function stop() {
  polling = false
  generation += 1
  clearTimeout(timer)
  request?.abort()
}
let refreshSeq = 0
async function refresh() {
  const identity = generation
  const seq = ++refreshSeq
  // One read owns the timer chain: a manual action retires the in-flight poll
  // instead of racing it, so a stale response can never overwrite fresh state.
  request?.abort()
  const controller = new AbortController()
  request = controller
  clearTimeout(timer)
  const timeout = setTimeout(() => controller.abort(), 10000)
  let responseStatus: number | undefined
  let stopPolling = false
  try {
    const response = await fetch(`/api/workspaces/tabs/${encodeURIComponent(props.tabId)}/messages`, {
      credentials: 'same-origin', signal: controller.signal,
    })
    responseStatus = response.status
    if (!response.ok) throw new Error('Inbox unavailable')
    const result: unknown = await response.json()
    if (!polling || identity !== generation || seq !== refreshSeq) return
    const hadFailure = consecutiveFailures > 0 || Boolean(error.value)
    receipts.value = pendingMessageReceipts(result)
    consecutiveFailures = 0
    error.value = ''
    if (hadFailure) emit('recovered')
  } catch {
    if (!polling || identity !== generation || seq !== refreshSeq) return
    consecutiveFailures += 1
    const authDenied = responseStatus === 401 || responseStatus === 403
    if (authDenied) {
      stopPolling = true
      polling = false
    }
    if (receipts.value.length > 0 || authDenied || consecutiveFailures >= 2) {
      error.value = messageInboxReadError(responseStatus, controller.signal.aborted)
    }
  } finally {
    clearTimeout(timeout)
    if (!stopPolling && polling && identity === generation && seq === refreshSeq) {
      clearTimeout(timer)
      timer = setTimeout(() => { void refresh() }, 3000)
    }
  }
}
function start() {
  if (polling || !props.active) return
  polling = true
  void refresh()
}
function retry() {
  // Retire the pending poll so its late result cannot replace this retry.
  stop()
  emit('retry')
  if (!props.active) {
    polling = true
    void refresh()
    return
  }
  start()
}
watch(() => props.tabId, () => {
  stop()
  consecutiveFailures = 0
  receipts.value = []
  error.value = ''
  for (const messageId of Object.keys(actionError)) delete actionError[messageId]
  for (const messageId of Object.keys(acting)) delete acting[messageId]
  start()
})
watch(() => props.active, isActive => {
  if (isActive) start()
  else stop()
})
onMounted(start)
onActivated(start)
onDeactivated(stop)
onUnmounted(stop)
onUnmounted(() => {
  receipts.value = []
})
</script>

<style scoped>
.message-inbox {
  flex-shrink: 0;
  max-height: min(12rem, 32dvh);
  overflow: auto;
  overflow-wrap: anywhere;
  padding: 6px 10px;
  font-size: 0.75rem;
  color: var(--text-secondary);
  border-top: 1px solid var(--border-color);
}
.message-inbox--error { max-height: min(18rem, 40dvh); }
.message-inbox p, .message-inbox ul { margin: 0; }
.message-inbox p { margin-bottom: 4px; }
.message-inbox button, .message-inbox summary {
  min-height: 44px;
  padding: 8px;
  cursor: pointer;
}
.message-inbox__error button {
  color: var(--ch-color-text);
  background: var(--ch-color-surface);
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-sm);
}
.message-inbox summary { align-content: center; }
.message-inbox__hint { color: var(--ch-color-text-subtle); }
.message-inbox__list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 0;
  list-style: none;
}
.message-inbox__pill {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  min-width: 0;
  padding: 2px 6px;
  border: 1px solid var(--ch-color-border);
  border-radius: 999px;
  background: var(--ch-color-surface-subtle, var(--ch-color-surface));
  font-size: 12.5px;
  line-height: 1.4;
}
.message-inbox__pill--open { border-radius: var(--ch-radius-sm); }
.message-inbox__main {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  flex: 1 1 auto;
  min-width: 0;
  min-height: 28px;
  padding: 2px 4px;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
}
.message-inbox__dot {
  flex: none;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--ch-color-text-subtle);
}
.message-inbox__pill--active .message-inbox__dot {
  background: var(--ch-color-accent);
  animation: message-inbox-breath 1.6s ease-in-out infinite;
}
.message-inbox__pill--ready .message-inbox__dot { background: var(--ch-color-accent); }
.message-inbox__pill--warning .message-inbox__dot { background: var(--ch-color-warning-strong, var(--ch-color-text)); }
.message-inbox__title {
  min-width: 0;
  color: var(--ch-color-text);
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.message-inbox__state { color: var(--ch-color-text-muted); }
.message-inbox__pill--active .message-inbox__state { color: var(--ch-color-accent); }
.message-inbox__pill--warning .message-inbox__state { color: var(--ch-color-warning-strong, var(--ch-color-text)); }
.message-inbox__open {
  min-height: 28px;
  padding: 2px 6px;
  border: 0;
  border-radius: var(--ch-radius-sm);
  background: transparent;
  color: var(--ch-color-accent);
  font: inherit;
}
.message-inbox__detail {
  flex-basis: 100%;
  padding: 2px 4px 4px 14px;
  color: var(--ch-color-text-subtle);
}
.message-inbox__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 4px;
}
.message-inbox__actions button {
  min-height: 28px;
  padding: 2px 8px;
  color: var(--ch-color-text);
  background: var(--ch-color-surface);
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-sm);
  font: inherit;
}
.message-inbox__action-error { color: var(--ch-color-warning-strong, var(--ch-color-text)); }
@keyframes message-inbox-breath {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}
@media (prefers-reduced-motion: reduce) {
  .message-inbox__pill--active .message-inbox__dot { animation: none; }
}
@media (max-width: 768px), (pointer: coarse) {
  .message-inbox__main, .message-inbox__open { min-height: 44px; min-width: 44px; }
}
</style>
