import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(
  new URL('../src/utils/chatGroups.ts', import.meta.url),
  'utf8',
)
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
})
const {
  CHAT_RECENT_REVIEW_WINDOW_MS,
  DEFAULT_HOT_WINDOW_HOURS,
  MAX_TOP_BAR_HOT_TABS,
  groupChatsByCwd,
  cwdLabel,
  buildChatSidebarGroups,
  buildChatSidebarStatusGroups,
  buildChatSidebarWorkspaceGroups,
  classifyChatStatusBucket,
  isTabHot,
  selectTopBarHotTabs,
  moveCwdGroup,
  moveTabById,
  canDropChatInGroup,
  parsePinnedChatIds,
} = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
)

function makeTab(overrides) {
  return {
    id: 'tab',
    name: 'Untitled',
    cwd: null,
    created_at: null,
    session_kind: 'chat',
    ...overrides,
  }
}

test('groupChatsByCwd groups tabs by their working directory', () => {
  const groups = groupChatsByCwd([
    makeTab({ id: 'a', cwd: '/home/user/project-a' }),
    makeTab({ id: 'b', cwd: '/home/user/project-b' }),
    makeTab({ id: 'c', cwd: '/home/user/project-a' }),
  ])
  assert.equal(groups.length, 2)
  const projectA = groups.find(g => g.cwd === '/home/user/project-a')
  assert.equal(projectA.tabs.length, 2)
  assert.deepEqual(projectA.tabs.map(t => t.id), ['a', 'c'])
})

test('groupChatsByCwd preserves persisted tab order even when timestamps disagree', () => {
  const groups = groupChatsByCwd([
    makeTab({ id: 'old', cwd: '/repo', created_at: '2026-01-01T00:00:00Z' }),
    makeTab({ id: 'new', cwd: '/repo', created_at: '2026-06-01T00:00:00Z' }),
  ])
  assert.deepEqual(groups[0].tabs.map(t => t.id), ['old', 'new'])
})

test('groupChatsByCwd preserves first directory appearance', () => {
  const groups = groupChatsByCwd([
    makeTab({ id: 'a', cwd: '/old-repo', created_at: '2026-01-01T00:00:00Z' }),
    makeTab({ id: 'b', cwd: '/new-repo', created_at: '2026-09-01T00:00:00Z' }),
  ])
  assert.deepEqual(groups.map(g => g.cwd), ['/old-repo', '/new-repo'])
})

test('groupChatsByCwd can follow the Chat workspace order and append terminal-only groups', () => {
  const groups = groupChatsByCwd([
    makeTab({ id: 'terminal-only', cwd: '/terminal-only', session_kind: 'terminal' }),
    makeTab({ id: 'chat-b', cwd: '/b' }),
    makeTab({ id: 'chat-a', cwd: '/a' }),
  ], ['/a', '/b'])
  assert.deepEqual(groups.map(group => group.cwd), ['/a', '/b', '/terminal-only'])
})

test('groupChatsByCwd buckets tabs without a cwd into the "No directory" sentinel', () => {
  const groups = groupChatsByCwd([
    makeTab({ id: 'a', cwd: null }),
    makeTab({ id: 'b', cwd: '' }),
  ])
  const noDir = groups.filter(g => g.cwd === 'No directory')
  assert.equal(noDir.length, 1)
  assert.equal(noDir[0].tabs.length, 2)
})

test('cwdLabel returns the last path segment', () => {
  assert.equal(cwdLabel('/home/user/project-a'), 'project-a')
  assert.equal(cwdLabel('/repo'), 'repo')
})

test('cwdLabel strips trailing slashes before taking the last segment', () => {
  assert.equal(cwdLabel('/home/user/project-a/'), 'project-a')
})

test('cwdLabel returns the sentinel for empty or missing directories', () => {
  assert.equal(cwdLabel(''), 'No directory')
  assert.equal(cwdLabel('No directory'), 'No directory')
})

test('cwdLabel returns the whole path when there is no separator', () => {
  assert.equal(cwdLabel('repo'), 'repo')
})

