<template>
  <Teleport to="body">
    <div
      v-if="target"
      class="peek-drawer-backdrop"
      @click.self="closeWorkInspector"
    >
      <aside
        ref="drawerRef"
        class="peek-drawer"
        role="dialog"
        aria-modal="true"
        :aria-label="`Subagent 关联 Task 检视与操控：${target.title}`"
      >
        <span
          class="peek-mobile-grip"
          aria-hidden="true"
        />
        <!-- 1. Header: Code, Title, Status, Quick Board Escape Hatch & Close -->
        <header class="peek-header">
          <div class="peek-header-top">
            <span class="peek-code">{{ shortCode }}</span>
            <span
              class="peek-status-pill"
              :data-tone="statusMeta.tone"
            >{{ statusMeta.label }}</span>
            <span
              v-if="branchLabel"
              class="peek-branch"
              :title="branchLabel"
            >{{ branchLabel }}</span>
            <div class="peek-header-spacer" />
            <button
              type="button"
              class="peek-board-link"
              title="切换到看板查看完整代码变更与产物文件"
              @click="jumpToFullWorkspaceBoard(target.workspaceId, target.taskId)"
            >
              关联 Task ↗
            </button>
            <button
              ref="closeBtnRef"
              type="button"
              class="peek-close-btn"
              aria-label="关闭抽屉"
              @click="closeWorkInspector"
            >
              ✕
            </button>
          </div>

          <h2 class="peek-title">
            {{ fullTask?.title || target.title }}
          </h2>

          <!-- 1.5 Pipeline Progress Bar -->
          <div class="peek-pipeline-bar">
            <span
              class="peek-pipe-step"
              :class="{
                'is-active': effectiveStatus === 'working' && !hasRealActiveReviewer,
                'is-done': effectiveStatus === 'review' || effectiveStatus === 'done' || hasRealActiveReviewer,
              }"
            >① Subagent 执行</span>
            <span class="peek-pipe-arrow">→</span>
            <span
              class="peek-pipe-step"
              :class="{
                'is-active': (effectiveStatus === 'review' && !pendingApproval) || hasRealActiveReviewer,
                'is-done': pendingApproval || effectiveStatus === 'done',
              }"
            >② 自动盲审</span>
            <span class="peek-pipe-arrow">→</span>
            <span
              class="peek-pipe-step"
              :class="{
                'is-active': pendingApproval,
                'is-done': effectiveStatus === 'done',
              }"
            >③ 你拍板验收</span>
            <span class="peek-pipe-owner">你拥有随时纠偏、中断与终止权</span>
          </div>

          <!-- 2. Explicit Lifecycle Action Bar (No buried <details>, no window.prompt!) -->
          <div class="peek-actions-bar">
            <button
              v-if="canApprove"
              type="button"
              class="peek-btn peek-btn--approve"
              :disabled="actionBusy !== null"
              @click="handleApprove"
            >
              {{ actionBusy === 'approve' ? '验收中…' : '✓ 验收通过' }}
            </button>

            <button
              v-if="canStart"
              type="button"
              class="peek-btn peek-btn--primary"
              :disabled="actionBusy !== null"
              @click="handleStartOrRetry"
            >
              {{ actionBusy === 'start' ? '启动中…' : (effectiveStatus === 'failed' ? '↻ 重新派发' : '▶ 启动任务') }}
            </button>

            <button
              v-if="canStopCurrentTurn"
              type="button"
              class="peek-btn peek-btn--warn"
              :disabled="actionBusy !== null"
              title="仅中断当前正在生成的这一步，不终止整个任务"
              @click="stopCurrentTurn"
            >
              {{ actionBusy === 'stop_turn' ? '中断中…' : '⏸ 中断当前步' }}
            </button>

            <button
              v-if="canAbort"
              type="button"
              class="peek-btn peek-btn--danger"
              :class="{ 'is-active': abortConfirmOpen }"
              :disabled="actionBusy !== null"
              @click="toggleAbortConfirm"
            >
              ✕ 终止任务
            </button>

            <span
              v-if="feedbackMsg"
              class="peek-feedback"
              :data-error="feedbackIsError"
            >{{ feedbackMsg }}</span>
          </div>

          <!-- Inline Non-blocking Abort Confirmation -->
          <div
            v-if="abortConfirmOpen"
            class="peek-abort-popover"
          >
            <div class="peek-abort-label">
              确认终止该任务并回收执行会话？（可选填写原因）
            </div>
            <div class="peek-abort-row">
              <input
                v-model="abortReason"
                type="text"
                class="peek-abort-input"
                placeholder="例如：方向调整 / 已在主对话解决…"
                @keydown.enter.prevent="confirmAbortTask"
              >
              <button
                type="button"
                class="peek-btn"
                @click="abortConfirmOpen = false"
              >
                取消
              </button>
              <button
                type="button"
                class="peek-btn peek-btn--danger-solid"
                :disabled="actionBusy !== null"
                @click="confirmAbortTask"
              >
                {{ actionBusy === 'abort' ? '终止中…' : '确认终止' }}
              </button>
            </div>
          </div>

          <!-- 3. Execution Topology & Seat Switcher (Worker / Reviewer / Nested Sub-agents) -->
          <div
            v-if="hasWorkerSeat || hasReviewerSeat || childSubagents.length > 0"
            class="peek-topology-bar"
          >
            <button
              v-if="hasWorkerSeat"
              type="button"
              class="peek-seat-chip"
              :class="{ 'is-active': selectedSeat === 'worker' }"
              @click="selectSeat('worker')"
            >
              <span
                class="peek-seat-dot"
                :data-live="effectiveStatus === 'working' && !hasRealActiveReviewer"
              />
              <span>Worker · {{ agentBadge }}</span>
            </button>

            <button
              v-if="hasReviewerSeat"
              type="button"
              class="peek-seat-chip"
              :class="{ 'is-active': selectedSeat === 'reviewer' }"
              @click="selectSeat('reviewer')"
            >
              <span
                class="peek-seat-dot"
                :data-live="(effectiveStatus === 'review' && !pendingApproval) || hasRealActiveReviewer"
              />
              <span>Reviewer · R{{ Math.max(1, fullTask?.review_attempts || 1) }}</span>
            </button>

            <button
              v-for="sub in childSubagents"
              :key="sub.id"
              type="button"
              class="peek-subagent-chip"
              :disabled="!sub.tab_id"
              :title="`点击钻取内部子代理：${sub.name}`"
              @click="sub.tab_id && drillIntoChildSubagent(sub.tab_id)"
            >
              <span
                class="peek-sub-dot"
                :data-status="sub.last_status"
              />
              <span>Sub: {{ sub.name || sub.id.slice(0, 8) }} ▸</span>
            </button>
          </div>
        </header>

        <!-- 4. Current Attempt Progress Digest -->
        <div
          v-if="cleanDigest"
          class="peek-digest-box"
        >
          <div class="peek-digest-head">
            <span>当前进展摘要</span>
            <span
              v-if="fullTask?.updated_at"
              class="peek-digest-time"
            >{{ formatClock(fullTask.updated_at) }}</span>
          </div>
          <p class="peek-digest-text">
            {{ cleanDigest }}
          </p>
        </div>

        <!-- 5. Live Structured Execution Stream -->
        <div
          ref="streamBoxRef"
          class="peek-stream-body"
          @scroll="onStreamScroll"
        >
          <div
            v-if="streamLoading && turns.length === 0"
            class="peek-empty-state"
          >
            正在连接实时执行流…
          </div>

          <div
            v-else-if="!hasActiveStreamSource && turns.length === 0"
            class="peek-empty-state"
          >
            <template v-if="effectiveStatus === 'todo' || effectiveStatus === 'queued'">
              任务尚未分配运行会话，可点击上方「▶ 启动任务」立即执行。
            </template>
            <template v-else>
              该任务的临时执行会话已回收，上方展示归档交付摘要；如需查看完整变更文件可点右上角「关联 Task ↗」。
            </template>
          </div>

          <div
            v-else-if="turns.length === 0"
            class="peek-empty-state"
          >
            会话已就绪（{{ activeTargetLabel }}），正在等待首轮输出…
          </div>

          <div
            v-else
            class="peek-turn-list"
          >
            <article
              v-for="(turn, idx) in turns"
              :key="turn.key"
              class="peek-turn"
            >
              <details
                v-if="turn.userText"
                class="peek-prompt-fold"
                :open="idx > 0 && turn.userText.length < 280"
              >
                <summary class="peek-prompt-summary">
                  <span class="peek-prompt-tag">{{ idx === 0 ? '初始任务指令' : '→ 实时干预 / Steer' }}</span>
                  <span class="peek-prompt-preview">{{ collapseOneLine(turn.userText, 90) }}</span>
                </summary>
                <pre class="peek-prompt-pre">{{ turn.userText }}</pre>
              </details>

              <template
                v-for="part in turn.parts"
                :key="part.key"
              >
                <details
                  v-if="part.kind === 'thinking'"
                  class="peek-fold"
                >
                  <summary class="peek-fold-summary">
                    <span>Thinking 思考过程</span>
                  </summary>
                  <pre class="peek-fold-pre">{{ part.text }}</pre>
                </details>

                <div
                  v-else-if="part.kind === 'tool_group'"
                  class="peek-tool-group"
                >
                  <details
                    v-for="tool in part.tools"
                    :key="tool.key"
                    class="peek-fold"
                  >
                    <summary class="peek-fold-summary">
                      <span class="peek-tool-name">{{ tool.name }}</span>
                      <span
                        class="peek-tool-status"
                        :data-status="tool.status"
                      >{{ tool.status }}</span>
                    </summary>
                    <pre
                      v-if="tool.argsText"
                      class="peek-fold-pre"
                    >{{ tool.argsText }}</pre>
                    <pre
                      v-if="tool.resultText"
                      class="peek-fold-pre peek-fold-result"
                    >{{ tool.resultText }}</pre>
                  </details>
                </div>

                <details
                  v-else-if="part.kind === 'tool' || part.kind === 'subagent'"
                  class="peek-fold"
                >
                  <summary class="peek-fold-summary">
                    <span class="peek-tool-name">{{ part.tool.name }}</span>
                    <span
                      class="peek-tool-status"
                      :data-status="part.tool.status"
                    >{{ part.tool.status }}</span>
                  </summary>
                  <pre
                    v-if="part.tool.argsText"
                    class="peek-fold-pre"
                  >{{ part.tool.argsText }}</pre>
                  <pre
                    v-if="part.tool.resultText"
                    class="peek-fold-pre peek-fold-result"
                  >{{ part.tool.resultText }}</pre>
                </details>

                <div
                  v-else-if="part.kind === 'text'"
                  class="peek-assistant-md"
                >
                  <MarkdownContent
                    :text="renderAgentDirectives(part.text, { complete: turn.completed })"
                    :tab-id="seatTabId || undefined"
                    compact
                    :complete="turn.completed"
                  />
                </div>

                <div
                  v-else-if="part.kind === 'error'"
                  class="peek-stream-error"
                >
                  <strong>{{ part.message }}</strong>
                  <pre v-if="part.detail">{{ part.detail }}</pre>
                </div>
              </template>

              <div
                v-if="!turn.completed"
                class="peek-turn-running"
              >
                <span class="peek-spinner" /> 正在执行当前轮次…
              </div>
            </article>
          </div>
        </div>

        <!-- 6. Pinned Live Steer Composer -->
        <footer
          v-if="canSteerCurrentSeat"
          class="peek-steer-footer"
        >
          <textarea
            v-model="steerText"
            rows="2"
            class="peek-steer-input"
            :placeholder="steerPlaceholder"
            @keydown.meta.enter.prevent="submitSteer"
            @keydown.ctrl.enter.prevent="submitSteer"
          />
          <div class="peek-steer-actions">
            <span class="peek-steer-hint">
              当前目标：<code>{{ activeTargetLabel }}</code>
            </span>
            <button
              type="button"
              class="peek-btn peek-btn--primary"
              :disabled="!steerText.trim() || actionBusy !== null"
              @click="submitSteer"
            >
              {{ actionBusy === 'steer' ? '发送中…' : steerButtonLabel }}
            </button>
          </div>
        </footer>
      </aside>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { getActivePinia } from 'pinia'
