import assert from 'node:assert/strict'
import test from 'node:test'
import { h, nextTick } from 'vue'
import { createSidebarLoader, installBrowser, makeRenderer } from './chatSidebarTestHarness.mjs'

const load = createSidebarLoader({
  'stores/terminalStore.ts': `
    let store
    export const setTerminalStore = value => { store = value }
    export const useTerminalStore = () => store
  `,
  'stores/workspaceStore.ts': `
    let store
    export const setWorkspaceStore = value => { store = value }
    export const useWorkspaceStore = () => store
  `,
  'stores/appStore.ts': `
    import { ref } from 'vue'
    const store = { mode: ref('terminal'), setMode: value => { store.mode.value = value } }
    export const useAppStore = () => store
  `,
})

const { setTerminalStore } = await load('stores/terminalStore.ts')
const { setWorkspaceStore } = await load('stores/workspaceStore.ts')
const {
  usePendingApprovals,
  buildBulkCleanupNotification,
  resetPendingApprovalsStateForTest,
} = await load('composables/usePendingApprovals.ts')
const { default: WorkspacePendingApprovals } = await load(
  'features/chat/sidebar/WorkspacePendingApprovals.vue',
)

const OVERVIEW_URL = '/api/workspaces/board-overview?done_per_workspace=1'
const CLEANUP_URL = '/api/workspaces/tasks/bulk-cleanup-review'

function reviewTask(id, extra = {}) {
  return {
    id,
    workspace_id: 'ws-1',
    title: `Review ${id}`,
    status: 'review',
    review_attempts: 1,
    review_cycle: 1,
    updated_at: '2026-10-17T00:00:00Z',
    ...extra,
  }
}

function boardPayload(tasks) {
  return {
    workspaces: [{ id: 'ws-1', name: 'ws-1', path: '/tmp/repo' }],
    tasks,
    reports: [],
  }
}

function find(node, predicate) {
  if (predicate(node)) return node
  for (const child of node.children ?? []) {
    const found = find(child, predicate)
    if (found) return found
  }
  return null
}

const cardsFor = (approvals, workspaceId = 'ws-1') =>
  approvals.byWorkspaceId.value.get(workspaceId) || []

