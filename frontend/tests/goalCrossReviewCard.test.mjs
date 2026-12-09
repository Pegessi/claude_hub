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

function mountCard(t, setupRender) {
  const prevStorage = globalThis.localStorage
  const prevSession = globalThis.sessionStorage
  const prevWin = globalThis.window
  const prevDoc = globalThis.document
  const prevComputed = globalThis.getComputedStyle
  const store = new Map()
  const session = new Map()
  globalThis.localStorage = {
    getItem: k => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: k => store.delete(k),
  }
  globalThis.sessionStorage = {
    getItem: k => session.get(k) ?? null,
    setItem: (k, v) => session.set(k, String(v)),
    removeItem: k => session.delete(k),
  }
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' })
  globalThis.document = {
    hidden: false,
    documentElement: { dataset: {} },
    querySelector: () => null,
    addEventListener() {},
    removeEventListener() {},
  }
  globalThis.window = {
    localStorage: globalThis.localStorage,
    sessionStorage: globalThis.sessionStorage,
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {
      return true
    },
  }
  function makeNode(tag) {
    const node = {
      nodeType: tag === '#text' ? 3 : tag === '#comment' ? 8 : 1,
      tag,
      props: {},
      children: [],
      parentNode: null,
      text: '',
    }
    return node
  }
  const root = makeNode('div')
  const renderer = vue.createRenderer({
    createElement: makeNode,
    createText(text) {
      const n = makeNode('#text')
      n.text = text
      return n
    },
    createComment(text) {
      const n = makeNode('#comment')
      n.text = text
      return n
    },
    setText(node, text) {
      node.text = text
    },
    setElementText(el, text) {
      el.children = []
      if (text) {
        const n = makeNode('#text')
        n.text = text
        n.parentNode = el
        el.children.push(n)
      }
    },
    insert(child, parent, anchor = null) {
      if (!parent) return
      const existing = parent.children.indexOf(child)
      if (existing !== -1) parent.children.splice(existing, 1)
      child.parentNode = parent
      const idx = anchor ? parent.children.indexOf(anchor) : -1
      if (idx === -1) parent.children.push(child)
      else parent.children.splice(idx, 0, child)
    },
    remove(child) {
      if (!child.parentNode) return
      const idx = child.parentNode.children.indexOf(child)
      if (idx !== -1) child.parentNode.children.splice(idx, 1)
      child.parentNode = null
    },
    patchProp(el, key, _prev, next) {
      if (next == null) delete el.props[key]
      else el.props[key] = next
    },
    parentNode: node => node.parentNode,
    nextSibling(node) {
      if (!node.parentNode) return null
      const idx = node.parentNode.children.indexOf(node)
      return idx >= 0 ? node.parentNode.children[idx + 1] ?? null : null
    },
  })
  const app = renderer.createApp({ setup: () => () => setupRender() })
  app.use(createPinia())
  app.mount(root)
  t.after(() => {
    app.unmount()
    globalThis.localStorage = prevStorage
    globalThis.sessionStorage = prevSession
    globalThis.window = prevWin
    globalThis.document = prevDoc
    globalThis.getComputedStyle = prevComputed
  })

  function textOf(node) {
    if (!node) return ''
    if (node.tag === '#text') return node.text
    if (node.tag === '#comment') return ''
    return node.children.map(textOf).join('')
  }
  function find(pred, node = root) {
    if (pred(node)) return node
    for (const child of node.children ?? []) {
      const hit = find(pred, child)
      if (hit) return hit
    }
    return null
  }
  return { root, find, textOf }
}

const GoalCrossReviewCard = (
  await import(
    await compileModuleUrl(new URL('features/chat/components/GoalCrossReviewCard.vue', sourceRoot))
  )
).default

const { openCrossReviewSession, partitionCrossReviewFindings } = await import(
  await compileModuleUrl(new URL('features/chat/presentation/crossReviewSession.ts', sourceRoot))
)

