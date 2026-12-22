import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(
  new URL('../src/utils/deepLink.ts', import.meta.url),
  'utf8',
)
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
})
const {
  buildTabLink,
  buildTabShareText,
  buildWorkspaceLink,
  buildWorkspaceShareText,
  parseTabDeepLink,
  parseWorkspaceDeepLink,
  stripTabDeepLink,
  stripWorkspaceDeepLink,
} = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
)

test('buildTabLink encodes the tab id into a query parameter on the current origin', () => {
  globalThis.window = {
    location: { origin: 'http://localhost:8173', pathname: '/' },
  }
  assert.equal(buildTabLink('abc-123'), 'http://localhost:8173/?tab=abc-123')
})

test('buildTabLink URL-encodes special characters in the tab id', () => {
  globalThis.window = {
    location: { origin: 'https://hub.example.com', pathname: '/app/' },
  }
  assert.equal(buildTabLink('a b&c'), 'https://hub.example.com/app/?tab=a%20b%26c')
})

test('parseTabDeepLink extracts the tab id from a query string', () => {
  assert.equal(parseTabDeepLink('?tab=abc-123'), 'abc-123')
})

test('parseTabDeepLink returns the first tab id when several are present', () => {
  assert.equal(parseTabDeepLink('?tab=first&tab=second'), 'first')
})

test('parseTabDeepLink returns null when there is no tab parameter', () => {
  assert.equal(parseTabDeepLink('?foo=bar'), null)
  assert.equal(parseTabDeepLink(''), null)
})

test('buildTabShareText puts the clean deep link on the first line', () => {
  globalThis.window = {
    location: { origin: 'http://localhost:8173', pathname: '/' },
  }
  const text = buildTabShareText('abc-123')
  assert.equal(text.split('\n')[0], 'http://localhost:8173/?tab=abc-123')
})

test('buildTabShareText recommends compact tab history CLI and digest API before paged stream events fallback', () => {
  globalThis.window = {
    location: { origin: 'http://localhost:8173', pathname: '/' },
  }
  const text = buildTabShareText('abc-123')
  const historyIdx = text.indexOf('claude-hub tab history abc-123')
  const digestIdx = text.indexOf('http://localhost:8173/api/workspaces/tabs/abc-123/stream/digest')
  const eventsIdx = text.indexOf(
    'http://localhost:8173/api/workspaces/tabs/abc-123/stream/events?since_sequence=-1&limit=5000',
  )
  assert.ok(historyIdx > 0, 'should recommend claude-hub tab history CLI first')
  assert.ok(digestIdx > historyIdx, 'should include compact /stream/digest API URL')
  assert.ok(eventsIdx > digestIdx, 'should retain /stream/events as fallback after compact digest')
  assert.match(text, /--turn <N>/)
  assert.match(text, /--search "<keyword>"/)
  assert.match(text, /paged JSON/)
})

test('buildTabShareText URL-encodes the tab id in the events URL', () => {
  globalThis.window = {
    location: { origin: 'https://hub.example.com', pathname: '/app/' },
  }
  const text = buildTabShareText('a b&c')
  assert.match(text, /https:\/\/hub.example.com\/api\/workspaces\/tabs\/a%20b%26c\/stream\/events/)
})

test('share text delegates transcript retrieval to raw stream events without filtering output', () => {
  globalThis.window = {
    location: { origin: 'https://hub.example.com', pathname: '/app/' },
  }
  const text = buildTabShareText('native-goal-tab')
  assert.match(text, /\/api\/workspaces\/tabs\/native-goal-tab\/stream\/events\?since_sequence=-1&limit=5000/)
  assert.doesNotMatch(text, /goal-status|goal-checkpoint|saniti[sz]e|strip/i)
})

test('stripTabDeepLink removes only the tab query param while preserving other params and hash', () => {
  assert.equal(
    stripTabDeepLink({ pathname: '/', search: '?tab=abc-123', hash: '' }),
    '/',
  )
  assert.equal(
    stripTabDeepLink({ pathname: '/app/', search: '?foo=1&tab=abc-123&bar=2', hash: '#sec' }),
    '/app/?foo=1&bar=2#sec',
  )
  assert.equal(
    stripTabDeepLink({ pathname: '/', search: '?foo=1', hash: '#keep' }),
    '/?foo=1#keep',
  )
})

test('buildWorkspaceLink and parseWorkspaceDeepLink round-trip workspace and task ids', () => {
  globalThis.window = {
    location: { origin: 'http://localhost:8173', pathname: '/' },
  }
  assert.equal(buildWorkspaceLink('ws-1'), 'http://localhost:8173/?workspace=ws-1')
  assert.equal(
    buildWorkspaceLink('ws-1', 'task-42'),
    'http://localhost:8173/?workspace=ws-1&task=task-42',
  )
  assert.deepEqual(parseWorkspaceDeepLink('?workspace=ws-1'), {
    workspaceId: 'ws-1',
    taskId: null,
  })
  assert.deepEqual(parseWorkspaceDeepLink('?workspace=ws-1&task=task-42'), {
    workspaceId: 'ws-1',
    taskId: 'task-42',
  })
  assert.equal(parseWorkspaceDeepLink('?tab=abc'), null)
})

test('buildWorkspaceShareText includes deep link and agent CLI/API instructions', () => {
  globalThis.window = {
    location: { origin: 'http://localhost:8173', pathname: '/' },
  }
  const wsShare = buildWorkspaceShareText({
    id: 'ws-evals',
    name: 'Feishu · EvalsBot',
    path: '/home/tiger/evo_workspace',
  })
  assert.equal(wsShare.split('\n')[0], 'http://localhost:8173/?workspace=ws-evals')
  assert.match(wsShare, /claude-hub task context --workspace-id ws-evals/)
  assert.match(wsShare, /\/api\/workspaces\/ws-evals\/board/)

  const taskShare = buildWorkspaceShareText(
    { id: 'ws-evals', name: 'Feishu · EvalsBot' },
    { id: 'task-99', title: 'Run m13 evals' },
  )
  assert.equal(
    taskShare.split('\n')[0],
    'http://localhost:8173/?workspace=ws-evals&task=task-99',
  )
  assert.match(taskShare, /claude-hub task status task-99 --workspace-id ws-evals/)
  assert.match(taskShare, /\/api\/workspaces\/tasks\/task-99/)
  assert.equal(
    stripWorkspaceDeepLink({ pathname: '/', search: '?workspace=ws-1&task=task-99&foo=bar', hash: '#h' }),
    '/?foo=bar#h',
  )
})
