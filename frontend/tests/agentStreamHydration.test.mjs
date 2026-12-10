import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import { setImmediate as nextImmediate, setTimeout as delay } from 'node:timers/promises'
import test from 'node:test'
import { createRenderer, isProxy, watch } from 'vue'
import ts from 'typescript'

const moduleUrls = new Map()
async function moduleUrl(path) {
  if (moduleUrls.has(path)) return moduleUrls.get(path)
  const source = await readFile(new URL(`../src/${path}.ts`, import.meta.url), 'utf8')
  let { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  })
  for (const [, specifier] of outputText.matchAll(/from ['"]([^'"]+)['"]/g)) {
    const url = specifier.startsWith('@/')
      ? await moduleUrl(specifier.slice(2))
      : import.meta.resolve(specifier)
    outputText = outputText.replaceAll(`'${specifier}'`, JSON.stringify(url))
      .replaceAll(`"${specifier}"`, JSON.stringify(url))
  }
  const url = `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
  moduleUrls.set(path, url)
  return url
}
const { useAgentStream } = await import(await moduleUrl('composables/useAgentStream'))
const { agentStreamHistoryCache } = await import(await moduleUrl('utils/agentStreamHistoryCache'))
const renderer = createRenderer({
  createComment: () => ({}), insert() {}, remove() {}, parentNode() {}, nextSibling() {},
})
function mountStream(configuration) {
  let stream
  const app = renderer.createApp({ setup() { stream = useAgentStream(configuration); return () => null } })
  app.mount({})
  return { stream, unmount: () => app.unmount() }
}

test('a permanent observation denial fails promptly without retrying or replacing the provider', async t => {
  const requests = []
  t.mock.method(globalThis, 'fetch', async url => {
    requests.push(url)
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [], next_sequence: -1, has_more: false }) }
    return { ok: false, status: 403 }
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('permanent-denial', 'terminal-tab')
  await nextImmediate()
  assert.equal(stream.connectionState.value, 'failed')
  assert.equal(requests.filter(url => url.endsWith('/wait')).length, 1)
  assert.ok(!requests.some(url => url.endsWith('/retry')))
})

test('a provider failure displays its detail without retrying or losing history', async t => {
  const event = { stream_sequence: 0, type: 'text_delta', payload: { text: 'Saved answer' } }
  const detail = 'provider exited with code 1: authentication failed or timed out'
  const requests = []
  t.mock.method(globalThis, 'fetch', async url => {
    requests.push(url)
    if (url.endsWith('/capabilities')) return Response.json({ structured: true })
    if (url.includes('/events?')) return Response.json({ events: [event], next_sequence: 0, has_more: false })
    return Response.json({ detail: `  ${detail}\n` }, { status: 409 })
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('provider-auth-failure', 'terminal-tab')
  await nextImmediate()
  assert.equal(stream.connectionState.value, 'failed')
  assert.equal(stream.errorMessage.value, `wait HTTP 409: ${detail}`)
  assert.deepEqual(stream.events.value, [event])
  assert.equal(requests.filter(url => url.endsWith('/wait')).length, 1)
  assert.ok(!requests.some(url => /\/(retry|send)$/.test(url)))
})

for (const [name, body] of [
  ['missing', '{}'],
  ['empty', '{"detail":" "}'],
  ['null', 'null'],
  ['object', '{"detail":{"message":"do not stringify"}}'],
  ['array', '{"detail":[{"msg":"validation issue"}]}'],
  ['number', '{"detail":401}'],
  ['HTML response', '<html>upstream failure</html>'],
]) {
  test(`a ${name} error detail keeps the HTTP fallback`, async t => {
    t.mock.method(globalThis, 'fetch', async url => {
      if (url.endsWith('/capabilities')) return Response.json({ structured: true })
      if (url.includes('/events?')) return Response.json({ events: [], next_sequence: -1, has_more: false })
      return new Response(body, { status: 409 })
    })
    const { stream, unmount } = mountStream()
    t.after(unmount)
    await stream.start(`malformed-detail-${name}`, 'terminal-tab')
    await nextImmediate()
    assert.equal(stream.connectionState.value, 'failed')
    assert.equal(stream.errorMessage.value, 'wait HTTP 409')
  })
}

for (const status of [408, 429, 503]) {
  test(`a ${status} detail preserves observation retry without replacing the provider`, async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const requests = []
    let waitCalls = 0
    t.mock.method(globalThis, 'fetch', async (url, options) => {
      requests.push(url)
      if (url.endsWith('/capabilities')) return Response.json({ structured: true })
      if (url.includes('/events?')) return Response.json({ events: [], next_sequence: -1, has_more: false })
      waitCalls += 1
      if (waitCalls === 1) return Response.json({ detail: 'temporary upstream failure' }, { status })
      return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
    })
    const { stream, unmount } = mountStream()
    t.after(unmount)
    await stream.start(`retryable-detail-${status}`, 'terminal-tab')
    await nextImmediate()
    assert.equal(stream.connectionState.value, 'live')
    t.mock.timers.tick(1_000)
    await nextImmediate()
    assert.equal(waitCalls, 2)
    assert.equal(stream.connectionState.value, 'live')
    assert.equal(stream.errorMessage.value, null)
    assert.ok(!requests.some(url => /\/(retry|send)$/.test(url)))
  })
}

test('the final delta-only hydration page is committed before live, without deep proxies', async t => {
  const event = { stream_sequence: 0, type: 'text_delta', payload: { text: 'Latest message' } }
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    requests.push(url)
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) return {
      ok: true, json: async () => ({ events: [event], next_sequence: 0, has_more: false }),
    }
    return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  let visibleAtLive
  const unwatch = watch(stream.connectionState, state => {
    if (state === 'live') visibleAtLive = stream.events.value.slice()
  }, { flush: 'sync' })
  t.after(unwatch)
  await stream.start('hydration-flush-test', 'terminal-tab')
  assert.deepEqual(visibleAtLive, [event])
  assert.equal(stream.events.value[0], event)
  assert.equal(isProxy(stream.events.value), false)
  assert.equal(isProxy(stream.events.value[0].payload), false)
  assert.ok(requests.some(url => url.endsWith('/wait')))
})

test('conversation hydration records lazy detail descriptors and attributed tool ids', async t => {
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    requests.push({ url, options })
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      assert.match(url, /view=conversation/)
      return {
        ok: true,
        json: async () => ({
          events: [{ stream_sequence: 0, type: 'turn_started', turn_id: 'turn-1', payload: { summary: 'q' }, session_id: 's', tab_id: 't', agent_type: 'codex', created_at: 'now', redacted: false }],
          next_sequence: 7,
          has_more: false,
          history_details: [{ turn_id: 'turn-1', first_sequence: 0, last_sequence: 6, event_count: 7 }],
          attributed_tool_ids: ['tool-1'],
        }),
      }
    }
    return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('summary-metadata', 'terminal-tab')

  assert.deepEqual(stream.historyDetails.value['turn-1'].descriptor, {
    turn_id: 'turn-1', first_sequence: 0, last_sequence: 6, event_count: 7,
  })
  assert.equal(stream.historyDetails.value['turn-1'].status, 'idle')
  assert.deepEqual([...stream.attributedToolIds.value], ['tool-1'])
  assert.ok(requests.some(({ url }) => /view=conversation/.test(url)))
})

test('history detail loading replaces a turn range without advancing the live cursor or breaking interleaved order', async t => {
  const requests = []
  const event = (seq, turnId, type, payload = {}) => ({
    stream_sequence: seq,
    type,
    turn_id: turnId,
    payload,
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: `2026-01-01T00:00:${String(seq).padStart(2, '0')}Z`,
    redacted: false,
  })
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    requests.push({ url, options })
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const parsed = new URL(url, 'http://local')
      if (parsed.searchParams.get('view') === 'conversation') {
        return {
          ok: true,
          json: async () => ({
            events: [
              event(0, 'target', 'turn_started', { summary: 'target q' }),
              event(1, 'other', 'turn_started', { summary: 'other q' }),
              event(3, 'other', 'text_delta', { text: 'other answer' }),
              event(4, 'target', 'text_delta', { text: 'target answer' }),
            ],
            next_sequence: 10,
            has_more: false,
            history_details: [{ turn_id: 'target', first_sequence: 0, last_sequence: 4, event_count: 3 }],
          }),
        }
      }
      assert.equal(parsed.searchParams.get('turn_id'), 'target')
      assert.equal(parsed.searchParams.get('through_sequence'), '4')
      const since = parsed.searchParams.get('since_sequence')
      return {
        ok: true,
        json: async () => since === '-1'
          ? { events: [event(0, 'target', 'turn_started', { summary: 'target q' }), event(2, 'target', 'thinking_delta', { text: 'work' })], next_sequence: 2, has_more: true }
          : { events: [event(4, 'target', 'text_delta', { text: 'target answer' })], next_sequence: 4, has_more: false },
      }
    }
    return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('detail-replace', 'terminal-tab')
  await stream.loadHistoryDetail('target')

  assert.equal(stream.historyDetails.value.target.status, 'loaded')
  assert.deepEqual(stream.events.value.map(e => e.stream_sequence), [0, 1, 2, 3, 4])
  assert.deepEqual(stream.events.value.map(e => `${e.turn_id}:${e.type}`), [
    'target:turn_started',
    'other:turn_started',
    'target:thinking_delta',
    'other:text_delta',
    'target:text_delta',
  ])
  const waitBodies = requests
    .filter(({ url }) => url.endsWith('/wait'))
    .map(({ options }) => JSON.parse(options.body))
  assert.ok(waitBodies.every(body => body.since_sequence === 10), 'detail fetches must not move the live wait cursor backwards')
})

test('stale history detail responses cannot mark a grown descriptor loaded', async t => {
  const streamPath = '/api/workspaces/tabs/descriptor-race/stream'
  const oldDescriptor = { turn_id: 'turn-1', first_sequence: 0, last_sequence: 2, event_count: 3 }
  const newDescriptor = { turn_id: 'turn-1', first_sequence: 0, last_sequence: 4, event_count: 5 }
  agentStreamHistoryCache.set(streamPath, {
    capabilities: { structured: true },
    events: [{ stream_sequence: 0, type: 'turn_started', turn_id: 'turn-1', payload: { summary: 'old' }, session_id: 's', tab_id: 't', agent_type: 'codex', created_at: 'now', redacted: false }],
    cursor: 0,
    historyDetails: { 'turn-1': { descriptor: oldDescriptor, status: 'idle' } },
    detailRevision: 0,
  })
  t.after(() => agentStreamHistoryCache.clear())

  let releaseCapabilities
  let releaseHistory
  let releaseDetail
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) {
      return new Promise(resolve => { releaseCapabilities = () => resolve({ ok: true, json: async () => ({ structured: true }) }) })
    }
    if (url.includes('/events?')) {
      const parsed = new URL(url, 'http://local')
      if (parsed.searchParams.get('view') === 'conversation') {
        return new Promise(resolve => {
          releaseHistory = () => resolve({ ok: true, json: async () => ({ events: [], next_sequence: 4, has_more: false, history_details: [newDescriptor] }) })
        })
      }
      return new Promise(resolve => {
        releaseDetail = () => resolve({
          ok: true,
          json: async () => ({
            events: [{ stream_sequence: 2, type: 'thinking_delta', turn_id: 'turn-1', payload: { text: 'old detail' }, session_id: 's', tab_id: 't', agent_type: 'codex', created_at: 'now', redacted: false }],
            next_sequence: 2,
            has_more: false,
          }),
        })
        options.signal.addEventListener('abort', () => resolve({ ok: false, status: 499, json: async () => ({}) }))
      })
    }
    return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  const startPromise = stream.start('descriptor-race', 'terminal-tab')
  await nextImmediate()
  const detailPromise = stream.loadHistoryDetail('turn-1')
  await nextImmediate()
  releaseHistory()
  await nextImmediate()
  releaseCapabilities()
  releaseDetail()
  await Promise.all([startPromise, detailPromise])

  assert.equal(stream.historyDetails.value['turn-1'].status, 'idle')
  assert.deepEqual(stream.historyDetails.value['turn-1'].descriptor, newDescriptor)
  assert.deepEqual(stream.events.value.map(event => event.payload.text).filter(Boolean), [])
})

test('explicit reset clears warm history cache before a renumbered edit reload', async t => {
  const streamPath = '/api/workspaces/tabs/edit-reset/stream'
  agentStreamHistoryCache.set(streamPath, {
    capabilities: { structured: true },
    events: [{ stream_sequence: 99, type: 'text_delta', turn_id: 'future', payload: { text: 'stale future' }, session_id: 's', tab_id: 't', agent_type: 'codex', created_at: 'old', redacted: false }],
    cursor: 99,
  })
  t.after(() => agentStreamHistoryCache.clear())

  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const since = new URL(url, 'http://local').searchParams.get('since_sequence')
      return since === '99'
        ? { ok: true, json: async () => ({ events: [], next_sequence: 99, has_more: false }) }
        : {
          ok: true,
          json: async () => ({
            events: [{ stream_sequence: 0, type: 'text_delta', turn_id: 'new', payload: { text: 'new answer' }, session_id: 's', tab_id: 't', agent_type: 'codex', created_at: 'new', redacted: false }],
            next_sequence: 0,
            has_more: false,
          }),
        }
    }
    return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('edit-reset', 'terminal-tab')
  assert.deepEqual(stream.events.value.map(event => event.payload.text), ['stale future'])

  stream.reset()
  await stream.start('edit-reset', 'terminal-tab')

  assert.deepEqual(stream.events.value.map(event => event.payload.text), ['new answer'])
  assert.equal(stream.events.value[0].stream_sequence, 0)
})

test('stop aborts in-flight history detail fetches and ignores late responses', async t => {
  const descriptor = { turn_id: 'turn-1', first_sequence: 0, last_sequence: 2, event_count: 3 }
  let detailSignal
  let releaseDetail
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const parsed = new URL(url, 'http://local')
      if (parsed.searchParams.get('view') === 'conversation') {
        return {
          ok: true,
          json: async () => ({
            events: [{ stream_sequence: 0, type: 'turn_started', turn_id: 'turn-1', payload: { summary: 'q' }, session_id: 's', tab_id: 't', agent_type: 'codex', created_at: 'now', redacted: false }],
            next_sequence: 2,
            has_more: false,
            history_details: [descriptor],
          }),
        }
      }
      detailSignal = options.signal
      return new Promise(resolve => {
        releaseDetail = () => resolve({
          ok: true,
          json: async () => ({
            events: [{ stream_sequence: 1, type: 'thinking_delta', turn_id: 'turn-1', payload: { text: 'late detail' }, session_id: 's', tab_id: 't', agent_type: 'codex', created_at: 'now', redacted: false }],
            next_sequence: 1,
            has_more: false,
          }),
        })
      })
    }
    return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('stop-detail', 'terminal-tab')
  const detailPromise = stream.loadHistoryDetail('turn-1')
  await nextImmediate()
  assert.ok(detailSignal)
  assert.equal(detailSignal.aborted, false)

  stream.stop()
  assert.equal(detailSignal.aborted, true)
  releaseDetail()
  await detailPromise

  assert.notEqual(stream.historyDetails.value['turn-1']?.status, 'loaded')
  assert.deepEqual(stream.events.value.map(event => event.payload.text).filter(Boolean), [])
})

test('SSE applies the same summary-attributed replay filter as long-poll and advances reconciliation cursor', async t => {
  const requests = []
  const sources = []
  const event = (seq, type, payload = {}, extra = {}) => ({
    stream_sequence: seq,
    type,
    turn_id: null,
    payload,
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: 'now',
    redacted: false,
    ...extra,
  })

  class FakeEventSource {
    constructor(url) {
      this.url = url
      this.listeners = new Map()
      this.closed = false
      sources.push(this)
    }
    addEventListener(type, listener) {
      const list = this.listeners.get(type) ?? []
      list.push(listener)
      this.listeners.set(type, list)
    }
    emit(type, data) {
      for (const listener of this.listeners.get(type) ?? []) listener({ data })
    }
    close() { this.closed = true }
  }

  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    requests.push({ url, options })
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      return {
        ok: true,
        json: async () => ({
          events: [],
          next_sequence: 10,
          has_more: false,
          attributed_tool_ids: ['tool-1'],
        }),
      }
    }
    if (url.endsWith('/wait')) {
      return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
    }
    throw new Error(`unexpected ${url}`)
  })
  const previousEventSource = globalThis.EventSource
  globalThis.EventSource = FakeEventSource
  t.after(() => {
    if (previousEventSource === undefined) delete globalThis.EventSource
    else globalThis.EventSource = previousEventSource
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('sse-dedupe', 'terminal-tab')
  assert.equal(sources.length, 1)
  sources[0].emit('agent-stream', JSON.stringify(event(11, 'tool_call_completed', { tool_call_id: 'tool-1', result: 'duplicate' }, { call_id: 'tool-1' })))
  sources[0].emit('agent-stream', JSON.stringify(event(12, 'text_delta', { text: 'fresh' })))
  await delay(60)

  assert.deepEqual(stream.events.value.map(e => e.type), ['text_delta'])
  stream.nudge()
  await delay(0)
  const waitBodies = requests
    .filter(({ url }) => url.endsWith('/wait'))
    .map(({ options }) => JSON.parse(options.body))
  assert.deepEqual(waitBodies.slice(0, 2).map(body => body.since_sequence), [10, 12])
})

test('live reconciliation filters null-turn replay identities learned from summaries while advancing the cursor', async t => {
  const requests = []
  let waitCalls = 0
  const event = (seq, type, payload = {}, extra = {}) => ({
    stream_sequence: seq,
    type,
    turn_id: null,
    payload,
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: 'now',
    redacted: false,
    ...extra,
  })
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    requests.push({ url, options })
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      return {
        ok: true,
        json: async () => ({
          events: [],
          next_sequence: 10,
          has_more: false,
          attributed_tool_ids: ['tool-1'],
        }),
      }
    }
    if (url.endsWith('/wait')) {
      waitCalls += 1
      if (waitCalls === 1) {
        return {
          ok: true,
          json: async () => ({
            events: [
              event(11, 'tool_call_completed', { tool_call_id: 'tool-1', result: 'duplicate' }, { call_id: 'tool-1' }),
              event(12, 'text_delta', { text: 'fresh' }),
            ],
            next_sequence: 12,
            has_more: false,
          }),
        }
      }
      return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))))
    }
    throw new Error(`unexpected ${url}`)
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('live-dedupe', 'terminal-tab')
  await delay(60)

  assert.deepEqual(stream.events.value.map(e => e.type), ['text_delta'])
  const waitBodies = requests
    .filter(({ url }) => url.endsWith('/wait'))
    .map(({ options }) => JSON.parse(options.body))
  assert.deepEqual(waitBodies.slice(0, 2).map(body => body.since_sequence), [10, 12])
})

test('stop flushes pending events even when capabilities are no longer ready', async t => {
  const previous = globalThis.EventSource
  const sources = []
  globalThis.EventSource = class {
    handlers = new Map()
    constructor() { sources.push(this) }
    addEventListener(name, callback) { this.handlers.set(name, callback) }
    close() {}
  }
  t.after(() => { if (previous === undefined) delete globalThis.EventSource; else globalThis.EventSource = previous })
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [], next_sequence: -1, has_more: false }) }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('stop-before-ready', 'terminal-tab')
  sources[0].handlers.get('agent-stream')({
    data: JSON.stringify({ stream_sequence: 0, type: 'text_delta', payload: { text: 'pending' } }),
  })
  stream.capabilities.value = null

  stream.stop()
  assert.equal(stream.events.value.length, 1, 'stop must synchronously settle the pending batch')
  await delay(60)
  assert.equal(stream.events.value.length, 1, 'a retired batch must not mutate history later')
})

test('failed retry preserves same-source history and cursor for the next recovery', async t => {
  const descriptor = { turn_id: 'turn-1', first_sequence: 0, last_sequence: 7, event_count: 8 }
  const event = { stream_sequence: 7, type: 'text_delta', turn_id: 'turn-1', payload: { text: 'saved answer' } }
  const historySince = []
  let capabilitiesAvailable = false
  let retryAttempts = 0
  let finishSuccessfulRetry
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) {
      return { ok: true, json: async () => ({ structured: capabilitiesAvailable, unavailable_reason: capabilitiesAvailable ? null : 'offline' }) }
    }
    if (url.includes('/events?')) {
      const params = new URL(url, 'http://test').searchParams
      const since = params.get('direction') === 'backward' ? -1 : Number(params.get('since_sequence'))
      historySince.push(since)
      return { ok: true, json: async () => since < 0
        ? { events: [event], next_sequence: 7, has_more: false, history_details: [descriptor] }
        : { events: [], next_sequence: 7, has_more: false, history_details: [descriptor] } }
    }
    if (url.endsWith('/retry')) {
      retryAttempts += 1
      if (retryAttempts === 1) return { ok: false, status: 503, json: async () => ({ detail: 'still offline' }) }
      return new Promise(resolve => {
        finishSuccessfulRetry = () => {
          capabilitiesAvailable = true
          resolve({ ok: true, json: async () => ({}) })
        }
      })
    }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)

  await stream.start('retry-history', 'terminal-tab')
  assert.equal(stream.connectionState.value, 'failed')
  assert.equal(stream.historyReady.value, true)

  await stream.retry('retry-history', 'terminal-tab')
  assert.equal(stream.connectionState.value, 'failed')
  assert.equal(stream.errorMessage.value, 'still offline')
  assert.equal(stream.historyReady.value, true)
  assert.deepEqual(stream.events.value, [event])
  assert.deepEqual(stream.historyDetails.value['turn-1'].descriptor, descriptor)

  const recovering = stream.retry('retry-history', 'terminal-tab')
  await nextImmediate()
  stream.historyDetails.value = {
    ...stream.historyDetails.value,
    'turn-1': { ...stream.historyDetails.value['turn-1'], status: 'loaded' },
  }
  finishSuccessfulRetry()
  await recovering
  assert.equal(stream.connectionState.value, 'live')
  assert.deepEqual(historySince, [-1, 7])
  assert.deepEqual(stream.events.value, [event])
  assert.equal(stream.historyDetails.value['turn-1'].status, 'loaded')
})

test('retry never carries history to a different source', async t => {
  let rejectOtherRetry
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) {
      return { ok: true, json: async () => ({ structured: false, unavailable_reason: 'offline' }) }
    }
    if (url.includes('/events?')) {
      return { ok: true, json: async () => ({
        events: [{ stream_sequence: 0, type: 'text_delta', payload: { text: 'source A' } }],
        next_sequence: 0,
        has_more: false,
      }) }
    }
    if (url.includes('/tabs/source-b/stream/retry')) {
      return new Promise(resolve => { rejectOtherRetry = () => resolve({ ok: false, status: 503, json: async () => ({}) }) })
    }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)

  await stream.start('source-a', 'terminal-tab')
  const retrying = stream.retry('source-b', 'terminal-tab')
  await nextImmediate()
  assert.equal(stream.historyReady.value, false)
  assert.deepEqual(stream.events.value, [])
  rejectOtherRetry()
  await retrying
})

function pendingUntilAbort(options) {
  return new Promise((_, reject) => {
    if (options.signal.aborted) reject(new Error('aborted'))
    else options.signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true })
  })
}

for (const outcome of ['success', 'unavailable', 'failure']) {
  test(`durable history is visible before delayed capabilities: ${outcome}`, async t => {
    let resolveCapabilities
    const pendingCapabilities = new Promise(resolve => { resolveCapabilities = resolve })
    t.mock.method(globalThis, 'fetch', async (url, options) => {
      if (url.endsWith('/capabilities')) return pendingCapabilities
      if (url.includes('/events?')) {
        assert.equal(new URL(url, 'http://test').searchParams.get('persisted_only'), 'true')
        return { ok: true, json: async () => ({ events: [{ stream_sequence: 0, type: 'text_delta', payload: { text: 'saved answer' } }], next_sequence: 0, has_more: false }) }
      }
      return pendingUntilAbort(options)
    })
    const { stream, unmount } = mountStream()
    t.after(unmount)
    const started = stream.start(`history-first-${outcome}`, 'terminal-tab')
    await nextImmediate()
    assert.equal(stream.historyReady.value, true)
    assert.equal(stream.events.value[0].payload.text, 'saved answer')
    assert.equal(stream.connectionState.value, 'reconciling')
    resolveCapabilities(outcome === 'failure'
      ? { ok: false, status: 503 }
      : { ok: true, json: async () => ({ structured: outcome === 'success', unavailable_reason: outcome === 'unavailable' ? 'offline' : null }) })
    await started
    assert.equal(stream.connectionState.value, outcome === 'success' ? 'live' : 'failed')
    assert.equal(stream.historyReady.value, true)
    assert.equal(stream.events.value[0].payload.text, 'saved answer')
  })
}

test('capability GET is reused for30 minutes and refreshed after configuration or explicit refresh', async t => {
  let clock = 10_000
  let configuration = 'original'
  let capabilityGets = 0
  const urls = []
  t.mock.method(Date, 'now', () => clock)
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    urls.push(url)
    if (url.includes('/capabilities')) {
      capabilityGets += 1
      return { ok: true, json: async () => ({ structured: true, current_model: `model-${capabilityGets}` }) }
    }
    if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [], next_sequence: -1, has_more: false }) }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream(() => configuration)
  t.after(unmount)
  await stream.start('capability-reuse', 'terminal-tab')
  clock += 29 * 60 * 1000
  await stream.start('capability-reuse', 'terminal-tab')
  assert.equal(capabilityGets, 1)
  clock += 60 * 1000
  await stream.start('capability-reuse', 'terminal-tab')
  assert.equal(capabilityGets, 2)
  configuration = 'different-provider-env'
  await stream.start('capability-reuse', 'terminal-tab')
  assert.equal(capabilityGets, 3)
  await stream.refreshCapabilities()
  assert.equal(capabilityGets, 4)
  assert.ok(urls.at(-1).endsWith('/capabilities?refresh=true'))
  assert.equal(stream.capabilities.value.current_model, 'model-4')
})

test('unavailable capabilities are retried on revisit rather than cached', async t => {
  let requests = 0
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.includes('/capabilities')) {
      requests += 1
      return { ok: true, json: async () => ({ structured: false, unavailable_reason: 'offline' }) }
    }
    return { ok: true, json: async () => ({ events: [], next_sequence: -1, has_more: false }) }
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('no-negative-capability-cache', 'terminal-tab')
  await stream.start('no-negative-capability-cache', 'terminal-tab')
  assert.equal(requests, 2)
  assert.equal(stream.connectionState.value, 'failed')
})

test('late capability refresh cannot overwrite a newer mode change when fetch ignores abort', async t => {
  let resolveRefresh
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.endsWith('/capabilities?refresh=true')) return new Promise(resolve => { resolveRefresh = resolve })
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true, current_mode: 'default' }) }
    if (url.endsWith('/mode')) return { ok: true, json: async () => ({ structured: true, current_mode: 'plan' }) }
    if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [], next_sequence: -1, has_more: false }) }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('latest-capabilities-win', 'terminal-tab')
  const refresh = stream.refreshCapabilities()
  await nextImmediate()
  await stream.setMode('plan')
  resolveRefresh({ ok: true, json: async () => ({ structured: true, current_mode: 'default' }) })
  await refresh
  assert.equal(stream.capabilities.value.current_mode, 'plan')
  await stream.start('latest-capabilities-win', 'terminal-tab')
  assert.equal(stream.capabilities.value.current_mode, 'plan')
})

test('an unavailable SSE hello retains readable history and a failed state, and expires capability hints', async t => {
  const previous = globalThis.EventSource
  const sources = []
  globalThis.EventSource = class {
    handlers = new Map()
    constructor() { sources.push(this) }
    addEventListener(name, callback) { this.handlers.set(name, callback) }
    close() {}
  }
  t.after(() => { if (previous === undefined) delete globalThis.EventSource; else globalThis.EventSource = previous })
  let gets = 0
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.endsWith('/capabilities')) {
      gets += 1
      return { ok: true, json: async () => ({ structured: true }) }
    }
    if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [{ stream_sequence: 0, type: 'text_delta', payload: { text: 'history remains' } }], next_sequence: 0, has_more: false }) }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('failed-live-capability', 'terminal-tab')
  sources[0].handlers.get('hello')({ data: JSON.stringify({ structured: false, unavailable_reason: 'runtime lost' }) })
  assert.equal(stream.connectionState.value, 'failed')
  assert.equal(stream.errorMessage.value, 'runtime lost')
  assert.equal(stream.historyReady.value, true)
  assert.equal(stream.events.value[0].payload.text, 'history remains')
  await stream.start('failed-live-capability', 'terminal-tab')
  assert.equal(gets, 2)
})

test('late capability preparation cannot poison a newer configuration cache', async t => {
  let configuration = 'one'
  let gets = 0
  let resolveOld
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.endsWith('/capabilities')) {
      gets += 1
      if (gets === 1) return new Promise(resolve => { resolveOld = resolve })
      return { ok: true, json: async () => ({ structured: true, current_model: 'new-model' }) }
    }
    if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [], next_sequence: -1, has_more: false }) }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream(() => configuration)
  t.after(unmount)
  const old = stream.start('config-race', 'terminal-tab')
  await nextImmediate()
  configuration = 'two'
  await stream.start('config-race', 'terminal-tab')
  resolveOld({ ok: true, json: async () => ({ structured: true, current_model: 'old-model' }) })
  await old
  await stream.start('config-race', 'terminal-tab')
  assert.equal(gets, 2)
  assert.equal(stream.capabilities.value.current_model, 'new-model')
})

for (const fails of [false, true]) {
  test(`hydration waits for a superseding capability refresh, including failure=${fails}`, async t => {
    let resolveInitial
    let resolveRefresh
    t.mock.method(globalThis, 'fetch', async (url, options) => {
      if (url.endsWith('/capabilities?refresh=true')) return new Promise(resolve => { resolveRefresh = resolve })
      if (url.endsWith('/capabilities')) return new Promise(resolve => { resolveInitial = resolve })
      if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [], next_sequence: -1, has_more: false }) }
      return pendingUntilAbort(options)
    })
    const { stream, unmount } = mountStream()
    t.after(unmount)
    const started = stream.start(`refresh-during-hydration-${fails}`, 'terminal-tab')
    await nextImmediate()
    const refreshed = stream.refreshCapabilities().catch(error => error)
    await nextImmediate()
    resolveInitial({ ok: true, json: async () => ({ structured: true, current_model: 'old' }) })
    await nextImmediate()
    assert.equal(stream.connectionState.value, 'reconciling')
    resolveRefresh(fails ? { ok: false, status: 503 } : { ok: true, json: async () => ({ structured: true, current_model: 'new' }) })
    await Promise.all([started, refreshed])
    assert.equal(stream.connectionState.value, fails ? 'failed' : 'live')
    assert.equal(stream.historyReady.value, true)
    if (!fails) assert.equal(stream.capabilities.value.current_model, 'new')
  })
}

for (const update of ['refresh', 'mode']) {
  test(`a live ${update} returning unavailable disables controls but preserves history`, async t => {
    t.mock.method(globalThis, 'fetch', async (url, options) => {
      if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
      if (url.endsWith('/capabilities?refresh=true') || url.endsWith('/mode')) {
        return { ok: true, json: async () => ({ structured: false, unavailable_reason: 'unavailable after update' }) }
      }
      if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [{ stream_sequence: 0, type: 'text_delta', payload: { text: 'retained answer' } }], next_sequence: 0, has_more: false }) }
      return pendingUntilAbort(options)
    })
    const { stream, unmount } = mountStream()
    t.after(unmount)
    await stream.start(`unavailable-${update}-result`, 'terminal-tab')
    assert.equal(stream.connectionState.value, 'live')
    await assert.rejects(update === 'mode' ? stream.setMode('plan') : stream.refreshCapabilities(), /unavailable after update/)
    assert.equal(stream.connectionState.value, 'failed')
    assert.equal(stream.historyReady.value, true)
    assert.equal(stream.events.value[0].payload.text, 'retained answer')
  })
}

test('history imported by cold capability preparation is caught up in compacted form before live', async t => {
  let finishPreparation
  let imported = false
  let historyReads = 0
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.endsWith('/capabilities')) return new Promise(resolve => {
      finishPreparation = () => { imported = true; resolve({ ok: true, json: async () => ({ structured: true }) }) }
    })
    if (url.includes('/events?')) {
      historyReads += 1
      assert.match(url, /persisted_only=true/)
      assert.match(url, /view=conversation/)
      return { ok: true, json: async () => imported
        ? { events: [{ stream_sequence: 6000, type: 'text_delta', turn_id: 'imported', payload: { text: 'folded historical answer' } }], next_sequence: 6000, has_more: false, history_details: [{ turn_id: 'imported', first_sequence: 0, last_sequence: 6000, event_count: 6001 }] }
        : { events: [], next_sequence: -1, has_more: false } }
    }
    assert.equal(JSON.parse(options.body).since_sequence, 6000)
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  const started = stream.start('cold-transcript-import', 'terminal-tab')
  await nextImmediate()
  assert.equal(stream.historyReady.value, true)
  finishPreparation()
  await started
  assert.equal(historyReads, 2)
  assert.equal(stream.connectionState.value, 'live')
  assert.equal(stream.events.value.length, 1)
  assert.equal(stream.historyDetails.value.imported.status, 'idle')
})

test('start performs bounded automatic retry with backoff on transient capability failures and unlocks to live', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const event = { stream_sequence: 0, type: 'text_delta', payload: { text: 'preserved history' } }
  let capabilityCalls = 0
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) {
      capabilityCalls += 1
      if (capabilityCalls < 3) {
        return { ok: false, status: 503 }
      }
      return { ok: true, json: async () => ({ structured: true }) }
    }
    if (url.includes('/events?')) {
      const params = new URL(url, 'http://test').searchParams
      const since = params.get('direction') === 'backward' ? -1 : Number(params.get('since_sequence'))
      return {
        ok: true,
        json: async () => since < 0
          ? { events: [event], next_sequence: 0, has_more: false }
          : { events: [], next_sequence: 0, has_more: false },
      }
    }
    return pendingUntilAbort(options)
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('auto-retry-cap-503', 'terminal-tab')
  assert.equal(stream.connectionState.value, 'failed')
  assert.equal(stream.errorMessage.value, 'capabilities HTTP 503')
  assert.equal(stream.historyReady.value, true)
  assert.deepEqual(stream.events.value, [event])
  assert.equal(capabilityCalls, 1)

  // Retry 1 after 1000ms backoff still fails with 503; history stays visible.
  t.mock.timers.tick(1_000)
  for (let i = 0; i < 6; i += 1) await nextImmediate()
  assert.equal(capabilityCalls, 2)
  assert.equal(stream.connectionState.value, 'failed')
  assert.equal(stream.historyReady.value, true)
  assert.deepEqual(stream.events.value, [event])

  // Retry 2 after 2000ms backoff succeeds and unlocks connectionState to live.
  t.mock.timers.tick(2_000)
  for (let i = 0; i < 6; i += 1) await nextImmediate()
  assert.equal(capabilityCalls, 3)
  assert.equal(stream.connectionState.value, 'live')
  assert.equal(stream.errorMessage.value, null)
  assert.deepEqual(stream.events.value, [event])
})

test('start stops automatic hydration retries after exhausting the bounded retry budget', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let capabilityCalls = 0
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) {
      capabilityCalls += 1
      return { ok: false, status: 503 }
    }
    if (url.includes('/events?')) {
      return { ok: true, json: async () => ({ events: [], next_sequence: -1, has_more: false }) }
    }
    return pendingUntilAbort(options)
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('auto-retry-budget', 'terminal-tab')
  assert.equal(capabilityCalls, 1)

  for (const delayMs of [1_000, 2_000, 4_000, 8_000, 16_000, 32_000]) {
    t.mock.timers.tick(delayMs)
    for (let i = 0; i < 6; i += 1) await nextImmediate()
  }
  assert.equal(capabilityCalls, 5, '1 initial attempt + 4 bounded retries')
  assert.equal(stream.connectionState.value, 'failed')
})

test('observation reconnect coalesces backoff and preserves unprepared history after budget exhaustion', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const event = { stream_sequence: 0, type: 'text_delta', payload: { text: 'readable without capabilities' } }
  let capabilityCalls = 0
  let holdHistory = false
  let finishHistory
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    requests.push(url)
    if (url.endsWith('/capabilities')) {
      capabilityCalls += 1
      return Response.json({}, { status: 503 })
    }
    if (url.includes('/events?')) {
      if (holdHistory) return new Promise(resolve => { finishHistory = resolve })
      const params = new URL(url, 'http://test').searchParams
      const since = params.get('direction') === 'backward' ? -1 : Number(params.get('since_sequence'))
      return Response.json({ events: since < 0 ? [event] : [], next_sequence: 0, has_more: false })
    }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('reconnect-history', 'terminal-tab')
  for (const delayMs of [1000, 2000, 4000, 8000]) {
    const before = capabilityCalls
    await stream.reconnect('reconnect-history', 'terminal-tab')
    assert.equal(capabilityCalls, before, 'inbox recovery must not reset an existing backoff chain')
    t.mock.timers.tick(delayMs)
    await nextImmediate()
  }
  assert.equal(capabilityCalls, 5)
  assert.equal(stream.capabilities.value, null)
  holdHistory = true
  const reconnecting = stream.reconnect('reconnect-history', 'terminal-tab')
  await nextImmediate()
  assert.equal(stream.connectionState.value, 'reconciling')
  assert.equal(stream.historyReady.value, true)
  assert.deepEqual(stream.events.value, [event])
  finishHistory(Response.json({}, { status: 503 }))
  await reconnecting
  assert.deepEqual(stream.events.value, [event], 'another history-read failure must not hide the transcript')
  assert.ok(!requests.some(url => url.endsWith('/retry')))
  stream.stop()
  const stoppedCalls = capabilityCalls
  t.mock.timers.tick(30000)
  await nextImmediate()
  assert.equal(capabilityCalls, stoppedCalls, 'stop retires the pending hydration retry')
})

for (const teardown of ['stop', 'unmount', 'manual retry']) {
  test(`${teardown} retires scheduled automatic hydration without a late restart`, async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    let capabilityCalls = 0
    let retryCalls = 0
    t.mock.method(globalThis, 'fetch', async url => {
      if (url.endsWith('/capabilities')) { capabilityCalls += 1; return Response.json({}, { status: 503 }) }
      if (url.endsWith('/retry')) { retryCalls += 1; return Response.json({}, { status: 503 }) }
      return Response.json({ events: [], next_sequence: -1, has_more: false })
    })
    const { stream, unmount } = mountStream()
    t.after(unmount)
    await stream.start(`retire-auto-${teardown}`, 'terminal-tab')
    if (teardown === 'manual retry') await stream.retry(`retire-auto-${teardown}`, 'terminal-tab')
    else if (teardown === 'unmount') unmount()
    else stream.stop()
    t.mock.timers.tick(30000)
    await nextImmediate()
    assert.equal(capabilityCalls, 1)
    assert.equal(retryCalls, teardown === 'manual retry' ? 1 : 0)
  })
}

test('cached capabilities populate immediately during history catch-up and refresh updates cached history snapshot', async t => {
  const { agentStreamCapabilitiesCache } = await import(await moduleUrl('utils/agentStreamCapabilitiesCache'))
  agentStreamCapabilitiesCache.clear()
  agentStreamHistoryCache.clear()

  let holdEvents = false
  let releaseEvents
  let currentModel = 'gpt-5.4'
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.includes('/capabilities')) {
      return Response.json({
        structured: true,
        metadata_cacheable: true,
        current_model: currentModel,
      })
    }
    if (url.includes('/events?')) {
      if (holdEvents) {
        return new Promise(resolve => {
          releaseEvents = () => resolve(Response.json({ events: [], next_sequence: 0, has_more: false }))
        })
      }
      return Response.json({
        events: [{ stream_sequence: 0, type: 'text_delta', payload: { text: 'hello' } }],
        next_sequence: 0,
        has_more: false,
      })
    }
    return new Promise((_resolve, reject) => {
      options.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    })
  })

  const first = mountStream(() => 'cfg-1')
  t.after(first.unmount)
  await first.stream.start('instant-caps', 'terminal-tab')
  assert.equal(first.stream.capabilities.value?.current_model, 'gpt-5.4')
  currentModel = 'gpt-5.5'
  await first.stream.refreshCapabilities()
  assert.equal(first.stream.capabilities.value?.current_model, 'gpt-5.5')
  assert.equal(
    agentStreamHistoryCache.get('/api/workspaces/tabs/instant-caps/stream')?.capabilities?.current_model,
    'gpt-5.5',
  )
  first.stream.stop()

  // Simulate LRU eviction of history snapshot while capability hint remains warm
  agentStreamHistoryCache.clear()
  holdEvents = true
  const second = mountStream(() => 'cfg-1')
  t.after(second.unmount)
  const starting = second.stream.start('instant-caps', 'terminal-tab')
  assert.equal(
    second.stream.capabilities.value?.current_model,
    'gpt-5.5',
    'warm capability hint should populate synchronously before events fetch settles',
  )
  releaseEvents()
  await starting
  second.stream.stop()
})

test('cold start issues exactly one backward tail request and paints before capabilities resolve', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const tailEvent = {
    stream_sequence: 249_900,
    type: 'text_delta',
    turn_id: 'turn-tail',
    payload: { text: 'newest tail answer' },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  }
  const eventUrls = []
  const waitPayloads = []
  let releaseCapabilities
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) {
      return new Promise(resolve => {
        releaseCapabilities = () => resolve({ ok: true, json: async () => ({ structured: true }) })
      })
    }
    if (url.includes('/events?')) {
      eventUrls.push(url)
      return {
        ok: true,
        json: async () => ({
          events: [tailEvent],
          next_sequence: 250_000,
          has_more: true,
          has_older: true,
          previous_sequence: 249_200,
        }),
      }
    }
    if (url.endsWith('/wait')) {
      waitPayloads.push(JSON.parse(options.body))
      return pendingUntilAbort(options)
    }
    throw new Error(`unexpected ${url}`)
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  const starting = stream.start('cold-tail-only', 'terminal-tab')
  await nextImmediate()

  assert.equal(eventUrls.length, 1, 'cold start must issue exactly one backward tail request even when has_more/has_older is true')
  const params = new URL(eventUrls[0], 'http://local').searchParams
  assert.equal(params.get('view'), 'conversation')
  assert.equal(params.get('direction'), 'backward')
  assert.equal(params.get('limit'), '800')
  assert.equal(params.get('compact'), 'true')
  assert.equal(params.get('persisted_only'), 'true')
  assert.equal(params.get('before_sequence'), null)
  assert.equal(params.get('since_sequence'), null)
  assert.equal(stream.historyReady.value, true, 'tail page must paint before capabilities resolve')
  assert.equal(stream.connectionState.value, 'reconciling')
  assert.equal(stream.hasOlderHistory.value, true)
  assert.deepEqual(stream.events.value, [tailEvent])

  releaseCapabilities()
  await starting
  assert.equal(stream.connectionState.value, 'live')
  assert.equal(eventUrls.length, 1)
  assert.deepEqual(waitPayloads.map(p => p.since_sequence), [250_000])
})

test('loadOlderHistory prepends in ascending order, deduplicates, recovers from one empty page, and stops at exhaustion', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: `turn-${seq}`,
    payload: { text },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  const backwardCalls = []
  const waitPayloads = []
  let releaseFirstOlder
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const params = new URL(url, 'http://local').searchParams
      if (params.get('direction') === 'backward') {
        const before = params.get('before_sequence')
        backwardCalls.push({ before, limit: params.get('limit') })
        if (before === null) {
          return {
            ok: true,
            json: async () => ({
              events: [mkEvent(100, 't100'), mkEvent(101, 't101')],
              next_sequence: 105,
              has_more: true,
              has_older: true,
              previous_sequence: 100,
            }),
          }
        }
        if (before === '100') {
          return new Promise(resolve => {
            releaseFirstOlder = () => resolve({
              ok: true,
              json: async () => ({
                // Out-of-order + duplicate sequence 100 to verify ascending sort + dedupe.
                events: [mkEvent(60, 't60'), mkEvent(50, 't50'), mkEvent(100, 'dup100')],
                next_sequence: 105,
                has_more: true,
                has_older: true,
                previous_sequence: 50,
              }),
            })
          })
        }
        if (before === '50') {
          // Empty-but-has_older page: loadOlderHistory should recover by continuing once.
          return {
            ok: true,
            json: async () => ({
              events: [],
              next_sequence: 105,
              has_more: true,
              has_older: true,
              previous_sequence: 20,
            }),
          }
        }
        if (before === '20') {
          return {
            ok: true,
            json: async () => ({
              events: [mkEvent(10, 't10')],
              next_sequence: 105,
              has_more: false,
              has_older: false,
              previous_sequence: -1,
            }),
          }
        }
      }
      return { ok: true, json: async () => ({ events: [], next_sequence: 105, has_more: false }) }
    }
    if (url.endsWith('/wait')) {
      waitPayloads.push(JSON.parse(options.body))
      return pendingUntilAbort(options)
    }
    throw new Error(`unexpected ${url}`)
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('older-pagination', 'terminal-tab')
  assert.equal(stream.hasOlderHistory.value, true)
  assert.deepEqual(stream.events.value.map(e => e.stream_sequence), [100, 101])

  // In-flight guard: a concurrent call while one is in flight is a no-op returning false.
  const firstLoad = stream.loadOlderHistory()
  await nextImmediate()
  assert.equal(await stream.loadOlderHistory(), false)
  assert.equal(backwardCalls.length, 2)
  releaseFirstOlder()
  assert.equal(await firstLoad, true)
  assert.deepEqual(stream.events.value.map(e => e.stream_sequence), [50, 60, 100, 101])
  assert.equal(stream.events.value[2].payload.text, 't100')
  assert.equal(stream.hasOlderHistory.value, true)

  // Cached snapshot preserves hasOlderHistory and oldestSequence across a warm remount.
  stream.stop()
  await stream.start('older-pagination', 'terminal-tab')
  assert.equal(stream.hasOlderHistory.value, true)
  assert.deepEqual(stream.events.value.map(e => e.stream_sequence), [50, 60, 100, 101])

  // Empty-but-has_older page at before_sequence=50 recovers once to before_sequence=20 and exhausts.
  assert.equal(await stream.loadOlderHistory(), true)
  assert.deepEqual(backwardCalls.map(c => c.before), [null, '100', '50', '20'])
  assert.ok(backwardCalls.every(c => c.limit === '800'))
  assert.deepEqual(stream.events.value.map(e => e.stream_sequence), [10, 50, 60, 100, 101])
  assert.equal(stream.hasOlderHistory.value, false)

  // Exhausted: no-op returning false without another fetch.
  assert.equal(await stream.loadOlderHistory(), false)
  assert.equal(backwardCalls.length, 4)
  assert.ok(waitPayloads.every(p => p.since_sequence === 105), 'older-page loads must never move the live cursor backwards')
})

test('stale older-page response is discarded after a tab switch', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, tabId, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: `${tabId}-${seq}`,
    payload: { text },
    session_id: 's',
    tab_id: tabId,
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  let olderSignal
  let resolveStaleOlder
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const parsed = new URL(url, 'http://local')
      const before = parsed.searchParams.get('before_sequence')
      if (url.includes('/tabs/tab-a/stream') && before === '50') {
        olderSignal = options.signal
        return new Promise(resolve => {
          resolveStaleOlder = () => resolve({
            ok: true,
            json: async () => ({
              events: [mkEvent(10, 'tab-a', 'stale-older-from-a')],
              next_sequence: 50,
              has_more: false,
              has_older: false,
              previous_sequence: -1,
            }),
          })
        })
      }
      if (url.includes('/tabs/tab-a/stream')) {
        return {
          ok: true,
          json: async () => ({
            events: [mkEvent(50, 'tab-a', 'tail-a')],
            next_sequence: 50,
            has_more: true,
            has_older: true,
            previous_sequence: 50,
          }),
        }
      }
      return {
        ok: true,
        json: async () => ({
          events: [mkEvent(5, 'tab-b', 'tail-b')],
          next_sequence: 5,
          has_more: false,
          has_older: false,
          previous_sequence: -1,
        }),
      }
    }
    return pendingUntilAbort(options)
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('tab-a', 'terminal-tab')
  const staleLoad = stream.loadOlderHistory()
  await nextImmediate()
  assert.ok(olderSignal)
  assert.equal(olderSignal.aborted, false)

  await stream.start('tab-b', 'terminal-tab')
  assert.equal(olderSignal.aborted, true, 'switching tabs must abort the in-flight older-page request')
  resolveStaleOlder()
  assert.equal(await staleLoad, false)
  assert.deepEqual(stream.events.value.map(e => e.payload.text), ['tail-b'])
  assert.deepEqual(
    agentStreamHistoryCache.get('/api/workspaces/tabs/tab-a/stream')?.events.map(e => e.payload.text),
    ['tail-a'],
  )
})

test('SSE re-open resumes from the current cursor with bounded backoff and resets on hello', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const sources = []
  class FakeEventSource {
    constructor(url) {
      this.url = url
      this.listeners = new Map()
      this.closed = false
      sources.push(this)
    }
    addEventListener(type, listener) {
      const list = this.listeners.get(type) ?? []
      list.push(listener)
      this.listeners.set(type, list)
    }
    emit(type, data) {
      for (const listener of this.listeners.get(type) ?? []) listener({ data })
    }
    close() {
      this.closed = true
    }
  }
  const previousEventSource = globalThis.EventSource
  globalThis.EventSource = FakeEventSource
  t.after(() => {
    if (previousEventSource === undefined) delete globalThis.EventSource
    else globalThis.EventSource = previousEventSource
  })

  let waitCalls = 0
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      return {
        ok: true,
        json: async () => ({
          events: [],
          next_sequence: 10,
          has_more: false,
          has_older: false,
          previous_sequence: -1,
        }),
      }
    }
    if (url.endsWith('/wait')) {
      waitCalls += 1
      if (waitCalls === 1) {
        return {
          ok: true,
          json: async () => ({
            events: [
              {
                stream_sequence: 11,
                type: 'text_delta',
                turn_id: 'turn-1',
                payload: { text: 'live-11' },
                session_id: 's',
                tab_id: 't',
                agent_type: 'codex',
                created_at: 'now',
                redacted: false,
              },
              {
                stream_sequence: 12,
                type: 'text_delta',
                turn_id: 'turn-1',
                payload: { text: 'live-12' },
                session_id: 's',
                tab_id: 't',
                agent_type: 'codex',
                created_at: 'now',
                redacted: false,
              },
            ],
            next_sequence: 12,
            has_more: false,
          }),
        }
      }
      return pendingUntilAbort(options)
    }
    throw new Error(`unexpected ${url}`)
  })

  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('sse-reopen', 'terminal-tab')
  await nextImmediate()
  assert.equal(sources.length, 1)
  assert.match(sources[0].url, /since_sequence=10$/)

  // First SSE error closes the broken EventSource while keeping the stream live.
  sources[0].emit('error', {})  
  assert.equal(sources[0].closed, true)
  assert.equal(stream.connectionState.value, 'live')

  // After 1s backoff, SSE re-opens from the current sequenceBuffer.cursor (12).
  t.mock.timers.tick(1_000)
  await nextImmediate()
  assert.equal(sources.length, 2)
  assert.match(sources[1].url, /since_sequence=12$/)

  // A second error before hello backs off to 2s.
  sources[1].emit('error', {})
  t.mock.timers.tick(1_000)
  await nextImmediate()
  assert.equal(sources.length, 2, '2s backoff must not fire at 1s')
  t.mock.timers.tick(1_000)
  await nextImmediate()
  assert.equal(sources.length, 3)

  // A greeting from a connection that dies immediately must not refresh the
  // budget, or a restarting server would be retried every second forever.
  sources[2].emit('hello', JSON.stringify({ structured: true }))
  sources[2].emit('error', {})
  t.mock.timers.tick(1_000)
  await nextImmediate()
  assert.equal(sources.length, 3, 'a flapping hello must not reset the backoff')
  t.mock.timers.tick(8_000)
  await nextImmediate()
  assert.equal(sources.length, 4, 'the third failure backs off to 8s')

  // stop() cancels any pending SSE reconnect timer.
  sources[3].emit('error', {})
  stream.stop()
  t.mock.timers.tick(30_000)
  await nextImmediate()
  assert.equal(sources.length, 4)
})



test('cold start recovers from a newest page that holds only hidden rows', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: `turn-${seq}`,
    payload: { text },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  const backwards = []
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const before = new URL(url, 'http://local').searchParams.get('before_sequence')
      backwards.push(before)
      if (before === null) {
        // A subagent-heavy tail: no conversation events, but older history exists.
        return { ok: true, json: async () => ({ events: [], next_sequence: 900, has_more: true, has_older: true, previous_sequence: 800 }) }
      }
      return { ok: true, json: async () => ({ events: [mkEvent(100, 'older answer')], next_sequence: 900, has_more: false, has_older: false, previous_sequence: -1 }) }
    }
    return pendingUntilAbort()
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('hidden-tail', 'terminal-tab')
  assert.deepEqual(backwards, [null, '800'])
  assert.deepEqual(stream.events.value.map(event => event.stream_sequence), [100])
  assert.equal(stream.historyReady.value, true)
  assert.equal(stream.hasOlderHistory.value, false)
})

test('loadOlderHistory keeps the transcript ordered when an expanded detail already owns lower sequences', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: 'turn-a',
    payload: { text },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const params = new URL(url, 'http://local').searchParams
      if (params.get('direction') === 'backward') {
        if (params.get('before_sequence') === null) {
          return {
            ok: true,
            json: async () => ({
              events: [mkEvent(50, 'tail')],
              next_sequence: 50,
              has_more: true,
              has_older: true,
              previous_sequence: 50,
              history_details: [{ turn_id: 'turn-a', first_sequence: 10, last_sequence: 40, event_count: 12 }],
            }),
          }
        }
        // Includes a sequence already owned by the expanded detail (12).
        return {
          ok: true,
          json: async () => ({
            events: [mkEvent(9, 'older'), mkEvent(12, 'duplicate of loaded detail'), mkEvent(30, 'between')],
            next_sequence: 50,
            has_more: false,
            has_older: false,
            previous_sequence: -1,
          }),
        }
      }
      // Detail read for the folded turn: covers 10..40.
      return {
        ok: true,
        json: async () => ({
          events: [mkEvent(10, 'detail-10'), mkEvent(12, 'detail-12'), mkEvent(40, 'detail-40')],
          next_sequence: 50,
          has_more: false,
          history_details: [{ turn_id: 'turn-a', first_sequence: 10, last_sequence: 40, event_count: 12 }],
        }),
      }
    }
    return pendingUntilAbort()
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('detail-then-older', 'terminal-tab')
  await stream.loadHistoryDetail('turn-a')
  const sequences = stream.events.value.map(event => event.stream_sequence)
  assert.ok(sequences.includes(12), 'detail read inserts the loaded range')
  assert.equal(await stream.loadOlderHistory(), true)
  const merged = stream.events.value.map(event => event.stream_sequence)
  assert.deepEqual(merged, [...merged].sort((a, b) => a - b), 'merged transcript stays ordered')
  assert.equal(new Set(merged).size, merged.length, 'no sequence is inserted twice')
  // The expanded detail owns 10..40, so rows inside it are not re-added; rows
  // below it (9) still arrive and the whole transcript stays ordered.
  assert.deepEqual(merged, [9, 10, 12, 40, 50])
})

test('SSE reconnect stops after the bounded attempt budget when the connection never stays up', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const sources = []
  class FakeEventSource {
    constructor(url) { this.url = url; this.listeners = new Map(); this.closed = false; sources.push(this) }
    addEventListener(type, listener) {
      const list = this.listeners.get(type) ?? []
      list.push(listener)
      this.listeners.set(type, list)
    }
    emit(type, data) { for (const listener of this.listeners.get(type) ?? []) listener({ data }) }
    close() { this.closed = true }
  }
  const previous = globalThis.EventSource
  globalThis.EventSource = FakeEventSource
  t.after(() => { if (previous === undefined) delete globalThis.EventSource; else globalThis.EventSource = previous })
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) return { ok: true, json: async () => ({ events: [], next_sequence: 5, has_more: false, has_older: false, previous_sequence: -1 }) }
    return pendingUntilAbort(options)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('sse-flap', 'terminal-tab')
  await nextImmediate()
  assert.equal(sources.length, 1)
  // Every connection greets and then closes immediately, like a restarting server.
  for (let attempt = 0; attempt < 12; attempt += 1) {
    const current = sources[sources.length - 1]
    current.emit('hello', JSON.stringify({ structured: true }))
    current.emit('error', {})
    t.mock.timers.tick(20_000)
    await nextImmediate()
  }
  assert.ok(sources.length <= 9, `reconnects stay bounded, got ${sources.length}`)
  assert.equal(stream.connectionState.value, 'live', 'long-poll keeps the surface live')
})

test('cold-start tail recovery keeps the cursor of the page that was actually scanned', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: `turn-${seq}`,
    payload: { text },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  const waitPayloads = []
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const before = new URL(url, 'http://local').searchParams.get('before_sequence')
      if (before === null) {
        // Empty newest page; the stream tail is 1000 at this read.
        return { ok: true, json: async () => ({ events: [], next_sequence: 1000, has_more: true, has_older: true, previous_sequence: 900 }) }
      }
      // The recovery read happens after live events 1001..1010 were appended, so
      // this response reports a NEWER tail than the page actually scanned.
      return { ok: true, json: async () => ({ events: [mkEvent(500, 'recovered answer')], next_sequence: 1010, has_more: false, has_older: false, previous_sequence: -1 }) }
    }
    if (url.endsWith('/wait')) {
      waitPayloads.push(JSON.parse(options.body))
      return pendingUntilAbort(options)
    }
    throw new Error(`unexpected ${url}`)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('tail-recovery-cursor', 'terminal-tab')
  await nextImmediate()
  assert.deepEqual(stream.events.value.map(event => event.stream_sequence), [500])
  assert.deepEqual(
    waitPayloads.map(payload => payload.since_sequence),
    [1000],
    'the live cursor stays on the scanned tail so appended events 1001..1010 are still delivered',
  )
})

test('older pages keep rows of interleaved turns inside an expanded detail span', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, turnId, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: turnId,
    payload: { text },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const params = new URL(url, 'http://local').searchParams
      if (params.get('direction') === 'backward') {
        if (params.get('before_sequence') === null) {
          return {
            ok: true,
            json: async () => ({
              events: [mkEvent(60, 'turn-a', 'tail-a')],
              next_sequence: 60,
              has_more: true,
              has_older: true,
              previous_sequence: 60,
              history_details: [{ turn_id: 'turn-a', first_sequence: 10, last_sequence: 40, event_count: 20 }],
            }),
          }
        }
        // Older page: turn-a rows inside its own loaded span (dropped) plus
        // rows of an interleaved turn and a turn-less row (must be kept).
        return {
          ok: true,
          json: async () => ({
            events: [
              mkEvent(12, 'turn-a', 'detail-owned-a'),
              mkEvent(20, 'turn-b', 'interleaved-b'),
              mkEvent(30, null, 'session-level notice'),
              mkEvent(35, 'turn-b', 'interleaved-b-2'),
            ],
            next_sequence: 60,
            has_more: false,
            has_older: false,
            previous_sequence: -1,
          }),
        }
      }
      // Detail read for turn-a only.
      return {
        ok: true,
        json: async () => ({
          events: [mkEvent(12, 'turn-a', 'detail-a-12'), mkEvent(40, 'turn-a', 'detail-a-40')],
          next_sequence: 60,
          has_more: false,
        }),
      }
    }
    return pendingUntilAbort()
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('interleaved-turns', 'terminal-tab')
  await stream.loadHistoryDetail('turn-a')
  assert.equal(await stream.loadOlderHistory(), true)
  const bySequence = new Map(stream.events.value.map(event => [event.stream_sequence, event]))
  assert.equal(bySequence.get(12)?.payload.text, 'detail-a-12', 'the expanded turn keeps its detail rows')
  assert.equal(bySequence.get(20)?.payload.text, 'interleaved-b', 'another turn inside the span is kept')
  assert.equal(bySequence.get(30)?.payload.text, 'session-level notice', 'a turn-less row inside the span is kept')
  assert.equal(bySequence.get(35)?.payload.text, 'interleaved-b-2', 'every interleaved row is kept')
  const sequences = stream.events.value.map(event => event.stream_sequence)
  assert.deepEqual(sequences, [...sequences].sort((a, b) => a - b))
})

test('a bounded backward page never widens a descriptor above the scanned cursor', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, turnId, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: turnId,
    payload: { text },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  const eventRequests = []
  const waitPayloads = []
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const params = new URL(url, 'http://local').searchParams
      eventRequests.push(Object.fromEntries(params))
      if (params.get('turn_id')) {
        // Detail read for the live turn: only what the client has scanned.
        return {
          ok: true,
          json: async () => ({ events: [mkEvent(700, 'live', 'detail-head')], next_sequence: 801, has_more: false }),
        }
      }
      if (params.get('before_sequence') === null) {
        return { ok: true, json: async () => ({ events: [], next_sequence: 801, has_more: true, has_older: true, previous_sequence: 800 }) }
      }
      // Recovery read: the stream grew to 803 after the tail read, so the
      // server's descriptor for the still-running turn reaches past the cursor.
      return {
        ok: true,
        json: async () => ({
          events: [mkEvent(500, 'older', 'older answer')],
          next_sequence: 803,
          has_more: false,
          has_older: false,
          previous_sequence: -1,
          history_details: [{ turn_id: 'live', first_sequence: 700, last_sequence: 803, event_count: 20 }],
        }),
      }
    }
    if (url.endsWith('/wait')) {
      waitPayloads.push(JSON.parse(options.body))
      if (waitPayloads.length === 1) {
        return { ok: true, json: async () => ({ events: [mkEvent(802, 'live', 'live-802'), mkEvent(803, 'live', 'live-803')], next_sequence: 803, has_more: false }) }
      }
      return pendingUntilAbort(options)
    }
    throw new Error(`unexpected ${url}`)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('bounded-descriptor', 'terminal-tab')
  await nextImmediate()
  assert.equal(stream.historyDetails.value.live.descriptor.last_sequence, 801, 'the descriptor stops at the scanned cursor')

  await stream.loadHistoryDetail('live')
  const detail = eventRequests.find(request => request.turn_id === 'live')
  assert.equal(detail.through_sequence, '801', 'the detail read must not fetch unscanned sequences')
  const sequences = stream.events.value.map(event => event.stream_sequence)
  assert.deepEqual(sequences, [...new Set(sequences)], 'no sequence is present twice after live delivery')
  assert.equal(waitPayloads[0].since_sequence, 801, 'live delivery starts at the scanned tail, not the recovery page tail')
  assert.ok(waitPayloads.every(payload => payload.since_sequence >= 801))
})

test('loadOlderHistory keeps an already loaded live turn detail loaded', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, turnId, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: turnId,
    payload: { text },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const params = new URL(url, 'http://local').searchParams
      if (params.get('turn_id')) {
        return {
          ok: true,
          json: async () => ({ events: [mkEvent(40, 'live', 'detail-40')], next_sequence: 60, has_more: false }),
        }
      }
      if (params.get('direction') === 'backward') {
        if (params.get('before_sequence') === null) {
          return {
            ok: true,
            json: async () => ({
              events: [mkEvent(60, 'live', 'live-tail')],
              next_sequence: 60,
              has_more: true,
              has_older: true,
              previous_sequence: 60,
              history_details: [{ turn_id: 'live', first_sequence: 40, last_sequence: 60, event_count: 6 }],
            }),
          }
        }
        // Bounded page whose descriptor for the same turn grew to the new tail.
        return {
          ok: true,
          json: async () => ({
            events: [mkEvent(20, 'older', 'older-20')],
            next_sequence: 62,
            has_more: false,
            has_older: false,
            previous_sequence: -1,
            history_details: [{ turn_id: 'live', first_sequence: 40, last_sequence: 62, event_count: 8 }],
          }),
        }
      }
      return { ok: true, json: async () => ({ events: [], next_sequence: 62, has_more: false }) }
    }
    return pendingUntilAbort()
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('keep-loaded-detail', 'terminal-tab')
  await stream.loadHistoryDetail('live')
  assert.equal(stream.historyDetails.value.live.status, 'loaded')
  assert.equal(await stream.loadOlderHistory(), true)
  assert.equal(
    stream.historyDetails.value.live.status,
    'loaded',
    'an older page must not retire a loaded detail back to a lazy fold',
  )
  assert.equal(stream.historyDetails.value.live.descriptor.last_sequence, 60, 'its range never grows past the scanned cursor')
  assert.ok(stream.historyDetails.value.live.descriptor.first_sequence <= 40)
})

test('an older page does not wedge an in-flight detail load for a turn it touches', async t => {
  agentStreamHistoryCache.clear()
  t.after(() => agentStreamHistoryCache.clear())
  const mkEvent = (seq, turnId, text) => ({
    stream_sequence: seq,
    type: 'text_delta',
    turn_id: turnId,
    payload: { text },
    session_id: 's',
    tab_id: 't',
    agent_type: 'codex',
    created_at: '2026-01-01T00:00:00Z',
    redacted: false,
  })
  let releaseDetail
  const waitPayloads = []
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    if (url.endsWith('/capabilities')) return { ok: true, json: async () => ({ structured: true }) }
    if (url.includes('/events?')) {
      const params = new URL(url, 'http://local').searchParams
      if (params.get('turn_id')) {
        return new Promise(resolve => {
          releaseDetail = () => resolve({
            ok: true,
            json: async () => ({ events: [mkEvent(50, 'live', 'detail-50')], next_sequence: 60, has_more: false }),
          })
        })
      }
      if (params.get('direction') === 'backward') {
        if (params.get('before_sequence') === null) {
          return {
            ok: true,
            json: async () => ({
              events: [mkEvent(60, 'live', 'live-tail')],
              next_sequence: 60,
              has_more: true,
              has_older: true,
              previous_sequence: 60,
              history_details: [{ turn_id: 'live', first_sequence: 40, last_sequence: 60, event_count: 6 }],
            }),
          }
        }
        // The older page reaches rows of the same turn below the detail's range
        // and reports the stream tail at its own read time.
        return {
          ok: true,
          json: async () => ({
            events: [mkEvent(10, 'live', 'older-10')],
            next_sequence: 61,
            has_more: false,
            has_older: false,
            previous_sequence: -1,
            history_details: [{ turn_id: 'live', first_sequence: 10, last_sequence: 61, event_count: 9 }],
          }),
        }
      }
      return { ok: true, json: async () => ({ events: [], next_sequence: 61, has_more: false }) }
    }
    if (url.endsWith('/wait')) {
      waitPayloads.push(JSON.parse(options.body))
      return pendingUntilAbort(options)
    }
    throw new Error(`unexpected ${url}`)
  })
  const { stream, unmount } = mountStream()
  t.after(unmount)
  await stream.start('in-flight-detail', 'terminal-tab')
  await nextImmediate()
  assert.equal(stream.historyDetails.value.live.descriptor.first_sequence, 40)

  const detail = stream.loadHistoryDetail('live')
  await nextImmediate()
  assert.equal(stream.historyDetails.value.live.status, 'loading')
  // A live batch advances the cursor, then an older page touches the same turn.
  assert.equal(await stream.loadOlderHistory(), true)
  assert.ok(waitPayloads.length >= 1)

  releaseDetail()
  await detail
  assert.equal(
    stream.historyDetails.value.live.status,
    'loaded',
    'the in-flight detail must complete instead of being wedged at loading',
  )
  assert.deepEqual(
    stream.events.value.filter(event => event.turn_id === 'live' && event.stream_sequence === 50).map(event => event.payload.text),
    ['detail-50'],
  )
  assert.equal(stream.historyDetails.value.live.descriptor.first_sequence, 40, 'a known turn keeps the range the pane already holds')
})
