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
  model?: string | null
  cwd?: string | null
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
    canOpen: tabId !== null || Boolean(summary.task_id && summary.workspace_id),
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
    linkedTask: buildFallbackTaskFromSummary(summary) ?? undefined,
  }
}

function buildFallbackTaskFromSummary(summary: SubagentSummary): DelegatedWorkspaceTaskCard | null {
  if (!summary.task_id || !summary.workspace_id) return null
  const taskStatus = summary.task_status || (summary.last_status === 'running' ? 'working' : 'done')
  const pendingApproval = Boolean(summary.pending_approval) && taskStatus === 'review'
  const needsAttention = taskStatus === 'failed'
  const inReviewStage = taskStatus === 'review' && !pendingApproval
  const tone: DelegatedWorkspaceTaskCard['tone'] = pendingApproval
    ? 'review'
    : needsAttention
      ? 'attention'
      : taskStatus === 'working' || taskStatus === 'queued' || inReviewStage
        ? 'working'
        : 'done'
  const statusLabel = pendingApproval
    ? '等你验收'
    : needsAttention
      ? '需你介入'
      : inReviewStage
        ? '自动盲审中'
        : taskStatus === 'working'
          ? 'Worker 执行中'
          : taskStatus === 'done'
            ? '已验收完成'
            : taskStatus
  const stageLabel = pendingApproval
    ? '3/3 等你验收'
    : needsAttention
      ? '需你介入'
      : inReviewStage
        ? '2/3 自动盲审 R1'
        : taskStatus === 'working'
          ? '1/3 Worker 执行中'
          : taskStatus === 'done'
            ? '已验收完成'
            : taskStatus
  const cleanCode = summary.task_id.replace(/[^a-zA-Z0-9]/g, '').slice(0, 6).toUpperCase()
  return {
    taskId: summary.task_id,
    workspaceId: summary.workspace_id,
    workspaceName: summary.workspace_name ?? null,
    title: summary.name || summary.task_id,
    code: '#' + (cleanCode || 'TASK'),
    status: taskStatus,
    // The subagent summary carries no lifecycle phase; the linked Task row
    // replaces this fallback card as soon as the child-work query answers.
    phase: null,
    statusLabel,
    stageLabel,
    actorLabel: summary.model || summary.agent_type || 'Agent',
    tone,
    pendingApproval,
    needsAttention,
    worktreeBranch: summary.worktree_branch ?? null,
    cwd: summary.cwd ?? null,
    summary: summary.last_summary || '',
    sessionId: null,
    reviewSessionId: null,
    subagentId: summary.id,
    subagentTabId: summary.tab_id,
    originTabId: summary.parent_tab_id,
    agentType: summary.agent_type,
    model: summary.model ?? null,
    updatedAt: summary.created_at || '',
    executionControl: 'workspace',
  }
}

function deriveTaskChipPlacement(task: DelegatedWorkspaceTaskCard): {
  group: 'active' | 'earlier'
  state: SubagentJumpChip['state']
} {
  if (task.status === 'done') return { group: 'earlier', state: 'completed' }
  if (task.status === 'todo') return { group: 'earlier', state: 'cancelled' }
  if (task.status === 'failed' || task.needsAttention) return { group: 'active', state: 'failed' }
  if (task.pendingApproval) return { group: 'active', state: 'completed' }
  return { group: 'active', state: 'running' }
}

function formatLinkedTaskSummary(task: DelegatedWorkspaceTaskCard, fallback = ''): string {
  const parts: string[] = []
  if (task.worktreeBranch) parts.push(task.worktreeBranch)
  const body = cleanSubagentSummary(task.summary || fallback || task.actorLabel)
  if (body) parts.push(body)
  return parts.join(' · ')
}

