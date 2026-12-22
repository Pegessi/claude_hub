import assert from 'node:assert/strict'
import test from 'node:test'
import { createPinia, setActivePinia } from 'pinia'
import { chatGroupsModuleUrl as groupsUrl, useTerminalStore } from './terminalStoreTestHarness.mjs'

function setup(t, initial = {}) {
  const storage = new Map(Object.entries(initial))
  t.mock.method(globalThis, 'fetch', async () => ({ ok: true, json: async () => ({}) }))
  const originalStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  } })
  Object.defineProperty(globalThis, 'window', { configurable: true, value: { setTimeout: () => 0 } })
  t.after(() => {
    if (originalStorage) Object.defineProperty(globalThis, 'localStorage', originalStorage)
    else delete globalThis.localStorage
    if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
    else delete globalThis.window
  })
  setActivePinia(createPinia())
  const store = useTerminalStore()
  store.tabs = [
    { id: 'a', cwd: '/repo', session_kind: 'chat' },
    { id: 'terminal', session_kind: 'terminal' },
    { id: 'b', cwd: '/repo', session_kind: 'chat' },
    { id: 'managed', workspace_id: 'ws', session_kind: 'chat' },
  ]
  return { store, storage }
}

function deferred() {
  let resolve
  const promise = new Promise(res => { resolve = res })
  return { promise, resolve }
}

test('stale tab snapshot cannot erase a locally created protected Chat', async t => {
  const { store } = setup(t)
  store.initializePanes()
  const oldSnapshot = [...store.tabs]
  const stale = deferred()
  const created = { id: 'created-during-fetch', cwd: '/repo', session_kind: 'chat' }
  let tabGets = 0
  globalThis.fetch.mock.mockImplementation(async (url, request) => {
    if (url === '/api/tabs' && !request) {
      tabGets += 1
      return stale.promise
    }
    if (url === '/api/tabs' && request?.method === 'POST') {
      return { ok: true, json: async () => created }
    }
    throw new Error(`unexpected request: ${url}`)
  })

  const loading = store.fetchTabs()
  while (tabGets === 0) await Promise.resolve()
  await store.createTab({ name: 'created', cwd: '/repo' })
  const paneId = store.panes.find(pane => pane.tabId === created.id)?.id
  assert.ok(paneId)
  store.getQueuedChatState(paneId, created.id).drafts.push({
    message: 'protected local draft',
    attachments: [],
  })
  stale.resolve({ ok: true, json: async () => oldSnapshot })
  await loading

  assert.equal(store.tabs.some(tab => tab.id === created.id), true)
  assert.equal(store.panes.some(pane => pane.tabId === created.id), true)
  assert.equal(store.protectedQueuedChatIds(paneId).includes(created.id), true)
})

test('forced tab fetch supersedes stale fetch without stale finally clearing it', async t => {
  const { store } = setup(t)
  const stale = deferred()
  const fresh = deferred()
  const freshTabs = [{ id: 'fresh', cwd: '/fresh', session_kind: 'chat' }]
  let tabGets = 0
  globalThis.fetch.mock.mockImplementation(async url => {
    if (url === '/api/tabs') {
      tabGets += 1
      return tabGets === 1 ? stale.promise : fresh.promise
    }
    if (url === '/api/tabs/sidebar-preferences/migrate-browser-pins') {
      return { ok: true, json: async () => ({ pinned_tab_ids: [] }) }
    }
    throw new Error(`unexpected request: ${url}`)
  })

  const requestA = store.fetchTabs()
  while (tabGets < 1) await Promise.resolve()
  const requestB = store.fetchTabs({ force: true })
  while (tabGets < 2) await Promise.resolve()
  stale.resolve({ ok: true, json: async () => [{ id: 'stale', session_kind: 'chat' }] })
  await requestA
  const coalescedWithB = store.fetchTabs()
  await Promise.resolve()
  assert.equal(tabGets, 2, 'stale A finally must not clear forced B ownership')

  fresh.resolve({ ok: true, json: async () => freshTabs })
  await Promise.all([requestB, coalescedWithB])
  assert.deepEqual(store.tabs.map(tab => tab.id), ['fresh'])
})

test('full tab snapshots remove stale managed state from panes and queued activation', async t => {
  const { store } = setup(t)
  store.initializePanes()
  const paneId = store.panes[0].id
  store.assignTabToPane('a', paneId)
  store.setActiveTab('a')
  store.getQueuedChatState(paneId, 'a').drafts.push({ message: 'stale', attachments: [] })
  store.requestQueuedChatActivation(paneId, 'a')
  assert.equal(store.queuedChatActivationOwner?.tabId, 'a')
  const nextTabs = store.tabs.filter(tab => tab.id !== 'a')

  globalThis.fetch.mock.mockImplementation(async url => {
    if (url === '/api/tabs') return { ok: true, json: async () => nextTabs }
    if (url === '/api/tabs/sidebar-preferences/migrate-browser-pins') {
      return { ok: true, json: async () => ({ pinned_tab_ids: [] }) }
    }
    throw new Error(`unexpected request: ${url}`)
  })

  await store.fetchTabs()

  assert.equal(store.tabs.some(tab => tab.id === 'a'), false)
  assert.equal(store.panes.some(pane => pane.tabId === 'a'), false)
  assert.notEqual(store.activeTabId, 'a')
  assert.equal(store.queuedChatActivationOwner, null)
  assert.equal(store.protectedQueuedChatIds(paneId).includes('a'), false)
  assert.equal(store.observedQueuedChatIds(paneId).includes('a'), false)
})

