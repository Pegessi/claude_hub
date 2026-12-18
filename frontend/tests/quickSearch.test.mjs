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
