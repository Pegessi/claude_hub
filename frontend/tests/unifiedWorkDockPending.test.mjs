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

test('wide-screen rail restores compact frosted-glass floating card without full-height bottom stretch', () => {
  const dock = readSrc('features/chat/components/ChatUnifiedWorkDock.vue')
  const treatments = readSrc('features/app-shell/styles/theme-treatments.css')

  // Root cause guard: the rail still teleports into .terminal-pane so top/right
  // never resolve against the 24px .pane-chrome flex row.
  assert.match(dock, /const paneEl = ref<HTMLElement \| null>\(null\)/)
  assert.match(dock, /closest<HTMLElement>\('\.terminal-pane'\)/)
  assert.match(dock, /paneEl\.value = pane/)
  assert.match(dock, /<Teleport[\s\S]*?v-if="railMode"[\s\S]*?:to="paneEl \?\? 'body'"[\s\S]*?:disabled="!paneEl"/)
  assert.match(dock, /<aside[\s\S]*?class="subagent-rail work-dock-rail"[\s\S]*?data-testid="subagent-rail"/)

  // Compact frosted-glass rounded card (restored from 6a82173fc~1): content-hugging
  // height with border, radius, translucent blur, and shadow — never fixed
  // `bottom: 84px` or a bare `border-left` line cutting across the bottom bar.
  const railCssMatch = dock.match(/\.work-dock-rail\s*\{([\s\S]*?)\}/)
  assert.ok(railCssMatch, '.work-dock-rail CSS rule exists')
  const railCss = railCssMatch[1]
  assert.match(railCss, /position:\s*absolute;/)
  assert.match(railCss, /top:\s*38px;/)
  assert.match(railCss, /right:\s*8px;/)
  assert.match(railCss, /z-index:\s*3;/)
  assert.match(railCss, /border:\s*1px solid var\(--ch-color-border-muted\);/)
  assert.match(railCss, /border-radius:\s*var\(--ch-radius-lg\);/)
  assert.match(railCss, /background:\s*color-mix\(in srgb,\s*var\(--ch-color-surface-raised\)\s*88%,\s*transparent\);/)
  assert.match(railCss, /backdrop-filter:\s*blur\(8px\);/)
  assert.match(railCss, /box-shadow:\s*0 4px 16px var\(--ch-shadow-color-soft\);/)
  assert.match(railCss, /overflow-y:\s*auto;/)
  assert.doesNotMatch(railCss, /\bbottom\s*:/, 'rail must hug content instead of stretching to a fixed bottom')
  assert.doesNotMatch(railCss, /\bborder-left\s*:/, 'rail must not regress to a bare left-border vertical line')

  // Collapse preference persists across reloads and bottom dock inset is tracked live.
  assert.match(dock, /const COLLAPSED_KEY = 'claude-hub:subagent-rail-collapsed'/)
  assert.match(dock, /pane\.querySelector<HTMLElement>\('\.structured-timeline'\)/)
  assert.match(dock, /computeRailMaxHeight\(paneHeight\.value, bottomInset\.value\)/)
  assert.match(dock, /computePopoverMaxHeight\(paneHeight\.value, bottomInset\.value\)/)
  assert.match(dock, /new MutationObserver/)

  // Game palettes must not lump .subagent-rail into the borderless footer main-bg rule.
  assert.doesNotMatch(
    treatments,
    /:is\(\.structured-composer,\s*\.message-inbox,\s*\.subagent-rail\)/,
  )
  assert.match(
    treatments,
    /\.subagent-rail\s*\{\s*background-color:\s*var\(--ch-color-surface-raised\);/,
  )
})

test('Runtime: wide-screen rail and desktop popover geometry never overlaps the chat column or bottom dock', async () => {
  const {
    CHAT_COLUMN_PX,
    RAIL_MIN_PX,
    RAIL_MAX_PX,
    RAIL_GUTTER_INSET_PX,
    RAIL_TOP_PX,
    RAIL_BOTTOM_GAP_PX,
    RAIL_MAX_HEIGHT_PX,
    POPOVER_TOP_PX,
    POPOVER_BOTTOM_GAP_PX,
    POPOVER_MAX_WIDTH_PX,
    POPOVER_MAX_HEIGHT_PX,
    POPOVER_MIN_HEIGHT_PX,
    DEFAULT_BOTTOM_INSET_PX,
    computeRailWidth,
    computeRailMaxHeight,
    computePopoverMaxWidth,
    computePopoverMaxHeight,
  } = await importTs('features/chat/presentation/workDockLayout.ts')

  // Matches 6a82173fc~1 constants so the 860px chat/composer column always keeps clear air.
  assert.equal(CHAT_COLUMN_PX, 900)
  assert.equal(RAIL_MIN_PX, 230)
  assert.equal(RAIL_MAX_PX, 300)
  assert.equal(RAIL_GUTTER_INSET_PX, 24)

  const ACTUAL_CHAT_COLUMN_PX = 860
  const RAIL_RIGHT_INSET_PX = 8
  for (let paneWidth = 1000; paneWidth <= 2560; paneWidth += 4) {
    const gutter = (paneWidth - CHAT_COLUMN_PX) / 2 - RAIL_GUTTER_INSET_PX
    const fits = gutter >= RAIL_MIN_PX
    if (paneWidth < 1408) {
      assert.equal(fits, false, `pane ${paneWidth}px must fold to popover`)
      continue
    }
    assert.equal(fits, true, `pane ${paneWidth}px fits wide-screen rail`)
    const width = computeRailWidth(gutter)
    assert.ok(width >= RAIL_MIN_PX && width <= RAIL_MAX_PX)
    const railLeft = paneWidth - RAIL_RIGHT_INSET_PX - width
    const chatColumnRight = (paneWidth + ACTUAL_CHAT_COLUMN_PX) / 2
    assert.ok(
      railLeft - chatColumnRight >= 36,
      `pane ${paneWidth}px: rail left (${railLeft}) must stay >=36px clear of 860px column right (${chatColumnRight})`,
    )
  }

  // Vertical avoidance across normal, split, and tall-composer/banner layouts.
  const paneHeights = [960, 760, 620, 500, 420, 340, 280, 220]
  const bottomInsets = [108, 140, 210, 250, 320]
  for (const paneHeight of paneHeights) {
    for (const bottomInset of bottomInsets) {
      const bottomDockTop = paneHeight - bottomInset
      const railMax = computeRailMaxHeight(paneHeight, bottomInset)
      assert.ok(railMax !== null && railMax >= 0)
      assert.ok(railMax <= RAIL_MAX_HEIGHT_PX)
      assert.ok(railMax <= Math.floor(paneHeight * 0.7))
      if (railMax > 0) {
        assert.ok(
          RAIL_TOP_PX + railMax <= bottomDockTop - RAIL_BOTTOM_GAP_PX,
          `rail (${RAIL_TOP_PX}+${railMax}) must clear bottom dock (${bottomDockTop}) on ${paneHeight}px pane / ${bottomInset}px inset`,
        )
      }

      const popMax = computePopoverMaxHeight(paneHeight, bottomInset)
      assert.ok(popMax !== null && popMax >= 0)
      assert.ok(popMax <= POPOVER_MAX_HEIGHT_PX)
      assert.ok(popMax <= paneHeight - POPOVER_TOP_PX - POPOVER_BOTTOM_GAP_PX)
      const safePopoverSpace = bottomDockTop - POPOVER_TOP_PX - POPOVER_BOTTOM_GAP_PX
      if (safePopoverSpace >= POPOVER_MIN_HEIGHT_PX) {
        assert.ok(
          POPOVER_TOP_PX + popMax <= bottomDockTop - POPOVER_BOTTOM_GAP_PX,
          `popover (${POPOVER_TOP_PX}+${popMax}) must clear bottom dock (${bottomDockTop}) on ${paneHeight}px pane / ${bottomInset}px inset`,
        )
      }
    }
  }

  // Monotonicity: shrinking paneHeight or growing bottomInset must never grow maxHeight.
  for (let h = 300; h <= 700; h += 25) {
    assert.ok(
      computePopoverMaxHeight(h - 1, 140) <= computePopoverMaxHeight(h, 140),
      `popover maxHeight must be monotonic at paneHeight=${h}`,
    )
    assert.ok(
      computeRailMaxHeight(h - 1, 140) <= computeRailMaxHeight(h, 140),
      `rail maxHeight must be monotonic at paneHeight=${h}`,
    )
  }

  // Fallback when timeline has not yet reported a bottom inset.
  assert.equal(computeRailMaxHeight(0, null), null)
  assert.equal(computePopoverMaxHeight(0, null), null)
  assert.equal(
    computeRailMaxHeight(600, null),
    Math.min(RAIL_MAX_HEIGHT_PX, Math.floor(600 * 0.7), 600 - RAIL_TOP_PX - DEFAULT_BOTTOM_INSET_PX - RAIL_BOTTOM_GAP_PX),
  )

  // Popover width stays inside narrow/split panes without left-edge clipping.
  assert.equal(computePopoverMaxWidth(0), null)
  assert.equal(computePopoverMaxWidth(600), POPOVER_MAX_WIDTH_PX)
  assert.equal(computePopoverMaxWidth(350), 334)
  assert.equal(computePopoverMaxWidth(170), 160)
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
  assert.match(dock, /const maxWidth = computePopoverMaxWidth\(paneWidth\.value\)/)
  assert.match(dock, /style\.maxWidth = `\$\{maxWidth\}px`/)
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
