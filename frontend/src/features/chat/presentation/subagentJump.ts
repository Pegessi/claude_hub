import type { TerminalAgentStatus, TerminalTab } from '@/types'
import type { DelegatedWorkspaceTaskCard } from '../controllers/useTabDelegatedWork'
import type { NativeSubagentRow } from './nativeSubagentRows'

/** `GET /api/subagents` row (fields this card consumes). */
export interface SubagentSummary {
  id: string
  tab_id: string | null
  parent_tab_id: string | null
  agent_type: string
  name: string
  keep: boolean
  closed: boolean
  close_reason: string | null
  created_at: string
  turn_count: number
  last_turn_id: string | null
  last_status: 'running' | 'completed' | 'failed' | 'timeout' | 'cancelled' | null
  last_summary: string | null
  last_error?: string | null
  notify_parent?: 'auto' | 'always' | 'never'
  last_caller_collected?: boolean
  parent_notify_status?: 'pending' | 'queued' | 'delivered' | 'skipped' | 'failed' | null
  parent_notify_message_id?: string | null
  parent_notify_error?: string | null
  parent_notified_at?: string | null
  task_id?: string | null
  workspace_id?: string | null
  workspace_name?: string | null
  worktree_branch?: string | null
  task_status?: string | null
  pending_approval?: boolean
}

export interface SubagentJumpChip {
  /** Discriminant for the shared dock list; native rows are ``'native'``. */
  kind: 'hub'
  key: string
  subagentId: string
  tabId: string | null
  name: string
  shortId: string
  agentType: string
  /** Terminal lifecycle state used for label and pill styling. */
  state: 'running' | 'completed' | 'failed' | 'timeout' | 'cancelled' | 'closed'
  stateLabel: string
  summary: string
  archived: boolean
  canJump: boolean
  /** Running children are "active"; everything else is history ("earlier"). */
  group: 'active' | 'earlier'
  createdAt: string
  lastTurnId: string | null
  lastCallerCollected: boolean
  notifyParent: NonNullable<SubagentSummary['notify_parent']>
  parentNotifyStatus: NonNullable<SubagentSummary['parent_notify_status']> | null
  parentNotifyError: string | null
  lastStatus: SubagentSummary['last_status']
  canDeliverToParent: boolean
  /** Both Hub and native children open in the unified detail window. */
  canOpen: boolean
  /** Optional attached Task lifecycle metadata when this Subagent tracks a deliverable. */
  taskId?: string | null
  linkedTask?: DelegatedWorkspaceTaskCard
}

/** One dock row: a Hub child Chat that jumps, or a native child that opens a
 *  detail window. The list, rail, popover and sheet render both identically. */
export type SubagentDockRow = SubagentJumpChip | NativeSubagentRow

export const SUBAGENT_JUMP_MAX_CHIPS = 30
const POLL_INTERVAL_MS = 5000

export function subagentActivePollIntervalMs(): number {
  return 2000
}

export function subagentPollIntervalMs(): number {
  return POLL_INTERVAL_MS
}

export function shortSubagentId(subagentId: string): string {
  // sa-0123456789ab -> sa…89ab keeps both the prefix and a stable tail.
  if (subagentId.length <= 9) return subagentId
  return `${subagentId.slice(0, 3)}…${subagentId.slice(-4)}`
}

const STATE_LABELS: Record<SubagentJumpChip['state'], string> = {
  running: 'Running',
  completed: 'Completed',
  failed: 'Failed',
  timeout: 'Timeout',
  cancelled: 'Cancelled',
  closed: 'Closed',
}

const FALLBACK_SUMMARY: Record<SubagentJumpChip['state'], string> = {
  running: 'Working…',
  completed: 'Completed',
  failed: 'Turn failed',
  timeout: 'Timed out',
  cancelled: 'Cancelled',
  closed: 'Subagent closed',
}

function chipState(summary: SubagentSummary, live: boolean): SubagentJumpChip['state'] {
  if (summary.closed) return 'closed'
  switch (summary.last_status) {
    case 'running':
      return 'running'
    case 'completed':
    case 'failed':
    case 'timeout':
    case 'cancelled':
      // A finished non-kept tab leaves the live list once it is archived.
      return live ? summary.last_status : 'closed'
    default:
      return 'running'
  }
}