const sidebarOptions = (overrides = {}) => ({
  query: '', activeTabId: null, collapsed: new Set(), expanded: new Set(), ...overrides,
})
const sessions = (count, cwd = '/repo') => Array.from({ length: count }, (_, index) =>
  makeTab({ id: `tab-${index}`, name: `Session ${index}`, cwd }))
const ids = tabs => tabs.map(tab => tab.id)

test('directories preview exactly six sessions; expanding and folding preserve full counts', () => {
  const tabs = sessions(9)
  const preview = buildChatSidebarGroups(tabs, new Set(), sidebarOptions())[0]
  assert.equal(preview.tabs.length, 9)
  assert.deepEqual(ids(preview.visibleTabs), ids(tabs.slice(0, 6)))
  assert.equal(preview.hiddenCount, 3)
  const expanded = buildChatSidebarGroups(tabs, new Set(), sidebarOptions({ expanded: new Set(['/repo']) }))[0]
  assert.deepEqual(ids(expanded.visibleTabs), ids(tabs))
  assert.equal(expanded.hiddenCount, 0)
  const folded = buildChatSidebarGroups(tabs, new Set(), sidebarOptions({ collapsed: new Set(['/repo']) }))[0]
  assert.deepEqual(folded.visibleTabs, [])
  assert.equal(folded.hiddenCount, 9)
})

test('active session beyond the preview replaces the sixth row and remains visible in a folded directory', () => {
  const tabs = sessions(9)
  const options = sidebarOptions({ activeTabId: 'tab-8' })
  const preview = buildChatSidebarGroups(tabs, new Set(), options)[0]
  assert.deepEqual(ids(preview.visibleTabs), ['tab-0', 'tab-1', 'tab-2', 'tab-3', 'tab-4', 'tab-8'])
  assert.equal(preview.hiddenCount, 3)
  const folded = buildChatSidebarGroups(tabs, new Set(), { ...options, collapsed: new Set(['/repo']) })[0]
  assert.deepEqual(ids(folded.visibleTabs), ['tab-8'])
  assert.equal(folded.collapsed, true)
})

test('pinned sessions start expanded, are excluded from normal groups, and keep persisted order', () => {
  const tabs = sessions(12)
  const pins = new Set(ids(tabs.slice(2, 10)).reverse())
  const groups = buildChatSidebarGroups(tabs, pins, sidebarOptions({ collapsed: new Set(['/repo']) }))
  assert.equal(groups[0].pinned, true)
  assert.equal(groups[0].collapsed, false)
  assert.deepEqual(ids(groups[0].visibleTabs), ids(tabs.slice(2, 10)))
  assert.equal(groups[0].hiddenCount, 0)
  assert.deepEqual(ids(groups[1].tabs), ['tab-0', 'tab-1', 'tab-10', 'tab-11'])
})

test('a folded pinned section keeps its count and only the active pinned row, and search unfolds it', () => {
  const tabs = sessions(6)
  const pins = new Set(['tab-1', 'tab-3', 'tab-4'])
  const folded = buildChatSidebarGroups(tabs, pins, sidebarOptions({ pinnedCollapsed: true }))[0]
  assert.equal(folded.collapsed, true)
  assert.deepEqual(folded.visibleTabs, [])
  assert.equal(folded.tabs.length, 3)
  assert.equal(folded.hiddenCount, 3)
  const withActive = buildChatSidebarGroups(tabs, pins, sidebarOptions({ pinnedCollapsed: true, activeTabId: 'tab-3' }))[0]
  assert.deepEqual(ids(withActive.visibleTabs), ['tab-3'])
  const searched = buildChatSidebarGroups(tabs, pins, sidebarOptions({ pinnedCollapsed: true, query: 'Session' }))[0]
  assert.equal(searched.collapsed, false)
  assert.deepEqual(ids(searched.visibleTabs), ['tab-1', 'tab-3', 'tab-4'])
})

