import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { extname } from 'node:path'
import test from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'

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
  const prevHtmlElement = globalThis.HTMLElement
  const prevDocumentClass = globalThis.Document
  const listeners = new Map()
  const winListeners = new Map()
  const store = new Map()
  const focusHistory = []
  class FakeHTMLElement {}
  class FakeDocument {}
  globalThis.HTMLElement = FakeHTMLElement
  globalThis.Document = FakeDocument
  globalThis.document = Object.assign(new FakeDocument(), {
    activeElement: null,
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
  globalThis.window = {
    localStorage: globalThis.localStorage,
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, new Set())
      winListeners.get(type).add(fn)
    },
    removeEventListener(type, fn) {
      winListeners.get(type)?.delete(fn)
    },
    dispatchEvent() {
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
    globalThis.HTMLElement = prevHtmlElement
    globalThis.Document = prevDocumentClass
  }
  return { listeners, focusHistory, cleanupDom }
}

function mountVNode(t, setupRender, focusHistory = [], cleanupDom = null) {
  const body = makeNode('body')
  function makeNode(tag) {
    const elListeners = new Map()
    const node = {
      tag,
      children: [],
      props: {},
      value: '',
      selectedIndex: -1,
      get options() {
        return (node.children || []).filter(c => c.tag === 'option')
      },
      addEventListener(type, fn) {
        if (!elListeners.has(type)) elListeners.set(type, new Set())
        elListeners.get(type).add(fn)
      },
      removeEventListener(type, fn) {
        elListeners.get(type)?.delete(fn)
      },
      dispatch(type, evt = {}) {
        for (const fn of elListeners.get(type) || []) {
          fn({ target: node, preventDefault() {}, stopPropagation() {}, ...evt })
        }
      },
      getRootNode() {
        return globalThis.document
      },
      focus() {
        focusHistory.push(node)
        if (globalThis.document) globalThis.document.activeElement = node
      },
      contains(other) {
        let cur = other
        while (cur) {
          if (cur === node) return true
          cur = cur.parent
        }
        return false
      },
      querySelectorAll(selector) {
        const out = []
        const visit = n => {
          if (selector === '[role="option"]' && n.props?.role === 'option') out.push(n)
          for (const ch of n.children || []) visit(ch)
        }
        visit(node)
        return out
      },
      scrollIntoView() {},
    }
    return node
  }
  const renderer = vue.createRenderer({
    createElement: tag => makeNode(tag),
    createText: text => ({ text }),
    createComment: text => ({ comment: text }),
    setText(node, text) {
      node.text = text
    },
    setElementText(node, text) {
      node.text = text
      node.children = []
    },
    patchProp(node, name, _prev, value) {
      node.props[name] = value
    },
    insert(node, parent, anchor = null) {
      if (node.parent) {
        const oldIdx = node.parent.children.indexOf(node)
        if (oldIdx >= 0) node.parent.children.splice(oldIdx, 1)
      }
      node.parent = parent
      parent.children ??= []
      const idx = anchor ? parent.children.indexOf(anchor) : -1
      if (idx < 0) parent.children.push(node)
      else parent.children.splice(idx, 0, node)
    },
    remove(node) {
      const idx = node.parent?.children.indexOf(node) ?? -1
      if (idx >= 0) node.parent.children.splice(idx, 1)
    },
    parentNode: node => node.parent ?? null,
    nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
    querySelector: selector => (selector === 'body' ? body : null),
  })
  const root = makeNode('root')
  const app = renderer.createApp({ setup: setupRender })
  app.mount(root)
  t.after(() => {
    app.unmount()
    if (cleanupDom) cleanupDom()
  })

  function textOf(node) {
    if (!node) return ''
    if (typeof node.text === 'string') return node.text
    return (node.children || []).map(textOf).join('')
  }

  function findAll(predicate, start = root, acc = []) {
    if (predicate(start)) acc.push(start)
    for (const ch of start.children || []) findAll(predicate, ch, acc)
    return acc
  }

  function find(predicate, start = root) {
    return findAll(predicate, start)[0] ?? null
  }

  return { root, body, find, findAll, textOf }
}