import MarkdownContent from '@/components/MarkdownContent.vue'
import { usePendingApprovals } from '@/composables/usePendingApprovals'
import { newestActiveReport } from '@/features/workspace/presentation/evidence'
import { useAppStore } from '@/stores/appStore'
import { API_BASE } from '@/stores/terminal/helpers'
import type { AgentReport, AgentStreamEvent, WorkspaceTask } from '@/types'
import { renderAgentDirectives } from '@/utils/agentDirectives'
import { groupEventsIntoTurns } from '../timeline/reducer'
import {
  deriveCleanSummary,
  extractReviewerSubagentId,
  invalidateTaskHydration,
  isSyntheticReviewerSession,
  resolveTaskNeedsAttention,
  resolveTaskPendingApproval,
  statusBadgeForTask,
} from '../controllers/useTabDelegatedWork'
import {
  closeWorkInspector,
  drillIntoChildSubagent,
  formatTaskShortCode,
  jumpToFullWorkspaceBoard,
  notifyWorkDockTabs,
  useWorkInspector,
  type InspectedWorkspaceTaskTarget,
} from '../controllers/workInspector'

interface ChildSubagentSummary {
  id: string
  tab_id: string | null
  name: string
  last_status: string
}

interface SubagentRecordLite {
  id: string
  tab_id: string | null
  parent_tab_id: string | null
  last_status?: string
  closed?: boolean
}