export function toSubagentJumpChip(
  summary: SubagentSummary,
  options: { liveTabIds: Set<string>; archivedTabIds: Set<string>; statusByTabId: Record<string, TerminalAgentStatus> },
): SubagentJumpChip {
  const live = summary.tab_id !== null && options.liveTabIds.has(summary.tab_id)
  const state = chipState(summary, live)
  // A finished non-kept child is auto-archived on the backend even when the
  // frontend has not opened the Archive modal (`archivedTabIds` still empty).
  const archived =
    summary.tab_id !== null &&
    (options.archivedTabIds.has(summary.tab_id) || (!live && state === 'closed'))
  const tabId = summary.tab_id
  return {
    kind: 'hub',
    key: summary.id,
    subagentId: summary.id,
    tabId,
    name: summary.name,
    shortId: shortSubagentId(summary.id),
    agentType: summary.agent_type,
    state,
    stateLabel: STATE_LABELS[state],
    summary:
      cleanSubagentSummary(summary.last_summary ?? summary.last_error) ||
      (state === 'closed' &&
      summary.last_status &&
      summary.last_status !== 'running' &&
      summary.last_status in FALLBACK_SUMMARY
        ? FALLBACK_SUMMARY[summary.last_status]
        : FALLBACK_SUMMARY[state]),
    archived,
    canJump: tabId !== null,
    canOpen: tabId !== null,
    group: state === 'running' ? 'active' : 'earlier',
    createdAt: summary.created_at,
    lastTurnId: summary.last_turn_id,
    lastCallerCollected: Boolean(summary.last_caller_collected),
    notifyParent: summary.notify_parent ?? 'auto',
    parentNotifyStatus: summary.parent_notify_status ?? null,
    parentNotifyError: summary.parent_notify_error ?? null,
    lastStatus: summary.last_status,
    canDeliverToParent: state !== 'running' && ['completed', 'failed', 'timeout'].includes(summary.last_status ?? '') && !['pending', 'queued'].includes(summary.parent_notify_status ?? ''),
    taskId: summary.task_id ?? null,
  }
}

export function mergeTaskCardsIntoSubagentChips(
  chips: readonly SubagentDockRow[],
  taskCards: readonly DelegatedWorkspaceTaskCard[],
): SubagentDockRow[] {
  if (taskCards.length === 0) return [...chips]

  const taskById = new Map<string, DelegatedWorkspaceTaskCard>()
  for (const t of taskCards) taskById.set(t.taskId, t)

  const matchedTaskIds = new Set<string>()
  const merged: SubagentDockRow[] = chips.map(chip => {
    if (chip.kind !== 'hub' || !chip.taskId) return chip
    const linked = taskById.get(chip.taskId)
    if (!linked) return chip
    matchedTaskIds.add(linked.taskId)
    const isTaskActive = linked.status !== 'done'
    return {
      ...chip,
      linkedTask: linked,
      group: isTaskActive ? 'active' : 'earlier',
      state: linked.status === 'failed' ? 'failed' : isTaskActive ? 'running' : 'completed',
      canOpen: true,
    }
  })

  const syntheticChips: SubagentJumpChip[] = []
  for (const task of taskCards) {
    if (matchedTaskIds.has(task.taskId)) continue
    const isTaskActive = task.status !== 'done'
    const state: SubagentJumpChip['state'] =
      task.status === 'failed' ? 'failed' : isTaskActive ? 'running' : 'completed'
    const summaryParts: string[] = []
    if (task.worktreeBranch) summaryParts.push(task.worktreeBranch)
    if (task.summary) summaryParts.push(task.summary)
    else summaryParts.push(task.actorLabel)

    syntheticChips.push({
      kind: 'hub',
      key: 'task-' + task.taskId,
      subagentId: 'task-' + task.taskId,
      tabId: null,
      name: task.title,
      shortId: task.code,
      agentType: task.agentType || 'agent',
      state,
      stateLabel: task.statusLabel,
      summary: summaryParts.join(' · '),
      archived: !isTaskActive,
      canJump: false,
      canOpen: true,
      group: isTaskActive ? 'active' : 'earlier',
      createdAt: task.updatedAt,
      lastTurnId: null,
      lastCallerCollected: !isTaskActive,
      notifyParent: 'auto',
      parentNotifyStatus: null,
      parentNotifyError: null,
      lastStatus: isTaskActive ? 'running' : 'completed',
      canDeliverToParent: false,
      taskId: task.taskId,
      linkedTask: task,
    })
  }

  return [...syntheticChips, ...merged]
}

export function buildSubagentJumpChips(
  summaries: SubagentSummary[],
  tabs: TerminalTab[],
  statuses: TerminalAgentStatus[],
): SubagentJumpChip[] {
  const liveTabIds = new Set(tabs.filter(tab => !tab.archived).map(tab => tab.id))
  const archivedTabIds = new Set(tabs.filter(tab => Boolean(tab.archived)).map(tab => tab.id))
  const statusByTabId: Record<string, TerminalAgentStatus> = {}
  for (const status of statuses) statusByTabId[status.tab_id] = status
  return summaries.slice(0, SUBAGENT_JUMP_MAX_CHIPS).map(summary =>
    toSubagentJumpChip(summary, { liveTabIds, archivedTabIds, statusByTabId }),
  )
}

/** Hub names sub-agents "<type> subagent: <task>"; the type already has its
 *  own column, so list rows show just the task. */
export function subagentDisplayName(name: string): string {
  const task = name.replace(/^\S+ subagent:\s*/i, '').trim()
  return task || name
}