const UnifiedModelSelector = (
  await import(await compileModuleUrl(new URL('components/UnifiedModelSelector.vue', sourceRoot)))
).default
const SubagentSettingsDialog = (
  await import(await compileModuleUrl(new URL('components/SubagentSettingsDialog.vue', sourceRoot)))
).default
const { resetModelCatalogCache } = await import(
  await compileModuleUrl(new URL('composables/useModelCatalog.ts', sourceRoot))
)
const { useLaunchEnvPresets } = await import(
  await compileModuleUrl(new URL('composables/useLaunchEnvPresets.ts', sourceRoot))
)

function eventStub(extra = {}) {
  return {
    preventDefault() {},
    stopPropagation() {},
    ...extra,
  }
}

test('mounted UnifiedModelSelector handles click, keyboard navigation, effort variants, presets, and 503 Retry recovery', async t => {
  const { focusHistory, cleanupDom } = createDomMocks()
  const prevFetch = globalThis.fetch
  let catalogShouldFail = true
  let catalogFetches = 0

  globalThis.fetch = async url => {
    const path = String(url)
    if (path.startsWith('/api/env-presets')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: 'preset-prod',
          name: 'Prod Gateway',
          text: 'MASO_BASE_URL=http://127.0.0.1:19004',
          custom_presets: [{ id: 'preset-prod', name: 'Prod Gateway', text: 'MASO_BASE_URL=http://127.0.0.1:19004' }],
          hidden_builtin_ids: [],
        }),
      }
    }
    if (path.endsWith('/api/models/catalog')) {
      catalogFetches += 1
      if (catalogShouldFail) {
        return { ok: false, status: 503, json: async () => ({ detail: 'Catalog offline' }) }
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          quota_reserve_percent: 15,
          providers: [
            {
              provider: 'maso',
              label: 'MASO',
              models: ['model-alpha', 'model-beta'],
              model_options: [
                {
                  id: 'model-alpha',
                  label: 'Alpha Reasoning',
                  default_reasoning_effort: 'medium',
                  supported_reasoning_efforts: [
                    { id: 'medium', label: 'Medium', provider_model_id: 'model-alpha_reasoning_medium' },
                    { id: 'high', label: 'High', provider_model_id: 'model-alpha_reasoning_high' },
                  ],
                },
                {
                  id: 'model-beta',
                  label: 'Beta Fast',
                  supported_reasoning_efforts: [],
                },
              ],
              supports_effort: true,
              effort_mode: 'model_variants',
              effort_options: ['medium', 'high'],
              model_env_key: 'MASO_MODEL',
              effort_env_key: null,
              quota_state: 'within',
              quota_summary: {
                state: 'within',
                available: true,
                stale: false,
                enforcing: true,
                limits: [
                  { scope: 'ep-a', label: 'model-alpha', state: 'within', used: 12, remaining: 88, resets_at: null },
                ],
              },
            },
          ],
        }),
      }
    }
    if (path.endsWith('/api/subagents/settings') || path.endsWith('/api/quota')) {
      return { ok: false, status: 503, json: async () => ({ detail: 'Fallback offline' }) }
    }
    throw new Error(`Unexpected fetch in mounted test: ${path}`)
  }
  t.after(() => {
    globalThis.fetch = prevFetch
    resetModelCatalogCache()
  })
  resetModelCatalogCache()
  await useLaunchEnvPresets().savePreset(
    'Prod Gateway',
    'MASO_BASE_URL=http://127.0.0.1:19004',
    'preset-prod',
  )

  const state = vue.reactive({
    provider: 'maso',
    model: '',
    effort: '',
    resolvedModel: '',
    envPreset: '',
  })

  const { find, findAll, textOf } = mountVNode(
    t,
    () => () =>
      vue.h(UnifiedModelSelector, {
        provider: state.provider,
        modelValue: state.model,
        effort: state.effort,
        showEnvPreset: true,
        envPreset: state.envPreset,
        testIdPrefix: 'ums-test',
        'onUpdate:modelValue': v => {
          state.model = v
        },
        'onUpdate:effort': v => {
          state.effort = v
        },
        'onUpdate:envPreset': v => {
          state.envPreset = v
        },
        onSelect: payload => {
          state.resolvedModel = payload.resolvedModel
        },
      }),
    focusHistory,
    cleanupDom,
  )

  await vue.nextTick()
  await new Promise(r => setTimeout(r, 10))
  await vue.nextTick()

  // 1. Open popover via keyboard ArrowDown on combobox trigger; initial 503 surfaces alert + Retry button
  const trigger = find(n => n.props?.['data-testid'] === 'ums-test-trigger')
  assert.ok(trigger, 'combobox trigger rendered')
  trigger.props.onKeydown(eventStub({ key: 'ArrowDown' }))
  await vue.nextTick()
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()

  const popover = find(n => n.props?.['data-testid'] === 'ums-test-popover')
  assert.ok(popover, 'popover opened')
  const searchInput = find(n => n.props?.['data-testid'] === 'ums-test-search')
  assert.equal(globalThis.document.activeElement, searchInput, 'opening popover focuses search input')

  const alertBox = find(n => n.props?.role === 'alert', popover)
  assert.ok(alertBox, '503 catalog error renders alert')
  const retryBtn = find(n => n.tag === 'button' && textOf(n).trim() === 'Retry', alertBox)
  assert.ok(retryBtn, 'Retry button rendered inside alert')

  // 2. Click Retry -> catalog recovers cleanly and renders live MASO models
  catalogShouldFail = false
  retryBtn.props.onClick(eventStub())
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()
  assert.equal(catalogFetches, 2)
  assert.equal(find(n => n.props?.role === 'alert', popover), null, 'alert cleared after Retry')

  // 3. Keyboard ArrowDown -> Enter selects "Alpha Reasoning" and restores focus to trigger
  searchInput.props.onKeydown(eventStub({ key: 'ArrowDown' }))
  await vue.nextTick()
  searchInput.props.onKeydown(eventStub({ key: 'Enter' }))
  await vue.nextTick()
  await vue.nextTick()

  assert.equal(state.model, 'model-alpha')
  assert.equal(state.resolvedModel, 'model-alpha')
  assert.equal(find(n => n.props?.['data-testid'] === 'ums-test-popover'), null, 'popover closed on Enter')
  assert.equal(globalThis.document.activeElement, trigger, 'focus restored to trigger after Enter')

  // 4. Select inline "High" effort pill -> emits effort="high" and resolvedModel="model-alpha_reasoning_high"
  const effortGroup = find(n => n.props?.['data-testid'] === 'ums-test-effort-group')
  assert.ok(effortGroup, 'inline effort radiogroup rendered for variant model')
  const highPill = find(n => n.tag === 'button' && textOf(n).trim() === 'High', effortGroup)
  assert.ok(highPill, 'High effort pill rendered')
  highPill.props.onClick(eventStub())
  await vue.nextTick()

  assert.equal(state.effort, 'high')
  assert.equal(state.resolvedModel, 'model-alpha_reasoning_high')
  const quotaBadge = find(n => n.props?.['data-testid'] === 'ums-test-quota')
  assert.ok(quotaBadge && textOf(quotaBadge).includes('88%'), 'per-model quota pill rendered')

  // 5. Escape from open popover closes without mutating selection and restores focus to trigger
  trigger.props.onClick(eventStub())
  await vue.nextTick()
  await vue.nextTick()
  const reopenedSearch = find(n => n.props?.['data-testid'] === 'ums-test-search')
  assert.ok(reopenedSearch)
  reopenedSearch.props.onKeydown(eventStub({ key: 'Escape' }))
  await vue.nextTick()
  await vue.nextTick()
  assert.equal(find(n => n.props?.['data-testid'] === 'ums-test-popover'), null)
  assert.equal(globalThis.document.activeElement, trigger, 'Escape restores focus to trigger')
  assert.equal(state.resolvedModel, 'model-alpha_reasoning_high')

  // 6. Custom model ID commit + Environment Preset selection
  trigger.props.onClick(eventStub())
  await vue.nextTick()
  const searchForCustom = find(n => n.props?.['data-testid'] === 'ums-test-search')
  searchForCustom.props['onUpdate:modelValue']('ep-custom-2026')
  await vue.nextTick()
  const customOpt = find(n => n.props?.['data-testid'] === 'ums-test-custom-option')
  assert.ok(customOpt, 'custom model option appears for novel query')
  customOpt.props.onClick(eventStub())
  await vue.nextTick()
  assert.equal(state.model, 'ep-custom-2026')
  assert.equal(state.resolvedModel, 'ep-custom-2026')

  const presetSelect = find(n => n.props?.['data-testid'] === 'ums-test-env-preset')
  assert.ok(presetSelect, 'env preset select rendered')
  assert.ok(findAll(n => n.tag === 'option', presetSelect).some(o => o.props.value === 'preset-prod'))
  presetSelect.props.onChange({ target: { value: 'preset-prod' } })
  await vue.nextTick()
  assert.equal(state.envPreset, 'preset-prod')
})