for (const navigation of ['none', 'before snapshot', 'after snapshot']) {
  test(`tab replacement respects navigation ${navigation}`, async t => {
    const { store } = setup(t)
    store.initializePanes()
    store.setActiveTab('a')
    const snapshot = deferred()
    const preferences = deferred()
    const applyingPreferences = deferred()
    const replacement = { id: 'replacement', cwd: '/repo', session_kind: 'chat' }
    const nextTabs = [...store.tabs.filter(tab => tab.id !== 'a'), replacement]
    globalThis.fetch.mock.mockImplementation(async url => {
      if (url === '/api/tabs') return snapshot.promise
      if (url === '/api/tabs/sidebar-preferences/migrate-browser-pins') {
        applyingPreferences.resolve()
        return preferences.promise
      }
      if (url.endsWith('/view')) return { ok: true, json: async () => ({}) }
      throw new Error(`unexpected request: ${url}`)
    })

    const loading = store.fetchTabs({
      force: true,
      activeTabReplacement: { from: 'a', to: replacement.id },
    })
    if (navigation === 'before snapshot') store.setActiveTab('b')
    snapshot.resolve({ ok: true, json: async () => nextTabs })
    await applyingPreferences.promise
    if (navigation === 'after snapshot') store.setActiveTab('b')
    preferences.resolve({ ok: true, json: async () => ({ pinned_tab_ids: [] }) })
    await loading

    const expected = navigation === 'none' ? replacement.id : 'b'
    assert.equal(store.activeTabId, expected)
    assert.equal(store.panes.find(pane => pane.id === store.activePaneId)?.tabId, expected)
  })
}

test('tab replacement leaves a later selected empty pane empty', async t => {
  const { store } = setup(t)
  store.setLayout('1x2')
  store.setActiveTab('a')
  const emptyPane = store.panes[1]
  const snapshot = deferred()
  const nextTabs = [...store.tabs.filter(tab => tab.id !== 'a'), { id: 'replacement', session_kind: 'chat' }]
  globalThis.fetch.mock.mockImplementation(async url => url === '/api/tabs'
    ? snapshot.promise
    : { ok: true, json: async () => ({ pinned_tab_ids: [] }) })

  const loading = store.fetchTabs({ force: true, activeTabReplacement: { from: 'a', to: 'replacement' } })
  store.setActivePane(emptyPane.id)
  assert.equal(store.activeTabId, 'a', 'empty panes retain the previous global tab id')
  snapshot.resolve({ ok: true, json: async () => nextTabs })
  await loading

  assert.equal(store.activePaneId, emptyPane.id)
  assert.equal(store.panes[1].tabId, null)
})

test('superseded replacement fetch cannot navigate after a newer snapshot', async t => {
  const { store } = setup(t)
  store.initializePanes()
  store.setActiveTab('a')
  const stale = deferred()
  const fresh = deferred()
  const replacement = { id: 'replacement', session_kind: 'chat' }
  const nextTabs = [...store.tabs.filter(tab => tab.id !== 'a'), replacement]
  let tabGets = 0
  globalThis.fetch.mock.mockImplementation(async url => {
    if (url === '/api/tabs') return ++tabGets === 1 ? stale.promise : fresh.promise
    return { ok: true, json: async () => ({ pinned_tab_ids: [] }) }
  })

  const replacing = store.fetchTabs({ force: true, activeTabReplacement: { from: 'a', to: replacement.id } })
  const newer = store.fetchTabs({ force: true })
  fresh.resolve({ ok: true, json: async () => nextTabs })
  await newer
  store.setActiveTab('b')
  stale.resolve({ ok: true, json: async () => nextTabs })
  await replacing

  assert.equal(store.activeTabId, 'b')
  assert.equal(store.panes.find(pane => pane.id === store.activePaneId)?.tabId, 'b')
})

test('tab replacement never selects a target absent from the returned snapshot', async t => {
  const { store } = setup(t)
  store.initializePanes()
  store.setActiveTab('a')
  const nextTabs = store.tabs.filter(tab => tab.id !== 'a')
  globalThis.fetch.mock.mockImplementation(async url => ({
    ok: true,
    json: async () => url === '/api/tabs' ? nextTabs : { pinned_tab_ids: [] },
  }))

  await store.fetchTabs({ force: true, activeTabReplacement: { from: 'a', to: 'missing' } })

  assert.notEqual(store.activeTabId, 'missing')
  assert.ok(store.tabs.some(tab => tab.id === store.activeTabId))
})

test('pin and unpin use server preferences and ignore other session surfaces', async t => {
  const { store, storage } = setup(t)
  globalThis.fetch.mock.mockImplementation(async (url, request) => {
    if (url === '/api/tabs/sidebar-preferences/pins/a') {
      const { pinned } = JSON.parse(request.body)
      return { ok: true, json: async () => ({ pinned_tab_ids: pinned ? ['a'] : [] }) }
    }
    throw new Error(`unexpected request: ${url}`)
  })

  assert.equal(await store.setChatPinned('a', true), true)
  assert.equal(await store.setChatPinned('terminal', true), false)
  assert.equal(await store.setChatPinned('managed', true), false)
  assert.equal(store.pinnedChatIds.has('a'), true)
  assert.equal(storage.has('claude_hub_pinned_chat_ids'), false)
  assert.equal(globalThis.fetch.mock.calls.length, 1)

  setActivePinia(createPinia())
  const reloaded = useTerminalStore()
  reloaded.tabs = store.tabs
  assert.equal(reloaded.pinnedChatIds.has('a'), false)
  assert.equal(await reloaded.setChatPinned('a', false), true)
  assert.equal(reloaded.pinnedChatIds.has('a'), false)
})

