import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { createRequire } from 'node:module'
import { setImmediate } from 'node:timers'
import test from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'

const require = createRequire(import.meta.url)
const { parse, compileScript } = require('vue/compiler-sfc')
const readFileSync = require('node:fs').readFileSync
const root = new URL('../src/', import.meta.url)

/** Load the real .vue/.ts modules (compiled, not stubbed) so the tests drive
 *  the component's own reactivity graph and the real reducer. */
function moduleLoader() {
  const urls = new Map()
  function urlFor(path) {
    if (urls.has(path)) return urls.get(path)
    const file = new URL(path, root)
    let source = readFileSync(file, 'utf8')
    if (path.endsWith('.vue')) {
      const descriptor = parse(source, { filename: path }).descriptor
      source = compileScript(descriptor, { id: path, inlineTemplate: true }).content
    }
    let { outputText } = ts.transpileModule(source, {
      compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
    })
    for (const [, specifier] of outputText.matchAll(/from\s+['"]([^'"]+)['"]/g)) {
      let target
      if (specifier.startsWith('@/')) target = specifier.slice(2)
      else if (specifier.startsWith('.')) target = new URL(specifier, file).pathname.slice(root.pathname.length)
      const resolved = target
        ? urlFor(/\.(vue|ts)$/.test(target) ? target : `${target}.ts`)
        : import.meta.resolve(specifier)
      outputText = outputText
        .replaceAll(`'${specifier}'`, JSON.stringify(resolved))
        .replaceAll(`"${specifier}"`, JSON.stringify(resolved))
    }
    const url = `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
    urls.set(path, url)
    return url
  }
  return async path => import(urlFor(path))
}

/** Minimal DOM: enough for a text-only component tree, and it keeps the
 *  rendered text addressable so assertions read what a user would see. */
function createRenderer() {
  const create = (tag, text) => ({
    tag, text, props: {}, children: [], parent: null,
    addEventListener() {}, removeEventListener() {}, setAttribute() {}, removeAttribute() {},
    focus() {}, querySelectorAll() { return [] },
    getBoundingClientRect() { return { top: 0, bottom: 0 } },
  })
  const body = create('body')
  return { body, renderer: vue.createRenderer({
    createElement: tag => create(tag, ''),
    createText: text => create('#text', text),
    createComment: text => create('#comment', text),
    setText(node, text) { node.text = text },
    setElementText(node, text) { node.text = text },
    patchProp(node, name, _old, value) { node.props[name] = value },
    insert(node, parent, anchor = null) {
      if (node.parent) {
        const i = node.parent.children.indexOf(node)
        if (i >= 0) node.parent.children.splice(i, 1)
      }
      node.parent = parent
      const index = anchor ? parent.children.indexOf(anchor) : -1
      if (index >= 0) parent.children.splice(index, 0, node)
      else parent.children.push(node)
    },
    remove(node) {
      const i = node.parent?.children.indexOf(node) ?? -1
      if (i >= 0) node.parent.children.splice(i, 1)
      node.parent = null
    },
    parentNode: node => node.parent,
    nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
    querySelector: () => body,
  }) }
}

const flush = async () => {
  await vue.nextTick()
  await new Promise(resolve => setImmediate(resolve))
  await vue.nextTick()
}

/** Text a reader would see: walk the vnode tree, skipping comments. */
function renderedText(vnode) {
  if (!vnode || vnode.type === vue.Comment) return ''
  if (typeof vnode.children === 'string') return vnode.children
  const own = Array.isArray(vnode.children) ? '' : (typeof vnode.children === 'number' ? String(vnode.children) : '')
  const children = Array.isArray(vnode.children)
    ? vnode.children.filter(child => typeof child === 'object').map(renderedText).join('')
    : ''
  const nested = vnode.component ? renderedText(vnode.component.subTree) : ''
  return `${own}${children}${nested}`
}

const event = (sequence, type, payload = {}, extra = {}) => ({
  stream_sequence: sequence, type, payload, session_id: 's', tab_id: 't',
  turn_id: 'turn', agent_type: 'claude', created_at: new Date().toISOString(),
  redacted: false, ...extra,
})

/** Mount the real footer over a real reducer and a real rate tracker, the way
 *  the pane drives it: the owner reports both the event count and the speed,
 *  and every batch replaces `turns` with a fresh array of in-place-mutated
 *  turn objects. */
async function mountFooter({ eventCount = 3, trackerClock = null } = {}) {
  const load = moduleLoader()
  const ChatTurnWorking = (await load('features/chat/components/ChatTurnWorking.vue')).default
  const owners = await load('features/chat/owners.ts')
  const reducerModule = await load('features/chat/timeline/reducer.ts')
  const rateModule = await load('features/chat/worklog/outputRate.ts')
  const turns = vue.ref([])
  const reducer = new reducerModule.IncrementalTimelineReducer()
  const tracker = new rateModule.OutputRateTracker()
  const { renderer } = createRenderer()
  // The pane hands the footer a replaced shallowRef per batch, which is what
  // invalidates the footer's computed speed; the fixture stands in for it with
  // one published reading, exactly as the owner does.
  const rate = vue.shallowRef(null)
  const clock = () => trackerClock ?? Date.now()
  const publish = () => { rate.value = tracker.rate(clock()) }
  const app = renderer.createApp({
    setup() {
      vue.provide(owners.chatTimelineKey, {
        turns,
        turnEventCount: () => eventCount,
        turnOutputRate: () => rate.value,
      })
      return () => vue.h(ChatTurnWorking, { startedAt: new Date(Date.now() - 65_000).toISOString() })
    },
  })
  const vm = app.mount({ children: [], parent: null })
  return {
    turns,
    tracker,
    publish,
    async apply(batch) {
      turns.value = reducer.reduce([...batch])
      await flush()
      return renderedText(vm.$.subTree).replace(/\s+/g, ' ').trim()
    },
    async rerender() {
      await flush()
      return renderedText(vm.$.subTree).replace(/\s+/g, ' ').trim()
    },
    unmount() { app.unmount() },
  }
}

/** A live writing burst: 20 ASCII characters every 100ms, which is 5 tokens
 *  per delta, recorded as the pane does — stamped with the provider's write
 *  time and delivered at one clock. */
function writeBurst(footer, { now, spanMs = 2_000, chars = 20 }) {
  for (let at = now - spanMs; at < now; at += 100) footer.tracker.record('x'.repeat(chars), at, now)
  footer.publish()
}

test('the speed rides after the event count on the counts line', async t => {
  const footer = await mountFooter()
  t.after(() => footer.unmount())

  const events = [event(1, 'turn_started', { summary: 'answer in English' })]
  events.push(event(2, 'text_delta', { text: 'Hello there, ' }))
  const text = await footer.apply(events)
  // No samples yet: the line still reports what has happened, and claims no speed.
  assert.match(text, /3 events so far/)
  assert.doesNotMatch(text, /tok\/s/, `a turn with no arrived text prints no speed: ${text}`)

  writeBurst(footer, { now: Date.now() })
  const streaming = await footer.rerender()
  assert.match(
    streaming,
    /3 events so far · ~\d+ tok\/s$/,
    `the speed must follow "events so far": ${streaming}`,
  )
  const reading = Number.parseInt(streaming.match(/~(\d+) tok\/s/)[1], 10)
  // 100 tokens over the two seconds it took to write them.
  assert.ok(reading >= 40 && reading <= 60, `a 50 tok/s burst reads near its own pace, got ${reading}`)
  assert.doesNotMatch(streaming, /~0 tok\/s/, 'zero is never a speed')
})

test('a blocked turn shows no speed, even right after it wrote', async t => {
  const footer = await mountFooter()
  t.after(() => footer.unmount())

  const events = [event(1, 'turn_started', { summary: 'asks first' })]
  events.push(event(2, 'text_delta', { text: 'Let me check the file. ' }))
  writeBurst(footer, { now: Date.now() })
  const writing = await footer.apply(events)
  assert.match(writing, /events so far · ~\d+ tok\/s$/, writing)

  // The provider stopped writing and asked for approval: the footer must drop
  // the pace it can no longer be producing, not leave a stale rate behind.
  events.push(event(3, 'approval_required', { tool_call_id: 'a1', kind: 'command', title: 'Run tests' }))
  const blocked = await footer.apply(events)
  assert.match(blocked, /Waiting for your answer/, blocked)
  assert.doesNotMatch(blocked, /tok\/s/, `a blocked turn claims no speed: ${blocked}`)
})

test('text older than the window is not a speed, so a replay cannot fake one', async t => {
  // A hydration replay delivers a finished minute of text at one instant: the
  // footer must not read the arrival as thousands of tokens per second.
  const now = Date.now()
  const footer = await mountFooter({ trackerClock: now })
  t.after(() => footer.unmount())

  const events = [event(1, 'turn_started', { summary: 'finished a minute ago' })]
  events.push(event(2, 'text_delta', { text: 'the whole answer arrived at once' }))
  for (let at = now - 60_000; at < now - 4_500; at += 100) {
    footer.tracker.record('x'.repeat(20), at, now)
  }
  footer.publish()
  const text = await footer.apply(events)
  assert.match(text, /events so far/, text)
  assert.doesNotMatch(text, /tok\/s/, `replayed history is not a live speed: ${text}`)

  // The last seconds of a turn that is still writing are measurable, and read
  // as their own pace instead of as the batch arrival.
  writeBurst(footer, { now, spanMs: 2_000 })
  const live = await footer.rerender()
  assert.match(live, /events so far · ~\d+ tok\/s$/, live)
})

test('the speed phrase is quiet, tabular, and explained on hover', () => {
  const source = readFileSync(new URL('../src/features/chat/components/ChatTurnWorking.vue', import.meta.url), 'utf8')
  const template = source.slice(0, source.indexOf('<script'))
  // Read order, not just presence: the rate must come after the counts phrase,
  // so the line reads "23 events so far · 48 tok/s".
  assert.ok(
    template.indexOf('turn-working-counts-text') < template.indexOf('turn-working-rate'),
    'the speed follows the event count',
  )
  assert.match(
    template,
    /class="turn-working-rate"[\s\S]{0,120}?title="rateTitle"/,
    'the estimated figure explains its method on hover',
  )
  // A live region that announced a per-second figure would never stop talking,
  // exactly like the stopwatch beside it.
  assert.match(
    template,
    /class="turn-working-rate"[\s\S]{0,140}?aria-hidden="true"/,
    'the speed is not announced every second',
  )
  const rule = source.match(/\.turn-working-rate\s*\{[^}]*\}/)
  assert.ok(rule, 'the speed has its own rule')
  // Digits must not shuffle the phrase sideways once per second.
  assert.match(rule[0], /font-variant-numeric:\s*tabular-nums/, rule[0])
})

test('the footer keeps its own clock and never re-renders the turn list', () => {
  // The one-second tick belongs to this component: a live footer that made the
  // timeline re-render every second would defeat the memoized turn above it.
  const source = readFileSync(new URL('../src/features/chat/components/ChatTurnWorking.vue', import.meta.url), 'utf8')
  assert.match(source, /setInterval\(\(\) => \{ now\.value = Date\.now\(\) \}, 1000\)/)
  assert.doesNotMatch(source, /watchEffect/, 'no reactive side channel: only the computed projections')
})