test('mounted SubagentSettingsDialog switches Primary/Lightweight tiers, clamps quota reserve, and saves exact payload', async t => {
  const { focusHistory, cleanupDom } = createDomMocks()
  const prevFetch = globalThis.fetch
  const savedPayloads = []

  globalThis.fetch = async (url, init = {}) => {
    const path = String(url)
    const method = init.method || 'GET'
    if (path.endsWith('/api/subagents/settings') && method === 'GET') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          settings: {
            preferred_candidates: [{ provider: 'maso', model: 'model-alpha', effort: 'high' }],
            lightweight_candidates: [],
            quota_reserve_percent: 15,
            push_remote_branch: false,
            default_preset: 'cross_review_slim',
          },
          providers: [
            {
              provider: 'maso',
              label: 'MASO',
              models: ['model-alpha', 'model-flash'],
              model_options: [
                {
                  id: 'model-alpha',
                  label: 'Alpha',
                  supported_reasoning_efforts: [
                    { id: 'high', label: 'High', provider_model_id: 'model-alpha_reasoning_high' },
                  ],
                },
                {
                  id: 'model-flash',
                  label: 'Flash Lite',
                  supported_reasoning_efforts: [],
                },
              ],
              supports_effort: true,
              effort_mode: 'model_variants',
              effort_options: ['high'],
              quota_state: 'within',
            },
          ],
        }),
      }
    }
    if (path.endsWith('/api/subagents/settings') && method === 'PUT') {
      const parsed = JSON.parse(init.body)
      savedPayloads.push(parsed)
      return {
        ok: true,
        status: 200,
        json: async () => ({
          settings: parsed,
          providers: [],
        }),
      }
    }
    throw new Error(`Unexpected fetch: ${method} ${path}`)
  }
  t.after(() => {
    globalThis.fetch = prevFetch
  })

  const { body, find, textOf } = mountVNode(
    t,
    () => () => vue.h(SubagentSettingsDialog),
    focusHistory,
    cleanupDom,
  )
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()

  // Teleported to body
  const lightTab = find(n => n.props?.['data-testid'] === 'sa-tier-lightweight', body)
  assert.ok(lightTab, 'Lightweight tier tab rendered inside teleported dialog')
  lightTab.props.onClick(eventStub())
  await vue.nextTick()

  const modelSelect = find(n => n.props?.id === 'subagent-model', body)
  modelSelect.props['onUpdate:modelValue']('model-flash')
  await vue.nextTick()

  const addBtn = find(n => n.tag === 'button' && textOf(n).trim() === 'Add priority', body)
  addBtn.props.onClick(eventStub())
  await vue.nextTick()

  const reserveInput = find(n => n.props?.['data-testid'] === 'sa-quota-reserve-input', body)
  reserveInput.props['onUpdate:modelValue'](150)
  reserveInput.props.onBlur(eventStub())
  await vue.nextTick()
  const formClamp = find(n => n.tag === 'form', body)
  await formClamp.props.onSubmit(eventStub())
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()
  assert.equal(savedPayloads[0].quota_reserve_percent, 50, 'out-of-range 150 clamps to MAX_QUOTA_RESERVE_PERCENT=50 on save')
  savedPayloads.length = 0
  reserveInput.props['onUpdate:modelValue'](25)
  reserveInput.props.onBlur(eventStub())
  await vue.nextTick()

  const form = find(n => n.tag === 'form', body)
  await form.props.onSubmit(eventStub())
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()

  assert.equal(savedPayloads.length, 1)
  assert.deepEqual(savedPayloads[0].preferred_candidates, [
    { provider: 'maso', model: 'model-alpha', effort: 'high' },
  ])
  assert.deepEqual(savedPayloads[0].lightweight_candidates, [
    { provider: 'maso', model: 'model-flash', effort: null },
  ])
  assert.equal(savedPayloads[0].quota_reserve_percent, 25)
})

