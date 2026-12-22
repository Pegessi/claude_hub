<template>
  <Teleport to="body">
    <div
      v-if="target"
      class="peek-drawer-backdrop"
      data-testid="work-peek-steer-drawer"
      @click.self="close"
    >
      <aside
        ref="drawerRef"
        class="peek-drawer"
        role="dialog"
        aria-modal="true"
        :aria-label="`Task ${displayTitle}`"
      >
        <!-- 1. Instant Header (<16ms using cached card state while full status hydrates) -->
        <header class="peek-head">
          <div class="peek-head-meta">
            <span
              class="peek-status-pill"
              :data-tone="statusBadge.tone"
            >
              <i class="peek-status-dot" />
              {{ statusBadge.label }}
            </span>
            <span class="peek-code">Subagent · Task {{ shortCode }}</span>
            <span
              v-if="workspaceLabel"
              class="peek-ws-name"
            >· {{ workspaceLabel }}</span>
            <span
              v-if="branchLabel"
              class="peek-branch"
              :title="branchLabel"
            >{{ branchLabel }}</span>

            <div class="peek-head-right">
              <button
                type="button"
                class="peek-link-btn"
                title="在任务看板查看关联 Task 的完整提交记录与文件对比"
                @click="openFullBoard"
              >
                关联 Task ↗
              </button>
              <button
                type="button"
                class="peek-close-btn"
                aria-label="关闭透视抽屉"
                @click="close"
              >
                ✕
              </button>
            </div>
          </div>

          <h2
            class="peek-title"
            :title="displayTitle"
          >
            {{ displayTitle }}
          </h2>

          <div class="peek-pipeline-strip">
            <span
              class="peek-pipe-step"
              :class="{ 'is-active': effectiveStatus === 'working' && !reviewerSessionId }"
            >1. Worker 执行</span>
            <span class="peek-pipe-arrow">→</span>
            <span
              class="peek-pipe-step"
              :class="{ 'is-active': (effectiveStatus === 'review' || Boolean(reviewerSessionId)) && !canApprove }"
            >2. Reviewer 盲审</span>
            <span class="peek-pipe-arrow">→</span>
            <span
              class="peek-pipe-step"
              :class="{ 'is-active': canApprove, 'is-done': effectiveStatus === 'done' }"
            >3. 你拍板验收</span>
            <span class="peek-pipe-owner">自动推进 · 底部随时发消息干预</span>
          </div>

          <!-- 2. Explicit Action & Control Strip (No hidden disclosure, no window.prompt!) -->
          <div class="peek-control-bar">
            <button
              v-if="canStart"
              type="button"
              class="peek-btn peek-btn--primary"
              :disabled="actionBusy !== null"
              @click="handleStartTask"
            >
              {{ actionBusy === 'start' ? '启动中…' : '▶ 启动任务' }}
            </button>

            <button
              v-if="canApprove"
              type="button"
              class="peek-btn peek-btn--approve"
              :disabled="actionBusy !== null"
              @click="handleApproveTask"
            >
              {{ actionBusy === 'approve' ? '提交中…' : '✓ 验收通过' }}
            </button>

            <button
              v-if="hasRunningTurn && activeSessionId"
              type="button"
              class="peek-btn peek-btn--warn"
              :disabled="actionBusy !== null"
              title="仅中断当前正在生成的单步轮次，不销毁工单或工作树"
              @click="handleStopCurrentTurn"
            >
              {{ actionBusy === 'cancel' ? '中断中…' : '⏹ 中断当前步' }}
            </button>

            <button
              v-if="canAbort"
              type="button"
              class="peek-btn peek-btn--danger"
              data-testid="peek-abort-btn"
              :disabled="actionBusy !== null"
              @click="toggleAbortConfirm"
            >
              {{ abortConfirmOpen ? '收起终止确认' : '✕ 终止任务' }}
            </button>

            <span
              v-if="feedbackBanner"
              class="peek-feedback"
              :data-kind="feedbackBanner.kind"
            >
              {{ feedbackBanner.text }}
            </span>
          </div>

          <!-- Inline Non-Blocking Abort Confirmation Strip -->
          <div
            v-if="abortConfirmOpen && canAbort"
            class="peek-abort-strip"
            data-testid="peek-abort-confirm"
          >
            <div class="peek-abort-label">
              确认终止该后台任务并退回待办（保留已有分支代码）？
            </div>
            <div class="peek-abort-row">
              <input
                v-model="abortReason"
                type="text"
                class="peek-abort-input"
                placeholder="终止原因（审计留痕）"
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
            v-if="workerSessionId || reviewerSessionId || childSubagents.length > 0"
            class="peek-topology-bar"
          >
            <button
              v-if="workerSessionId"
              type="button"
              class="peek-seat-chip"
              :class="{ 'is-active': selectedSeat === 'worker' }"
              @click="selectedSeat = 'worker'"
            >
              <span
                class="peek-seat-dot"
                :data-live="effectiveStatus === 'working' && !reviewerSessionId"
              />
              <span>Worker · {{ agentBadge }}</span>
            </button>

            <button
              v-if="reviewerSessionId"
              type="button"
              class="peek-seat-chip"
              :class="{ 'is-active': selectedSeat === 'reviewer' }"
              @click="selectedSeat = 'reviewer'"
            >
              <span
                class="peek-seat-dot"
                :data-live="effectiveStatus === 'review' || effectiveStatus === 'working'"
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
            v-else-if="!activeSessionId && turns.length === 0"
            class="peek-empty-state"
          >
            <template v-if="effectiveStatus === 'todo' || effectiveStatus === 'queued'">
              任务尚未分配运行会话，可点击上方「▶ 启动任务」立即执行。
            </template>
            <template v-else>
              该任务的临时执行会话已回收，上方展示归档交付摘要；如需查看完整变更文件可点右上角「完整看板 ↗」。
            </template>
          </div>

          <div
            v-else-if="turns.length === 0"
            class="peek-empty-state"
          >
            会话已就绪（{{ activeSessionId }}），正在等待首轮输出…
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
          v-if="activeSessionId"
          class="peek-steer-footer"
        >
          <textarea
            v-model="steerText"
            rows="2"
            class="peek-steer-input"
            :placeholder="`向 ${selectedSeat === 'reviewer' ? 'Reviewer' : 'Worker'} 发送实时干预指令（补充约束、纠偏方向或回答提问，⌘+Enter 发送）…`"
            @keydown.meta.enter.prevent="submitSteer"
            @keydown.ctrl.enter.prevent="submitSteer"
          />
          <div class="peek-steer-actions">
            <span class="peek-steer-hint">
              当前目标会话：<code>{{ activeSessionId }}</code>
            </span>
            <button
              type="button"
              class="peek-btn peek-btn--primary"
              :disabled="!steerText.trim() || actionBusy !== null"
              @click="submitSteer"
            >
              {{ actionBusy === 'steer' ? '发送中…' : '发送干预指令' }}
            </button>
          </div>
        </footer>
      </aside>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import MarkdownContent from '@/components/MarkdownContent.vue'
