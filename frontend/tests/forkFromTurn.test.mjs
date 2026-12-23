import assert from 'node:assert/strict'
import test from 'node:test'
import { createPinia, setActivePinia } from 'pinia'
import { useTerminalStore } from './terminalStoreTestHarness.mjs'

// ── Browser globals the store touches ───────────────────────────────────────
// Use Reflect.apply wrappers that read globalThis at call time so that
// mock.timers (which swaps globalThis.setTimeout) is honored when enabled.
if (!globalThis.window) {
  globalThis.window = {
    setTimeout: (...args) => Reflect.apply(globalThis.setTimeout, globalThis, args),
    clearTimeout: (...args) => Reflect.apply(globalThis.clearTimeout, globalThis, args),
    setInterval: (...args) => Reflect.apply(globalThis.setInterval, globalThis, args),
    clearInterval: (...args) => Reflect.apply(globalThis.clearInterval, globalThis, args),
  }
}
if (!globalThis.localStorage) {
  globalThis.localStorage = {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
  }
}

// ── Helpers ─────────────────────────────────────────────────────────────────
function makeTab(id, name) {
  return {
    id,
    name,
    shell: 'bash',
    agent_type: 'claude',
    session_kind: 'chat',
    port: 0,
    created_at: new Date().toISOString(),
    is_active: false,
  }
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function freshStore() {
  setActivePinia(createPinia())
  return useTerminalStore()
}

// Seed a 1x1 layout with the source tab in the active pane.
function seedSinglePane(store, sourceTab, otherTab) {
  store.tabs.push(sourceTab)
  if (otherTab) store.tabs.push(otherTab)
  store.initializePanes()
  store.assignTabToPane(sourceTab.id)
}

// ── Fix 1: fork must not override the user's tab switch ─────────────────────

test('fork resolving after a tab switch does not override the switch', async () => {
  const store = freshStore()
  const tabA = makeTab('tab-a', 'A')
  const tabB = makeTab('tab-b', 'B')
  seedSinglePane(store, tabA, tabB)

  const forkData = makeTab('fork-1', 'Fork of A')
  const forkDeferred = deferred()
  globalThis.fetch = (url, opts) => {
    assert.ok(url.includes('/tabs/tab-a/fork'), 'fork endpoint hit')
    assert.equal(opts.method, 'POST')
    return forkDeferred.promise.then(() => ({
      ok: true,
      json: async () => forkData,
    }))
  }

  // Kick off the fork, then switch to B before it resolves.
  const forkPromise = store.forkTab(tabA.id, 0)
  store.setActiveTab(tabB.id)
  assert.equal(store.activeTabId, tabB.id)

  forkDeferred.resolve()
  const result = await forkPromise

  assert.equal(result.id, 'fork-1')
  assert.ok(store.tabs.some(t => t.id === 'fork-1'), 'fork tab is added regardless')
  assert.deepEqual(
    store.tabs.map(tab => tab.id),
    ['fork-1', 'tab-a', 'tab-b'],
    'fork is prepended without reordering existing sessions',
  )
  assert.equal(
    store.activeTabId,
    tabB.id,
    'user switch is preserved — not yanked to the fork',
  )
  assert.ok(
    store.notifications.some(
      n => n.type === 'success' && n.message.includes('Fork created'),
    ),
    'non-intrusive success notification shown',
  )
})

test('fork resolving while still on the source tab auto-switches to the fork', async () => {
  const store = freshStore()
  const tabA = makeTab('tab-a', 'A')
  seedSinglePane(store, tabA)

  const forkData = makeTab('fork-1', 'Fork of A')
  const forkDeferred = deferred()
  globalThis.fetch = () =>
    forkDeferred.promise.then(() => ({ ok: true, json: async () => forkData }))

  // No switch — the user stays on A.
  const forkPromise = store.forkTab(tabA.id, 0)
  forkDeferred.resolve()
  await forkPromise

  assert.deepEqual(store.tabs.map(tab => tab.id), ['fork-1', 'tab-a'])
  assert.equal(store.activeTabId, 'fork-1', 'auto-switched to the fork')
  const pane = store.panes.find(p => p.id === store.activePaneId)
  assert.equal(pane.tabId, 'fork-1', 'fork assigned to the active pane')
})

// ── Fix 2: fork fetch timeout ───────────────────────────────────────────────

test('fork fetch that hangs times out, resets forkingOrdinal, and shows an error', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })

  const store = freshStore()
  const tabA = makeTab('tab-a', 'A')
  seedSinglePane(store, tabA)

  // Hanging fetch that only settles (rejects) when the abort signal fires.
  globalThis.fetch = (url, opts) =>
    new Promise((resolve, reject) => {
      opts.signal.addEventListener('abort', () => {
        const err = new Error('The operation was aborted')
        err.name = 'AbortError'
        reject(err)
      })
    })

  // Mirror StructuredPane.forkFromTurn's forkingOrdinal bookkeeping so we can
  // assert the fork buttons get re-enabled.
  let forkingOrdinal = null
  const forkFromTurn = async ordinal => {
    if (forkingOrdinal !== null) return
    forkingOrdinal = ordinal
    try {
      await store.forkTab(tabA.id, ordinal)
    } finally {
      forkingOrdinal = null
    }
  }

  const p = forkFromTurn(0)
  assert.equal(forkingOrdinal, 0, 'forkingOrdinal set while in flight')

  // Fast-forward past the 30s fork timeout.
  t.mock.timers.tick(30000)
  await p

  assert.equal(forkingOrdinal, null, 'forkingOrdinal reset after timeout')
  assert.equal(store.isLoading, false, 'isLoading reset')
  assert.ok(
    store.notifications.some(
      n => n.type === 'error' && n.message.includes('timed out'),
    ),
    'timeout error shown',
  )
  assert.ok(
    !store.tabs.some(tab => tab.name === 'Fork of A'),
    'no fork tab created on timeout',
  )
})