const { inspectedTask: target } = useWorkInspector()
const appStore = getActivePinia() ? useAppStore() : null

const drawerRef = ref<HTMLElement | null>(null)
const closeBtnRef = ref<HTMLButtonElement | null>(null)
const fullTask = ref<(WorkspaceTask & { lifecycle?: { attention?: boolean; phase?: string } }) | null>(null)
const taskReports = ref<AgentReport[]>([])
const latestReportPayload = ref<AgentReport | null>(null)
const latestReviewPayload = ref<AgentReport | null>(null)
const rawEvents = shallowRef<AgentStreamEvent[]>([])
const childSubagents = ref<ChildSubagentSummary[]>([])
const seatTabId = ref<string | null>(null)
const workerSubagentMeta = ref<SubagentRecordLite | null>(null)
const reviewerSubagentMeta = ref<SubagentRecordLite | null>(null)

const selectedSeat = ref<'worker' | 'reviewer'>('worker')
const seatAutoSelectedForTask = ref<string | null>(null)
const streamLoading = ref(false)
const actionBusy = ref<'approve' | 'start' | 'stop_turn' | 'abort' | 'steer' | null>(null)
const abortConfirmOpen = ref(false)
const abortReason = ref('')
const steerText = ref('')
const feedbackMsg = ref('')
const feedbackIsError = ref(false)

const streamBoxRef = ref<HTMLElement | null>(null)
const stickToBottom = ref(true)

let pollTimer: ReturnType<typeof setTimeout> | null = null
let fetchEpoch = 0
let openerEl: HTMLElement | null = null
let previousBodyOverflow = ''
let feedbackTimer: ReturnType<typeof setTimeout> | null = null
let actionSeq = 0

const shortCode = computed(() =>
  target.value ? formatTaskShortCode(target.value.taskId, fullTask.value?.title || target.value.title) : '',
)

const effectiveStatus = computed(() => fullTask.value?.status || target.value?.status || 'working')

const workerManagedSessionId = computed(() =>
  fullTask.value !== null ? (fullTask.value.session_id || null) : (target.value?.sessionId || null),
)
const workerSubagentId = computed(() => {
  const raw =
    fullTask.value !== null
      ? (fullTask.value.subagent_id || null)
      : (target.value?.subagentId || null)
  return raw && !raw.startsWith('task-') ? raw : null
})
const workerSubagentTabId = computed(() => {
  const saId = workerSubagentId.value
  if (!saId) return null
  if (workerSubagentMeta.value?.id === saId && workerSubagentMeta.value.tab_id) {
    return workerSubagentMeta.value.tab_id
  }
  if (target.value?.subagentId === saId && target.value.subagentTabId) {
    return target.value.subagentTabId
  }
  return null
})
const hasWorkerSeat = computed(() =>
  Boolean(workerManagedSessionId.value || workerSubagentTabId.value || workerSubagentId.value),
)

const rawReviewerSessionId = computed(() =>
  fullTask.value !== null
    ? (fullTask.value.review_session_id || null)
    : (target.value?.reviewSessionId || null),
)
const reviewerManagedSessionId = computed(() =>
  rawReviewerSessionId.value && !isSyntheticReviewerSession(rawReviewerSessionId.value)
    ? rawReviewerSessionId.value
    : null,
)
const reviewerSubagentId = computed(() => extractReviewerSubagentId(rawReviewerSessionId.value))
const reviewerSubagentTabId = computed(() => reviewerSubagentMeta.value?.tab_id || null)
const hasReviewerSeat = computed(() =>
  Boolean(reviewerManagedSessionId.value || reviewerSubagentTabId.value || reviewerSubagentId.value),
)

const hasRealActiveReviewer = computed(
  () =>
    Boolean(reviewerManagedSessionId.value) &&
    (effectiveStatus.value === 'review' || effectiveStatus.value === 'working'),
)

const activeManagedSessionId = computed(() =>
  selectedSeat.value === 'reviewer' ? reviewerManagedSessionId.value : workerManagedSessionId.value,
)
const activeSubagentId = computed(() =>
  selectedSeat.value === 'reviewer' ? reviewerSubagentId.value : workerSubagentId.value,
)
const activeSubagentTabId = computed(() =>
  selectedSeat.value === 'reviewer' ? reviewerSubagentTabId.value : workerSubagentTabId.value,
)
const hasActiveStreamSource = computed(() =>
  Boolean(activeManagedSessionId.value || activeSubagentTabId.value),
)
const activeTargetLabel = computed(
  () =>
    activeManagedSessionId.value ||
    activeSubagentId.value ||
    activeSubagentTabId.value ||
    (effectiveStatus.value === 'review' || effectiveStatus.value === 'failed'
      ? `Task ${shortCode.value}`
      : ''),
)

const latestReport = computed(
  () => latestReportPayload.value ?? newestActiveReport(taskReports.value),
)
const latestReview = computed(
  () =>
    latestReviewPayload.value ??
    newestActiveReport(taskReports.value.filter(r => r.state.startsWith('review_'))),
)