import { API_BASE } from '@/stores/terminal/helpers'
import { bumpBackgroundTasksRevision, usePendingApprovals } from '@/composables/usePendingApprovals'
import { filterActiveAttemptReports } from '@/features/workspace/presentation/evidence'
import type { AgentReport, AgentStreamEvent, WorkspaceTask } from '@/types'
import { renderAgentDirectives } from '@/utils/agentDirectives'
import { groupEventsIntoTurns } from '../timeline/reducer'
import { statusBadgeForTask } from '../controllers/useTabDelegatedWork'
import {
  closeWorkInspector,
  drillIntoChildSubagent,
  formatTaskShortCode,
  jumpToFullWorkspaceBoard,
  useWorkInspector,
} from '../controllers/workInspector'

interface ChildSubagentRow {
  id: string
  tab_id: string | null
  name: string
  last_status: string
}

const { inspectedTask } = useWorkInspector()
const { approveTask } = usePendingApprovals()

const target = computed(() => inspectedTask.value)
const fullTask = ref<(WorkspaceTask & { lifecycle?: { attention?: boolean; phase?: string } }) | null>(null)
const reports = ref<AgentReport[]>([])
const events = shallowRef<AgentStreamEvent[]>([])
const childSubagents = ref<ChildSubagentRow[]>([])