test('fetching tabs migrates legacy browser pins once and reloads server state', async t => {
  const { store, storage } = setup(t, {
    claude_hub_pinned_chat_ids: JSON.stringify(['a', '', 'a']),
  })
  const serverTabs = [...store.tabs]
  globalThis.fetch.mock.mockImplementation(async (url, request) => {
    if (url === '/api/tabs') return { ok: true, json: async () => serverTabs }
    if (url === '/api/tabs/sidebar-preferences/migrate-browser-pins') {
      assert.deepEqual(JSON.parse(request.body), { pinned_tab_ids: ['a'] })
      return { ok: true, json: async () => ({ pinned_tab_ids: ['a'] }) }
    }
    if (url === '/api/tabs/sidebar-preferences') {
      return { ok: true, json: async () => ({ pinned_tab_ids: ['b'] }) }
    }
    throw new Error(`unexpected request: ${url}`)
  })

  await store.fetchTabs()
  assert.deepEqual([...store.pinnedChatIds], ['a'])
  assert.equal(storage.has('claude_hub_pinned_chat_ids'), false)

  await store.fetchTabs({ force: true })
  assert.deepEqual([...store.pinnedChatIds], ['b'])
  assert.equal(
    globalThis.fetch.mock.calls.filter(
      call => call.arguments[0] === '/api/tabs/sidebar-preferences/migrate-browser-pins',
    ).length,
    1,
  )
})

test('first fetch records an empty legacy migration before stale browsers can revive pins', async t => {
  const { store, storage } = setup(t)
  const requestOrder = []
  globalThis.fetch.mock.mockImplementation(async (url, request) => {
    requestOrder.push(url)
    if (url === '/api/tabs') return { ok: true, json: async () => [...store.tabs] }
    if (url === '/api/tabs/sidebar-preferences/migrate-browser-pins') {
      assert.deepEqual(JSON.parse(request.body), { pinned_tab_ids: [] })
      return { ok: true, json: async () => ({ pinned_tab_ids: [] }) }
    }
    if (url === '/api/tabs/sidebar-preferences') {
      return { ok: true, json: async () => ({ pinned_tab_ids: [] }) }
    }
    throw new Error(`unexpected request: ${url}`)
  })

  await store.fetchTabs()
  await store.fetchTabs({ force: true })

  assert.deepEqual(requestOrder, [
    '/api/tabs',
    '/api/tabs/sidebar-preferences/migrate-browser-pins',
    '/api/tabs',
    '/api/tabs/sidebar-preferences',
  ])
  assert.equal(storage.has('claude_hub_pinned_chat_ids'), false)
})

test('pin mutation waits for an in-flight legacy migration', async t => {
  const { store } = setup(t, {
    claude_hub_pinned_chat_ids: JSON.stringify(['b']),
  })
  let finishMigration
  const requestOrder = []
  globalThis.fetch.mock.mockImplementation(async (url, request) => {
    requestOrder.push(url)
    if (url === '/api/tabs') return { ok: true, json: async () => [...store.tabs] }
    if (url === '/api/tabs/sidebar-preferences/migrate-browser-pins') {
      await new Promise(resolve => { finishMigration = resolve })
      return { ok: true, json: async () => ({ pinned_tab_ids: ['b'] }) }
    }
    if (url === '/api/tabs/sidebar-preferences/pins/a') {
      assert.deepEqual(JSON.parse(request.body), { pinned: true })
      return { ok: true, json: async () => ({ pinned_tab_ids: ['b', 'a'] }) }
    }
    throw new Error(`unexpected request: ${url}`)
  })

  const loading = store.fetchTabs()
  while (!finishMigration) await Promise.resolve()
  const pinning = store.setChatPinned('a', true)
  await Promise.resolve()
  assert.deepEqual(requestOrder, [
    '/api/tabs',
    '/api/tabs/sidebar-preferences/migrate-browser-pins',
  ])

  finishMigration()
  await Promise.all([loading, pinning])
  assert.deepEqual(requestOrder, [
    '/api/tabs',
    '/api/tabs/sidebar-preferences/migrate-browser-pins',
    '/api/tabs/sidebar-preferences/pins/a',
  ])
  assert.deepEqual([...store.pinnedChatIds], ['b', 'a'])
})

test('newly created and duplicated sessions are prepended without reordering existing sessions', async t => {
  const { store } = setup(t)
  const responses = [
    { id: 'new', cwd: '/repo', session_kind: 'chat' },
    { id: 'duplicate', cwd: '/repo', session_kind: 'chat' },
  ]
  globalThis.fetch.mock.mockImplementation(async () => ({
    ok: true,
    json: async () => responses.shift(),
  }))

  await store.createTab({ name: 'New session' })
  assert.deepEqual(store.tabs.map(tab => tab.id), ['new', 'a', 'terminal', 'b', 'managed'])

  await store.duplicateTab('a')
  assert.deepEqual(
    store.tabs.map(tab => tab.id),
    ['duplicate', 'new', 'a', 'terminal', 'b', 'managed'],
  )
})