const pendingApproval = computed(() => {
  if (fullTask.value) {
    return resolveTaskPendingApproval(fullTask.value, latestReport.value, latestReview.value)
  }
  return effectiveStatus.value === 'review' && Boolean(target.value?.pendingApproval)
})

const needsAttention = computed(() => {
  if (fullTask.value) {
    return resolveTaskNeedsAttention(fullTask.value, latestReview.value)
  }
  return effectiveStatus.value === 'failed' || Boolean(target.value?.needsAttention)
})

const statusMeta = computed(() =>
  statusBadgeForTask(
    effectiveStatus.value,
    pendingApproval.value,
    needsAttention.value,
    hasRealActiveReviewer.value || (effectiveStatus.value === 'review' && !pendingApproval.value),
  ),
)

const branchLabel = computed(
  () =>
    (fullTask.value as { worktree_branch?: string | null } | null)?.worktree_branch ||
    target.value?.worktreeBranch ||
    null,
)

const agentBadge = computed(() => {
  const model = fullTask.value?.model || target.value?.model
  const agent = fullTask.value?.agent_type || target.value?.agentType || 'agent'
  return model ? `${agent} (${model.slice(0, 18)})` : agent
})

const turns = computed(() => groupEventsIntoTurns(rawEvents.value))

const hasRunningTurn = computed(() => {
  if (turns.value.some(t => !t.completed)) return true
  if (selectedSeat.value === 'worker' && effectiveStatus.value === 'working') {
    return Boolean(workerManagedSessionId.value || workerSubagentId.value)
  }
  return false
})

const canStart = computed(() => ['todo', 'failed'].includes(effectiveStatus.value))
const canAbort = computed(() =>
  ['queued', 'working', 'review'].includes(effectiveStatus.value),
)
const canApprove = computed(() => pendingApproval.value && !needsAttention.value)

const canStopCurrentTurn = computed(() => {
  if (!hasRunningTurn.value) return false
  if (selectedSeat.value === 'reviewer') {
    return Boolean(
      reviewerManagedSessionId.value ||
        (reviewerSubagentId.value && !reviewerSubagentMeta.value?.closed),
    )
  }
  return Boolean(workerManagedSessionId.value || workerSubagentId.value)
})

const useTaskContinueMode = computed(
  () =>
    selectedSeat.value === 'worker' &&
    !workerManagedSessionId.value &&
    !(workerSubagentId.value && effectiveStatus.value === 'working') &&
    ['review', 'failed'].includes(effectiveStatus.value),
)

const canSteerCurrentSeat = computed(() => {
  if (selectedSeat.value === 'reviewer') {
    return Boolean(reviewerManagedSessionId.value)
  }
  if (workerManagedSessionId.value) return true
  if (workerSubagentId.value && effectiveStatus.value === 'working') return true
  return useTaskContinueMode.value
})

const steerPlaceholder = computed(() => {
  if (useTaskContinueMode.value) {
    return '补充修改意见或重试要求，直接唤醒该任务继续推进（⌘+Enter 发送）…'
  }
  const role = selectedSeat.value === 'reviewer' ? 'Reviewer' : 'Subagent'
  return `向 ${role} 发送实时干预指令（补充约束、纠偏方向或回答提问，⌘+Enter 发送）…`
})

const steerButtonLabel = computed(() =>
  useTaskContinueMode.value ? '继续推进任务' : '发送干预指令',
)

const cleanDigest = computed(() => {
  const t = fullTask.value
  if (!t) return target.value?.summary || ''
  return deriveCleanSummary(t, taskReports.value, target.value?.summary || '')
})

function collapseOneLine(text: string, maxLen: number): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  return clean.length > maxLen ? `${clean.slice(0, maxLen)}…` : clean
}

