<template>
  <div
    v-if="cards.length > 0"
    class="pending-approvals"
    :data-pending-workspace="workspaceId"
  >
    <div class="pending-approvals__header">
      <button
        type="button"
        class="pending-approvals__toggle"
        data-testid="pending-approvals-toggle"
        :aria-expanded="expanded"
        @click="expanded = !expanded"
      >
        <span>{{ expanded ? '▾' : '▸' }}</span>
        <span class="pending-approvals__title">待拍板 ({{ cards.length }})</span>
      </button>
      <button
        type="button"
        class="pending-approvals__cleanup-btn"
        data-testid="pending-approvals-bulk-cleanup"
        :disabled="cleaning"
        title="一键归档本工作区已超期 / 已合入 / 纯只读历史评审单"
        @click.stop="handleBulkCleanup"
      >
        {{ cleaning ? '清理中…' : '清理历史' }}
      </button>
    </div>

    <div
      v-if="expanded"
      class="pending-approvals__list"
    >
      <article
        v-for="card in visibleCards"
        :key="card.id"
        class="pending-card"
        :data-pending-task-id="card.id"
      >
        <!-- Line 1: Repo / branch + diff summary + task title -->
        <button
          type="button"
          class="pending-card__line1"
          :title="`${card.title} — 点击进入工作区详情`"
          @click="openTask(card)"
        >
          <span class="pending-card__repo">{{ card.repoBranchLabel }}</span>
          <span class="pending-card__diff">{{ card.changedSummary }}</span>
          <span class="pending-card__title">{{ card.title }}</span>
        </button>

        <!-- Line 2: Self-check & blind-review verdict -->
        <div class="pending-card__line2">
          <span
            class="pending-card__verdict"
            :data-tone="card.reviewVerdictTone"
          >{{ card.reviewVerdictLabel }}</span>
          <span class="pending-card__summary">{{ card.reviewSummary }}</span>
        </div>

        <!-- Line 3: MR / Arena link + Approve / Reject -->
        <div class="pending-card__line3">
          <a
            v-if="card.linkUrl"
            :href="card.linkUrl"
            target="_blank"
            rel="noopener noreferrer"
            class="pending-card__link"
            @click.stop
          >
            {{ card.linkLabel }} ↗
          </a>
          <span
            v-else
            class="pending-card__link-empty"
          >无外链</span>
          <div class="pending-card__actions">
            <button
              type="button"
              class="pending-card__btn pending-card__btn--approve"
              :disabled="busyTaskId === card.id"
              @click.stop="handleApprove(card)"
            >
              通过
            </button>
            <button
              type="button"
              class="pending-card__btn pending-card__btn--reject"
              :disabled="busyTaskId === card.id"
              @click.stop="toggleRejectInput(card.id)"
            >
              打回
            </button>
          </div>
        </div>

        <div
          v-if="rejectingTaskId === card.id"
          class="pending-card__reject-box"
        >
          <input
            v-model="rejectReason"
            type="text"
            class="pending-card__reject-input"
            placeholder="简述打回原因（回车提交）…"
            @keyup.enter="submitReject(card)"
            @keyup.escape="rejectingTaskId = null"
          >
          <button
            type="button"
            class="pending-card__btn pending-card__btn--reject"
            @click="submitReject(card)"
          >
            发送
          </button>
        </div>
      </article>

      <button
        v-if="cards.length > MAX_INLINE_CARDS"
        type="button"
        class="pending-approvals__more"
        @click="showAll = !showAll"
      >
        {{ showAll ? '收起' : `展开其余 ${cards.length - MAX_INLINE_CARDS} 单` }}
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useAppStore } from '@/stores/appStore'
import { useTerminalStore } from '@/stores/terminalStore'
import { useWorkspaceStore } from '@/stores/workspaceStore'
import {
  buildBulkCleanupNotification,
  usePendingApprovals,
  type PendingApprovalCard,
} from '@/composables/usePendingApprovals'

const props = defineProps<{
  workspaceId: string
  cards: PendingApprovalCard[]
}>()

const MAX_INLINE_CARDS = 4
const expanded = ref(false)
const showAll = ref(false)
const busyTaskId = ref<string | null>(null)
const rejectingTaskId = ref<string | null>(null)
const rejectReason = ref('')
const cleaning = ref(false)

const appStore = useAppStore()
const terminalStore = useTerminalStore()
const workspaceStore = useWorkspaceStore()
const { approveTask, rejectTask, bulkCleanupWorkspace } = usePendingApprovals()

const visibleCards = computed(() =>
  showAll.value ? props.cards : props.cards.slice(0, MAX_INLINE_CARDS),
)

function openTask(card: PendingApprovalCard) {
  workspaceStore.setPendingDeepLinkTask(card.id)
  workspaceStore.setActiveWorkspace(card.workspaceId)
  appStore.setMode('workspace')
  void workspaceStore.fetchBoard(card.workspaceId, { reset: true })
}

async function handleApprove(card: PendingApprovalCard) {
  busyTaskId.value = card.id
  try {
    const ok = await approveTask(card.id)
    if (ok) {
      terminalStore.pushNotification({
        type: 'success',
        message: `已通过并结单：${card.title}`,
        autoDismissMs: 3000,
      })
    }
  } finally {
    busyTaskId.value = null
  }
}