test('a rejected duplicate shows the server reason and keeps the session list', async t => {
  const { store } = setup(t)
  globalThis.fetch.mock.mockImplementation(async () => ({
    ok: false,
    status: 429,
    json: async () => ({ detail: 'live tab limit reached (200); archive or delete a session to create more' }),
  }))

  assert.equal(await store.duplicateTab('a'), undefined)
  assert.deepEqual(store.tabs.map(tab => tab.id), ['a', 'terminal', 'b', 'managed'])
  assert.equal(
    store.notifications.at(-1)?.message,
    'Failed to duplicate tab: live tab limit reached (200); archive or delete a session to create more',
  )

  globalThis.fetch.mock.mockImplementation(async () => ({
    ok: false,
    status: 502,
    json: async () => { throw new SyntaxError('Unexpected token <') },
  }))
  await store.duplicateTab('a')
  assert.equal(store.notifications.at(-1)?.message, 'Failed to duplicate tab')
})

test('deleting a session reports success and clears its pinned preference', async t => {
  const { store } = setup(t)
  store.pinnedChatIds = new Set(['a'])
  store.activeTabId = 'a'

  const deleted = await store.deleteTab('a')

  assert.equal(deleted, true)
  assert.deepEqual(store.tabs.map(tab => tab.id), ['terminal', 'b', 'managed'])
  assert.equal(store.activeTabId, 'terminal')
  assert.equal(store.pinnedChatIds.has('a'), false)
})

test('failed deletion reports failure and preserves session state', async t => {
  const { store } = setup(t)
  store.pinnedChatIds = new Set(['a'])
  globalThis.fetch.mock.mockImplementation(async () => ({ ok: false }))

  const deleted = await store.deleteTab('a')

  assert.equal(deleted, false)
  assert.ok(store.tabs.some(tab => tab.id === 'a'))
  assert.equal(store.pinnedChatIds.has('a'), true)
})

test('ID-based reorder keeps managed and terminal rows and saves the complete order', async t => {
  const { store } = setup(t)
  store.activeTabId = 'b'
  store.reorderTabById('b', 'a', 'before')
  await store.saveTabOrder()
  assert.deepEqual(store.tabs.map(tab => tab.id), ['b', 'a', 'terminal', 'managed'])
  assert.equal(store.activeTabId, 'b')
  const [url, request] = globalThis.fetch.mock.calls[0].arguments
  assert.equal(url, '/api/tabs/order')
  assert.equal(request.method, 'PUT')
  assert.deepEqual(JSON.parse(request.body), { tab_ids: ['b', 'a', 'terminal', 'managed'] })
  assert.deepEqual(store.chatTabsByCwd[0].tabs.map(tab => tab.id), ['b', 'a'])
})

test('rapid reorder writes wait for earlier saves before persisting the latest order', async t => {
  const { store } = setup(t)
  let completeFirst
  const requests = []
  globalThis.fetch.mock.mockImplementation(async (_url, request) => {
    requests.push(JSON.parse(request.body).tab_ids)
    if (requests.length === 1) await new Promise(resolve => { completeFirst = resolve })
    return { ok: true }
  })
  store.reorderTabById('b', 'a', 'before')
  await Promise.resolve()
  store.reorderTabById('a', 'b', 'before')
  const settled = store.saveTabOrder()
  await Promise.resolve()
  assert.equal(requests.length, 1)
  assert.deepEqual(requests[0], ['b', 'a', 'terminal', 'managed'])
  completeFirst()
  await settled
  assert.deepEqual(requests.at(-1), ['a', 'b', 'terminal', 'managed'])
})

test('missing or managed drag IDs do not write order or remove sessions', async t => {
  const { store } = setup(t)
  const previous = store.tabs
  store.reorderTabById('missing', 'a', 'before')
  store.reorderTabById('managed', 'a', 'before')
  store.reorderTabById('a', 'managed', 'after')
  store.reorderTabById('a', 'a', 'after')
  await Promise.resolve()
  assert.equal(store.tabs, previous)
  assert.equal(globalThis.fetch.mock.calls.length, 0)
})

test('workspace reorder moves every manual tab in the cwd and saves complete order', async t => {
  const { store } = setup(t)
  store.tabs = [
    { id: 'a-chat', cwd: '/a', session_kind: 'chat' },
    { id: 'b-chat', cwd: '/b', session_kind: 'chat' },
    { id: 'a-terminal', cwd: '/a', session_kind: 'terminal' },
    { id: 'managed', workspace_id: 'ws', session_kind: 'chat' },
  ]

  store.reorderChatWorkspace('/a', '/b', 'after')
  await store.saveTabOrder()

  assert.deepEqual(
    store.tabs.map(tab => tab.id),
    ['b-chat', 'a-chat', 'a-terminal', 'managed'],
  )
  assert.deepEqual(
    JSON.parse(globalThis.fetch.mock.calls.at(-1).arguments[1].body).tab_ids,
    ['b-chat', 'a-chat', 'a-terminal', 'managed'],
  )
})

test('workspace reorder leaves pinned chats and their pinned order in place', async t => {
  const { store } = setup(t)
  store.tabs = [
    { id: 'pinned-a', cwd: '/a', session_kind: 'chat' },
    { id: 'a-chat', cwd: '/a', session_kind: 'chat' },
    { id: 'pinned-b', cwd: '/b', session_kind: 'chat' },
    { id: 'b-chat', cwd: '/b', session_kind: 'chat' },
  ]
  store.pinnedChatIds = new Set(['pinned-a', 'pinned-b'])

  store.reorderChatWorkspace('/b', '/a', 'before')
  await store.saveTabOrder()

  assert.deepEqual(
    store.tabs.map(tab => tab.id),
    ['pinned-a', 'b-chat', 'pinned-b', 'a-chat'],
  )
  const order = pinned => store.chatTabs
    .filter(tab => store.pinnedChatIds.has(tab.id) === pinned)
    .map(tab => tab.id)
  assert.deepEqual(order(true), ['pinned-a', 'pinned-b'])
  assert.deepEqual(order(false), ['b-chat', 'a-chat'])
})