// ── Fix 3: one logical fork, one physical session ──────────────────────────
// A fork is slow (fresh tab + copied store + provider seed), so one click can
// be delivered twice: a double click, or a pane that lost its local lock to a
// KeepAlive eviction and started a second request. The store now owns mutual
// exclusion, and the Hub replays a repeated ``request_id``.

function forkFetchRecorder(responses) {
  const calls = []
  globalThis.fetch = (url, opts) => {
    assert.ok(url.includes('/fork'), 'only the fork endpoint is called')
    calls.push({ url, body: JSON.parse(opts.body), signal: opts.signal })
    const next = responses[calls.length - 1]
    return Promise.resolve(next).then(() => ({ ok: true, json: async () => ({
      ...makeTab(`fork-${calls.length}`, 'Fork of A'),
      ...(typeof next?.tab === 'object' ? next.tab : {}),
    }) }))
  }
  return calls
}

test('two deliveries of the same fork point send exactly one request', async () => {
  const store = freshStore()
  const tabA = makeTab('tab-a', 'A')
  seedSinglePane(store, tabA)

  const forkDeferred = deferred()
  const calls = []
  globalThis.fetch = (url, opts) => {
    calls.push(JSON.parse(opts.body))
    return forkDeferred.promise.then(() => ({
      ok: true,
      json: async () => makeTab('fork-1', 'Fork of A'),
    }))
  }

  // Two calls in the same tick = a double click, or a remounted pane retrying.
  const first = store.forkTab(tabA.id, 0)
  const second = store.forkTab(tabA.id, 0)
  assert.equal(calls.length, 1, 'the duplicate delivery joins the in-flight fork')
  assert.equal(store.isForkInFlight(tabA.id), true, 'store reports the fork as in flight')

  forkDeferred.resolve()
  const [a, b] = await Promise.all([first, second])

  assert.equal(calls.length, 1, 'still one POST after both callers settle')
  assert.equal(a.id, 'fork-1')
  assert.equal(b.id, 'fork-1', 'both callers share the same created tab')
  assert.deepEqual(store.tabs.map(tab => tab.id), ['fork-1', 'tab-a'])
  assert.equal(store.isForkInFlight(tabA.id), false, 'in-flight state released')
})