test('mounted UnifiedModelSelector shows Fast toggle only for supported models and emits resolved -fast ids', async t => {
  const { focusHistory, cleanupDom } = createDomMocks()

  const prevFetch = globalThis.fetch
  globalThis.fetch = async (url) => {
    const path = typeof url === 'string' ? url : url.toString()
    if (path.endsWith('/api/models/catalog')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          quota_reserve_percent: 15,
          providers: [
            {
              provider: 'cursor',
              label: 'Cursor',
              models: ['grok-4.7', 'plain-model'],
              model_options: [
                {
                  id: 'grok-4.7',
                  label: 'Grok 4.7',
                  provider_model_id: 'grok-4.7-high',
                  supports_fast: true,
                  fast_provider_model_id: 'grok-4.7-high-fast',
                  default_reasoning_effort: 'high',
                  supported_reasoning_efforts: [
                    { id: 'high', label: 'High', provider_model_id: 'grok-4.7-high', fast_provider_model_id: 'grok-4.7-high-fast' },
                  ],
                },
                {
                  id: 'plain-model',
                  label: 'Plain Model',
                  provider_model_id: 'plain-model',
                  supports_fast: false,
                  supported_reasoning_efforts: [],
                },
              ],
              supports_effort: true,
              effort_mode: 'model_id_suffix',
              effort_options: ['high'],
              supports_fast: true,
              model_env_key: 'CURSOR_MODEL',
              effort_env_key: null,
              fast_env_key: null,
              quota_state: 'within',
            },
          ],
        }),
      }
    }
    throw new Error(`Unexpected fetch: ${path}`)
  }
  t.after(() => {
    globalThis.fetch = prevFetch
  })

  resetModelCatalogCache()
  const selectedModel = vue.ref('grok-4.7')
  const selectedEffort = vue.ref('high')
  const selectedFast = vue.ref(false)
  const emitted = []
  const { root, find } = mountVNode(
    t,
    () => () => vue.h(UnifiedModelSelector, {
      provider: 'cursor',
      modelValue: selectedModel.value,
      effort: selectedEffort.value,
      fast: selectedFast.value,
      mode: 'embedded',
      eager: true,
      testIdPrefix: 'fast-ums',
      onSelect: payload => {
        emitted.push(payload)
        selectedModel.value = payload.model
        selectedEffort.value = payload.effort
        selectedFast.value = Boolean(payload.fast)
      },
    }),
    focusHistory,
    cleanupDom,
  )
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()

  const fastToggle = find(n => n.props?.['data-testid'] === 'fast-ums-fast-toggle', root)
  assert.ok(fastToggle, 'Fast toggle must render for Fast-capable Cursor model')
  fastToggle.props.onClick(eventStub())
  await vue.nextTick()
  assert.equal(emitted.length, 1)
  assert.equal(emitted[0].fast, true)
  assert.equal(emitted[0].resolvedModel, 'grok-4.7-high-fast')

  // Switch to non-Fast model -> Fast toggle disappears.
  selectedModel.value = 'plain-model'
  selectedEffort.value = ''
  selectedFast.value = false
  await vue.nextTick()
  assert.equal(
    find(n => n.props?.['data-testid'] === 'fast-ums-fast-toggle', root),
    null,
    'Fast toggle must hide for models that do not support Fast',
  )
})