test('mobile drawer open/close/toggle actions update visibility', t => {
  const { store } = setup(t)
  assert.equal(store.mobileDrawerOpen, false)
  store.openMobileDrawer()
  assert.equal(store.mobileDrawerOpen, true)
  // open is idempotent
  store.openMobileDrawer()
  assert.equal(store.mobileDrawerOpen, true)
  store.closeMobileDrawer()
  assert.equal(store.mobileDrawerOpen, false)
  store.toggleMobileDrawer()
  assert.equal(store.mobileDrawerOpen, true)
  store.toggleMobileDrawer()
  assert.equal(store.mobileDrawerOpen, false)
})

test('selecting a session from the mobile drawer switches tab AND dismisses it', t => {
  const { store } = setup(t)
  store.openMobileDrawer()
  store.activeTabId = 'a'
  store.selectMobileTab('b')
  assert.equal(store.activeTabId, 'b')
  assert.equal(store.mobileDrawerOpen, false)
  // An unknown id neither switches nor opens anything.
  store.selectMobileTab('does-not-exist')
  assert.equal(store.activeTabId, 'b')
})

test('queued Chat activation is FIFO and protects local drafts from cache eviction', async t => {
  const { store } = setup(t)
  store.initializePanes()
  const paneId = store.activePaneId
  assert.ok(paneId)

  store.getQueuedChatState(paneId, 'a').drafts.push({ message: 'queued', attachments: [] })
  assert.equal(store.paneHasProtectedQueuedChat(paneId), true)

  store.requestQueuedChatActivation(paneId, 'a')
  store.requestQueuedChatActivation(paneId, 'b')
  assert.equal(store.activeTabId, 'a', 'a later completion must not supersede the FIFO head')
  assert.equal(store.isQueuedChatActivationOwner(paneId, 'a'), true)
  assert.equal(store.isQueuedChatActivationOwner(paneId, 'b'), false)

  store.setActiveTab('terminal')
  await new Promise(resolve => setTimeout(resolve, 0))
  assert.equal(store.activeTabId, 'a', 'a user selection before activation acknowledgement is retried')

  store.releaseQueuedChatActivation(paneId, 'a')
  assert.equal(store.activeTabId, 'b', 'the next ready Chat activates after the first send attempt')
  assert.equal(store.isQueuedChatActivationOwner(paneId, 'b'), true)

  store.releaseQueuedChatActivation(paneId, 'b')
  store.getQueuedChatState(paneId, 'a').drafts = []
  assert.equal(store.paneHasProtectedQueuedChat(paneId), false)
})

test('a pane with a queued Chat cannot be removed by a smaller layout', t => {
  const { store } = setup(t)
  store.setLayout('2x1')
  const protectedPane = store.panes[1]
  store.assignTabToPane('a', protectedPane.id)
  store.getQueuedChatState(protectedPane.id, 'a').drafts.push({ message: 'queued', attachments: [] })

  store.setLayout('1x1')

  assert.equal(store.layoutType, '2x1')
  assert.equal(store.panes.some(pane => pane.id === protectedPane.id), true)
  assert.equal(
    store.notifications.at(-1)?.message,
    'Wait for queued Chat messages before reducing the pane layout.',
  )
})

test('moving a cached queued Chat migrates its state and FIFO request between panes', t => {
  const { store } = setup(t)
  store.setLayout('2x1')
  const [firstPane, secondPane] = store.panes

  store.assignTabToPane('a', firstPane.id)
  const queue = store.getQueuedChatState(firstPane.id, 'a')
  queue.drafts.push({ message: 'follow the cached Chat', attachments: [] })
  store.requestQueuedChatActivation(firstPane.id, 'a')

  store.assignTabToPane('a', secondPane.id)
  assert.equal(queue.paneId, secondPane.id)
  assert.equal(store.isQueuedChatActivationOwner(secondPane.id, 'a'), true)
  assert.equal(store.isQueuedChatActivationOwner(firstPane.id, 'a'), false)
  assert.deepEqual(store.observedQueuedChatIds(secondPane.id), ['a'])

  store.assignTabToPane('a', firstPane.id)
  assert.equal(queue.paneId, firstPane.id)
  assert.equal(store.isQueuedChatActivationOwner(firstPane.id, 'a'), true)
  assert.equal(store.isQueuedChatActivationOwner(secondPane.id, 'a'), false)
  assert.deepEqual(store.observedQueuedChatIds(firstPane.id), ['a'])
})

test('an in-flight queued send settles its migrated owner by tab and advances FIFO', t => {
  const { store } = setup(t)
  store.setLayout('2x1')
  const [firstPane, secondPane] = store.panes
  store.assignTabToPane('a', firstPane.id)
  store.getQueuedChatState(firstPane.id, 'a').drafts.push({ message: 'sending', attachments: [] })
  store.requestQueuedChatActivation(firstPane.id, 'a')
  store.requestQueuedChatActivation(firstPane.id, 'b')
  const requestId = store.queuedChatActivationRequestId(firstPane.id, 'a')
  assert.ok(requestId)

  store.assignTabToPane('a', secondPane.id)
  assert.equal(store.isQueuedChatActivationOwner(secondPane.id, 'a'), true)

  // The POST was started by the old first-pane component, but settlement must
  // retire the request after its ownership migrated to the second pane.
  store.settleQueuedChatActivation('a', requestId)

  assert.equal(store.hasQueuedChatActivationRequest(secondPane.id, 'a'), false)
  assert.equal(store.isQueuedChatActivationOwner(firstPane.id, 'b'), true)
  assert.equal(store.activeTabId, 'b')
})

