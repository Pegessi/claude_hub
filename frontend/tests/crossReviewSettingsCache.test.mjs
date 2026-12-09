import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { extname } from 'node:path'
import test from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'
import { createPinia } from 'pinia'

const require = createRequire(import.meta.url)
const { parse, compileScript, compileTemplate } = require('vue/compiler-sfc')
const sourceRoot = new URL('../src/', import.meta.url)
const moduleUrls = new Map()

async function compileModuleUrl(url) {
  if (moduleUrls.has(url.href)) return moduleUrls.get(url.href)
  let source = await readFile(url, 'utf8')
  if (url.pathname.endsWith('.vue')) {
    const { descriptor } = parse(source, { filename: url.pathname })
    const script = compileScript(descriptor, { id: url.pathname, genDefaultAs: '__component' })
    const template = compileTemplate({
      source: descriptor.template?.content || '',
      filename: url.pathname,
      id: url.pathname,
      compilerOptions: { bindingMetadata: script.bindings },
    })
    if (template.errors.length) throw new Error(template.errors.join('\n'))
    source = `${script.content}\n${template.code}\n__component.render = render\nexport default __component`
  }
  let { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
  })
  const specifiers = [
    ...new Set([...outputText.matchAll(/from\s+['"]([^'"]+)['"]/g)].map(match => match[1])),
  ]
  for (const specifier of specifiers) {
    let target
    if (specifier.startsWith('@/') || specifier.startsWith('.')) {
      let path = specifier.startsWith('@/')
        ? new URL(specifier.slice(2), sourceRoot)
        : new URL(specifier, url)
      if (!extname(path.pathname)) path = new URL(`${path.href}.ts`)
      target = await compileModuleUrl(path)
    } else {
      target = import.meta.resolve(specifier)
    }
    outputText = outputText
      .replaceAll(`'${specifier}'`, JSON.stringify(target))
      .replaceAll(`"${specifier}"`, JSON.stringify(target))
  }
  const compiled = `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
  moduleUrls.set(url.href, compiled)
  return compiled
}

function createDomMocks() {
  const prevDoc = globalThis.document
  const prevWin = globalThis.window
  const prevStorage = globalThis.localStorage
  const prevSessionStorage = globalThis.sessionStorage
  const prevComputed = globalThis.getComputedStyle
  const prevHtmlElement = globalThis.HTMLElement
  const prevDocumentClass = globalThis.Document
  const listeners = new Map()
  const winListeners = new Map()
  const store = new Map()
  const sessionStore = new Map()
  class FakeHTMLElement {}
  class FakeDocument {}
  globalThis.HTMLElement = FakeHTMLElement
  globalThis.Document = FakeDocument
  globalThis.document = Object.assign(new FakeDocument(), {
    activeElement: null,
    documentElement: { dataset: {} },
    querySelector: () => null,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(fn)
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn)
    },
  })
  globalThis.localStorage = {
    getItem: key => store.get(key) ?? null,
    setItem: (key, val) => store.set(key, String(val)),
    removeItem: key => store.delete(key),
  }
  globalThis.sessionStorage = {
    getItem: key => sessionStore.get(key) ?? null,
    setItem: (key, val) => sessionStore.set(key, String(val)),
    removeItem: key => sessionStore.delete(key),
  }
  globalThis.getComputedStyle = () => ({
    getPropertyValue: () => '',
  })
  globalThis.window = {
    localStorage: globalThis.localStorage,
    sessionStorage: globalThis.sessionStorage,
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
    matchMedia: () => ({
      matches: true,
      addEventListener() {},
      removeEventListener() {},
    }),
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, new Set())
      winListeners.get(type).add(fn)
    },
    removeEventListener(type, fn) {
      winListeners.get(type)?.delete(fn)
    },
    dispatchEvent(event) {
      for (const fn of [...(winListeners.get(event.type) ?? [])]) {
        fn(event)
      }
      return true
    },
  }
  if (typeof globalThis.CustomEvent === 'undefined') {
    globalThis.CustomEvent = class CustomEvent {
      constructor(type, init = {}) {
        this.type = type
        this.detail = init.detail
      }
    }
  }
  const cleanupDom = () => {
    globalThis.document = prevDoc
    globalThis.window = prevWin
    globalThis.localStorage = prevStorage
    globalThis.sessionStorage = prevSessionStorage
    globalThis.getComputedStyle = prevComputed
    globalThis.HTMLElement = prevHtmlElement
    globalThis.Document = prevDocumentClass
  }
  return { winListeners, cleanupDom }
}

function mountDialog(t, setupRender, cleanupDom) {
  function makeNode(tag) {
    const elListeners = new Map()
    const node = {
      nodeType: tag === '#text' ? 3 : tag === '#comment' ? 8 : 1,
      tag,
      props: {},
      children: [],
      parentNode: null,
      text: '',
      value: '',
      checked: false,
      scrollTop: 0,
      get options() {
        return node.children.filter(c => c.tag === 'option')
      },
      focus() {},
      addEventListener(type, fn) {
        if (!elListeners.has(type)) elListeners.set(type, new Set())
        elListeners.get(type).add(fn)
      },
      removeEventListener(type, fn) {
        elListeners.get(type)?.delete(fn)
      },
      querySelectorAll() {
        return []
      },
      getClientRects() {
        return [{ width: 100, height: 32 }]
      },
      contains() {
        return false
      },
    }
    return node
  }

  const body = makeNode('body')
  const root = makeNode('div')
  globalThis.document.body = body
  globalThis.document.querySelector = sel => (sel === 'body' ? body : null)

  const renderer = vue.createRenderer({
    querySelector: sel => (sel === 'body' ? body : null),
    createElement: tag => makeNode(tag),
    createText: text => ({ ...makeNode('#text'), text }),
    createComment: text => ({ ...makeNode('#comment'), text }),
    setText: (node, text) => {
      node.text = text
    },
    setElementText: (el, text) => {
      el.children = text ? [{ ...makeNode('#text'), text, parentNode: el }] : []
    },
    insert: (child, parent, anchor = null) => {
      if (child.parentNode) {
        const prev = child.parentNode.children
        const idx = prev.indexOf(child)
        if (idx >= 0) prev.splice(idx, 1)
      }
      child.parentNode = parent
      if (!anchor) {
        parent.children.push(child)
      } else {
        const idx = parent.children.indexOf(anchor)
        if (idx >= 0) parent.children.splice(idx, 0, child)
        else parent.children.push(child)
      }
    },
    remove: child => {
      if (!child.parentNode) return
      const idx = child.parentNode.children.indexOf(child)
      if (idx >= 0) child.parentNode.children.splice(idx, 1)
      child.parentNode = null
    },
    parentNode: node => node.parentNode,
    nextSibling: node => {
      const siblings = node.parentNode?.children
      if (!siblings) return null
      const idx = siblings.indexOf(node)
      return idx >= 0 ? (siblings[idx + 1] ?? null) : null
    },
    patchProp: (el, key, _prev, next) => {
      if (next === null || next === undefined) delete el.props[key]
      else el.props[key] = next
    },
  })

  const app = renderer.createApp({ setup: setupRender })
  app.use(createPinia())
  app.mount(root)
  t.after(() => {
    app.unmount()
    cleanupDom()
  })

  function textOf(node) {
    if (!node) return ''
    if (node.nodeType === 3) return node.text
    return (node.children || []).map(textOf).join('')
  }

  function findAll(predicate, start = body) {
    const out = []
    const walk = node => {
      if (predicate(node)) out.push(node)
      for (const child of node.children || []) walk(child)
    }
    walk(start)
    return out
  }

  function find(predicate, start = body) {
    return findAll(predicate, start)[0] ?? null
  }

  return { body, find, findAll, textOf }
}

const CrossReviewDialog = (
  await import(await compileModuleUrl(new URL('components/CrossReviewDialog.vue', sourceRoot)))
).default
const {
  SUBAGENT_SETTINGS_UPDATED_EVENT,
  commitSubagentSettings,
  getCachedSubagentSettings,
  loadSubagentSettings,
  resetSubagentSettingsCache,
  scheduleSubagentSettingsPrewarm,
} = await import(await compileModuleUrl(new URL('composables/useSubagentSettings.ts', sourceRoot)))
const { resetModelCatalogCache } = await import(
  await compileModuleUrl(new URL('composables/useModelCatalog.ts', sourceRoot))
)

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function makeSettingsResponse(overrides = {}) {
  return {
    ok: true,
    status: 200,
    json: async () => ({
      settings: {
        preferred_candidates: [{ provider: 'codex', model: 'gpt-5.4', effort: 'high' }],
        lightweight_candidates: [],
        quota_reserve_percent: 15,
        push_remote_branch: false,
        default_preset: 'cross_review_slim',
        ...overrides,
      },
      providers: [],
    }),
  }
}

test('useSubagentSettings coalesces concurrent loads, guards stale GET against newer commits, and supports idle prewarm', async t => {
  const { cleanupDom } = createDomMocks()
  const prevFetch = globalThis.fetch
  resetSubagentSettingsCache()
  resetModelCatalogCache()
  t.after(() => {
    globalThis.fetch = prevFetch
    resetSubagentSettingsCache()
    resetModelCatalogCache()
    cleanupDom()
  })

  const firstGate = deferred()
  let fetchCount = 0
  globalThis.fetch = async () => {
    fetchCount += 1
    return firstGate.promise
  }

  // Two concurrent cold callers share a single HTTP GET.
  const p1 = loadSubagentSettings({ url: '/api/goals/cross-review-settings' })
  const p2 = loadSubagentSettings({ url: '/api/goals/cross-review-settings' })
  assert.equal(fetchCount, 1)

  // A newer local commit bumps writeRevision so the older in-flight GET cannot overwrite it.
  commitSubagentSettings({
    preferred_candidates: [{ provider: 'maso', model: 'model-alpha', effort: 'high' }],
    quota_reserve_percent: 25,
    push_remote_branch: true,
    default_preset: 'cross_review_slim',
  })

  firstGate.resolve(
    makeSettingsResponse({
      preferred_candidates: [{ provider: 'codex', model: 'stale-model', effort: 'low' }],
      push_remote_branch: false,
    }),
  )
  const [r1, r2] = await Promise.all([p1, p2])
  assert.equal(r1.ok, true)
  assert.equal(r2.ok, true)
  assert.deepEqual(getCachedSubagentSettings().preferred_candidates, [
    { provider: 'maso', model: 'model-alpha', effort: 'high' },
  ])
  assert.equal(getCachedSubagentSettings().push_remote_branch, true)

  // Prewarm is a no-op when cache is already warm.
  const cancelWarm = scheduleSubagentSettingsPrewarm({ delayMs: 5 })
  await new Promise(r => setTimeout(r, 20))
  cancelWarm()
  assert.equal(fetchCount, 1)

  // Reset cache and verify idle prewarm populates it after the configured delay.
  resetSubagentSettingsCache()
  globalThis.fetch = async () => {
    fetchCount += 1
    return makeSettingsResponse({ quota_reserve_percent: 30 })
  }
  const cancelCold = scheduleSubagentSettingsPrewarm({ delayMs: 5 })
  await new Promise(r => setTimeout(r, 30))
  cancelCold()
  assert.equal(fetchCount, 2)
  assert.equal(getCachedSubagentSettings()?.quota_reserve_percent, 30)
})

test('mounted CrossReviewDialog opens instantly on warm cache via SWR without flashing Loading defaults, syncs events, and stays fail-closed on 503', async t => {
  const { cleanupDom } = createDomMocks()
  const prevFetch = globalThis.fetch
  resetSubagentSettingsCache()
  resetModelCatalogCache()

  const submitted = []
  let nextGetGate = deferred()
  let nextGetStatus = 200
  let getCount = 0
  let patchCount = 0

  globalThis.fetch = async (url, init = {}) => {
    const method = init.method || 'GET'
    if (String(url).endsWith('/api/goals/cross-review-settings') && method === 'GET') {
      getCount += 1
      const gate = nextGetGate
      const status = nextGetStatus
      const payload = await gate.promise
      if (status !== 200) {
        return { ok: false, status, json: async () => ({ detail: 'unavailable' }) }
      }
      return { ok: true, status: 200, json: async () => payload }
    }
    if (String(url).endsWith('/api/goals/cross-review-settings') && method === 'PATCH') {
      patchCount += 1
      const patch = JSON.parse(init.body)
      return makeSettingsResponse({
        push_remote_branch: Boolean(patch.push_remote_branch),
      })
    }
    throw new Error(`Unexpected fetch: ${method} ${url}`)
  }

  t.after(() => {
    globalThis.fetch = prevFetch
    resetSubagentSettingsCache()
    resetModelCatalogCache()
  })

  const openRef = vue.ref(false)
  const { body, find, textOf } = mountDialog(
    t,
    () => () =>
      vue.h(CrossReviewDialog, {
        open: openRef.value,
        busy: false,
        error: null,
        onClose: () => {
          openRef.value = false
        },
        onSubmit: payload => submitted.push(payload),
      }),
    cleanupDom,
  )

  const startBtn = () =>
    find(n => n.tag === 'button' && textOf(n).trim() === 'Start Cross-Review', body)
  const loadingPill = () => find(n => n.props?.class === 'cr-head-pill', body)
  const summaryText = () => textOf(find(n => n.props?.class === 'cr-run-summary', body))

  // 1. Cold open blocks Start Cross-Review and displays Loading defaults… until hydrated.
  openRef.value = true
  await vue.nextTick()
  assert.equal(getCount, 1)
  assert.equal(Boolean(startBtn()?.props?.disabled), true)
  assert.equal(textOf(loadingPill()), 'Loading defaults…')
  assert.ok(summaryText().includes('Loading saved defaults…'))

  nextGetGate.resolve({
    settings: {
      preferred_candidates: [{ provider: 'codex', model: 'gpt-5.4', effort: 'high' }],
      lightweight_candidates: [],
      quota_reserve_percent: 15,
      push_remote_branch: false,
      default_preset: 'cross_review_slim',
    },
    providers: [],
  })
  await new Promise(r => setTimeout(r, 10))
  await vue.nextTick()
  assert.equal(Boolean(startBtn()?.props?.disabled), false)
  assert.equal(loadingPill(), null)
  assert.ok(summaryText().includes('1 shared priority subagent'))

  // 2. Close and reopen with warm cache while background SWR GET is still pending:
  //    Start Cross-Review MUST be immediately enabled with zero "Loading defaults…" flash.
  openRef.value = false
  await vue.nextTick()
  nextGetGate = deferred()
  openRef.value = true
  await vue.nextTick()
  assert.equal(getCount, 2)
  assert.equal(Boolean(startBtn()?.props?.disabled), false)
  assert.equal(loadingPill(), null)
  assert.ok(summaryText().includes('1 shared priority subagent'))

  // When silent SWR GET resolves with updated settings from server, UI syncs seamlessly.
  nextGetGate.resolve({
    settings: {
      preferred_candidates: [
        { provider: 'codex', model: 'gpt-5.4', effort: 'high' },
        { provider: 'claude', model: 'claude-sonnet-4-6', effort: null },
      ],
      lightweight_candidates: [],
      quota_reserve_percent: 20,
      push_remote_branch: true,
      default_preset: 'cross_review_slim',
    },
    providers: [],
  })
  await new Promise(r => setTimeout(r, 10))
  await vue.nextTick()
  assert.ok(summaryText().includes('2 shared priority subagents'))
  assert.ok(summaryText().includes('Push on PASS'))

  // 3. Global settings event updates dialog & shared cache immediately.
  window.dispatchEvent(
    new CustomEvent(SUBAGENT_SETTINGS_UPDATED_EVENT, {
      detail: {
        preferred_candidates: [{ provider: 'maso', model: 'model-alpha', effort: 'high' }],
        lightweight_candidates: [],
        quota_reserve_percent: 10,
        push_remote_branch: false,
        default_preset: 'cross_review_slim',
      },
    }),
  )
  await vue.nextTick()
  assert.ok(summaryText().includes('1 shared priority subagent'))
  assert.ok(!summaryText().includes('Push on PASS'))

  // 4. Toggling push preference while a silent SWR GET is in-flight preserves the PATCH commit.
  openRef.value = false
  await vue.nextTick()
  const slowStaleGet = deferred()
  nextGetGate = slowStaleGet
  openRef.value = true
  await vue.nextTick()
  const checkbox = find(n => n.tag === 'input' && n.props?.type === 'checkbox', body)
  checkbox.props['onUpdate:modelValue']?.(true)
  await checkbox.props.onChange?.()
  await new Promise(r => setTimeout(r, 10))
  await vue.nextTick()
  assert.equal(patchCount, 1)
  // Now resolve the stale GET with push_remote_branch: false; it must NOT clobber the PATCH!
  slowStaleGet.resolve({
    settings: {
      preferred_candidates: [{ provider: 'maso', model: 'model-alpha', effort: 'high' }],
      lightweight_candidates: [],
      quota_reserve_percent: 10,
      push_remote_branch: false,
      default_preset: 'cross_review_slim',
    },
    providers: [],
  })
  await new Promise(r => setTimeout(r, 10))
  await vue.nextTick()
  assert.ok(summaryText().includes('Push on PASS'))

  // 5. Fail-closed R1: explicit HTTP 503 during background revalidation blocks Start until Retry succeeds.
  openRef.value = false
  await vue.nextTick()
  nextGetStatus = 503
  nextGetGate = deferred()
  openRef.value = true
  await vue.nextTick()
  nextGetGate.resolve(null)
  await new Promise(r => setTimeout(r, 10))
  await vue.nextTick()
  assert.equal(Boolean(startBtn()?.props?.disabled), true)
  assert.ok(summaryText().includes('Saved defaults unavailable'))

  // Direct form submit while loadError is active must NOT emit submit.
  const form = find(n => n.tag === 'form', body)
  form.props.onSubmit({ preventDefault() {} })
  assert.equal(submitted.length, 0)

  // Retry load recovers cleanly and restores Start Cross-Review.
  nextGetStatus = 200
  nextGetGate = deferred()
  const retryBtn = find(n => n.tag === 'button' && textOf(n).trim() === 'Retry load', body)
  retryBtn.props.onClick()
  await vue.nextTick()
  // While explicit retry is in flight, Start Cross-Review remains disabled.
  assert.equal(Boolean(startBtn()?.props?.disabled), true)
  nextGetGate.resolve({
    settings: {
      preferred_candidates: [{ provider: 'codex', model: 'gpt-5.4', effort: 'high' }],
      lightweight_candidates: [],
      quota_reserve_percent: 15,
      push_remote_branch: false,
      default_preset: 'readonly_brief',
    },
    providers: [],
  })
  await new Promise(r => setTimeout(r, 10))
  await vue.nextTick()
  assert.equal(Boolean(startBtn()?.props?.disabled), false)
  assert.ok(summaryText().includes('Read-Only Audit'))
})

test('CrossReviewDialog supports optional single-run reviewer override without mutating shared settings and resets on reopen', async t => {
  resetSubagentSettingsCache()
  resetModelCatalogCache()
  const { cleanupDom } = createDomMocks()

  t.mock.method(globalThis, 'fetch', async () =>
    new Response(
      JSON.stringify({
        settings: {
          preferred_candidates: [{ provider: 'claude', model: 'claude-opus-4-6', effort: null }],
          lightweight_candidates: [],
          quota_reserve_percent: 15,
          push_remote_branch: false,
          default_preset: 'cross_review_slim',
        },
        providers: [
          {
            provider: 'codex',
            label: 'Codex',
            models: ['gpt-5.4'],
            model_options: [
              {
                id: 'gpt-5.4',
                label: 'GPT-5.4',
                provider_model_id: 'gpt-5.4',
                supports_fast: true,
                supported_reasoning_efforts: [
                  { id: 'high', label: 'High' },
                  { id: 'xhigh', label: 'Extra High' },
                ],
              },
            ],
            supports_effort: true,
            effort_mode: 'env_key',
            effort_options: ['high', 'xhigh'],
            supports_fast: true,
            model_env_key: 'CODEX_MODEL',
            effort_env_key: 'CODEX_REASONING_EFFORT',
            fast_env_key: 'CODEX_FAST',
            quota_state: null,
          },
          {
            provider: 'claude',
            label: 'Claude',
            models: ['claude-opus-4-6'],
            model_options: [{ id: 'claude-opus-4-6', label: 'Claude Opus 4.6' }],
            supports_effort: false,
            effort_mode: 'none',
            effort_options: [],
            supports_fast: false,
            model_env_key: 'ANTHROPIC_MODEL',
            effort_env_key: null,
            quota_state: null,
          },
        ],
      }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ),
  )

  const openRef = vue.ref(false)
  const submitted = []
  const { body, find, textOf } = mountDialog(
    t,
    () => () =>
      vue.h(CrossReviewDialog, {
        open: openRef.value,
        busy: false,
        error: null,
        onClose: () => {
          openRef.value = false
        },
        onSubmit: payload => {
          submitted.push(payload)
        },
      }),
    cleanupDom,
  )

  openRef.value = true
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()

  const summaryText = () => textOf(find(n => n.props?.class === 'cr-run-summary', body))
  const form = () => find(n => n.tag === 'form', body)

  // Default run omits strict_review_reviewer.
  assert.ok(summaryText().includes('1 shared priority subagent'))
  form().props.onSubmit({ preventDefault() {} })
  assert.equal(submitted.length, 1)
  assert.equal('strict_review_reviewer' in submitted[0], false)

  // Enable single-run override and configure codex / gpt-5.4 / high / fast.
  const toggleBtn = find(n => n.props?.['data-testid'] === 'cr-override-toggle', body)
  toggleBtn.props.onClick()
  await vue.nextTick()

  const providerSel = find(n => n.props?.['data-testid'] === 'cr-override-provider', body)
  providerSel.props['onUpdate:modelValue']('codex')
  await vue.nextTick()

  const modelSel = find(n => n.props?.['data-testid'] === 'cr-override-model', body)
  modelSel.props['onUpdate:modelValue']('gpt-5.4')
  await vue.nextTick()

  const effortSel = find(n => n.props?.['data-testid'] === 'cr-override-effort', body)
  effortSel.props['onUpdate:modelValue']('high')
  await vue.nextTick()

  const fastCheckbox = find(n => n.props?.['data-testid'] === 'cr-override-fast', body)
  fastCheckbox.props['onUpdate:modelValue'](true)
  await vue.nextTick()

  assert.ok(summaryText().includes('Override: Codex/gpt-5.4 (high) · Fast'))
  form().props.onSubmit({ preventDefault() {} })
  assert.equal(submitted.length, 2)
  assert.deepEqual(submitted[1].strict_review_reviewer, {
    provider: 'codex',
    model: 'gpt-5.4',
    effort: 'high',
    fast: true,
  })
  // Shared cached settings remain untouched.
  assert.equal(getCachedSubagentSettings().preferred_candidates[0].provider, 'claude')

  // Closing and reopening resets the single-run override back to shared priority.
  openRef.value = false
  await vue.nextTick()
  openRef.value = true
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()
  assert.ok(summaryText().includes('1 shared priority subagent'))
  form().props.onSubmit({ preventDefault() {} })
  assert.equal(submitted.length, 3)
  assert.equal('strict_review_reviewer' in submitted[2], false)
})