test('mounted SubagentSettingsDialog toggles Fast for supported models and saves fast=true', async t => {
  const { focusHistory, cleanupDom } = createDomMocks()

  const savedPayloads = []
  const prevFetch = globalThis.fetch
  globalThis.fetch = async (url, init = {}) => {
    const path = typeof url === 'string' ? url : url.toString()
    const method = (init.method || 'GET').toUpperCase()
    if (path.endsWith('/api/subagents/settings') && method === 'GET') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          settings: {
            preferred_candidates: [],
            lightweight_candidates: [],
            quota_reserve_percent: 15,
            default_preset: 'cross_review_slim',
          },
          providers: [
            {
              provider: 'codex',
              label: 'Codex',
              models: ['gpt-5.4', 'gpt-5.4-mini'],
              model_options: [
                { id: 'gpt-5.4', label: 'gpt-5.4', supports_fast: true, supported_reasoning_efforts: [{ id: 'high', label: 'High' }] },
                { id: 'gpt-5.4-mini', label: 'gpt-5.4-mini', supports_fast: false, supported_reasoning_efforts: [{ id: 'medium', label: 'Medium' }] },
              ],
              supports_effort: true,
              effort_mode: 'env_key',
              effort_options: ['medium', 'high'],
              supports_fast: true,
              model_env_key: 'CODEX_MODEL',
              effort_env_key: 'CODEX_REASONING_EFFORT',
              fast_env_key: 'CODEX_FAST',
              quota_state: 'within',
            },
          ],
        }),
      }
    }
    if (path.endsWith('/api/subagents/settings') && method === 'PUT') {
      const parsed = JSON.parse(init.body)
      savedPayloads.push(parsed)
      return { ok: true, status: 200, json: async () => ({ settings: parsed, providers: [] }) }
    }
    throw new Error(`Unexpected fetch: ${method} ${path}`)
  }
  t.after(() => {
    globalThis.fetch = prevFetch
  })

  const { body, find, textOf } = mountVNode(
    t,
    () => () => vue.h(SubagentSettingsDialog),
    focusHistory,
    cleanupDom,
  )
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()

  const modelSelect = find(n => n.props?.id === 'subagent-model', body)
  modelSelect.props['onUpdate:modelValue']('gpt-5.4')
  await vue.nextTick()

  const fastCheckbox = find(n => n.props?.['data-testid'] === 'sa-fast-toggle', body)
  assert.ok(fastCheckbox, 'Fast checkbox renders for gpt-5.4')
  fastCheckbox.props['onUpdate:modelValue'](true)
  await vue.nextTick()

  const addBtn = find(n => n.tag === 'button' && textOf(n).trim() === 'Add priority', body)
  addBtn.props.onClick(eventStub())
  await vue.nextTick()

  const form = find(n => n.tag === 'form', body)
  await form.props.onSubmit(eventStub())
  await new Promise(r => setTimeout(r, 15))
  await vue.nextTick()

  assert.equal(savedPayloads.length, 1)
  assert.deepEqual(savedPayloads[0].preferred_candidates, [
    { provider: 'codex', model: 'gpt-5.4', effort: null, fast: true },
  ])
})