test('an old queued POST cannot settle a same-tab request recreated after archive cleanup', t => {
  const { store } = setup(t)
  store.initializePanes()
  const paneId = store.activePaneId
  store.getQueuedChatState(paneId, 'a').drafts.push({ message: 'old generation', attachments: [] })
  store.requestQueuedChatActivation(paneId, 'a')
  const oldRequestId = store.queuedChatActivationRequestId(paneId, 'a')
  assert.ok(oldRequestId)

  // Archive/unarchive reuses the tab ID after discard; model that store
  // boundary without touching a backend endpoint.
  store.discardQueuedChat('a')
  store.getQueuedChatState(paneId, 'a').drafts.push({ message: 'new generation', attachments: [] })
  store.requestQueuedChatActivation(paneId, 'a')
  const newRequestId = store.queuedChatActivationRequestId(paneId, 'a')
  assert.ok(newRequestId)
  assert.notEqual(newRequestId, oldRequestId)

  store.settleQueuedChatActivation('a', oldRequestId)

  assert.equal(store.queuedChatActivationRequestId(paneId, 'a'), newRequestId)
  assert.equal(store.isQueuedChatActivationOwner(paneId, 'a'), true)
})

test('deleting a queued Chat discards its state and advances FIFO', async t => {
  const { store } = setup(t)
  store.initializePanes()
  const paneId = store.activePaneId
  store.getQueuedChatState(paneId, 'a').drafts.push({ message: 'discard me', attachments: [] })
  store.requestQueuedChatActivation(paneId, 'a')
  store.requestQueuedChatActivation(paneId, 'b')

  await store.deleteTab('a')

  assert.equal(store.tabs.some(tab => tab.id === 'a'), false)
  assert.equal(store.paneHasProtectedQueuedChat(paneId), false)
  assert.equal(store.isQueuedChatActivationOwner(paneId, 'b'), true)
  assert.equal(store.activeTabId, 'b')

  store.getQueuedChatState(paneId, 'b').drafts.push({ message: 'archive me', attachments: [] })
  await store.archiveTab('b')
  assert.equal(store.tabs.some(tab => tab.id === 'b'), false)
  assert.equal(store.paneHasProtectedQueuedChat(paneId), false)
  assert.equal(store.queuedChatActivationOwner, null)
})

test('pinned group is still built for mobile-shaped chat data (presentation-agnostic)', async t => {
  const { store } = setup(t)
  store.pinnedChatIds = new Set(['a'])
  // Mobile reuses the exact same buildChatSidebarGroups source as desktop;
  // import it through the same transpile harness used for the store above.
  const { buildChatSidebarGroups } = await import(groupsUrl)
  const groups = buildChatSidebarGroups(store.chatTabs, store.pinnedChatIds, {
    query: '',
    activeTabId: 'b',
    collapsed: new Set(),
    expanded: new Set(),
  })
  const pinned = groups.find(group => group.pinned)
  assert.ok(pinned, 'a pinned group is rendered')
  assert.deepEqual(pinned.visibleTabs.map(tab => tab.id), ['a'])
  // The pinned row is absent from every cwd group.
  assert.ok(
    groups.filter(group => !group.pinned).every(group => !group.tabs.some(tab => tab.id === 'a')),
  )
})

test('editing a hidden queue yields activation and cannot starve another ready Chat', t => {
  const { store } = setup(t)
  store.initializePanes()
  const paneId = store.panes[0].id
  const a = store.getQueuedChatState(paneId, 'a')
  a.drafts.push({ id: 'a-draft', message: 'Keep until saved', attachments: [] })
  a.editing = true
  assert.equal(store.observedQueuedChatIds(paneId).includes('a'), false)
  store.requestQueuedChatActivation(paneId, 'a')
  assert.equal(store.queuedChatActivationOwner, null)
  store.requestQueuedChatActivation(paneId, 'b')
  assert.equal(store.queuedChatActivationOwner?.tabId, 'b')
  assert.equal(a.drafts[0].message, 'Keep until saved')
  a.editing = false
  assert.equal(store.observedQueuedChatIds(paneId).includes('a'), true)
})

test('switchEnv updates the target tab optimistically without full-list refetch and rolls back on failure', async t => {
  const { store } = setup(t)
  store.tabs = [
    { id: 'a', cwd: '/repo', session_kind: 'chat', agent_type: 'codex', env: { CODEX_MODEL: 'old' } },
  ]
  const switchReq = deferred()
  const requests = []
  globalThis.fetch.mock.mockImplementation(async (url, init) => {
    requests.push([init?.method ?? 'GET', url])
    if (url === '/api/tabs/a/switch-env') return switchReq.promise
    throw new Error(`unexpected request: ${url}`)
  })

  const pending = store.switchEnv('a', { env: { CODEX_MODEL: 'new' } })
  assert.equal(store.isLoading, false)
  assert.deepEqual(store.tabs[0].env, { CODEX_MODEL: 'new' })

  switchReq.resolve({
    ok: true,
    json: async () => ({ id: 'a', cwd: '/repo', session_kind: 'chat', agent_type: 'codex', env: { CODEX_MODEL: 'new' } }),
  })
  await pending
  assert.deepEqual(requests, [['POST', '/api/tabs/a/switch-env']])
  assert.deepEqual(store.tabs[0].env, { CODEX_MODEL: 'new' })

  globalThis.fetch.mock.mockImplementation(async url => {
    if (url === '/api/tabs/a/switch-env') {
      return { ok: false, status: 409, text: async () => 'conflict' }
    }
    throw new Error(`unexpected request: ${url}`)
  })
  await assert.rejects(store.switchEnv('a', { env: { CODEX_MODEL: 'rejected' } }), /conflict/)
  assert.deepEqual(store.tabs[0].env, { CODEX_MODEL: 'new' })
})