test('bulkCleanupWorkspace separates success, zero-match, timeout and HTTP failure while always refreshing the overview', async t => {
  resetPendingApprovalsStateForTest()
  let overviewTasks = [reviewTask('t-1')]
  let bulkMode = 'success'
  const cleanupPosts = []

  const origFetch = globalThis.fetch
  t.after(() => {
    globalThis.fetch = origFetch
    resetPendingApprovalsStateForTest()
  })

  globalThis.fetch = async (url, init = {}) => {
    const urlStr = String(url)
    if (urlStr === OVERVIEW_URL) {
      return { ok: true, status: 200, json: async () => boardPayload(overviewTasks) }
    }
    if (urlStr === CLEANUP_URL) {
      cleanupPosts.push(JSON.parse(init.body))
      if (bulkMode === 'success') {
        if (JSON.parse(init.body).dry_run) {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              dry_run: true,
              matched_count: 3,
              closed_count: 0,
              items: [{ id: 't-1' }, { id: 't-2' }, { id: 't-3' }],
            }),
          }
        }
        overviewTasks = []
        return {
          ok: true,
          status: 200,
          json: async () => ({
            dry_run: false,
            matched_count: 3,
            closed_count: 3,
            items: [{ id: 't-1' }, { id: 't-2' }, { id: 't-3' }],
          }),
        }
      }
      if (bulkMode === 'zero') {
        return {
          ok: true,
          status: 200,
          json: async () => ({ dry_run: false, matched_count: 0, closed_count: 0, items: [] }),
        }
      }
      if (bulkMode === 'timeout_abort') {
        overviewTasks = []
        return await new Promise((_resolve, reject) => {
          const onAbort = () => {
            const err = new Error('The operation was aborted')
            err.name = 'AbortError'
            reject(err)
          }
          if (init.signal?.aborted) onAbort()
          else init.signal?.addEventListener('abort', onAbort, { once: true })
        })
      }
      if (bulkMode === 'http_500') {
        return {
          ok: false,
          status: 500,
          json: async () => ({ detail: 'sqlite database is locked' }),
        }
      }
    }
    throw new Error(`Unexpected fetch: ${urlStr}`)
  }

  const approvals = usePendingApprovals()
  await approvals.fetchPendingApprovals(true)
  assert.equal(cardsFor(approvals).length, 1)

  // 1) Successful close: count is reported and the cached cards drop to zero.
  bulkMode = 'success'
  const okRes = await approvals.bulkCleanupWorkspace('ws-1', { dryRun: false })
  assert.equal(okRes.ok, true)
  assert.equal(okRes.closed_count, 3)
  assert.equal(okRes.errorReason, undefined)
  assert.equal(cardsFor(approvals).length, 0)
  assert.deepEqual(cleanupPosts.at(-1), {
    workspace_id: 'ws-1',
    older_than_hours: 72,
    include_readonly: true,
    include_merged: true,
    dry_run: false,
  })
  assert.deepEqual(buildBulkCleanupNotification(okRes, 'sidebar'), {
    type: 'success',
    message: '已清理 3 单历史/已合入/只读评审单',
    autoDismissMs: 4000,
  })
  assert.deepEqual(buildBulkCleanupNotification(okRes, 'header'), {
    type: 'success',
    message: '已归档 3 单历史 / 已合入 / 只读评审单',
    autoDismissMs: 4000,
  })

  // 2) Zero matches is a success that must still refresh the cache and emit info.
  overviewTasks = [reviewTask('t-keep', { review_attempts: 0, review_completed_at: null })]
  bulkMode = 'zero'
  const zeroRes = await approvals.bulkCleanupWorkspace('ws-1', { dryRun: false })
  assert.equal(zeroRes.ok, true)
  assert.equal(zeroRes.closed_count, 0)
  assert.equal(cardsFor(approvals).length, 1)
  assert.deepEqual(buildBulkCleanupNotification(zeroRes, 'sidebar'), {
    type: 'info',
    message: '暂无可自动清理的超期 / 已合入 / 只读评审单',
    autoDismissMs: 3000,
  })
  assert.equal(buildBulkCleanupNotification(zeroRes, 'header').type, 'info')

  // 3) Client-side timeout aborts and is reported as a warning, never as "nothing to clean".
  bulkMode = 'timeout_abort'
  const timeoutRes = await approvals.bulkCleanupWorkspace('ws-1', {
    dryRun: false,
    timeoutMs: 15,
  })
  assert.equal(timeoutRes.ok, false)
  assert.equal(timeoutRes.errorReason, 'timeout')
  assert.equal(cardsFor(approvals).length, 0)
  const timeoutNotice = buildBulkCleanupNotification(timeoutRes, 'sidebar')
  assert.deepEqual(timeoutNotice, {
    type: 'warning',
    message: '清理请求超时，后台可能仍在处理，已刷新待拍板列表',
    autoDismissMs: 5000,
  })
  assert.doesNotMatch(timeoutNotice.message, /暂无可自动清理/)

  // 4) HTTP failure keeps the server detail and still refreshes the cache.
  bulkMode = 'http_500'
  const errRes = await approvals.bulkCleanupWorkspace('ws-1', { dryRun: false })
  assert.equal(errRes.ok, false)
  assert.equal(errRes.errorReason, 'http_error')
  assert.equal(errRes.status, 500)
  const errNotice = buildBulkCleanupNotification(errRes, 'header')
  assert.deepEqual(errNotice, {
    type: 'error',
    message: '清理历史评审单失败（sqlite database is locked），已刷新待拍板列表',
    autoDismissMs: 5000,
  })

  // Dry runs never hit the refresh path and are still reported as successes.
  bulkMode = 'success'
  const dryRes = await approvals.bulkCleanupWorkspace('ws-1', { dryRun: true })
  assert.equal(dryRes.ok, true)
  assert.equal(dryRes.dry_run, true)
  assert.equal(cleanupPosts.at(-1).dry_run, true)
})