function formatClock(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

function extractApiError(err: unknown, fallback: string): string {
  const detail = (err as { detail?: unknown } | null)?.detail
  if (typeof detail === 'string' && detail.trim()) return detail
  return fallback
}

function clearFeedbackTimer() {
  if (feedbackTimer !== null) {
    clearTimeout(feedbackTimer)
    feedbackTimer = null
  }
}

function flashFeedback(msg: string, isError = false) {
  clearFeedbackTimer()
  feedbackMsg.value = msg
  feedbackIsError.value = isError
  feedbackTimer = setTimeout(() => {
    feedbackTimer = null
    if (feedbackMsg.value === msg) feedbackMsg.value = ''
  }, 4200)
}

function onStreamScroll() {
  const el = streamBoxRef.value
  if (!el) return
  stickToBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 64
}

async function scrollStreamToBottomIfNeeded() {
  if (!stickToBottom.value) return
  await nextTick()
  const el = streamBoxRef.value
  if (el) el.scrollTop = el.scrollHeight
}

function notifyRelatedTabs(cur: InspectedWorkspaceTaskTarget) {
  invalidateTaskHydration(cur.taskId)
  notifyWorkDockTabs(
    fullTask.value?.source?.tab_id,
    cur.originTabId,
    workerSubagentMeta.value?.parent_tab_id,
  )
}

async function fetchSubagentLite(subagentId: string): Promise<SubagentRecordLite | null> {
  try {
    const res = await fetch(`${API_BASE}/subagents/${encodeURIComponent(subagentId)}`, {
      credentials: 'same-origin',
    })
    if (!res.ok) return null
    return (await res.json()) as SubagentRecordLite
  } catch {
    return null
  }
}

async function fetchTaskStatus(taskId: string, epoch: number) {
  try {
    const res = await fetch(
      `${API_BASE}/workspaces/tasks/${encodeURIComponent(taskId)}/status?reports_limit=10`,
      { credentials: 'same-origin' },
    )
    if (!res.ok || epoch !== fetchEpoch) return
    const data = (await res.json()) as {
      task?: WorkspaceTask & { lifecycle?: { attention?: boolean; phase?: string } }
      reports?: AgentReport[]
      latest_report?: AgentReport | null
      latest_review?: AgentReport | null
    }
    if (epoch !== fetchEpoch) return
    if (data.task) {
      fullTask.value = data.task
      if (seatAutoSelectedForTask.value !== taskId) {
        seatAutoSelectedForTask.value = taskId
        const realRev =
          data.task.review_session_id && !isSyntheticReviewerSession(data.task.review_session_id)
        if (realRev && (data.task.status === 'review' || data.task.status === 'working')) {
          selectedSeat.value = 'reviewer'
        } else {
          selectedSeat.value = 'worker'
        }
      }
    }
    if (Array.isArray(data.reports)) {
      taskReports.value = data.reports
    }
    latestReportPayload.value = data.latest_report ?? null
    latestReviewPayload.value = data.latest_review ?? null

    const wSaId = data.task?.subagent_id || null
    if (wSaId && !wSaId.startsWith('task-')) {
      const meta = await fetchSubagentLite(wSaId)
      if (epoch === fetchEpoch && meta) workerSubagentMeta.value = meta
    } else {
      workerSubagentMeta.value = null
    }
    const rSaId = extractReviewerSubagentId(data.task?.review_session_id)
    if (rSaId) {
      const rMeta = await fetchSubagentLite(rSaId)
      if (epoch === fetchEpoch && rMeta) reviewerSubagentMeta.value = rMeta
    } else {
      reviewerSubagentMeta.value = null
    }
  } catch {
    // Ignore transient network errors during poll.
  }
}

async function resolveSeatTabAndChildren(epoch: number) {
  const managedSid = activeManagedSessionId.value
  const subTabId = activeSubagentTabId.value

  if (managedSid) {
    try {
      const sRes = await fetch(
        `${API_BASE}/workspaces/sessions/${encodeURIComponent(managedSid)}`,
        { credentials: 'same-origin' },
      )
      if (!sRes.ok || epoch !== fetchEpoch) return
      const sData = (await sRes.json()) as { tab_id?: string | null }
      const tabId = sData.tab_id || null
      seatTabId.value = tabId
      if (!tabId) {
        childSubagents.value = []
        return
      }
      const subRes = await fetch(
        `${API_BASE}/subagents?parent_tab_id=${encodeURIComponent(tabId)}`,
        { credentials: 'same-origin' },
      )
      if (!subRes.ok || epoch !== fetchEpoch) return
      const subs = (await subRes.json()) as ChildSubagentSummary[]
      childSubagents.value = Array.isArray(subs) ? subs : []
    } catch {
      // Optional enrichment only.
    }
    return
  }

  seatTabId.value = subTabId || null
  if (!subTabId) {
    childSubagents.value = []
    return
  }
  try {
    const subRes = await fetch(
      `${API_BASE}/subagents?parent_tab_id=${encodeURIComponent(subTabId)}`,
      { credentials: 'same-origin' },
    )
    if (!subRes.ok || epoch !== fetchEpoch) return
    const subs = (await subRes.json()) as ChildSubagentSummary[]
    childSubagents.value = Array.isArray(subs) ? subs : []
  } catch {
    childSubagents.value = []
  }
}

async function fetchStreamEvents(epoch: number) {
  const managedSid = activeManagedSessionId.value
  const subTabId = activeSubagentTabId.value
  if (!managedSid && !subTabId) {
    rawEvents.value = []
    return
  }
  const url = managedSid
    ? `${API_BASE}/workspaces/sessions/${encodeURIComponent(managedSid)}/stream/events?since_sequence=-1&limit=180&compact=true`
    : `${API_BASE}/workspaces/tabs/${encodeURIComponent(subTabId!)}/stream/events?since_sequence=-1&limit=180&compact=true`
  try {
    const res = await fetch(url, { credentials: 'same-origin' })
    if (!res.ok || epoch !== fetchEpoch) return
    const page = (await res.json()) as { events?: AgentStreamEvent[] }
    if (epoch !== fetchEpoch) return
    rawEvents.value = Array.isArray(page.events) ? page.events : []
    await scrollStreamToBottomIfNeeded()
  } catch {
    // Keep last rendered stream snapshot.
  }
}

async function refreshAll(epoch: number, initial = false) {
  const cur = target.value
  if (!cur || epoch !== fetchEpoch) return
  if (initial) streamLoading.value = true
  try {
    await fetchTaskStatus(cur.taskId, epoch)
    if (epoch !== fetchEpoch) return
    await Promise.all([fetchStreamEvents(epoch), resolveSeatTabAndChildren(epoch)])
  } finally {
    if (initial && epoch === fetchEpoch) streamLoading.value = false
  }
}

async function selectSeat(seat: 'worker' | 'reviewer') {
  if (selectedSeat.value === seat || !target.value) return
  selectedSeat.value = seat
  stopPolling()
  const epoch = ++fetchEpoch
  rawEvents.value = []
  stickToBottom.value = true
  streamLoading.value = true
  try {
    await Promise.all([fetchStreamEvents(epoch), resolveSeatTabAndChildren(epoch)])
  } finally {
    if (epoch === fetchEpoch) {
      streamLoading.value = false
      scheduleNextPoll(epoch)
    }
  }
}

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function scheduleNextPoll(epoch: number) {
  stopPolling()
  if (epoch !== fetchEpoch || !target.value) return
  if (effectiveStatus.value === 'done' && !hasRunningTurn.value) return
  pollTimer = setTimeout(() => {
    pollTimer = null
    if (epoch !== fetchEpoch || !target.value) return
    if (typeof document !== 'undefined' && document.hidden) {
      scheduleNextPoll(epoch)
      return
    }
    void refreshAll(epoch, false).finally(() => scheduleNextPoll(epoch))
  }, 2400)
}

async function handleApprove() {
  const cur = target.value
  if (!cur) return
  const epoch = fetchEpoch
  const seq = ++actionSeq
  actionBusy.value = 'approve'
  try {
    const { approveTask, fetchPendingApprovals } = usePendingApprovals()
    let ok = false
    if (
      !workerManagedSessionId.value &&
      workerSubagentId.value &&
      !workerSubagentMeta.value?.closed
    ) {
      const res = await fetch(
        `${API_BASE}/subagents/${encodeURIComponent(workerSubagentId.value)}/accept-task`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify({}),
        },
      )
      if (res.ok) {
        ok = true
        void fetchPendingApprovals()
      } else if (res.status === 404 || res.status === 405) {
        ok = await approveTask(cur.taskId)
      } else if (res.status === 409) {
        const errBody = await res.json().catch(() => ({}))
        const detail = extractApiError(errBody, '')
        if (/closed/i.test(detail)) {
          ok = await approveTask(cur.taskId)
        }
      }
    } else {
      ok = await approveTask(cur.taskId)
    }
    notifyRelatedTabs(cur)
    if (epoch !== fetchEpoch) return
    if (ok) {
      flashFeedback('已验收通过并归档会话')
      await refreshAll(epoch)
    } else {
      flashFeedback('验收请求未通过，请查看盲审或风险提示', true)
    }
  } finally {
    if (seq === actionSeq) actionBusy.value = null
  }
}

