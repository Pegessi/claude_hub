import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const SRC = resolve(dirname(fileURLToPath(import.meta.url)), '..', 'src')

function readSrc(rel) {
  return readFileSync(resolve(SRC, rel), 'utf8')
}

function importTs(rel) {
  const { outputText } = ts.transpileModule(readSrc(rel), {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  })
  return import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)
}

function taskCard(overrides) {
  return {
    taskId: 'task-x',
    workspaceId: 'ws-1',
    workspaceName: 'claude_hub',
    title: 'Task',
    code: '#TASKX',
    status: 'review',
    statusLabel: '等你验收',
    stageLabel: '3/3 等你验收',
    actorLabel: '盲审已通过',
    tone: 'review',
    pendingApproval: false,
    needsAttention: false,
    worktreeBranch: null,
    cwd: '/tmp',
    summary: 'Automated review passed',
    sessionId: null,
    reviewSessionId: null,
    subagentId: null,
    subagentTabId: null,
    originTabId: null,
    agentType: 'claude',
    model: 'claude-4',
    updatedAt: '2026-12-23T10:00:00Z',
    executionControl: 'workspace',
    ...overrides,
  }
}

function subagentSummary(overrides) {
  return {
    id: 'sa-000000000001',
    tab_id: 'tab-1',
    parent_tab_id: 'parent-1',
    agent_type: 'claude',
    name: 'claude subagent: deliverable',
    keep: true,
    closed: false,
    close_reason: null,
    created_at: '2026-12-23T09:00:00Z',
    turn_count: 1,
    last_turn_id: 'turn-1',
    last_status: 'completed',
    last_summary: 'Waiting for acceptance',
    task_id: null,
    workspace_id: null,
    workspace_name: null,
    worktree_branch: null,
    task_status: null,
    pending_approval: false,
    ...overrides,
  }
}

const chipOptions = {
  liveTabIds: new Set(['tab-1', 'tab-2', 'tab-3', 'tab-4', 'tab-5', 'tab-6']),
  archivedTabIds: new Set(['tab-old']),
  statusByTabId: {},
}

