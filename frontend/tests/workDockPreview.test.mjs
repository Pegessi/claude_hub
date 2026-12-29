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

function transpileTsWithMocks(rel, mocks = {}) {
  let code = readSrc(rel)
  for (const [spec, replacement] of Object.entries(mocks)) {
    code = code.replaceAll(`'${spec}'`, `'${replacement}'`)
    code = code.replaceAll(`"${spec}"`, `"${replacement}"`)
  }
  const { outputText } = ts.transpileModule(code, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  })
  return `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
}

test('CSS tokens in WorkPeekSteerDrawer and ChatUnifiedWorkDock exist in theme.css', () => {
  const themeCss = readSrc('features/app-shell/styles/theme.css')
  const definedVars = new Set(
    [...themeCss.matchAll(/(--ch-color-[a-z0-9-]+)\s*:/g)].map(m => m[1]),
  )
  for (const file of [
    'features/chat/components/WorkPeekSteerDrawer.vue',
    'features/chat/components/ChatUnifiedWorkDock.vue',
    'features/chat/components/ChatSubagentRow.vue',
  ]) {
    const content = readSrc(file)
    const usedVars = [...content.matchAll(/var\((--ch-color-[a-z0-9-]+)/g)].map(m => m[1])
    for (const v of usedVars) {
      assert.equal(
        definedVars.has(v),
        true,
        `${file} uses undefined CSS token ${v}`,
      )
    }
  }
})

test('WorkPeekSteerDrawer targets exact backend routes for ManagedSession and Subagent-backed tasks', () => {
  const drawer = readSrc('features/chat/components/WorkPeekSteerDrawer.vue')
  const approvals = readSrc('composables/usePendingApprovals.ts')

  // Must include /workspaces prefix on session stream cancel
  assert.match(drawer, /\$\{API_BASE\}\/workspaces\/sessions\/\$\{encodeURIComponent\(managedSid\)\}\/stream\/cancel/)
  assert.doesNotMatch(drawer, /\$\{API_BASE\}\/sessions\//)
  // Must support Subagent-backed Task stream, steer, cancel, and accept-task
  assert.match(drawer, /\$\{API_BASE\}\/workspaces\/tabs\/\$\{encodeURIComponent\(subTabId!\)\}\/stream\/events/)
  assert.match(drawer, /\$\{API_BASE\}\/subagents\/\$\{encodeURIComponent\(activeSubagentId\.value\)\}\/steer/)
  assert.match(drawer, /\$\{API_BASE\}\/subagents\/\$\{encodeURIComponent\(saId!\)\}\/cancel/)
  assert.match(drawer, /\$\{API_BASE\}\/subagents\/\$\{encodeURIComponent\(workerSubagentId\.value\)\}\/accept-task/)
  assert.match(drawer, /\$\{API_BASE\}\/workspaces\/tasks\/\$\{encodeURIComponent\(cur\.taskId\)\}\/continue/)
  // Must fix /cleanup-session -> /cleanup
  assert.match(approvals, /\/cleanup'/)
  assert.doesNotMatch(approvals, /cleanup-session/)
  // Must not allow aborting failed tasks or bypassing blind review
  assert.match(drawer, /\['queued', 'working', 'review'\]\.includes\(effectiveStatus\.value\)/)
  assert.doesNotMatch(drawer, /Boolean\(fullTask\.value\)/)
  assert.doesNotMatch(drawer, /window\.prompt\s*\(/)
})

test('Runtime: filterActiveAttemptReports and newestActiveReport handle descending /status reports & restart boundaries', async () => {
  const reportsMod = transpileTsWithMocks('features/workspace/presentation/reports.ts')
  const evidenceUrl = transpileTsWithMocks('features/workspace/presentation/evidence.ts', {
    './reports': reportsMod,
  })
  const { filterActiveAttemptReports, newestActiveReport } = await import(evidenceUrl)

  const staleAbort = {
    id: 'r1',
    state: 'blocked',
    risk_level: 'manual_control',
    message: '操作员已手动终止任务',
    created_at: '2026-12-22T10:00:00',
  }
  const freshProgress = {
    id: 'r2',
    state: 'working',
    risk_level: 'low',
    message: '已完成子模块重构',
    created_at: '2026-12-22T10:15:00Z',
  }

  // Descending order as returned by GET /tasks/{id}/status
  const descending = [freshProgress, staleAbort]
  assert.equal(newestActiveReport(descending).id, 'r2')
  // Ascending order as returned by board payload
  assert.equal(newestActiveReport([staleAbort, freshProgress]).id, 'r2')

  // 1. Restarted working task suppresses prior manual_control abort report
  const restartedTask = {
    id: 't1',
    status: 'working',
    manual_aborted_at: null,
    started_at: '2026-12-22T10:05:00Z',
  }
  const filteredWorking = filterActiveAttemptReports(restartedTask, descending)
  assert.deepEqual(filteredWorking.map(r => r.id), ['r2'])

  // 2. Restarted task that failed before started_at was written still suppresses prior abort via queued_at/failed_at
  //    (including Z-suffixed staleAbort vs naive UTC queued_at across any timezone!)
  const staleAbortWithZ = {
    id: 'r0',
    state: 'blocked',
    risk_level: 'manual_control',
    message: '旧轮次终止',
    created_at: '2026-12-22T10:00:00Z',
  }
  const earlyFailedTask = {
    id: 't1',
    status: 'failed',
    manual_aborted_at: null,
    started_at: null,
    queued_at: '2026-12-22T10:02:00',
    failed_at: '2026-12-22T10:03:00',
  }
  assert.equal(filterActiveAttemptReports(earlyFailedTask, [staleAbort, staleAbortWithZ]).length, 0)

  // 3. Currently aborted task preserves manual_control report
  const abortedTask = {
    id: 't1',
    status: 'todo',
    manual_aborted_at: '2026-12-22T10:00:00Z',
    started_at: null,
  }
  assert.equal(filterActiveAttemptReports(abortedTask, [staleAbort]).length, 1)
})

test('Runtime: resolveTaskPendingApproval & resolveTaskNeedsAttention respect backend awaiting_acceptance with attention=true', async () => {
  const vueStub = `data:text/javascript;base64,${Buffer.from(
    'export const ref = v => ({ value: v }); export const computed = fn => ({ get value() { return fn() } }); export const watch = () => {}; export const onMounted = () => {}; export const onUnmounted = () => {};',
  ).toString('base64')}`
  const reportsMod = transpileTsWithMocks('features/workspace/presentation/reports.ts')
  const evidenceMod = transpileTsWithMocks('features/workspace/presentation/evidence.ts', {
    './reports': reportsMod,
  })
  const taskAcceptanceMod = transpileTsWithMocks('utils/taskAcceptance.ts', {
    '@/features/workspace/presentation/reports': reportsMod,
  })
  const childWorkPhaseMod = transpileTsWithMocks('features/chat/presentation/childWorkPhase.ts')
  const utdwMod = transpileTsWithMocks('features/chat/controllers/useTabDelegatedWork.ts', {
    vue: vueStub,
    pinia: `data:text/javascript;base64,${Buffer.from('export const getActivePinia = () => null;').toString('base64')}`,
    '@/composables/usePendingApprovals': `data:text/javascript;base64,${Buffer.from(
      'export const useBackgroundTasksRevision = () => ({ value: {} }); export const usePendingApprovals = () => ({});',
    ).toString('base64')}`,
    '@/features/workspace/presentation/evidence': evidenceMod,
    '@/features/workspace/presentation/reports': reportsMod,
    '@/stores/appStore': `data:text/javascript;base64,${Buffer.from(
      'export const useAppStore = () => ({ mode: "terminal" });',
    ).toString('base64')}`,
    '@/utils/taskAcceptance': taskAcceptanceMod,
    './workInspector': `data:text/javascript;base64,${Buffer.from(
      'export const formatTaskShortCode = id => "#" + id;',
    ).toString('base64')}`,
    '../presentation/childWorkPhase': childWorkPhaseMod,
    './useChildWorkRevision': `data:text/javascript;base64,${Buffer.from(
      'export const useChildWorkRevision = () => {};',
    ).toString('base64')}`,
  })
  const {
    extractBackgroundTasksPayload,
    resolveTaskPendingApproval,
    resolveTaskNeedsAttention,
  } = await import(utdwMod)

  // /api/tabs/{id}/background-tasks returns a top-level JSON array [...]
  assert.equal(extractBackgroundTasksPayload([{ id: 'bg-1' }, { id: 'bg-2' }]).length, 2)
  assert.equal(extractBackgroundTasksPayload({ tasks: [{ id: 'bg-1' }] }).length, 1)
  assert.deepEqual(extractBackgroundTasksPayload(null), [])

  // Backend sets lifecycle.attention = true on awaiting_acceptance!
  const awaitingTask = {
    id: 't-accept',
    status: 'review',
    lifecycle: { phase: 'awaiting_acceptance', attention: true },
  }
  assert.equal(resolveTaskPendingApproval(awaitingTask, null, null), true)
  assert.equal(resolveTaskNeedsAttention(awaitingTask, null), false)

  // Backend sets phase = needs_user with attention = true -> needsAttention=true, pendingApproval=false
  const needsUserTask = {
    id: 't-block',
    status: 'review',
    lifecycle: { phase: 'needs_user', attention: true },
  }
  assert.equal(resolveTaskPendingApproval(needsUserTask, null, null), false)
  assert.equal(resolveTaskNeedsAttention(needsUserTask, null), true)

  // review_failed report -> needsAttention=true when no lifecycle.phase & review not skipped
  const reviewFailedTask = { id: 't-rf', status: 'review' }
  assert.equal(
    resolveTaskNeedsAttention(reviewFailedTask, { id: 'rev-1', state: 'review_failed' }),
    true,
  )

  // Skipped review / awaiting_acceptance with stale R1 review_failed -> pendingApproval=true, needsAttention=false!
  const skippedReviewTask = {
    id: 't-skip',
    status: 'review',
    review_skipped_at: '2026-12-22T12:00:00Z',
    lifecycle: { phase: 'awaiting_acceptance', attention: true },
  }
  assert.equal(
    resolveTaskPendingApproval(skippedReviewTask, null, { id: 'rev-1', state: 'review_failed' }),
    true,
  )
  assert.equal(
    resolveTaskNeedsAttention(skippedReviewTask, { id: 'rev-1', state: 'review_failed' }),
    false,
  )

  // R2 rework (status=working, phase=running) with stale R1 review_failed -> needsAttention=false!
  const r2ReworkTask = {
    id: 't-r2',
    status: 'working',
    lifecycle: { phase: 'running', attention: false },
  }
  assert.equal(
    resolveTaskNeedsAttention(r2ReworkTask, { id: 'rev-1', state: 'review_failed' }),
    false,
  )

  // Done or aborted/todo task with historical review_failed / blocked progress -> needsAttention=false!
  assert.equal(
    resolveTaskNeedsAttention(
      { id: 't-done', status: 'done', latest_progress: { state: 'blocked' } },
      { id: 'rev-1', state: 'review_failed' },
    ),
    false,
  )
  assert.equal(
    resolveTaskNeedsAttention(
      { id: 't-todo', status: 'todo', latest_progress: { state: 'needs_input' } },
      { id: 'rev-1', state: 'review_failed' },
    ),
    false,
  )
})

test('Runtime: mergeTaskCardsIntoSubagentChips deduplicates same taskId, handles fallback & separates running vs pending counts', async () => {
  const inlineHelpers = `data:text/javascript;base64,${Buffer.from(`
    export function statusBadgeForTask(status, pendingApproval, needsAttention, inReviewStage = false) {
      if (pendingApproval && !needsAttention) return { label: '等你验收', tone: 'review' };
      if (status === 'failed' || needsAttention) return { label: '需你介入', tone: 'attention' };
      if (status === 'review' || inReviewStage) return { label: '自动盲审中', tone: 'working' };
      if (status === 'working') return { label: 'Worker 执行中', tone: 'working' };
      return { label: status, tone: 'done' };
    }
    export function describeTaskPipeline(status, pendingApproval, needsAttention) {
      if (pendingApproval && !needsAttention) return { stageLabel: '3/3 等你验收', actorLabel: '盲审通过' };
      if (status === 'todo') return { stageLabel: '待启动', actorLabel: '已暂停' };
      return { stageLabel: '1/3 Worker 执行中', actorLabel: 'Agent' };
    }
    export function formatTaskShortCode(id) { return '#' + id.slice(0, 6).toUpperCase(); }
  `).toString('base64')}`

  const subagentJumpUrl = transpileTsWithMocks('features/chat/presentation/subagentJump.ts', {
    '../controllers/useTabDelegatedWork': inlineHelpers,
    '../controllers/workInspector': inlineHelpers,
  })
  const {
    toSubagentJumpChip,
    mergeTaskCardsIntoSubagentChips,
    subagentWorkDockBreakdown,
  } = await import(subagentJumpUrl)

  // Two Hub subagents pointing at the same task-1 (an archived R1 and an active R2)
  const opts = {
    liveTabIds: new Set(['tab-new', 'tab-9']),
    archivedTabIds: new Set(['tab-old']),
    statusByTabId: {},
  }
  const chipOld = toSubagentJumpChip(
    {
      id: 'sa-old111',
      tab_id: 'tab-old',
      parent_tab_id: 'parent-1',
      name: 'Backend refactor',
      agent_type: 'claude',
      cwd: '/tmp',
      closed: true,
      close_reason: 'done',
      created_at: '2026-12-22T10:00:00Z',
      turn_count: 1,
      last_turn_id: 't1',
      keep: false,
      last_status: 'completed',
      last_summary: 'First pass',
      task_id: 'task-1',
      workspace_id: 'ws-1',
    },
    opts,
  )
  const chipNew = toSubagentJumpChip(
    {
      id: 'sa-new222',
      tab_id: 'tab-new',
      parent_tab_id: 'parent-1',
      name: 'Backend refactor',
      agent_type: 'claude',
      cwd: '/tmp',
      closed: false,
      close_reason: null,
      created_at: '2026-12-22T10:30:00Z',
      turn_count: 1,
      last_turn_id: 't2',
      keep: true,
      last_status: 'completed',
      last_summary: 'Ready for acceptance',
      task_id: 'task-1',
      workspace_id: 'ws-1',
    },
    opts,
  )
  const chipFallback = toSubagentJumpChip(
    {
      id: 'sa-beyond8',
      tab_id: 'tab-9',
      parent_tab_id: 'parent-1',
      name: 'Cross-tab linked task',
      agent_type: 'codex',
      cwd: '/tmp',
      closed: false,
      close_reason: null,
      created_at: '2026-12-22T10:45:00Z',
      turn_count: 1,
      last_turn_id: 't9',
      keep: true,
      last_status: 'running',
      last_summary: 'Editing files',
      task_id: 'task-9',
      workspace_id: 'ws-1',
      worktree_branch: 'feat/task-9',
      task_status: 'working',
    },
    opts,
  )

  const task1Card = {
    taskId: 'task-1',
    workspaceId: 'ws-1',
    title: 'Backend refactor',
    code: '#TASK1',
    status: 'review',
    statusLabel: '等你验收',
    stageLabel: '3/3 等你验收',
    actorLabel: '盲审通过',
    tone: 'review',
    pendingApproval: true,
    needsAttention: false,
    worktreeBranch: 'feat/task-1',
    summary: 'All tests green',
    updatedAt: '2026-12-22T11:00:00Z',
    executionControl: 'workspace',
  }
  const abortedTodoCard = {
    taskId: 'task-aborted',
    workspaceId: 'ws-1',
    title: 'Aborted draft',
    code: '#ABORT',
    status: 'todo',
    statusLabel: '已暂停/待启动',
    stageLabel: '待启动',
    actorLabel: '已暂停',
    tone: 'done',
    pendingApproval: false,
    needsAttention: false,
    summary: '手动终止',
    updatedAt: '2026-12-22T10:30:00Z',
    executionControl: 'workspace',
  }

  const merged = mergeTaskCardsIntoSubagentChips(
    [chipOld, chipNew, chipFallback],
    [task1Card, abortedTodoCard],
  )

  // 1. Only chipNew owns task-1; chipOld stays in 'earlier' with no duplicate linkedTask
  const oldMerged = merged.find(c => c.key === 'sa-old111')
  const newMerged = merged.find(c => c.key === 'sa-new222')
  assert.equal(oldMerged.group, 'earlier')
  assert.equal(oldMerged.linkedTask, undefined)
  assert.equal(newMerged.group, 'active')
  assert.equal(newMerged.state, 'completed') // Not 'running' when pendingApproval!
  assert.equal(newMerged.linkedTask?.subagentId, 'sa-new222')
  assert.equal(newMerged.linkedTask?.subagentTabId, 'tab-new')

  // 2. Aborted todo card goes to 'earlier' + 'cancelled', never counted as running!
  const todoMerged = merged.find(c => c.key === 'task-task-aborted')
  assert.equal(todoMerged.group, 'earlier')
  assert.equal(todoMerged.state, 'cancelled')

  // 3. Fallback task-9 keeps synthesized linkedTask even when absent from taskCards
  const fallbackMerged = merged.find(c => c.key === 'sa-beyond8')
  assert.equal(fallbackMerged.linkedTask?.taskId, 'task-9')
  assert.equal(fallbackMerged.linkedTask?.worktreeBranch, 'feat/task-9')

  // 4. Dock counts strictly separate running (1: task-9) vs pendingApproval (1: task-1)
  const counts = subagentWorkDockBreakdown(merged)
  assert.equal(counts.running, 1)
  assert.equal(counts.pendingApproval, 1)
  assert.equal(counts.needsAttention, 0)
  assert.equal(counts.history, 2)
  assert.equal(counts.total, 4)
})

test('mobile Subagents pill matches 24px pane-chrome controls and sheets use compact bottom-sheet layout', () => {
  const dock = readSrc('features/chat/components/ChatUnifiedWorkDock.vue')
  const pane = readSrc('components/TerminalPane.vue')
  const sheet = readSrc('features/chat/components/ChatSubagentSheet.vue')
  const drawer = readSrc('features/chat/components/WorkPeekSteerDrawer.vue')

  // Visual height stays 24px matching .pane-session-name; coarse touch uses ::after hit-slop, never min-height: 36px
  assert.match(dock, /height:\s*var\(--pane-chrome-control-size,\s*24px\)/)
  assert.match(dock, /box-shadow:\s*0 1px 4px var\(--ch-shadow-color-soft\)/)
  assert.doesNotMatch(dock, /min-height:\s*36px/)
  assert.match(dock, /@media \(pointer: coarse\)[\s\S]*?\.work-dock-pill::after/)

  // Subagent dock precedes session-name pill in TerminalPane chrome
  assert.ok(pane.indexOf('<ChatUnifiedWorkDock') < pane.indexOf('class="pane-session-name"'))

  // Mobile bottom sheets share unified naming and bounded height
  assert.match(sheet, /<strong>Subagents<\/strong>/)
  assert.match(sheet, /max-height:\s*min\(56dvh,\s*420px/)
  assert.match(drawer, /@media \(max-width: 768px\)[\s\S]*?border-radius:\s*var\(--ch-radius-xl\) var\(--ch-radius-xl\) 0 0/)
})