function toggleRejectInput(taskId: string) {
  if (rejectingTaskId.value === taskId) {
    rejectingTaskId.value = null
    rejectReason.value = ''
  } else {
    rejectingTaskId.value = taskId
    rejectReason.value = ''
  }
}

async function submitReject(card: PendingApprovalCard) {
  busyTaskId.value = card.id
  try {
    const ok = await rejectTask(card.id, rejectReason.value)
    if (ok) {
      rejectingTaskId.value = null
      rejectReason.value = ''
      terminalStore.pushNotification({
        type: 'info',
        message: `已打回修改：${card.title}`,
        autoDismissMs: 3000,
      })
    }
  } finally {
    busyTaskId.value = null
  }
}

async function handleBulkCleanup() {
  if (cleaning.value) return
  cleaning.value = true
  try {
    const res = await bulkCleanupWorkspace(props.workspaceId, { dryRun: false, olderThanHours: 72 })
    terminalStore.pushNotification(buildBulkCleanupNotification(res, 'sidebar'))
    // A timeout may still have closed tasks server-side, so realign the board too. Only the active
    // workspace has a board in the store; `fetchBoard` re-throws after surfacing its own error toast.
    if (
      (res.closed_count > 0 || !res.ok)
      && workspaceStore.activeWorkspaceId === props.workspaceId
    ) {
      try {
        await workspaceStore.fetchBoard(props.workspaceId, { reset: true })
      } catch {
        // The cleanup toast above already explains the outcome; do not mask it with a second one.
      }
    }
  } finally {
    cleaning.value = false
  }
}
</script>

<style scoped>
.pending-approvals {
  margin: 2px 0 6px;
  padding: 5px 6px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md);
  background: var(--ch-color-surface-raised);
}

.pending-approvals__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 4px;
}

.pending-approvals__toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: none;
  background: transparent;
  color: var(--ch-color-warning);
  font-size: 11px;
  font-weight: 700;
  cursor: pointer;
  padding: 2px 3px;
}

.pending-approvals__cleanup-btn {
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: transparent;
  color: var(--ch-color-text-subtle);
  font-size: 10px;
  padding: 1px 6px;
  cursor: pointer;
}

.pending-approvals__cleanup-btn:hover:not(:disabled) {
  border-color: var(--ch-color-border-strong);
  color: var(--ch-color-text);
  background: var(--ch-color-surface-control-hover);
}

.pending-approvals__list {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-top: 5px;
}

.pending-card {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 6px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface);
}

.pending-card__line1 {
  display: flex;
  align-items: center;
  gap: 4px;
  border: none;
  background: transparent;
  padding: 0;
  color: var(--ch-color-text);
  font-size: 11px;
  text-align: left;
  cursor: pointer;
  min-width: 0;
}

.pending-card__repo {
  flex: 0 0 auto;
  max-width: 82px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 10px;
}

.pending-card__diff {
  flex: 0 0 auto;
  color: var(--ch-color-text-subtle);
  font-size: 10px;
}

.pending-card__title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
}

.pending-card__line2 {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  font-size: 10px;
}

.pending-card__verdict {
  flex: 0 0 auto;
  padding: 1px 5px;
  border-radius: 999px;
  font-weight: 700;
  background: var(--ch-color-chip-bg);
  color: var(--ch-color-text-muted);
}

.pending-card__verdict[data-tone='passed'] {
  background: var(--ch-color-success-bg);
  color: var(--ch-color-success);
}

.pending-card__verdict[data-tone='attention'] {
  background: var(--ch-color-warning-bg);
  color: var(--ch-color-warning);
}

.pending-card__summary {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ch-color-text-muted);
}

.pending-card__line3 {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 4px;
  font-size: 10px;
}

.pending-card__link {
  color: var(--ch-color-accent);
  text-decoration: none;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pending-card__link:hover {
  text-decoration: underline;
}

.pending-card__link-empty {
  color: var(--ch-color-text-subtle);
}

.pending-card__actions {
  display: inline-flex;
  gap: 4px;
  flex: 0 0 auto;
}

.pending-card__btn {
  height: 20px;
  padding: 0 7px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: 10px;
  font-weight: 600;
  cursor: pointer;
}

.pending-card__btn--approve {
  border-color: color-mix(in srgb, var(--ch-color-success) 45%, transparent);
  background: var(--ch-color-success-bg);
  color: var(--ch-color-success);
}

.pending-card__btn--reject {
  border-color: color-mix(in srgb, var(--ch-color-warning) 45%, transparent);
  color: var(--ch-color-warning);
}

.pending-card__reject-box {
  display: flex;
  gap: 4px;
  margin-top: 2px;
}

.pending-card__reject-input {
  flex: 1;
  min-width: 0;
  height: 22px;
  padding: 0 6px;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: 11px;
}

.pending-approvals__more {
  border: none;
  background: transparent;
  color: var(--ch-color-text-muted);
  font-size: 10px;
  text-align: left;
  cursor: pointer;
  padding: 2px 4px;
}
</style>