test('search reaches hidden and folded sessions by name and full directory path', () => {
  const tabs = sessions(12, '/work/deep/repo')
  const options = sidebarOptions({ query: 'SESSION 11', collapsed: new Set(['/work/deep/repo']) })
  assert.deepEqual(ids(buildChatSidebarGroups(tabs, new Set(), options)[0].visibleTabs), ['tab-11'])
  const all = buildChatSidebarGroups(tabs, new Set(), { ...options, query: ' /WORK/DEEP ' })[0]
  assert.equal(all.visibleTabs.length, 12)
  assert.equal(all.collapsed, false)
  assert.equal(buildChatSidebarGroups(tabs, new Set(), { ...options, query: 'missing' }).length, 0)
})

test('stale pinned IDs do not create empty sections and matching pinned search has no duplicates', () => {
  const tabs = sessions(3)
  assert.equal(buildChatSidebarGroups(tabs, new Set(['archived']), sidebarOptions()).length, 1)
  const found = buildChatSidebarGroups(tabs, new Set(['tab-2']), sidebarOptions({ query: 'Session 2' }))
  assert.equal(found.length, 1)
  assert.equal(found[0].pinned, true)
  assert.deepEqual(ids(found[0].visibleTabs), ['tab-2'])
})

test('moveTabById respects before and after in either direction without mutating the input', () => {
  const tabs = sessions(4)
  assert.deepEqual(ids(moveTabById(tabs, 'tab-0', 'tab-2', 'before')), ['tab-1', 'tab-0', 'tab-2', 'tab-3'])
  assert.deepEqual(ids(moveTabById(tabs, 'tab-0', 'tab-2', 'after')), ['tab-1', 'tab-2', 'tab-0', 'tab-3'])
  assert.deepEqual(ids(moveTabById(tabs, 'tab-3', 'tab-1', 'before')), ['tab-0', 'tab-3', 'tab-1', 'tab-2'])
  assert.deepEqual(ids(moveTabById(tabs, 'tab-3', 'tab-1', 'after')), ['tab-0', 'tab-1', 'tab-3', 'tab-2'])
  assert.deepEqual(ids(tabs), ['tab-0', 'tab-1', 'tab-2', 'tab-3'])
})

test('moveTabById ignores deleted sources, deleted targets, self drops, and unchanged positions', () => {
  const tabs = sessions(3)
  for (const [source, target, position] of [
    ['missing', 'tab-1', 'before'], ['tab-1', 'missing', 'after'],
    ['tab-1', 'tab-1', 'after'], ['tab-0', 'tab-1', 'before'],
  ]) assert.equal(moveTabById(tabs, source, target, position), tabs)
})

test('moveCwdGroup moves a whole workspace block and retains its internal tab order', () => {
  const tabs = [
    makeTab({ id: 'a-chat', cwd: '/a' }),
    makeTab({ id: 'b-chat', cwd: '/b' }),
    makeTab({ id: 'a-terminal', cwd: '/a', session_kind: 'terminal' }),
    makeTab({ id: 'c-chat', cwd: '/c' }),
  ]
  assert.deepEqual(
    ids(moveCwdGroup(tabs, '/a', '/c', 'after')),
    ['b-chat', 'c-chat', 'a-chat', 'a-terminal'],
  )
  assert.deepEqual(
    ids(moveCwdGroup(tabs, '/c', '/a', 'before')),
    ['c-chat', 'a-chat', 'a-terminal', 'b-chat'],
  )
  assert.equal(moveCwdGroup(tabs, '/a', '/a', 'after'), tabs)
  assert.equal(moveCwdGroup(tabs, '/missing', '/a', 'before'), tabs)
})

test('filtered drag IDs retain unrelated sessions and resolve against concurrently inserted rows', () => {
  const tabs = [makeTab({ id: 'a', cwd: '/one' }), makeTab({ id: 'new', cwd: '/other' }), makeTab({ id: 'b', cwd: '/one' })]
  const moved = moveTabById(tabs, 'b', 'a', 'before')
  assert.deepEqual(ids(moved), ['b', 'a', 'new'])
  assert.equal(moved.find(tab => tab.id === 'new'), tabs[1])
  assert.equal(moved[0].cwd, '/one')
})