test('dock pill count equals the acceptance rows the panel renders', async () => {
  const {
    toSubagentJumpChip,
    mergeTaskCardsIntoSubagentChips,
    subagentWorkDockBreakdown,
    isAwaitingAcceptance,
  } = await importTs('features/chat/presentation/subagentJump.ts')

  // Reported state: the pill said "4 待验收" while the expanded panel showed
  // nothing. Four rows really were waiting for acceptance: two Task cards the
  // tab's background-task poller knows about, and two Subagent rows whose
  // /api/subagents record carries the Task lifecycle only (no hydrated card).
  const cards = [
    taskCard({ taskId: 'task-1', title: 'Fix dock pending list', pendingApproval: true }),
    taskCard({ taskId: 'task-2', title: 'Backfill regression test', pendingApproval: true }),
    taskCard({
      taskId: 'task-3',
      title: 'Worker still running',
      status: 'working',
      statusLabel: 'Worker 执行中',
      stageLabel: '1/3 Worker 执行中',
      tone: 'working',
      updatedAt: '2026-12-23T10:05:00Z',
    }),
    taskCard({
      taskId: 'task-4',
      title: 'Accepted deliverable',
      status: 'done',
      statusLabel: '已验收完成',
      stageLabel: '已验收完成',
      tone: 'done',
      summary: '',
      updatedAt: '2026-12-23T09:30:00Z',
    }),
    taskCard({
      taskId: 'task-7',
      title: 'Build failure',
      status: 'failed',
      statusLabel: '需你介入',
      stageLabel: '需你介入',
      tone: 'attention',
      needsAttention: true,
      pendingApproval: false,
      summary: 'pytest failed',
      updatedAt: '2026-12-23T09:45:00Z',
    }),
  ]

  const chips = [
    // Same Task as task-1: an older archived child Chat must never double-count.
    toSubagentJumpChip(
      subagentSummary({
        id: 'sa-old11111111',
        tab_id: 'tab-old',
        closed: true,
        close_reason: 'replaced',
        created_at: '2026-12-23T08:00:00Z',
        last_status: 'completed',
        task_id: 'task-1',
        workspace_id: 'ws-1',
        task_status: 'review',
        pending_approval: true,
      }),
      chipOptions,
    ),
    toSubagentJumpChip(
      subagentSummary({
        id: 'sa-new11111111',
        tab_id: 'tab-1',
        name: 'claude subagent: Fix dock pending list',
        task_id: 'task-1',
        workspace_id: 'ws-1',
      }),
      chipOptions,
    ),
    // Pending Task whose hydration fell outside this tab's poller: the
    // Subagent record alone must still render as "等你验收".
    toSubagentJumpChip(
      subagentSummary({
        id: 'sa-fallback1',
        tab_id: 'tab-2',
        name: 'claude subagent: Cross-tab acceptance',
        task_id: 'task-5',
        workspace_id: 'ws-1',
        task_status: 'review',
        pending_approval: true,
        last_status: 'running',
        last_summary: 'Review passed, waiting for you',
      }),
      chipOptions,
    ),
    toSubagentJumpChip(
      subagentSummary({
        id: 'sa-fallback2',
        tab_id: 'tab-3',
        name: 'claude subagent: Second cross-tab acceptance',
        task_id: 'task-6',
        workspace_id: 'ws-1',
        task_status: 'review',
        pending_approval: true,
      }),
      chipOptions,
    ),
    toSubagentJumpChip(
      subagentSummary({
        id: 'sa-failed1111',
        tab_id: 'tab-4',
        name: 'claude subagent: Failing child',
        last_status: 'failed',
        last_summary: 'Build failed',
      }),
      chipOptions,
    ),
    {
      kind: 'native',
      key: 'turn-1:thread-1',
      turnKey: 'turn-1',
      turnId: null,
      threadId: 'thread-1',
      name: 'Claude sub-agent',
      agentType: 'Claude sub-agent',
      state: 'completed',
      stateLabel: 'Completed',
      summary: 'child report ready',
      createdAt: '2026-12-23T09:10:00Z',
      group: 'earlier',
      archived: false,
      canJump: false,
      canOpen: true,
    },
  ]

  const merged = mergeTaskCardsIntoSubagentChips(chips, cards)
  const counts = subagentWorkDockBreakdown(merged)

  // The count on the pill.
  assert.equal(counts.pendingApproval, 4, 'four rows are waiting for acceptance')

  // Exactly the partition ChatSubagentList renders: Active + Earlier must cover
  // every row, and every acceptance row must sit in the visible Active section.
  const active = merged.filter(chip => chip.group === 'active')
  const earlier = merged.filter(chip => chip.group === 'earlier')
  assert.equal(active.length + earlier.length, merged.length, 'no row may be dropped by the list')

  const pendingRows = active.filter(
    chip => chip.kind === 'hub' && isAwaitingAcceptance(chip.linkedTask),
  )
  assert.equal(
    pendingRows.length,
    counts.pendingApproval,
    'the pill count must equal the acceptance rows the panel actually renders',
  )
  assert.equal(
    merged.filter(chip => chip.kind === 'hub' && isAwaitingAcceptance(chip.linkedTask)).length,
    counts.pendingApproval,
    'no acceptance row may hide in the collapsed Earlier section',
  )

  // Every acceptance row carries the core information and a working entry point.
  for (const row of pendingRows) {
    assert.ok(row.name.trim().length > 0, 'row has a title')
    assert.equal(row.linkedTask.stageLabel, '3/3 等你验收', 'row exposes the acceptance stage')
    assert.equal(row.stateLabel, '等你验收', 'row exposes the status label')
    assert.equal(row.canOpen, true, 'row can open its Task inspector')
    assert.notEqual(row.state, 'running', 'an acceptance row is not counted as running')
  }

  // Deduplication: the archived R1 child of task-1 stays history without a
  // second acceptance badge.
  const oldRow = merged.find(chip => chip.key === 'sa-old11111111')
  assert.equal(oldRow.group, 'earlier')
  assert.equal(oldRow.linkedTask, undefined)

  // The unified breakdown still splits running / failing / history correctly.
  assert.equal(counts.running, 1, 'only the working Task counts as running')
  assert.equal(counts.needsAttention, 1, 'the failed child needs intervention')
  assert.equal(counts.total, merged.length)
})