async function handleStartOrRetry() {
  const cur = target.value
  if (!cur) return
  const epoch = fetchEpoch
  const seq = ++actionSeq
  actionBusy.value = 'start'
  try {
    const res = await fetch(
      `${API_BASE}/workspaces/tasks/${encodeURIComponent(cur.taskId)}/start`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({}),
      },
    )
    if (!res.ok) {
      const err = await res.json().catch(() => ({}))
      if (epoch === fetchEpoch) flashFeedback(extractApiError(err, `启动失败 (${res.status})`), true)
      return
    }
    notifyRelatedTabs(cur)
    if (epoch !== fetchEpoch) return
    flashFeedback('任务已启动派发')
    await refreshAll(epoch)
    scheduleNextPoll(epoch)
  } catch {
    if (epoch === fetchEpoch) flashFeedback('网络异常，启动失败', true)
  } finally {
    if (seq === actionSeq) actionBusy.value = null
  }
}

async function stopCurrentTurn() {
  const cur = target.value
  const managedSid = activeManagedSessionId.value
  const saId = activeSubagentId.value
  if (!cur || (!managedSid && !saId)) return
  const epoch = fetchEpoch
  const seq = ++actionSeq
  actionBusy.value = 'stop_turn'
  try {
    const url = managedSid
      ? `${API_BASE}/workspaces/sessions/${encodeURIComponent(managedSid)}/stream/cancel`
      : `${API_BASE}/subagents/${encodeURIComponent(saId!)}/cancel`
    const res = await fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({}))
      if (epoch === fetchEpoch) flashFeedback(extractApiError(err, `中断失败 (${res.status})`), true)
      return
    }
    notifyRelatedTabs(cur)
    if (epoch !== fetchEpoch) return
    flashFeedback('已中断当前生成轮次，可在下方输入新指令纠偏')
    await refreshAll(epoch)
  } catch {
    if (epoch === fetchEpoch) flashFeedback('中断请求发送失败', true)
  } finally {
    if (seq === actionSeq) actionBusy.value = null
  }
}

function toggleAbortConfirm() {
  abortConfirmOpen.value = !abortConfirmOpen.value
}

async function confirmAbortTask() {
  const cur = target.value
  if (!cur) return
  const epoch = fetchEpoch
  const seq = ++actionSeq
  actionBusy.value = 'abort'
  try {
    const res = await fetch(
      `${API_BASE}/workspaces/tasks/${encodeURIComponent(cur.taskId)}/abort`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({
          reason: abortReason.value.trim() || '操作员在透视抽屉中手动终止任务',
        }),
      },
    )
    if (!res.ok) {
      const err = await res.json().catch(() => ({}))
      if (epoch === fetchEpoch) flashFeedback(extractApiError(err, `终止失败 (${res.status})`), true)
      return
    }
    const { fetchPendingApprovals } = usePendingApprovals()
    void fetchPendingApprovals()
    notifyRelatedTabs(cur)
    if (epoch !== fetchEpoch) return
    abortConfirmOpen.value = false
    abortReason.value = ''
    flashFeedback('任务已手动终止并回收执行会话')
    await refreshAll(epoch)
  } catch {
    if (epoch === fetchEpoch) flashFeedback('终止请求发送失败', true)
  } finally {
    if (seq === actionSeq) actionBusy.value = null
  }
}

async function submitSteer() {
  const cur = target.value
  const message = steerText.value.trim()
  if (!cur || !message || !canSteerCurrentSeat.value) return
  const epoch = fetchEpoch
  const seq = ++actionSeq
  actionBusy.value = 'steer'
  try {
    let url = ''
    if (activeManagedSessionId.value) {
      url = `${API_BASE}/workspaces/sessions/${encodeURIComponent(activeManagedSessionId.value)}/send`
    } else if (activeSubagentId.value && effectiveStatus.value === 'working') {
      url = `${API_BASE}/subagents/${encodeURIComponent(activeSubagentId.value)}/steer`
    } else {
      url = `${API_BASE}/workspaces/tasks/${encodeURIComponent(cur.taskId)}/continue`
    }
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ message }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({}))
      if (epoch === fetchEpoch) flashFeedback(extractApiError(err, `发送失败 (${res.status})`), true)
      return
    }
    notifyRelatedTabs(cur)
    if (epoch !== fetchEpoch) return
    steerText.value = ''
    stickToBottom.value = true
    flashFeedback(useTaskContinueMode.value ? '已唤醒任务继续推进' : '干预指令已送达当前会话')
    await refreshAll(epoch)
    scheduleNextPoll(epoch)
  } catch {
    if (epoch === fetchEpoch) flashFeedback('干预指令发送失败', true)
  } finally {
    if (seq === actionSeq) actionBusy.value = null
  }
}

function syncBodyScrollLock(locked: boolean) {
  if (typeof document === 'undefined' || !document.body) return
  if (locked) {
    previousBodyOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
  } else {
    document.body.style.overflow = previousBodyOverflow
  }
}

function onKeydown(event: KeyboardEvent) {
  if (!target.value || event.isComposing || event.defaultPrevented) return
  if (typeof document !== 'undefined' && document.querySelector('dialog[open]') !== null) return
  if (appStore?.quickSearchVisible) return

  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    if (abortConfirmOpen.value) {
      abortConfirmOpen.value = false
      return
    }
    closeWorkInspector()
    return
  }

  if (event.key !== 'Tab') return
  const root = drawerRef.value
  if (!root) return
  const focusables = [
    ...root.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), summary, [tabindex]:not([tabindex="-1"])',
    ),
  ].filter(el => el.getClientRects().length > 0)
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

