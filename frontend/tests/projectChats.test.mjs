import assert from 'node:assert/strict'
import test from 'node:test'
import { groupProjectChats } from '../src/features/workspace/presentation/projectChats.ts'

function tab(id, project, overrides = {}) {
  return {
    id, session_kind: 'chat',
    project_link: { workspace_id: 'evo', mode: 'manual', project },
    ...overrides,
  }
}

test('project view keeps original tabs and order without assigning execution ownership', () => {
  const managed = tab('managed', null, {
    managed_session_id: 'owner',
    project_link: { workspace_id: 'evo', mode: 'managed', project: null },
  })
  const a = tab('a', '130B')
  const b = tab('b', 'Omni')
  const c = tab('c', '130B')
  const groups = groupProjectChats([managed, a, b, c], 'evo')
  assert.deepEqual(groups.map(g => g.project), ['130B', 'Omni', null])
  assert.deepEqual(groups[0].chats, [a, c])
  assert.equal(groups[0].chats[0], a)
  assert.equal(a.workspace_id, undefined)
  assert.equal(groups[2].chats[0], managed)
})

test('never infer a project locally from cwd, title, archived tabs, or other workspaces', () => {
  const tabs = [
    tab('a', 'Omni', { archived: true }),
    tab('b', 'Omni', { subagent_id: 'child' }),
    tab('c', 'Omni', { session_kind: 'terminal' }),
    tab('d', 'Omni', { project_link: undefined, cwd: '/evo', name: 'Omni' }),
    tab('e', 'Omni', { project_link: { workspace_id: 'other', mode: 'manual', project: 'Omni' } }),
  ]
  assert.deepEqual(groupProjectChats(tabs, 'evo'), [])
  assert.deepEqual(groupProjectChats(tabs, null), [])
})