test('GoalCrossReviewCard renders live blind R1 banner, full PASS summary, coverage scope, P2/P3 slimming suggestions, and earlier rounds', async t => {
  const longSummary =
    'Audited all 28 changed files across merge-base..HEAD against the five-dimension checklist. ' +
    'Verified cross-layer contracts, hot-path SQLite tail bounds, and unit test wiring in scripts/verify.sh. ' +
    'No blocking correctness or security defects remain; two structural slimming opportunities are noted below.'

  const goalRef = vue.ref({
    id: 'goal-cr-1',
    tab_id: 'tab-parent',
    objective: 'Cross-review branch',
    status: 'active',
    token_usage: null,
    usage_quality: 'unavailable',
    turns_completed: 0,
    dispatch_state: 'dispatched',
    strict_review: true,
    strict_review_preset: 'cross_review_slim',
    strict_review_rounds: 0,
    strict_review_max_rounds: 3,
    strict_review_in_progress: true,
    status_message: 'Running blind cross-model review (round 1/3)…',
    strict_review_history: [],
    created_at: '2026-12-09T00:00:00Z',
    updated_at: '2026-12-09T00:00:00Z',
  })

  const { root, find, textOf } = mountCard(t, () =>
    vue.h(GoalCrossReviewCard, { goal: goalRef.value, managedChat: false }),
  )

  // 1. Cold-start blind R1 live status banner before any round completes.
  const liveStatus = find(n => n.props?.['data-testid'] === 'cross-review-live-status', root)
  assert.ok(liveStatus)
  assert.ok(textOf(liveStatus).includes('Running blind cross-model review (round 1/3)'))

  // 2. Transition to R2 PASS after R1 BLOCK: full summary (>240 chars), coverage scope, and P2/P3 suggestions are clearly shown.
  goalRef.value = {
    ...goalRef.value,
    status: 'complete',
    dispatch_state: 'idle',
    strict_review_in_progress: false,
    strict_review_rounds: 2,
    strict_review_history: [
      {
        round_number: 1,
        worker_turn_id: 'blind-r1',
        reviewer_subagent_id: 'sub-r1',
        reviewer_tab_id: 'tab-rev-r1',
        reviewer_provider: 'codex',
        reviewer_model: 'gpt-5.4',
        reviewed_scope: 'repo @ feat/x · 1111111..2222222 · 28 files, +640/-210',
        verdict: 'BLOCK',
        summary: 'Found race condition in R1.',
        findings: [
          {
            severity: 'P1',
            file: 'backend/auth.py:55',
            summary: 'Missing lock around refresh.',
            fix: 'Acquire refresh lock.',
          },
        ],
        created_at: '2026-12-09T00:01:00Z',
      },
      {
        round_number: 2,
        worker_turn_id: 'turn-fix-1',
        reviewer_subagent_id: 'sub-r2',
        reviewer_tab_id: 'tab-rev-r2',
        reviewer_provider: 'codex',
        reviewer_model: 'gpt-5.4',
        reviewed_scope: 'repo @ feat/x · 1111111..3333333 · 29 files, +665/-214',
        verdict: 'PASS',
        summary: longSummary,
        findings: [
          {
            severity: 'P2',
            file: 'backend/helper.py:18',
            summary: 'Redundant pass-through wrapper _proxy_call adds 19 lines for a single caller.',
            fix: 'Inline _proxy_call into service.py:102.',
          },
          {
            severity: 'P3',
            file: 'frontend/Card.vue:44',
            summary: 'Dead CSS selector .legacy-pill is unused.',
            fix: 'Delete .legacy-pill rule.',
          },
        ],
        created_at: '2026-12-09T00:03:00Z',
      },
    ],
  }
  await vue.nextTick()

  assert.equal(textOf(find(n => n.props?.['data-testid'] === 'cross-review-verdict', root)).trim(), 'PASS')
  assert.equal(textOf(find(n => n.props?.['data-testid'] === 'cross-review-reviewer', root)).trim(), 'codex/gpt-5.4')
  assert.ok(
    textOf(find(n => n.props?.['data-testid'] === 'cross-review-scope', root)).includes(
      '1111111..3333333 · 29 files, +665/-214',
    ),
  )
  // Full summary is rendered without 240-char truncation.
  assert.equal(textOf(find(n => n.props?.['data-testid'] === 'cross-review-summary', root)).trim(), longSummary)

  const suggestionsText = textOf(find(n => n.props?.['data-testid'] === 'cross-review-suggestions', root))
  assert.ok(suggestionsText.includes('Slimming & advisory suggestions (2)'))
  assert.ok(suggestionsText.includes('Redundant pass-through wrapper _proxy_call'))
  assert.ok(suggestionsText.includes('Dead CSS selector .legacy-pill'))
  assert.ok(find(n => n.props?.['data-testid'] === 'open-cross-review-session', root))

  // Expand earlier rounds to inspect R1 blocker history.
  const earlierToggle = find(n => n.props?.['data-testid'] === 'toggle-earlier-review-rounds', root)
  assert.ok(earlierToggle)
  earlierToggle.props.onClick()
  await vue.nextTick()
  assert.ok(textOf(root).includes('Found race condition in R1.'))
})

test('openCrossReviewSession activates live reviewer tabs, unarchives archived tabs, and falls back to subagent lookup', async t => {
  const partitioned = partitionCrossReviewFindings([
    { severity: 'P0', summary: 'crash' },
    { severity: 'P2', summary: 'slim' },
  ])
  assert.equal(partitioned.blockers.length, 1)
  assert.equal(partitioned.suggestions.length, 1)

  const activated = []
  const unarchived = []
  const modes = []

  // 1. Live kept reviewer tab switches directly.
  const okLive = await openCrossReviewSession(
    { reviewer_tab_id: 'tab-live-rev', reviewer_subagent_id: 'sub-1' },
    {
      terminalStore: {
        tabs: [{ id: 'tab-live-rev' }],
        setActiveTab: id => activated.push(id),
      },
      appStore: { setMode: m => modes.push(m) },
    },
  )
  assert.equal(okLive, true)
  assert.deepEqual(activated, ['tab-live-rev'])
  assert.deepEqual(modes, ['terminal'])

  // 2. Historical round with only reviewer_subagent_id resolves tab_id via API and unarchives when closed.
  t.mock.method(globalThis, 'fetch', async url => {
    assert.ok(String(url).endsWith('/subagents/sub-archived'))
    return new Response(JSON.stringify({ id: 'sub-archived', tab_id: 'tab-archived-rev' }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  })
  const okArchived = await openCrossReviewSession(
    { reviewer_tab_id: null, reviewer_subagent_id: 'sub-archived' },
    {
      terminalStore: {
        tabs: [],
        fetchTabs: async () => {},
        setActiveTab: id => activated.push(id),
        unarchiveTab: async id => {
          unarchived.push(id)
          return true
        },
      },
      appStore: { setMode: m => modes.push(m) },
    },
  )
  assert.equal(okArchived, true)
  assert.deepEqual(unarchived, ['tab-archived-rev'])
})