test('wide-screen rail anchors to the pane box, not the 24px pane chrome', () => {
  const dock = readSrc('features/chat/components/ChatUnifiedWorkDock.vue')

  // Root cause guard: the rail must leave .pane-chrome's containing block.
  // Rendered in place, `top: 40px; bottom: 84px` resolved against the 24px
  // chrome row and clamped the rail to zero height (visible as an empty panel).
  assert.match(dock, /const paneEl = ref<HTMLElement \| null>\(null\)/)
  assert.match(dock, /closest<HTMLElement>\('\.terminal-pane'\)/)
  assert.match(dock, /paneEl\.value = pane/)
  assert.match(dock, /<Teleport[\s\S]*?v-if="railMode"[\s\S]*?:to="paneEl \?\? 'body'"[\s\S]*?:disabled="!paneEl"/)
  assert.match(dock, /<aside[\s\S]*?class="subagent-rail work-dock-rail"[\s\S]*?data-testid="subagent-rail"/)
  assert.match(dock, /\.work-dock-rail \{[\s\S]*?position: absolute;[\s\S]*?top: 40px;[\s\S]*?right: 12px;[\s\S]*?bottom: 84px;[\s\S]*?z-index: 3;/)

  // Narrow/short panes: the popover is bounded by the measured pane height so
  // .terminal-pane's overflow: hidden can never clip its rows.
  assert.match(dock, /:style="popoverStyle"/)
  assert.match(dock, /const paneHeight = ref\(0\)/)
  assert.match(dock, /paneHeight\.value = rect\?\.height \?\? pane\.clientHeight/)
  assert.match(
    dock,
    /style\.maxHeight = `\$\{Math\.max\(160, Math\.min\(440, paneHeight\.value - 48\)\)\}px`/,
  )
})

test('desktop popover stays inside a narrow pane instead of clipping at its left edge', () => {
  const dock = readSrc('features/chat/components/ChatUnifiedWorkDock.vue')
  const pane = readSrc('components/TerminalPane.vue')

  // The dock is the left-most .pane-chrome child (session name and the Feishu
  // trigger sit to its right), so with `right: 0` on the dock a 376px panel
  // starts at paneWidth/2-ish and runs past x=0 on 519-620px panes
  // (769-870px viewport with the 240px sidebar) or 2x1 splits, where
  // .terminal-pane's overflow: hidden cuts the left column.
  assert.match(pane, /\.pane-chrome \{[\s\S]*?position: absolute;[\s\S]*?right: 8px;[\s\S]*?max-width: 55%;/)
  assert.match(pane, /\.terminal-pane \{[\s\S]*?overflow: hidden;/)

  // While the popover is open the dock drops its positioning, so the panel's
  // `right: 0` resolves against .pane-chrome (pane right edge - 8px).
  assert.match(dock, /:class="\{ 'is-rail': railMode, 'is-popover': showPopover \}"/)
  assert.match(
    dock,
    /const showPopover = computed\(\(\) => open\.value && !railFits\.value && !isMobile\.value\)/,
  )
  assert.match(dock, /v-if="showPopover"/)
  assert.match(dock, /\.subagent-dock\.is-popover \{\s+position: static;\s+\}/)
  assert.match(dock, /\.work-dock-popover \{[\s\S]*?right: 0;/)

  // ...and the panel width follows the measured pane, so even a pane narrower
  // than the 376px design width keeps the panel inside it.
  assert.match(
    dock,
    /style\.maxWidth = `\$\{Math\.max\(160, Math\.min\(376, paneWidth\.value - 16\)\)\}px`/,
  )
})

test('pill counter and row action label share one acceptance predicate', () => {
  const jump = readSrc('features/chat/presentation/subagentJump.ts')
  const dock = readSrc('features/chat/components/ChatUnifiedWorkDock.vue')
  const row = readSrc('features/chat/components/ChatSubagentRow.vue')
  const list = readSrc('features/chat/components/ChatSubagentList.vue')

  assert.match(jump, /export function isAwaitingAcceptance\(/)
  assert.match(jump, /if \(isAwaitingAcceptance\(linked\)\) pendingApproval \+= 1/)
  assert.match(row, /if \(isAwaitingAcceptance\(linkedTask\.value\)\) return '验收'/)
  assert.match(dock, /const pendingCount = computed\(\(\) => counts\.value\.pendingApproval\)/)
  assert.match(dock, /if \(pendingCount\.value > 0\) parts\.push\(`\$\{pendingCount\.value\} 待验收`\)/)
  assert.match(dock, /<ChatSubagentList\s+:chips="unifiedChips"/)
  assert.match(list, /props\.chips\.filter\(chip => chip\.group === 'active'\)/)
})