watch(
  () => target.value?.taskId ?? null,
  (taskId, prevTaskId) => {
    stopPolling()
    fetchEpoch += 1
    actionSeq += 1
    actionBusy.value = null
    fullTask.value = null
    taskReports.value = []
    latestReportPayload.value = null
    latestReviewPayload.value = null
    rawEvents.value = []
    childSubagents.value = []
    seatTabId.value = null
    workerSubagentMeta.value = null
    reviewerSubagentMeta.value = null
    abortConfirmOpen.value = false
    abortReason.value = ''
    steerText.value = ''
    feedbackMsg.value = ''
    stickToBottom.value = true
    selectedSeat.value = 'worker'
    seatAutoSelectedForTask.value = null

    if (!taskId) {
      if (prevTaskId) {
        syncBodyScrollLock(false)
        if (typeof window !== 'undefined') {
          window.removeEventListener('keydown', onKeydown, true)
        }
        const restore = openerEl
        openerEl = null
        void nextTick(() => {
          if (restore && restore.isConnected) {
            restore.focus()
            return
          }
          if (typeof document !== 'undefined') {
            document
              .querySelector<HTMLElement>('[data-testid="subagent-dock"] .work-dock-pill')
              ?.focus()
          }
        })
      }
      return
    }

    if (!prevTaskId) {
      openerEl =
        typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null
      syncBodyScrollLock(true)
      if (typeof window !== 'undefined') {
        window.addEventListener('keydown', onKeydown, true)
      }
      void nextTick(() => closeBtnRef.value?.focus())
    }

    const epoch = fetchEpoch
    void refreshAll(epoch, true).finally(() => scheduleNextPoll(epoch))
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  stopPolling()
  clearFeedbackTimer()
  fetchEpoch += 1
  if (target.value) syncBodyScrollLock(false)
  if (typeof window !== 'undefined') {
    window.removeEventListener('keydown', onKeydown, true)
  }
})
</script>

<style scoped>
.peek-drawer-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1020;
  background: var(--ch-color-backdrop);
  display: flex;
  justify-content: flex-end;
}

.peek-drawer {
  width: min(560px, 94vw);
  height: 100%;
  background: var(--ch-color-surface);
  border-left: 1px solid var(--ch-color-border);
  box-shadow: var(--ch-shadow-dialog);
  display: flex;
  flex-direction: column;
  color: var(--ch-color-text);
  overflow: hidden;
}

.peek-mobile-grip {
  display: none;
}

.peek-header {
  padding: 14px 16px 12px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
  display: flex;
  flex-direction: column;
  gap: 8px;
  flex-shrink: 0;
}

.peek-header-top {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.peek-code {
  font-family: var(--ch-font-mono, monospace);
  font-size: 11px;
  font-weight: 700;
  padding: 2px 6px;
  border-radius: 5px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.peek-status-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.peek-status-pill[data-tone='working'] {
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-accent);
}

.peek-status-pill[data-tone='review'] {
  background: var(--ch-color-success-bg);
  color: var(--ch-color-success);
}

.peek-status-pill[data-tone='attention'] {
  background: var(--ch-color-warning-bg);
  color: var(--ch-color-warning);
}

.peek-branch {
  font-family: var(--ch-font-mono, monospace);
  font-size: 11px;
  color: var(--ch-color-text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 170px;
}

.peek-header-spacer {
  flex: 1;
}

.peek-board-link {
  border: 1px solid var(--ch-color-border-muted);
  background: transparent;
  color: var(--ch-color-text-muted);
  font-size: 11px;
  font-weight: 500;
  padding: 3px 8px;
  border-radius: 6px;
  cursor: pointer;
  white-space: nowrap;
}

.peek-board-link:hover {
  color: var(--ch-color-text-strong);
  background: var(--ch-color-surface-hover);
}

.peek-close-btn {
  border: none;
  background: transparent;
  color: var(--ch-color-text-muted);
  font-size: 14px;
  width: 26px;
  height: 26px;
  border-radius: 6px;
  cursor: pointer;
}

.peek-close-btn:hover {
  background: var(--ch-color-surface-hover);
  color: var(--ch-color-text-strong);
}

.peek-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--ch-color-text-strong);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.peek-actions-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
}

.peek-btn {
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: 11.5px;
  font-weight: 600;
  padding: 4px 10px;
  border-radius: 6px;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease;
}

.peek-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.peek-btn--primary {
  background: var(--ch-color-accent-strong);
  border-color: transparent;
  color: var(--ch-color-text-inverse);
}

.peek-btn--primary:hover:not(:disabled) {
  background: var(--ch-color-accent-fill-hover);
}

.peek-btn--approve {
  background: var(--ch-color-success-hover);
  border-color: transparent;
  color: var(--ch-color-text-inverse);
}

.peek-btn--warn {
  background: var(--ch-color-warning-bg);
  border-color: color-mix(in srgb, var(--ch-color-warning) 45%, transparent);
  color: var(--ch-color-warning);
}

.peek-btn--danger {
  background: var(--ch-color-danger-bg);
  border-color: color-mix(in srgb, var(--ch-color-danger) 42%, transparent);
  color: var(--ch-color-danger);
}

.peek-btn--danger-solid {
  background: var(--ch-color-danger-hover);
  border-color: transparent;
  color: var(--ch-color-text-inverse);
}

.peek-feedback {
  font-size: 11px;
  color: var(--ch-color-success);
  margin-left: 4px;
}

.peek-feedback[data-error='true'] {
  color: var(--ch-color-danger);
}

.peek-abort-popover {
  padding: 9px 10px;
  border-radius: 8px;
  border: 1px solid color-mix(in srgb, var(--ch-color-danger) 45%, var(--ch-color-border));
  background: var(--ch-color-danger-bg);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.peek-abort-label {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ch-color-danger);
}

.peek-abort-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.peek-abort-input {
  flex: 1;
  min-width: 0;
  padding: 4px 8px;
  border-radius: 6px;
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-sunken);
  color: var(--ch-color-text);
  font-size: max(12px, var(--ch-editable-font-min, 0px));
}

.peek-pipeline-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 5px 9px;
  border-radius: 7px;
  background: var(--ch-color-surface-sunken);
  border: 1px solid var(--ch-color-border-muted);
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.peek-pipe-step {
  font-weight: 500;
}