test('directory drops preserve cwd while pinned groups accept sessions from any directory', () => {
  const tab = makeTab({ cwd: '/work/a' })
  assert.equal(canDropChatInGroup(tab, { pinned: false, cwd: '/work/a' }), true)
  assert.equal(canDropChatInGroup(tab, { pinned: false, cwd: '/work/b' }), false)
  assert.equal(canDropChatInGroup(tab, { pinned: true, cwd: '' }), true)
  assert.equal(canDropChatInGroup({ ...tab, workspace_id: 'managed' }, { pinned: true, cwd: '' }), false)
  assert.equal(canDropChatInGroup({ ...tab, session_kind: 'terminal' }, { pinned: true, cwd: '' }), false)
  assert.equal(canDropChatInGroup(makeTab({}), { pinned: false, cwd: 'No directory' }), true)
})

test('pin preference parsing tolerates malformed storage and accepts only unique nonempty IDs', () => {
  for (const raw of [null, '', '{broken', 'null', '{}', '42']) assert.deepEqual([...parsePinnedChatIds(raw)], [])
  assert.deepEqual([...parsePinnedChatIds('["a",3,null,"","a","b"]')], ['a', 'b'])
})

test('buildChatSidebarStatusGroups buckets chats into Pinned + Needs you / Working / Review / Done with 4h active-to-Review rule', () => {
  const nowMs = Date.parse('2026-11-17T10:00:00Z')
  assert.equal(CHAT_RECENT_REVIEW_WINDOW_MS, 4 * 60 * 60 * 1000)

  const tabs = [
    makeTab({ id: 'pin-1', name: 'Pinned chat', cwd: '/repo' }),
    makeTab({ id: 'unread-done', name: 'Unread answer', cwd: '/repo', is_unread: true }),
    makeTab({ id: 'blocked-q', name: 'Pending question', cwd: '/repo' }),
    makeTab({ id: 'working-1', name: 'Running task', cwd: '/repo' }),
    makeTab({ id: 'review-recent', name: 'Active 2h ago', cwd: '/repo', created_at: '2026-11-17T07:00:00Z' }),
    makeTab({ id: 'review-4h-edge', name: 'Active 4h ago', cwd: '/repo', created_at: '2026-11-17T06:00:00Z' }),
    makeTab({ id: 'review-mr', name: 'MR open chat (old)', cwd: '/repo', created_at: '2026-11-16T09:00:00Z' }),
    makeTab({ id: 'done-old', name: 'Old done', cwd: '/repo', created_at: '2026-11-10T00:00:00Z' }),
    makeTab({ id: 'done-4h01m', name: 'Idle 4h01m ago', cwd: '/repo', created_at: '2026-11-17T05:59:00Z' }),
  ]
  const statuses = {
    'unread-done': { status: 'idle', last_activity_at: '2026-11-16T10:00:00Z' },
    'blocked-q': { status: 'working', pending_question: true, last_activity_at: '2026-11-16T12:00:00Z' },
    'working-1': { status: 'working', last_activity_at: '2026-11-17T09:30:00Z' },
    'review-recent': { status: 'idle', last_activity_at: '2026-11-17T08:00:00Z' },
    'review-4h-edge': { status: 'idle', last_activity_at: '2026-11-17T06:00:00Z' },
    'review-mr': { status: 'idle', review_state: 'mr_open', review_label: 'MR !4164', last_activity_at: '2026-11-16T09:00:00Z' },
    'done-old': { status: 'idle', last_activity_at: '2026-11-10T00:00:00Z' },
    'done-4h01m': { status: 'idle', last_activity_at: '2026-11-17T05:59:00Z' },
  }

  assert.equal(classifyChatStatusBucket(tabs[1], statuses['unread-done'], nowMs), 'needs_you')
  assert.equal(classifyChatStatusBucket(tabs[2], statuses['blocked-q'], nowMs), 'needs_you')
  assert.equal(classifyChatStatusBucket(tabs[3], statuses['working-1'], nowMs), 'working')
  assert.equal(classifyChatStatusBucket(tabs[4], statuses['review-recent'], nowMs), 'review')
  assert.equal(classifyChatStatusBucket(tabs[5], statuses['review-4h-edge'], nowMs), 'review')
  assert.equal(classifyChatStatusBucket(tabs[6], statuses['review-mr'], nowMs), 'review')
  assert.equal(classifyChatStatusBucket(tabs[7], statuses['done-old'], nowMs), 'done')
  assert.equal(classifyChatStatusBucket(tabs[8], statuses['done-4h01m'], nowMs), 'done')

  const groups = buildChatSidebarStatusGroups(
    tabs,
    new Set(['pin-1']),
    statuses,
    sidebarOptions({ nowMs }),
  )
  assert.deepEqual(groups.map(g => g.label), ['Pinned', 'Needs you', 'Working', 'Review', 'Done'])
  assert.deepEqual(ids(groups[1].visibleTabs), ['blocked-q', 'unread-done'])
  assert.deepEqual(ids(groups[2].visibleTabs), ['working-1'])
  assert.deepEqual(ids(groups[3].visibleTabs), ['review-recent', 'review-4h-edge', 'review-mr'])
  assert.deepEqual(ids(groups[4].visibleTabs), ['done-4h01m', 'done-old'])

  // Status buckets are derived from live runtime, so drag-drop into non-pinned status buckets is disabled
  assert.equal(canDropChatInGroup(tabs[7], groups[3]), false)
  assert.equal(canDropChatInGroup(tabs[7], groups[0]), true)
})