test('mounted SubagentSettingsDialog retains distinct env preset routes through reorder, remove, save and reopen', async t => {
  const { focusHistory, cleanupDom } = createDomMocks()
  const previousFetch = globalThis.fetch
  const presetId = 'custom-1a29d09a658'
  const presetName = 'deepseek-v4.1-flash-1214'
  const savedPayloads = []
  let storedSettings = {
    preferred_candidates: [],
    lightweight_candidates: [],
    quota_reserve_percent: 15,
    push_remote_branch: false,
    default_preset: 'cross_review_slim',
  }
  globalThis.fetch = async (url, init = {}) => {
    const path = String(url)
    if (path === `/api/env-presets/${presetId}`) {
      return { ok: true, json: async () => ({ id: presetId, ...JSON.parse(init.body) }) }
    }
    if (path === '/api/subagents/settings') {
      if (init.method === 'PUT') {
        storedSettings = JSON.parse(init.body)
        savedPayloads.push(storedSettings)
      }
      return {
        ok: true,
        json: async () => ({
          settings: storedSettings,
          providers: ['claude', 'codex', 'maso'].map(provider => ({
            provider,
            label: provider,
            models: ['model-alpha'],
            model_options: [{ id: 'model-alpha', label: 'Alpha', supported_reasoning_efforts: [] }],
          })),
        }),
      }
    }
    throw new Error(`Unexpected fetch: ${init.method || 'GET'} ${path}`)
  }
  t.after(() => { globalThis.fetch = previousFetch })
  await useLaunchEnvPresets().savePreset(presetName, 'MODEL=flash', presetId)

  const open = vue.ref(true)
  const { body, find, textOf } = mountVNode(
    t,
    () => () => open.value ? vue.h(SubagentSettingsDialog) : null,
    focusHistory,
    cleanupDom,
  )
  await new Promise(resolve => setTimeout(resolve, 15))
  await vue.nextTick()
  const providerSelect = () => find(node => node.props?.id === 'subagent-provider', body)
  const presetSelect = () => find(node => node.props?.['data-testid'] === 'sa-env-preset', body)
  // The preset control is the shared EnvPresetSelect (a native select with a
  // change handler), not a hand-written v-model select.
  const selectPreset = id => presetSelect().props.onChange({ target: { value: id } })
  const chip = index => find(node => node.props?.['data-testid'] === `sa-candidate-env-preset-${index}`, body)
  assert.equal(presetSelect(), null, 'the initial Codex provider has no preset picker')
  providerSelect().props['onUpdate:modelValue']('claude')
  await vue.nextTick()
  assert.ok(presetSelect(), 'supported provider exposes the preset picker')
  assert.ok(presetSelect().options.some(option => option.props.value === presetId && textOf(option).trim() === presetName))
  assert.equal(presetSelect().options.some(option => option.props.value === 'none'), false)

  selectPreset(presetId)
  providerSelect().props['onUpdate:modelValue']('maso')
  await vue.nextTick()
  assert.equal(presetSelect().value, '', 'changing between supported providers clears the preset')
  selectPreset(presetId)
  providerSelect().props['onUpdate:modelValue']('codex')
  await vue.nextTick()
  assert.equal(presetSelect(), null, 'unsupported providers hide the picker')
  providerSelect().props['onUpdate:modelValue']('claude')
  await vue.nextTick()
  assert.equal(presetSelect().value, '', 'a hidden preset cannot leak into a later provider')

  const addWithPreset = async id => {
    find(node => node.props?.id === 'subagent-model', body).props['onUpdate:modelValue']('model-alpha')
    selectPreset(id)
    await vue.nextTick()
    find(node => node.tag === 'button' && textOf(node).trim() === 'Add priority', body).props.onClick(eventStub())
    await vue.nextTick()
  }
  await addWithPreset(presetId)
  await addWithPreset('local-proxy-7890')
  await addWithPreset('')
  assert.equal(textOf(chip(0)).trim(), presetName)
  assert.equal(textOf(chip(1)).trim(), 'Local proxy :7890')
  assert.equal(chip(2), null, 'provider-default entries have no preset chip')
  find(node => node.props?.['aria-label'] === 'Remove subagent 3', body).props.onClick(eventStub())
  await vue.nextTick()
  find(node => node.props?.['aria-label'] === 'Move subagent 2 up', body).props.onClick(eventStub())
  await vue.nextTick()
  assert.equal(textOf(chip(1)).trim(), presetName)
  await find(node => node.tag === 'form', body).props.onSubmit(eventStub())
  await vue.nextTick()
  assert.deepEqual(savedPayloads[0].preferred_candidates, [
    { provider: 'claude', model: 'model-alpha', effort: null, env_preset: 'local-proxy-7890' },
    { provider: 'claude', model: 'model-alpha', effort: null, env_preset: presetId },
  ])

  open.value = false
  await vue.nextTick()
  open.value = true
  await vue.nextTick()
  await new Promise(resolve => setTimeout(resolve, 15))
  assert.equal(textOf(chip(0)).trim(), 'Local proxy :7890')
  assert.equal(textOf(chip(1)).trim(), presetName)
  await find(node => node.tag === 'form', body).props.onSubmit(eventStub())
  assert.deepEqual(savedPayloads[1], savedPayloads[0], 'reopening and saving preserves both distinct routes')
})