test('bulkCleanupWorkspace coalesces concurrent identical calls and refreshPendingApprovalsIfStale honours maxAgeMs', async t => {
  resetPendingApprovalsStateForTest()
  let cleanupPosts = 0
  let overviewFetches = 0
  let releaseCleanup

  const origFetch = globalThis.fetch
  t.after(() => {
    globalThis.fetch = origFetch
    resetPendingApprovalsStateForTest()
  })

  globalThis.fetch = async url => {
    const urlStr = String(url)
    if (urlStr === OVERVIEW_URL) {
      overviewFetches += 1
      return { ok: true, status: 200, json: async () => boardPayload([]) }
    }
    if (urlStr === CLEANUP_URL) {
      cleanupPosts += 1
      // Only the first POST is held open so the coalescing assertion can observe it.
      if (cleanupPosts === 1) await new Promise(resolve => { releaseCleanup = resolve })
      return {
        ok: true,
        status: 200,
        json: async () => ({
          dry_run: false,
          matched_count: 2,
          closed_count: 2,
          items: [{ id: 'a' }, { id: 'b' }],
        }),
      }
    }
    throw new Error(`Unexpected fetch: ${urlStr}`)
  }

  const approvals = usePendingApprovals()
  const first = approvals.bulkCleanupWorkspace('ws-1', { dryRun: false })
  const second = approvals.bulkCleanupWorkspace('ws-1', { dryRun: false })
  await new Promise(resolve => setTimeout(resolve, 5))
  assert.equal(cleanupPosts, 1, 'concurrent cleanup calls must share one POST')

  releaseCleanup()
  const [r1, r2] = await Promise.all([first, second])
  assert.equal(r1.closed_count, 2)
  assert.equal(r2.closed_count, 2)
  assert.equal(overviewFetches, 1, 'one shared refresh after the coalesced cleanup')

  // A dry run and a real run must not share one in-flight request.
  const dry = approvals.bulkCleanupWorkspace('ws-1', { dryRun: true })
  const apply = approvals.bulkCleanupWorkspace('ws-1', { dryRun: false })
  await Promise.all([dry, apply])
  assert.equal(cleanupPosts, 3, 'dry and apply runs issue separate POSTs')

  // Fresh cache: joining the in-flight refresh does not add another overview fetch.
  await approvals.refreshPendingApprovalsIfStale(60_000)
  assert.equal(overviewFetches, 2)

  // Stale threshold of 0 forces a refresh.
  await approvals.refreshPendingApprovalsIfStale(0)
  assert.equal(overviewFetches, 3)

  // An unloaded cache also refreshes regardless of the age threshold.
  resetPendingApprovalsStateForTest()
  globalThis.fetch = async url => {
    if (String(url) === OVERVIEW_URL) {
      overviewFetches += 1
      return { ok: true, status: 200, json: async () => boardPayload([]) }
    }
    throw new Error(`Unexpected fetch: ${url}`)
  }
  const fresh = usePendingApprovals()
  await fresh.refreshPendingApprovalsIfStale(60_000)
  assert.equal(overviewFetches, 4)
})

test('WorkspacePendingApprovals reports a gateway timeout as a warning and realigns cards plus board', async t => {
  installBrowser(t)
  resetPendingApprovalsStateForTest()

  const notifications = []
  const boardResets = []
  setTerminalStore({
    pushNotification(n) {
      notifications.push(n)
    },
  })
  setWorkspaceStore({
    activeWorkspaceId: 'ws-1',
    async fetchBoard(wid, opts) {
      boardResets.push({ wid, opts })
    },
    setPendingDeepLinkTask() {},
    setActiveWorkspace() {},
  })

  let overviewTasks = [reviewTask('task-stale-1')]

  const origFetch = globalThis.fetch
  t.after(() => {
    globalThis.fetch = origFetch
    resetPendingApprovalsStateForTest()
  })

  globalThis.fetch = async url => {
    const urlStr = String(url)
    if (urlStr === OVERVIEW_URL) {
      return { ok: true, status: 200, json: async () => boardPayload(overviewTasks) }
    }
    if (urlStr === CLEANUP_URL) {
      // The backend finished the cleanup while the gateway already gave up on us.
      overviewTasks = []
      return { ok: false, status: 504, json: async () => ({ detail: 'Gateway Timeout' }) }
    }
    throw new Error(`Unexpected fetch: ${urlStr}`)
  }

  const approvals = usePendingApprovals()
  await approvals.fetchPendingApprovals(true)
  assert.equal(cardsFor(approvals).length, 1)

  const root = { children: [] }
  const app = makeRenderer().createApp({
    setup: () => () => h(WorkspacePendingApprovals, {
      workspaceId: 'ws-1',
      cards: cardsFor(approvals),
    }),
  })
  app.mount(root)
  await nextTick()

  const toggleBtn = find(root, node => node.attributes?.class?.includes('pending-approvals__toggle'))
  assert.ok(toggleBtn, 'toggle button should render while cards exist')
  toggleBtn.attributes.onClick()

  const cleanupBtn = find(
    root,
    node => node.attributes?.['data-testid'] === 'pending-approvals-bulk-cleanup',
  )
  assert.ok(cleanupBtn, 'bulk cleanup button should render in the header')
  assert.equal(cleanupBtn.attributes.disabled, false)

  await cleanupBtn.attributes.onClick({ stopPropagation() {} })
  await nextTick()

  assert.equal(notifications.length, 1)
  assert.equal(notifications[0].type, 'warning')
  assert.match(notifications[0].message, /清理请求超时，后台可能仍在处理，已刷新待拍板列表/)
  assert.doesNotMatch(notifications[0].message, /暂无可自动清理/)
  assert.equal(cardsFor(approvals).length, 0)
  assert.equal(boardResets.length, 1)
  assert.deepEqual(boardResets[0], { wid: 'ws-1', opts: { reset: true } })
  app.unmount()
})