/** One plain line from a markdown-ish summary ('### Title', '**bold**', code). */
export function cleanSubagentSummary(text: string | null | undefined): string {
  if (!text) return ''
  const line = text
    .split('\n')
    .map(part => part.trim())
    .find(part => part.replace(/[#>*\-_`\s]/g, '').length > 0)
  if (!line) return ''
  return line
    .replace(/^#{1,6}\s+/, '')
    .replace(/^>\s?/, '')
    .replace(/^[-*]\s+/, '')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/(\*\*|__|\*|`)/g, '')
    .trim()
}

/** "just now" / "5m ago" / "3h ago" / "2d ago"; '' when the date is unusable. */
export function relativeSubagentTime(iso: string, now: number = Date.now()): string {
  const then = Date.parse(iso)
  if (!Number.isFinite(then)) return ''
  const seconds = Math.max(0, Math.round((now - then) / 1000))
  if (seconds < 45) return 'just now'
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))}m ago`
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`
  return `${Math.round(seconds / 86400)}d ago`
}

export interface SubagentDockCounts {
  running: number
  history: number
  total: number
}

export function subagentDockCounts(chips: readonly SubagentDockRow[]): SubagentDockCounts {
  // Only the grouping matters here, so both row kinds count the same way.
  const running = chips.filter(chip => chip.group === 'active').length
  return { running, history: chips.length - running, total: chips.length }
}

const HUB_SUBAGENT_ID_RE = /\bsa-[0-9a-f]{12}\b/
const HUB_CLI_RE = /\bclaude-hub\b/
const HUB_AGENT_RUN_RE = /\bagent\s+(?:run|send)\b/
const HUB_AGENT_STDERR_RE = /\[agent\]\s+subagent\s+(sa-[0-9a-f]{12})\b/

/** Hub sub-agent id of a `claude-hub agent run` Bash call, only when the
 *  command is an agent run AND its output clearly names the id (background
 *  runs, `--json`, and the CLI's stderr start banner print it). */
export function hubSubagentIdFromTool(argsText: string, resultText: string): string | null {
  if (!HUB_CLI_RE.test(argsText) || !HUB_AGENT_RUN_RE.test(argsText)) return null
  return (
    HUB_AGENT_STDERR_RE.exec(resultText)?.[1] ??
    HUB_SUBAGENT_ID_RE.exec(resultText)?.[0] ??
    HUB_SUBAGENT_ID_RE.exec(argsText)?.[0] ??
    null
  )
}

export interface SubagentInboxReceiptSummary {
  kind: 'message' | 'question_answer' | 'subagent_result' | 'subagent_advisory'
  state: 'queued' | 'waiting' | 'dispatching' | 'uncertain'
  waiting_reason: string | null
}

function formatHoldReason(reason: string | null | undefined): string | null {
  const trimmed = typeof reason === 'string' ? reason.trim() : ''
  if (!trimmed) return null
  return trimmed.replace(/^Waiting for /i, '')
}

export function subagentWaitingNotice(
  chips: readonly SubagentJumpChip[],
  options: {
    goalStrictReviewActive?: boolean
    goalDeliveryHoldReason?: string | null
    inboxReceipts?: readonly SubagentInboxReceiptSummary[]
  } = {},
) {
  const running = chips.filter(chip => chip.state === 'running')
  const hasAutoNotifyRunning = running.some(chip => chip.notifyParent !== 'never')
  const goalReviewManaged =
    Boolean(options.goalStrictReviewActive) &&
    running.some(chip => chip.notifyParent === 'never' && chip.name.startsWith('Goal Review '))
  const inboxSubagentReceipts = (options.inboxReceipts ?? []).filter(
    receipt => receipt.kind === 'subagent_result',
  )
  const inboxWaitingReason = formatHoldReason(
    inboxSubagentReceipts.find(
      receipt => receipt.state === 'waiting' && Boolean(receipt.waiting_reason?.trim()),
    )?.waiting_reason,
  )
  const deliveryHoldReason = inboxWaitingReason ?? formatHoldReason(options.goalDeliveryHoldReason)
  const pendingDeliveries = chips.filter(
    chip =>
      chip.state !== 'running' &&
      (chip.parentNotifyStatus === 'pending' || chip.parentNotifyStatus === 'queued') &&
      !chip.lastCallerCollected,
  )
  // Once ChatMessageInbox owns a subagent_result pill for this tab, suppress
  // the footer's duplicate "delivering to this chat…" pill so both components
  // never display conflicting delivery states.
  const inboxOwnsPendingDelivery = inboxSubagentReceipts.length > 0
  return {
    running,
    autoResumeExpected: hasAutoNotifyRunning || goalReviewManaged,
    goalReviewManaged,
    deliveryHoldReason,
    inboxOwnsPendingDelivery,
    showPendingDeliveryPill: pendingDeliveries.length > 0 && !inboxOwnsPendingDelivery,
    failedDeliveries: chips.filter(
      chip =>
        chip.state !== 'running' &&
        chip.parentNotifyStatus === 'failed' &&
        !chip.lastCallerCollected,
    ),
    pendingDeliveries,
  }
}