const selectedSeat = ref<'worker' | 'reviewer'>('worker')
const seatAutoSelectedForTask = ref<string | null>(null)
const streamLoading = ref(false)
const actionBusy = ref<'steer' | 'cancel' | 'abort' | 'approve' | 'start' | null>(null)
const feedbackBanner = ref<{ kind: 'ok' | 'err'; text: string } | null>(null)
const steerText = ref('')
const abortConfirmOpen = ref(false)
const abortReason = ref('操作员在对话透视抽屉中手动终止任务')

const drawerRef = ref<HTMLElement | null>(null)
const streamBoxRef = ref<HTMLElement | null>(null)
const stickToBottom = ref(true)

let pollTimer: ReturnType<typeof setInterval> | null = null
let fetchEpoch = 0

const displayTitle = computed(() => fullTask.value?.title || target.value?.title || '后台任务')
const shortCode = computed(() =>
  target.value ? formatTaskShortCode(target.value.taskId, displayTitle.value) : '#TASK',
)
const workspaceLabel = computed(() => target.value?.workspaceName || '')
const branchLabel = computed(
  () => (fullTask.value as { worktree_branch?: string | null } | null)?.worktree_branch || target.value?.worktreeBranch || '',
)
const effectiveStatus = computed(() => fullTask.value?.status || target.value?.status || 'working')

const workerSessionId = computed(() => fullTask.value?.session_id || target.value?.sessionId || null)
const reviewerSessionId = computed(
  () => fullTask.value?.review_session_id || target.value?.reviewSessionId || null,
)

const activeSessionId = computed(() => {
  if (selectedSeat.value === 'reviewer' && reviewerSessionId.value) {
    return reviewerSessionId.value
  }
  return workerSessionId.value || reviewerSessionId.value || null
})

const agentBadge = computed(() => {
  const agent = fullTask.value?.agent_type || target.value?.agentType || 'agent'
  const model = fullTask.value?.model || target.value?.model
  return model ? `${agent} (${model.slice(0, 18)})` : agent
})

const pendingApproval = computed(() => {
  if (fullTask.value) {
    return (
      fullTask.value.status === 'review' &&
      Boolean(fullTask.value.review_completed_at || fullTask.value.human_acceptance_requested_at)
    )
  }
  return Boolean(target.value?.pendingApproval)
})

const needsAttention = computed(() => {
  const t = fullTask.value
  if (!t) return effectiveStatus.value === 'failed'
  return (
    t.status === 'failed' ||
    Boolean(t.lifecycle?.attention) ||
    t.latest_progress?.state === 'needs_input' ||
    t.latest_progress?.state === 'blocked'
  )
})

const statusBadge = computed(() =>
  statusBadgeForTask(
    effectiveStatus.value,
    pendingApproval.value,
    needsAttention.value,
    Boolean(reviewerSessionId.value),
  ),
)

const canAbort = computed(() =>
  ['queued', 'working', 'review', 'failed'].includes(effectiveStatus.value) &&
  (fullTask.value?.execution_control ?? 'workspace') !== 'initiator',
)

const canApprove = computed(
  () => effectiveStatus.value === 'review' && (pendingApproval.value || Boolean(fullTask.value)),
)

const canStart = computed(
  () => ['todo', 'failed'].includes(effectiveStatus.value),
)