test('selectTopBarHotTabs converges 50+ manual chats to <=15 hot tabs and folds >48h & >2h Feishu triage tabs into dormant', () => {
  const nowMs = Date.parse('2026-12-17T14:00:00Z')
  assert.equal(DEFAULT_HOT_WINDOW_HOURS, 48)
  assert.equal(MAX_TOP_BAR_HOT_TABS, 15)

  const recentHot = Array.from({ length: 20 }, (_, i) =>
    makeTab({
      id: `hot-${i}`,
      name: `Hot ${i}`,
      cwd: '/workspace/umbrella',
      display_workspace_id: 'ws-umbrella',
      display_workspace_name: 'umbrella_ws',
      created_at: new Date(nowMs - (i + 1) * 3600_000).toISOString(),
      last_viewed_at: new Date(nowMs - (i + 1) * 3600_000).toISOString(),
    }),
  )
  const dormantOld = Array.from({ length: 30 }, (_, i) =>
    makeTab({
      id: `dormant-${i}`,
      name: `Dormant ${i}`,
      cwd: '/workspace/umbrella',
      display_workspace_id: 'ws-umbrella',
      display_workspace_name: 'umbrella_ws',
      created_at: new Date(nowMs - (72 + i) * 3600_000).toISOString(),
      last_viewed_at: new Date(nowMs - (72 + i) * 3600_000).toISOString(),
    }),
  )
  const feishuStale = makeTab({
    id: 'feishu-3h',
    name: 'Feishu /ai · abc',
    cwd: '/home/dev',
    created_at: new Date(nowMs - 3 * 3600_000).toISOString(),
    last_viewed_at: new Date(nowMs - 3 * 3600_000).toISOString(),
  })
  const pinnedOld = makeTab({
    id: 'pinned-old',
    name: 'Pinned Old',
    cwd: '/workspace/umbrella',
    display_workspace_id: 'ws-umbrella',
    display_workspace_name: 'umbrella_ws',
    created_at: new Date(nowMs - 240 * 3600_000).toISOString(),
    last_viewed_at: new Date(nowMs - 240 * 3600_000).toISOString(),
  })

  const all = [...recentHot, ...dormantOld, feishuStale, pinnedOld]
  assert.equal(isTabHot(feishuStale, { pinnedIds: new Set(), nowMs }), false)
  assert.equal(isTabHot(pinnedOld, { pinnedIds: new Set(['pinned-old']), nowMs }), true)

  const selected = selectTopBarHotTabs(all, {
    pinnedIds: new Set(['pinned-old']),
    statusesByTabId: {},
    activeTabId: 'dormant-29',
    hotWindowHours: 48,
    nowMs,
  })
  assert.equal(selected.visibleTabs.length, 15)
  assert.ok(selected.visibleTabs.some(t => t.id === 'pinned-old'))
  assert.ok(selected.visibleTabs.some(t => t.id === 'dormant-29'))
  assert.ok(selected.dormantTabs.some(t => t.id === 'feishu-3h'))
  assert.equal(selected.dormantTabs.length, 30) // 29 non-active dormant + feishu-3h
})