test('Hub subagent tabs are excluded from manual live and archived lists while keeping forked chats', t => {
  const { store } = setup(t)
  store.tabs = [
    { id: 'a', cwd: '/repo', session_kind: 'chat' },
    { id: 'forked', cwd: '/repo', session_kind: 'chat', forked_from_tab_id: 'a' },
    { id: 'terminal', session_kind: 'terminal' },
    { id: 'unattributed-sub', cwd: '/other', session_kind: 'chat', subagent_id: 'sa-1' },
    { id: 'parent-only-sub', cwd: '/repo', session_kind: 'chat', parent_tab_id: 'a' },
    { id: 'blind-reviewer', cwd: '/repo', workspace_id: 'ws', session_kind: 'chat', subagent_id: 'sa-rev' },
    { id: 'managed', workspace_id: 'ws', session_kind: 'chat' },
  ]
  store.archivedTabs = [
    { id: 'arch-manual', cwd: '/repo', session_kind: 'chat', archived: true },
    { id: 'arch-forked', cwd: '/repo', session_kind: 'chat', archived: true, forked_from_tab_id: 'a' },
    { id: 'arch-sub-unattributed', cwd: '/other', session_kind: 'chat', archived: true, subagent_id: 'sa-closed' },
    { id: 'arch-sub-parent', cwd: '/repo', session_kind: 'chat', archived: true, parent_tab_id: 'a' },
    {
      id: 'arch-managed',
      cwd: '/repo',
      session_kind: 'chat',
      archived: true,
      workspace_id: 'ws',
      managed_session_id: 'ms-1',
    },
  ]

  assert.deepEqual(store.manualTabs.map(tab => tab.id), ['a', 'forked', 'terminal'])
  assert.deepEqual(store.chatTabs.map(tab => tab.id), ['a', 'forked'])
  assert.deepEqual(
    store.chatTabsByCwd.flatMap(group => group.tabs.map(tab => tab.id)),
    ['a', 'forked'],
  )
  assert.deepEqual(
    store.managedTabs.map(tab => tab.id),
    ['unattributed-sub', 'parent-only-sub', 'blind-reviewer', 'managed'],
  )
  assert.deepEqual(store.archivedManualTabs.map(tab => tab.id), ['arch-manual', 'arch-forked'])
  assert.deepEqual(store.archivedManagedTabs.map(tab => tab.id), ['arch-managed'])
})

test('reordering manual tabs and workspaces preserves hidden Hub subagent tabs in store.tabs', t => {
  const { store } = setup(t)
  store.tabs = [
    { id: 'a', cwd: '/repo-1', session_kind: 'chat' },
    { id: 'unattributed-sub', cwd: '/repo-1', session_kind: 'chat', subagent_id: 'sa-1' },
    { id: 'b', cwd: '/repo-2', session_kind: 'chat' },
    { id: 'managed', workspace_id: 'ws', session_kind: 'chat' },
  ]

  store.reorderTabById('b', 'a')
  assert.deepEqual(store.manualTabs.map(tab => tab.id), ['b', 'a'])
  assert.equal(store.tabs.some(tab => tab.id === 'unattributed-sub'), true)
  assert.equal(store.tabs.some(tab => tab.id === 'managed'), true)

  store.reorderChatWorkspace('/repo-1', '/repo-2')
  assert.deepEqual(store.manualTabs.map(tab => tab.id), ['a', 'b'])
  assert.equal(store.tabs.some(tab => tab.id === 'unattributed-sub'), true)
})

test('focusing, assigning, fetching, or unarchiving a subagent tab opens read-only inspection without pane leakage', async t => {
  const { store } = setup(t)
  store.tabs = [
    { id: 'a', cwd: '/repo', session_kind: 'chat' },
    { id: 'live-sub', cwd: '/other', session_kind: 'chat', subagent_id: 'sa-live', is_unread: true },
  ]
  store.archivedTabs = [
    { id: 'arch-sub', cwd: '/other', session_kind: 'chat', archived: true, subagent_id: 'sa-arch' },
  ]
  store.initializePanes()
  store.setActiveTab('a')
  const paneId = store.panes[0].id
  assert.equal(store.activeTabId, 'a')

  const requests = []
  globalThis.fetch.mock.mockImplementation(async url => {
    requests.push(url)
    if (url === '/api/tabs') return { ok: true, json: async () => [...store.tabs] }
    if (url === '/api/tabs/sidebar-preferences/migrate-browser-pins') {
      return { ok: true, json: async () => ({ pinned_tab_ids: [] }) }
    }
    throw new Error(`unexpected request: ${url}`)
  })

  store.setActiveTab('live-sub')
  assert.equal(store.inspectedSubagentTabId, 'live-sub')
  assert.equal(store.activeTabId, 'a')
  assert.equal(store.panes[0].tabId, 'a')
  assert.deepEqual(requests, [])

  store.closeSubagentInspection()
  assert.equal(store.inspectedSubagentTabId, null)

  store.assignTabToPane('live-sub', paneId)
  assert.equal(store.inspectedSubagentTabId, 'live-sub')
  assert.equal(store.panes[0].tabId, 'a')

  const restored = await store.unarchiveTab('arch-sub')
  assert.equal(restored, false)
  assert.equal(store.inspectedSubagentTabId, 'arch-sub')
  assert.equal(store.activeTabId, 'a')
  assert.deepEqual(requests, [])

  // Simulate stale browser state holding a subagent tab in a pane before fetchTabs.
  store.panes[0].tabId = 'live-sub'
  store.activeTabId = 'live-sub'
  await store.fetchTabs()
  assert.equal(store.panes[0].tabId, 'a')
  assert.equal(store.activeTabId, 'a')
})