.peek-pipe-step.is-active {
  color: var(--ch-color-accent);
  font-weight: 700;
}

.peek-pipe-step.is-done {
  color: var(--ch-color-success);
  font-weight: 600;
}

.peek-pipe-arrow {
  opacity: 0.45;
  font-size: 10px;
}

.peek-pipe-owner {
  margin-left: auto;
  font-size: 10px;
  color: var(--ch-color-text-subtle);
}

.peek-topology-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding-top: 2px;
}

.peek-seat-chip,
.peek-subagent-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 23px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
}

.peek-seat-chip.is-active {
  border-color: var(--ch-color-accent);
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-text-strong);
  font-weight: 600;
}

.peek-seat-dot,
.peek-sub-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ch-color-text-subtle);
}

.peek-seat-dot[data-live='true'],
.peek-sub-dot[data-status='running'] {
  background: var(--ch-color-accent);
}

.peek-digest-box {
  padding: 9px 16px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-sunken);
  flex-shrink: 0;
}

.peek-digest-head {
  display: flex;
  justify-content: space-between;
  font-size: 10px;
  font-weight: 600;
  color: var(--ch-color-text-subtle);
  margin-bottom: 3px;
}

.peek-digest-text {
  margin: 0;
  font-size: 12px;
  line-height: 1.45;
  color: var(--ch-color-text);
  max-height: 68px;
  overflow-y: auto;
}

.peek-stream-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 16px;
}

.peek-empty-state {
  padding: 28px 12px;
  text-align: center;
  font-size: 12px;
  color: var(--ch-color-text-muted);
  line-height: 1.5;
}

.peek-turn-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.peek-turn {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-bottom: 12px;
  border-bottom: 1px dashed var(--ch-color-border-muted);
}

.peek-prompt-fold,
.peek-fold {
  border-radius: 7px;
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
  overflow: hidden;
}

.peek-prompt-summary,
.peek-fold-summary {
  padding: 6px 9px;
  font-size: 11px;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--ch-color-text);
  user-select: none;
}

.peek-prompt-tag {
  font-weight: 600;
  color: var(--ch-color-accent);
  flex-shrink: 0;
}

.peek-prompt-preview {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ch-color-text-muted);
}

.peek-prompt-pre,
.peek-fold-pre {
  margin: 0;
  padding: 8px 10px;
  border-top: 1px solid var(--ch-color-border-muted);
  font-family: var(--ch-font-mono, monospace);
  font-size: 11px;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 220px;
  overflow-y: auto;
  color: var(--ch-color-text);
}

.peek-fold-result {
  background: var(--ch-color-surface-sunken);
}

.peek-tool-group {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.peek-tool-name {
  font-family: var(--ch-font-mono, monospace);
  font-weight: 600;
  color: var(--ch-color-text-strong);
}

.peek-tool-status {
  margin-left: auto;
  font-size: 10px;
  text-transform: uppercase;
  color: var(--ch-color-text-muted);
}

.peek-tool-status[data-status='running'] {
  color: var(--ch-color-warning);
}

.peek-tool-status[data-status='completed'] {
  color: var(--ch-color-success);
}

.peek-tool-status[data-status='failed'] {
  color: var(--ch-color-danger);
}

.peek-assistant-md {
  font-size: 13px;
  line-height: 1.55;
  color: var(--ch-color-text);
}

.peek-stream-error {
  padding: 8px 10px;
  border-radius: 7px;
  border: 1px solid color-mix(in srgb, var(--ch-color-danger) 45%, transparent);
  background: var(--ch-color-danger-bg);
  color: var(--ch-color-danger);
  font-size: 12px;
}

.peek-turn-running {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--ch-color-warning);
}

.peek-spinner {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  border: 1.5px solid currentColor;
  border-top-color: transparent;
  animation: peek-spin 0.8s linear infinite;
}

@keyframes peek-spin {
  to { transform: rotate(360deg); }
}

.peek-steer-footer {
  padding: 10px 16px 12px;
  border-top: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
  display: flex;
  flex-direction: column;
  gap: 7px;
  flex-shrink: 0;
}

.peek-steer-input {
  width: 100%;
  box-sizing: border-box;
  padding: 7px 10px;
  border-radius: 8px;
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-sunken);
  color: var(--ch-color-text);
  font-size: max(12px, var(--ch-editable-font-min, 0px));
  font-family: inherit;
  resize: none;
}

.peek-steer-input:focus,
.peek-abort-input:focus {
  outline: none;
  border-color: var(--ch-color-accent);
}

.peek-close-btn:focus-visible,
.peek-board-link:focus-visible,
.peek-btn:focus-visible,
.peek-seat-chip:focus-visible,
.peek-subagent-chip:focus-visible {
  outline: 2px solid var(--ch-color-accent);
  outline-offset: 1px;
}

.peek-steer-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.peek-steer-hint {
  font-size: 10px;
  color: var(--ch-color-text-subtle);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (max-width: 768px) {
  .peek-drawer-backdrop {
    align-items: flex-end;
    justify-content: stretch;
  }

  .peek-drawer {
    width: 100%;
    height: auto;
    max-height: min(78dvh, calc(var(--visual-viewport-height, 100dvh) - 24px - env(safe-area-inset-top, 0px)));
    border-left: 0;
    border-top: 1px solid var(--ch-color-border-muted);
    border-radius: var(--ch-radius-xl) var(--ch-radius-xl) 0 0;
    background: var(--ch-color-surface-raised);
    padding-bottom: env(safe-area-inset-bottom, 0px);
    animation: peek-sheet-in var(--ch-motion-standard) ease-out;
  }

  .peek-mobile-grip {
    display: block;
    align-self: center;
    width: 36px;
    height: 4px;
    margin-top: 8px;
    flex-shrink: 0;
    border-radius: 999px;
    background: var(--ch-color-border-strong);
  }

  .peek-header {
    padding: 8px 12px 10px;
    gap: 6px;
  }

  .peek-steer-bar {
    padding: 8px 10px;
  }

  @keyframes peek-sheet-in {
    from {
      transform: translateY(24px);
      opacity: 0;
    }
  }
}

@media (prefers-reduced-motion: reduce) {
  .peek-drawer,
  .peek-btn,
  .peek-spinner {
    transition: none;
    animation: none;
  }
}
</style>