test('buildChatSidebarWorkspaceGroups groups by display_workspace_id and folds dormant tabs below hot rows', () => {
  const nowMs = Date.parse('2026-12-17T14:00:00Z')
  const tabs = [
    makeTab({
      id: 'umbrella-hot',
      name: 'release-101 mix',
      cwd: '/srv/repos/repo-alpha',
      display_workspace_id: 'ws-umbrella',
      display_workspace_name: 'umbrella_ws',
      last_viewed_at: new Date(nowMs - 2 * 3600_000).toISOString(),
    }),
    makeTab({
      id: 'umbrella-old',
      name: 'Old bench',
      cwd: '/workspace/umbrella/repo-beta',
      display_workspace_id: 'ws-umbrella',
      display_workspace_name: 'umbrella_ws',
      last_viewed_at: new Date(nowMs - 96 * 3600_000).toISOString(),
    }),
  ]
  const groups = buildChatSidebarWorkspaceGroups(tabs, new Set(), {}, {
    query: '',
    activeTabId: null,
    collapsed: new Set(),
    expanded: new Set(),
    dormantExpanded: new Set(),
    hotWindowHours: 48,
    nowMs,
  })
  assert.equal(groups.length, 1)
  assert.equal(groups[0].label, 'umbrella_ws')
  assert.equal(groups[0].workspaceId, 'ws-umbrella')
  assert.deepEqual(ids(groups[0].visibleTabs), ['umbrella-hot'])
  assert.deepEqual(ids(groups[0].dormantTabs), ['umbrella-old'])
  assert.equal(groups[0].dormantExpanded, false)

  // Searching unfolds dormant matches directly into visibleTabs.
  const searched = buildChatSidebarWorkspaceGroups(tabs, new Set(), {}, {
    query: 'Old bench',
    activeTabId: null,
    collapsed: new Set(),
    expanded: new Set(),
    dormantExpanded: new Set(),
    hotWindowHours: 48,
    nowMs,
  })
  assert.deepEqual(ids(searched[0].visibleTabs), ['umbrella-old'])
})

test('canDropChatInGroup and moveCwdGroup support workspace-attributed groups (ws:<id>)', () => {
  const repoA = makeTab({
    id: 'repo-a',
    cwd: '/srv/repos/repo-alpha',
    display_workspace_id: 'ws-umbrella',
    display_workspace_name: 'umbrella_ws',
  })
  const repoB = makeTab({
    id: 'repo-b',
    cwd: '/srv/repos/repo-beta',
    display_workspace_id: 'ws-umbrella',
    display_workspace_name: 'umbrella_ws',
  })
  const hubA = makeTab({
    id: 'hub-a',
    cwd: '/workspace/claude_hub',
    display_workspace_id: 'ws-hub',
    display_workspace_name: 'claude_hub',
  })
  const plain = makeTab({ id: 'plain', cwd: '/tmp/scratch' })

  const umbrellaGroup = { pinned: false, cwd: 'ws:ws-umbrella', workspaceId: 'ws-umbrella' }
  const hubGroup = { pinned: false, cwd: 'ws:ws-hub', workspaceId: 'ws-hub' }
  assert.equal(canDropChatInGroup(repoA, umbrellaGroup), true)
  assert.equal(canDropChatInGroup(repoB, umbrellaGroup), true)
  assert.equal(canDropChatInGroup(hubA, umbrellaGroup), false)
  assert.equal(canDropChatInGroup(plain, umbrellaGroup), false)
  assert.equal(canDropChatInGroup(hubA, hubGroup), true)

  // Moving workspace block ws:ws-hub before ws:ws-umbrella keeps both umbrella tabs grouped together.
  const moved = moveCwdGroup([repoA, repoB, hubA, plain], 'ws:ws-hub', 'ws:ws-umbrella', 'before')
  assert.deepEqual(ids(moved), ['hub-a', 'repo-a', 'repo-b', 'plain'])
})