test('hotWindowHours defaults to 48 when localStorage has no stored preference and preserves explicit 0', t => {
  const { store } = setup(t)
  assert.equal(store.hotWindowHours, 48)
  store.setHotWindowHours(0)
  assert.equal(store.hotWindowHours, 0)
  assert.equal(globalThis.localStorage.getItem('claude_hub_hot_window_hours'), '0')
})

test('fetchTabs persists compact manual tab summaries in localStorage and tracks initial load / error state', async t => {
  const { store } = setup(t)
  assert.equal(store.hasLoadedTabs, false)
  assert.equal(store.isFetchingTabs, false)
  assert.equal(store.tabsLoadError, null)

  // 1) Initial fetch failure records tabsLoadError while keeping hasLoadedTabs false.
  globalThis.fetch.mock.mockImplementation(async () => ({ ok: false, status: 503 }))
  await store.fetchTabs({ force: true })
  assert.equal(store.hasLoadedTabs, false)
  assert.equal(store.isFetchingTabs, false)
  assert.equal(store.tabsLoadError, 'Failed to fetch tabs')

  // 2) Subsequent successful fetch sets hasLoadedTabs=true, clears tabsLoadError, and caches only manual tabs.
  const serverTabs = [
    {
      id: 'chat-1',
      name: 'Evo Server Fix',
      port: 7681,
      agent_type: 'claude',
      session_kind: 'chat',
      target: 'local',
      cwd: '/home/tiger/evo_workspace',
      created_at: '2026-10-18T10:00:00Z',
      display_workspace_id: 'ws-evo',
      display_workspace_name: 'evo_workspace',
      env: { SECRET_TOKEN: 'do-not-cache' },
    },
    {
      id: 'sub-1',
      name: 'Subagent',
      port: 7682,
      agent_type: 'claude',
      session_kind: 'chat',
      target: 'local',
      cwd: '/home/tiger/evo_workspace',
      created_at: '2026-10-18T10:01:00Z',
      subagent_id: 'sa-1',
    },
    {
      id: 'managed-1',
      name: 'Dispatcher',
      port: 7683,
      agent_type: 'claude',
      session_kind: 'chat',
      target: 'local',
      cwd: '/home/tiger/evo_workspace',
      created_at: '2026-10-18T10:02:00Z',
      workspace_role: 'dispatcher',
      managed_session_id: 'ms-1',
    },
    {
      id: 'ws-bound-only',
      name: 'Workspace-bound handoff tab',
      port: 7684,
      agent_type: 'claude',
      session_kind: 'chat',
      target: 'local',
      cwd: '/home/tiger/evo_workspace',
      created_at: '2026-10-18T10:03:00Z',
      workspace_id: 'ws-evo',
    },
  ]
  globalThis.fetch.mock.mockImplementation(async url => {
    if (url === '/api/tabs') return { ok: true, json: async () => serverTabs }
    if (url === '/api/tabs/sidebar-preferences/migrate-browser-pins') {
      return { ok: true, json: async () => ({ pinned_tab_ids: [] }) }
    }
    throw new Error(`unexpected request: ${url}`)
  })
  await store.fetchTabs({ force: true })
  assert.equal(store.hasLoadedTabs, true)
  assert.equal(store.isFetchingTabs, false)
  assert.equal(store.tabsLoadError, null)
  assert.equal(store.cachedChatTabs.length, 1)
  assert.equal(store.cachedChatTabs[0].id, 'chat-1')

  const rawCached = JSON.parse(globalThis.localStorage.getItem('claude_hub_cached_manual_tabs_v1'))
  assert.equal(rawCached.length, 1)
  assert.equal(rawCached[0].id, 'chat-1')
  assert.equal(rawCached[0].display_workspace_name, 'evo_workspace')
  assert.equal(rawCached[0].env, undefined, 'sensitive/bulky env must not be persisted in localStorage cache')

  // 3) If localStorage contains a stale workspace_id-only entry, loadCachedManualTabs rejects it on store init.
  globalThis.localStorage.setItem(
    'claude_hub_cached_manual_tabs_v1',
    JSON.stringify([
      ...rawCached,
      {
        id: 'ws-stale',
        name: 'Stale workspace-bound tab',
        port: 7685,
        agent_type: 'claude',
        session_kind: 'chat',
        target: 'local',
        cwd: '/home/tiger/evo_workspace',
        created_at: '2026-10-18T10:04:00Z',
        workspace_id: 'ws-evo',
      },
    ]),
  )
  setActivePinia(createPinia())
  const freshStore = useTerminalStore()
  assert.deepEqual(
    freshStore.cachedManualTabs.map(tab => tab.id),
    ['chat-1'],
  )
})