test('the fork request carries an idempotency key and the named turn', async () => {
  const store = freshStore()
  const tabA = makeTab('tab-a', 'A')
  seedSinglePane(store, tabA)
  const calls = forkFetchRecorder([{ tab: { id: 'fork-1' } }])

  await store.forkTab(tabA.id, 7, 'turn-x')

  assert.equal(calls.length, 1)
  assert.equal(calls[0].body.ordinal, 7)
  assert.equal(calls[0].body.turn_id, 'turn-x')
  assert.match(calls[0].body.request_id, /^[A-Za-z0-9_-]{6,}$/, 'request_id is a stable token')
})

test('a retried fork replays its request id instead of creating a second tab', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })

  const store = freshStore()
  const tabA = makeTab('tab-a', 'A')
  seedSinglePane(store, tabA)
  const bodies = []
  let attempt = 0
  globalThis.fetch = (url, opts) => {
    bodies.push(JSON.parse(opts.body))
    attempt += 1
    if (attempt === 1) {
      // The first attempt hangs past the client's own 30s bound.
      return new Promise((resolve, reject) => {
        opts.signal.addEventListener('abort', () => {
          const err = new Error('The operation was aborted')
          err.name = 'AbortError'
          reject(err)
        })
      })
    }
    return Promise.resolve({ ok: true, json: async () => makeTab('fork-1', 'Fork of A') })
  }

  const first = store.forkTab(tabA.id, 2, 'turn-c')
  assert.equal(bodies.length, 1)
  t.mock.timers.tick(30000)
  await first
  assert.equal(store.isForkInFlight(tabA.id), false, 'timeout releases the in-flight lock')

  // The Hub may still have finished the fork the client stopped waiting for.
  await store.forkTab(tabA.id, 2, 'turn-c')

  assert.equal(bodies.length, 2, 'the retry is a second request, not a joined one')
  assert.equal(
    bodies[1].request_id,
    bodies[0].request_id,
    'the retry reuses the key so the Hub replays the tab it already built',
  )
})

test('a fork confirmed by the Hub is not replayed by the next click', async () => {
  const store = freshStore()
  const tabA = makeTab('tab-a', 'A')
  seedSinglePane(store, tabA)
  const calls = forkFetchRecorder([{ tab: { id: 'fork-1' } }, { tab: { id: 'fork-2' } }])

  await store.forkTab(tabA.id, 1)
  await store.forkTab(tabA.id, 1)

  assert.equal(calls.length, 2, 'an intentional second fork still creates a second tab')
  assert.notEqual(
    calls[1].body.request_id,
    calls[0].body.request_id,
    'a confirmed fork consumed its key, so the next fork is a new action',
  )
})

test('a fork that a background tab refresh already listed keeps one row', async () => {
  const store = freshStore()
  const tabA = makeTab('tab-a', 'A')
  seedSinglePane(store, tabA)

  // A poll-started GET /api/tabs resolved first and already contains the
  // session the Hub just created; the fork response lands right after it.
  store.tabs.unshift(makeTab('fork-1', 'Fork of A'))
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => makeTab('fork-1', 'Fork of A'),
  })

  await store.forkTab(tabA.id, 0)

  const rows = store.tabs.filter(tab => tab.id === 'fork-1')
  assert.equal(rows.length, 1, 'the same tab id is listed once')
  assert.equal(store.tabs.filter(tab => tab.id === 'tab-a').length, 1)
})
