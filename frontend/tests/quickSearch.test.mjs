import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(
  new URL('../src/utils/quickSearch.ts', import.meta.url),
  'utf8',
)
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
})
const {
  isQuickSearchShortcut,
  quickSearchStatusBadge,
  quickSearchMrStateBadge,
  quickSearchMatchReasonLabel,
  quickSearchLinkContextSnippet,
  splitHighlightSegments,
  formatCompactUrl,
  formatSearchUpdatedAt,
  groupQuickSearchHits,
} = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
)

test('isQuickSearchShortcut matches Cmd+K and Ctrl+K only without modifiers or IME', () => {
  assert.equal(isQuickSearchShortcut({ key: 'k', metaKey: true }), true)
  assert.equal(isQuickSearchShortcut({ key: 'K', ctrlKey: true }), true)
  assert.equal(isQuickSearchShortcut({ key: 'k', metaKey: true, shiftKey: true }), false)
  assert.equal(isQuickSearchShortcut({ key: 'k', ctrlKey: true, altKey: true }), false)
  assert.equal(isQuickSearchShortcut({ key: 'k', metaKey: true, isComposing: true }), false)
  assert.equal(isQuickSearchShortcut({ key: 'k' }), false)
})

test('quickSearchStatusBadge renders Chinese status labels for active, dormant, archived, pending_approval, and links', () => {
  assert.deepEqual(quickSearchStatusBadge({ kind: 'chat', status: 'active' }), { label: '活跃', tone: 'active' })
  assert.deepEqual(quickSearchStatusBadge({ kind: 'chat', status: 'dormant' }), { label: '休眠', tone: 'dormant' })
  assert.deepEqual(quickSearchStatusBadge({ kind: 'chat', status: 'archived', archived: true }), { label: '已归档', tone: 'archived' })
  assert.deepEqual(quickSearchStatusBadge({ kind: 'task', status: 'pending_approval' }), { label: '待拍板', tone: 'pending' })
  assert.deepEqual(quickSearchStatusBadge({ kind: 'link', status: 'mr' }), { label: 'MR', tone: 'active' })
  assert.deepEqual(quickSearchStatusBadge({ kind: 'link', status: 'arena' }), { label: '评测', tone: 'pending' })
})

test('quickSearchMrStateBadge maps cached MR states and ignores unknown/empty', () => {
  assert.deepEqual(quickSearchMrStateBadge('open'), { label: 'Open', tone: 'active' })
  assert.deepEqual(quickSearchMrStateBadge('Opened '), { label: 'Open', tone: 'active' })
  assert.deepEqual(quickSearchMrStateBadge('merged'), { label: 'Merged', tone: 'merged' })
  assert.deepEqual(quickSearchMrStateBadge('closed'), { label: 'Closed', tone: 'archived' })
  assert.deepEqual(quickSearchMrStateBadge('draft'), { label: 'draft', tone: 'neutral' })
  assert.equal(quickSearchMrStateBadge('unknown'), null)
  assert.equal(quickSearchMrStateBadge(null), null)
})

test('quickSearchMatchReasonLabel formats Chinese match provenance labels', () => {
  assert.equal(quickSearchMatchReasonLabel('direct'), '链接/标题命中')
  assert.equal(quickSearchMatchReasonLabel('context'), '上下文命中')
  assert.equal(quickSearchMatchReasonLabel('source_title'), '来源标题命中')
  assert.equal(quickSearchMatchReasonLabel(null), null)
})

test('quickSearchLinkContextSnippet suppresses duplicates of title, source_title, and bullet prefixes', () => {
  assert.equal(
    quickSearchLinkContextSnippet({
      title: 'feat(omni): fix kv cache',
      context_snippet: '修复 omni Prefill 显存泄漏',
      source_title: '推理排查',
    }),
    '修复 omni Prefill 显存泄漏',
  )
  assert.equal(
    quickSearchLinkContextSnippet({
      title: 'feat(omni): fix kv cache',
      context_snippet: '- feat(omni): fix kv cache',
      snippet: '推理排查',
      source_title: '推理排查',
    }),
    '',
  )
  assert.equal(
    quickSearchLinkContextSnippet({
      title: 'seed/llmserver !3976',
      context_snippet: '推理排查',
      snippet: '推理排查',
      source_title: '推理排查',
    }),
    '',
  )
  assert.equal(
    quickSearchLinkContextSnippet({
      title: 'seed/llmserver !3976',
      context_snippet: '',
      snippet: '独立的上下文补充说明',
      source_title: '推理排查',
    }),
    '独立的上下文补充说明',
  )
})