const turns = computed(() => groupEventsIntoTurns(events.value))
const seatTabId = computed(() => events.value[0]?.tab_id || null)
const hasRunningTurn = computed(() => turns.value.some(t => !t.completed))

const cleanDigest = computed(() => {
  const t = fullTask.value
  if (t) {
    if (t.status === 'failed' && t.failure_reason) return t.failure_reason
    if (t.latest_progress?.summary) return t.latest_progress.summary
    const active = filterActiveAttemptReports(t, reports.value)
    for (let i = active.length - 1; i >= 0; i -= 1) {
      const r = active[i]
      const text = (r.summary_zh || r.message_zh || r.message || '').trim()
      if (text) return text
    }
    return ''
  }
  return target.value?.summary || ''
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

function setFeedback(kind: 'ok' | 'err', text: string) {
  feedbackBanner.value = { kind, text }
  setTimeout(() => {
    if (feedbackBanner.value?.text === text) feedbackBanner.value = null
  }, 4000)
}

function onStreamScroll() {
  const el = streamBoxRef.value
  if (!el) return
  stickToBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 64
}

function scrollToBottomIfNeeded() {
  if (!stickToBottom.value) return
  void nextTick(() => {
    const el = streamBoxRef.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

async function fetchStatusAndStream(epoch: number) {
  const cur = target.value
  if (!cur) return
  try {
    const statusRes = await fetch(
      `${API_BASE}/workspaces/tasks/${encodeURIComponent(cur.taskId)}/status?reports_limit=12`,
      { credentials: 'same-origin' },
    )
    if (statusRes.ok && epoch === fetchEpoch) {
      const data = (await statusRes.json()) as {
        task?: WorkspaceTask & { lifecycle?: { attention?: boolean; phase?: string } }
        reports?: AgentReport[]
      }
      if (data.task) {
        fullTask.value = data.task
        reports.value = Array.isArray(data.reports) ? data.reports : []
        if (seatAutoSelectedForTask.value !== data.task.id) {
          seatAutoSelectedForTask.value = data.task.id
          if (data.task.review_session_id && (data.task.status === 'review' || !data.task.session_id)) {
            selectedSeat.value = 'reviewer'
          } else {
            selectedSeat.value = 'worker'
          }
        }
      }
    }
  } catch {
    // Keep cached task summary when status call fails transiently.
  }

  if (epoch !== fetchEpoch) return
  const sid = activeSessionId.value
  if (!sid) {
    events.value = []
    childSubagents.value = []
    return
  }

  try {
    const evRes = await fetch(
      `${API_BASE}/workspaces/sessions/${encodeURIComponent(sid)}/stream/events?since_sequence=-1&limit=180&compact=true`,
      { credentials: 'same-origin' },
    )
    if (evRes.ok && epoch === fetchEpoch) {
      const page = (await evRes.json()) as { events?: AgentStreamEvent[] }
      const nextEvents = Array.isArray(page.events) ? page.events : []
      const prevLen = events.value.length
      events.value = nextEvents
      if (nextEvents.length !== prevLen) scrollToBottomIfNeeded()

      const parentTab = nextEvents[0]?.tab_id
      if (parentTab) {
        const subRes = await fetch(
          `${API_BASE}/subagents?parent_tab_id=${encodeURIComponent(parentTab)}&include_closed=true`,
          { credentials: 'same-origin' },
        )
        if (subRes.ok && epoch === fetchEpoch) {
          const subs = (await subRes.json()) as ChildSubagentRow[]
          childSubagents.value = Array.isArray(subs) ? subs : []
        }
      } else {
        childSubagents.value = []
      }
    }
  } catch {
    // Ignore transient stream fetch errors.
  }
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function syncPolling(epoch: number) {
  stopPolling()
  if (!target.value) return
  if (['working', 'queued', 'review'].includes(effectiveStatus.value)) {
    pollTimer = setInterval(() => {
      void fetchStatusAndStream(epoch)
    }, 2500)
  }
}

async function submitSteer() {
  const sid = activeSessionId.value
  const msg = steerText.value.trim()
  if (!sid || !msg || actionBusy.value !== null) return
  actionBusy.value = 'steer'
  try {
    const res = await fetch(`${API_BASE}/workspaces/sessions/${encodeURIComponent(sid)}/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ message: msg, attachments: [] }),
    })
    if (!res.ok) {
      const err = (await res.json().catch(() => ({}))) as { detail?: string }
      throw new Error(err.detail || `发送失败 (${res.status})`)
    }
    steerText.value = ''
    stickToBottom.value = true
    setFeedback('ok', '✓ 干预指令已实时送达会话')
    await fetchStatusAndStream(fetchEpoch)
  } catch (e) {
    setFeedback('err', e instanceof Error ? e.message : '发送干预指令失败')
  } finally {
    actionBusy.value = null
  }
}

async function handleStopCurrentTurn() {
  const sid = activeSessionId.value
  if (!sid || actionBusy.value !== null) return
  actionBusy.value = 'cancel'
  try {
    const res = await fetch(`${API_BASE}/sessions/${encodeURIComponent(sid)}/stream/cancel`, {
      method: 'POST',
      credentials: 'same-origin',
    })
    if (!res.ok) throw new Error(`中断失败 (${res.status})`)
    setFeedback('ok', '✓ 已请求中断当前轮次')
    await fetchStatusAndStream(fetchEpoch)
  } catch (e) {
    setFeedback('err', e instanceof Error ? e.message : '中断轮次失败')
  } finally {
    actionBusy.value = null
  }
}

function toggleAbortConfirm() {
  abortConfirmOpen.value = !abortConfirmOpen.value
}

async function confirmAbortTask() {
  const cur = target.value
  if (!cur || actionBusy.value !== null) return
  actionBusy.value = 'abort'
  try {
    const res = await fetch(
      `${API_BASE}/workspaces/tasks/${encodeURIComponent(cur.taskId)}/abort`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({
          reason: abortReason.value.trim() || '操作员手动终止任务',
        }),
      },
    )
    if (!res.ok) {
      const err = (await res.json().catch(() => ({}))) as { detail?: string }
      throw new Error(err.detail || `终止失败 (${res.status})`)
    }
    abortConfirmOpen.value = false
    const srcTabId = fullTask.value?.source?.tab_id
    if (srcTabId) bumpBackgroundTasksRevision(srcTabId)
    setFeedback('ok', '✓ 任务已终止并退回待办')
    await fetchStatusAndStream(fetchEpoch)
  } catch (e) {
    setFeedback('err', e instanceof Error ? e.message : '终止任务失败')
  } finally {
    actionBusy.value = null
  }
}

async function handleApproveTask() {
  const cur = target.value
  if (!cur || actionBusy.value !== null) return
  actionBusy.value = 'approve'
  try {
    const ok = await approveTask(cur.taskId)
    if (!ok) throw new Error('验收请求未成功')
    const srcTabId = fullTask.value?.source?.tab_id
    if (srcTabId) bumpBackgroundTasksRevision(srcTabId)
    setFeedback('ok', '✓ 已验收通过并归档临时会话')
    await fetchStatusAndStream(fetchEpoch)
  } catch (e) {
    setFeedback('err', e instanceof Error ? e.message : '验收失败')
  } finally {
    actionBusy.value = null
  }
}

async function handleStartTask() {
  const cur = target.value
  if (!cur || actionBusy.value !== null) return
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
      const err = (await res.json().catch(() => ({}))) as { detail?: string }
      throw new Error(err.detail || `启动失败 (${res.status})`)
    }
    const srcTabId = fullTask.value?.source?.tab_id
    if (srcTabId) bumpBackgroundTasksRevision(srcTabId)
    setFeedback('ok', '✓ 任务已启动执行')
    await fetchStatusAndStream(fetchEpoch)
    syncPolling(fetchEpoch)
  } catch (e) {
    setFeedback('err', e instanceof Error ? e.message : '启动任务失败')
  } finally {
    actionBusy.value = null
  }
}

function openFullBoard() {
  if (!target.value) return
  jumpToFullWorkspaceBoard(target.value.workspaceId, target.value.taskId)
}

function close() {
  closeWorkInspector()
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && target.value) {
    event.preventDefault()
    event.stopPropagation()
    close()
  }
}

watch(
  () => target.value?.taskId ?? null,
  async nextTaskId => {
    stopPolling()
    fetchEpoch += 1
    const epoch = fetchEpoch
    fullTask.value = null
    reports.value = []
    events.value = []
    childSubagents.value = []
    abortConfirmOpen.value = false
    feedbackBanner.value = null
    stickToBottom.value = true

    if (!nextTaskId) {
      document.removeEventListener('keydown', onKeydown, true)
      return
    }
    document.addEventListener('keydown', onKeydown, true)
    streamLoading.value = true
    await fetchStatusAndStream(epoch)
    if (epoch !== fetchEpoch) return
    streamLoading.value = false
    scrollToBottomIfNeeded()
    syncPolling(epoch)
  },
  { immediate: true },
)

watch(selectedSeat, async () => {
  if (!target.value) return
  streamLoading.value = true
  stickToBottom.value = true
  await fetchStatusAndStream(fetchEpoch)
  streamLoading.value = false
  scrollToBottomIfNeeded()
})

watch(effectiveStatus, () => {
  if (target.value) syncPolling(fetchEpoch)
})

onBeforeUnmount(() => {
  stopPolling()
  document.removeEventListener('keydown', onKeydown, true)
})
</script>

<style scoped>
.peek-drawer-backdrop {
  position: fixed;
  inset: 0;
  z-index: 120;
  background: rgba(6, 8, 12, 0.42);
  display: flex;
  justify-content: flex-end;
}

.peek-drawer {
  width: min(580px, 94vw);
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--ch-color-surface-base, #111318);
  border-left: 1px solid var(--ch-color-border-strong, var(--ch-color-border-muted));
  box-shadow: -20px 0 48px rgba(0, 0, 0, 0.48);
  animation: peek-slide-in 0.14s cubic-bezier(0.16, 1, 0.3, 1);
}

@keyframes peek-slide-in {
  from { transform: translateX(24px); opacity: 0.7; }
  to { transform: translateX(0); opacity: 1; }
}

.peek-head {
  padding: 14px 16px 12px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
  display: flex;
  flex-direction: column;
  gap: 9px;
  flex-shrink: 0;
}

.peek-head-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.peek-head-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 6px;
}

.peek-status-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-primary);
}

.peek-status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.peek-status-pill[data-tone='working'] {
  color: var(--ch-color-warning);
  background: color-mix(in srgb, var(--ch-color-warning) 15%, transparent);
}

.peek-status-pill[data-tone='review'] {
  color: var(--ch-color-accent);
  background: color-mix(in srgb, var(--ch-color-accent) 16%, transparent);
}

.peek-status-pill[data-tone='attention'] {
  color: var(--ch-color-danger, #ef4444);
  background: color-mix(in srgb, var(--ch-color-danger, #ef4444) 16%, transparent);
}

.peek-status-pill[data-tone='done'] {
  color: var(--ch-color-success);
  background: color-mix(in srgb, var(--ch-color-success) 16%, transparent);
}

.peek-code {
  font-family: var(--ch-font-mono, monospace);
  font-weight: 600;
}

.peek-branch {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--ch-color-surface-control);
  font-family: var(--ch-font-mono, monospace);
  font-size: 10px;
  max-width: 190px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.peek-link-btn,
.peek-close-btn {
  height: 24px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-secondary);
  font-size: 11px;
  cursor: pointer;
}

.peek-link-btn:hover,
.peek-close-btn:hover {
  color: var(--ch-color-text-primary);
  border-color: var(--ch-color-accent);
}

.peek-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--ch-color-text-primary);
}

.peek-control-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.peek-btn {
  height: 26px;
  padding: 0 10px;
  border-radius: 6px;
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-primary);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}

.peek-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.peek-btn--primary {
  border-color: transparent;
  background: var(--ch-color-accent-fill);
  color: var(--ch-color-on-accent, #fff);
}

.peek-btn--approve {
  border-color: transparent;
  background: var(--ch-color-success);
  color: #fff;
}

.peek-btn--warn {
  border-color: color-mix(in srgb, var(--ch-color-warning) 50%, var(--ch-color-border-muted));
  color: var(--ch-color-warning);
}

.peek-btn--danger {
  border-color: color-mix(in srgb, var(--ch-color-danger, #ef4444) 55%, var(--ch-color-border-muted));
  color: var(--ch-color-danger, #ef4444);
  background: color-mix(in srgb, var(--ch-color-danger, #ef4444) 10%, transparent);
}

.peek-btn--danger:hover {
  background: color-mix(in srgb, var(--ch-color-danger, #ef4444) 20%, transparent);
}

.peek-btn--danger-solid {
  border-color: transparent;
  background: var(--ch-color-danger, #ef4444);
  color: #fff;
}

.peek-feedback {
  font-size: 11px;
  font-weight: 500;
  color: var(--ch-color-success);
}

.peek-feedback[data-kind='err'] {
  color: var(--ch-color-danger, #ef4444);
}

.peek-abort-strip {
  padding: 9px 10px;
  border-radius: 8px;
  border: 1px solid color-mix(in srgb, var(--ch-color-danger, #ef4444) 45%, var(--ch-color-border-muted));
  background: color-mix(in srgb, var(--ch-color-danger, #ef4444) 10%, var(--ch-color-surface-control));
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.peek-abort-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-primary);
}

.peek-abort-row {
  display: flex;
  gap: 6px;
}

.peek-abort-input {
  flex: 1;
  min-width: 0;
  height: 26px;
  padding: 0 8px;
  border-radius: 5px;
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-base, #111318);
  color: var(--ch-color-text-primary);
  font-size: 11px;
}

.peek-pipeline-strip {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  padding: 5px 8px;
  border-radius: 6px;
  background: var(--ch-color-surface-control);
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
  color: var(--ch-color-text-secondary);
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
}

.peek-seat-chip.is-active {
  border-color: var(--ch-color-accent);
  background: color-mix(in srgb, var(--ch-color-accent) 16%, transparent);
  color: var(--ch-color-text-primary);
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
  background: color-mix(in srgb, var(--ch-color-surface-raised) 65%, transparent);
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
  color: var(--ch-color-text-secondary);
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
  color: var(--ch-color-text-secondary);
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
  color: var(--ch-color-text-secondary);
}

.peek-fold-result {
  background: rgba(0, 0, 0, 0.18);
}

.peek-tool-group {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.peek-tool-name {
  font-family: var(--ch-font-mono, monospace);
  font-weight: 600;
  color: var(--ch-color-text-primary);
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
  color: var(--ch-color-danger, #ef4444);
}

.peek-assistant-md {
  font-size: 13px;
  line-height: 1.55;
  color: var(--ch-color-text-primary);
}

.peek-stream-error {
  padding: 8px 10px;
  border-radius: 7px;
  border: 1px solid color-mix(in srgb, var(--ch-color-danger, #ef4444) 45%, transparent);
  background: color-mix(in srgb, var(--ch-color-danger, #ef4444) 12%, transparent);
  color: var(--ch-color-danger, #ef4444);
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
  background: var(--ch-color-surface-base, #111318);
  color: var(--ch-color-text-primary);
  font-size: 12px;
  font-family: inherit;
  resize: none;
}

.peek-steer-input:focus {
  outline: none;
  border-color: var(--ch-color-accent);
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
</style>