export function mergeTaskCardsIntoSubagentChips(
  chips: readonly SubagentDockRow[],
  taskCards: readonly DelegatedWorkspaceTaskCard[],
): SubagentDockRow[] {
  const taskById = new Map<string, DelegatedWorkspaceTaskCard>()
  for (const t of taskCards) taskById.set(t.taskId, t)

  // Bind at most ONE primary Hub Subagent chip per taskId (prefer non-archived / running).
  const primaryChipKeyByTaskId = new Map<string, string>()
  for (const chip of chips) {
    if (chip.kind !== 'hub' || !chip.taskId) continue
    const prevKey = primaryChipKeyByTaskId.get(chip.taskId)
    if (!prevKey) {
      primaryChipKeyByTaskId.set(chip.taskId, chip.key)
      continue
    }
    const prev = chips.find(c => c.key === prevKey)
    if (prev && prev.kind === 'hub') {
      const preferCurrent =
        (prev.archived && !chip.archived) ||
        (prev.state !== 'running' && chip.state === 'running')
      if (preferCurrent) primaryChipKeyByTaskId.set(chip.taskId, chip.key)
    }
  }

  const matchedTaskIds = new Set<string>()
  const merged: SubagentDockRow[] = chips.map(chip => {
    if (chip.kind !== 'hub' || !chip.taskId) return chip
    if (primaryChipKeyByTaskId.get(chip.taskId) !== chip.key) {
      return { ...chip, linkedTask: undefined, group: 'earlier' }
    }
    const baseTask = taskById.get(chip.taskId) ?? chip.linkedTask
    if (!baseTask) return chip
    matchedTaskIds.add(baseTask.taskId)
    const enrichedTask: DelegatedWorkspaceTaskCard = {
      ...baseTask,
      subagentId: baseTask.sessionId ? baseTask.subagentId : (baseTask.subagentId || chip.subagentId),
      subagentTabId: baseTask.sessionId ? baseTask.subagentTabId : (baseTask.subagentTabId || chip.tabId),
    }
    const { group, state } = deriveTaskChipPlacement(enrichedTask)
    return {
      ...chip,
      linkedTask: enrichedTask,
      group,
      state,
      stateLabel: enrichedTask.statusLabel,
      summary: formatLinkedTaskSummary(enrichedTask, chip.summary),
      canOpen: true,
    }
  })

  const syntheticChips: SubagentJumpChip[] = []
  for (const task of taskCards) {
    if (matchedTaskIds.has(task.taskId)) continue
    const { group, state } = deriveTaskChipPlacement(task)
    syntheticChips.push({
      kind: 'hub',
      key: 'task-' + task.taskId,
      subagentId: task.subagentId || 'task-' + task.taskId,
      tabId: task.subagentTabId ?? null,
      name: task.title,
      shortId: task.code,
      agentType: task.agentType || 'agent',
      state,
      stateLabel: task.statusLabel,
      summary: formatLinkedTaskSummary(task),
      archived: group === 'earlier',
      canJump: false,
      canOpen: true,
      group,
      createdAt: task.updatedAt,
      lastTurnId: null,
      lastCallerCollected: group === 'earlier',
      notifyParent: 'auto',
      parentNotifyStatus: null,
      parentNotifyError: null,
      lastStatus: state === 'running' ? 'running' : 'completed',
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

export interface SubagentWorkDockBreakdown extends SubagentDockCounts {
  pendingApproval: number
  needsAttention: number
}

export function subagentDockCounts(chips: readonly SubagentDockRow[]): SubagentDockCounts {
  const running = chips.filter(chip => chip.group === 'active').length
  return { running, history: chips.length - running, total: chips.length }
}

/** One definition of "waiting for your acceptance". The pill counter, the row
 *  action label and the list badge read this predicate, so the number on the
 *  pill cannot drift from the rows the panel renders. */
export function isAwaitingAcceptance(
  task:
    | Pick<DelegatedWorkspaceTaskCard, 'pendingApproval' | 'needsAttention'>
    | null
    | undefined,
): boolean {
  return Boolean(task?.pendingApproval && !task?.needsAttention)
}

export function subagentWorkDockBreakdown(
  chips: readonly SubagentDockRow[],
): SubagentWorkDockBreakdown {
  let running = 0
  let pendingApproval = 0
  let needsAttention = 0
  for (const chip of chips) {
    const linked = chip.kind === 'hub' ? chip.linkedTask : undefined
    if (linked) {
      if (isAwaitingAcceptance(linked)) pendingApproval += 1
      else if (linked.needsAttention || linked.status === 'failed') needsAttention += 1
      else if (chip.state === 'running') running += 1
    } else if (chip.group === 'active' && chip.state === 'running') {
      running += 1
    }
  }
  const activeTotal = running + pendingApproval + needsAttention
  return {
    running,
    pendingApproval,
    needsAttention,
    history: Math.max(0, chips.length - activeTotal),
    total: chips.length,
  }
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