test('splitHighlightSegments splits case-insensitive, multi-token, overlapping, and regex-special queries safely', () => {
  assert.deepEqual(
    splitHighlightSegments('修复 Omni KV Cache !3976', 'omni 3976'),
    [
      { text: '修复 ', match: false },
      { text: 'Omni', match: true },
      { text: ' KV Cache !', match: false },
      { text: '3976', match: true },
    ],
  )
  assert.deepEqual(
    splitHighlightSegments('Omnidirectional omni test', 'omni omnidirectional'),
    [
      { text: 'Omnidirectional', match: true },
      { text: ' ', match: false },
      { text: 'omni', match: true },
      { text: ' test', match: false },
    ],
  )
  assert.deepEqual(
    splitHighlightSegments('Check <script>[a+b]</script>(c)', '[a+b]'),
    [
      { text: 'Check <script>', match: false },
      { text: '[a+b]', match: true },
      { text: '</script>(c)', match: false },
    ],
  )
  assert.deepEqual(splitHighlightSegments('', 'omni'), [])
  assert.deepEqual(splitHighlightSegments('plain text', '   '), [{ text: 'plain text', match: false }])
})

test('formatCompactUrl strips scheme and truncates long URLs with head+tail preservation', () => {
  assert.equal(
    formatCompactUrl('https://code.byted.org/seed/llmserver/merge_requests/3976/'),
    'code.byted.org/seed/llmserver/merge_requests/3976',
  )
  const compacted = formatCompactUrl(
    'https://merlin.byted.org/very/long/nested/evaluation/path/with/segments/task_1234567890',
    42,
  )
  assert.ok(compacted.length <= 42)
  assert.ok(compacted.includes('…'))
  assert.ok(compacted.endsWith('task_1234567890'))
})

test('formatSearchUpdatedAt produces compact relative labels and handles cross-year, future, and invalid dates', () => {
  const now = Date.parse('2026-12-22T12:00:00Z')
  assert.equal(formatSearchUpdatedAt('2026-12-22T11:59:30Z', now), '刚刚')
  assert.equal(formatSearchUpdatedAt('2026-12-22T12:05:00Z', now), '刚刚')
  assert.equal(formatSearchUpdatedAt('2026-12-22T11:45:00Z', now), '15m')
  assert.equal(formatSearchUpdatedAt('2026-12-22T09:00:00Z', now), '3h')
  assert.equal(formatSearchUpdatedAt('2026-12-19T12:00:00Z', now), '3d')
  assert.equal(formatSearchUpdatedAt('2026-11-05T12:00:00Z', now), '11-05')
  assert.equal(formatSearchUpdatedAt('2025-11-05T12:00:00Z', now), '2025-11-05')
  assert.equal(formatSearchUpdatedAt('not-a-date', now), '')
  assert.equal(formatSearchUpdatedAt(null, now), '')
  assert.equal(formatSearchUpdatedAt(undefined, now), '')
})

test('groupQuickSearchHits preserves chat -> task -> link section order and omits empty sections', () => {
  const groups = groupQuickSearchHits([
    { kind: 'link', id: 'l1', title: 'https://example.com/mr/1', status: 'mr' },
    { kind: 'chat', id: 'c1', title: 'release-101 chat', status: 'active' },
    { kind: 'task', id: 't1', title: 'release-101 task', status: 'pending_approval' },
    { kind: 'chat', id: 'c2', title: 'release-101 archived', status: 'archived', archived: true },
  ])
  assert.deepEqual(groups.map(g => g.kind), ['chat', 'task', 'link'])
  assert.deepEqual(groups[0].rows.map(r => r.id), ['c1', 'c2'])
})
