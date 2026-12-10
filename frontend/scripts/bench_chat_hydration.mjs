/**
 * Measure Chat hydration cost on real API payloads.
 *
 * Two client strategies open the same conversation:
 *
 * ``legacy``
 *   Forward paging with 5k-event pages from the first event until the
 *   transcript ends, painting only after the last page (the loop sets
 *   ``historyReady`` when ``has_more`` goes false).
 * ``tail``
 *   One backward page: the newest turns, painted immediately, with older pages
 *   requested only when a reader scrolls back.
 *
 * Payloads come from ``backend/scripts/profile_conversation_load.py --export``,
 * which writes the exact JSON responses (``compact=true``, the client's own
 * query) plus each page's server-side time into ``manifest.json``. Nothing in
 * this repository carries transcript data: point ``--pages`` at a temporary
 * export directory.
 *
 * Usage:
 *   node scripts/bench_chat_hydration.mjs --pages /tmp/chat-hydration-pages/<stream>
 *
 * Reports: round trips, bytes, JSON parse time, array-append time, server time,
 * time to first painted batch, and the real timeline reducer's cost for each
 * strategy on the events it would have displayed.
 */

import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import process from 'node:process'
import ts from 'typescript'

const moduleUrls = new Map()

/** Resolve a relative specifier against the importing module's own path. */
function relativeModulePath(path, specifier) {
  const base = path.split('/').slice(0, -1)
  for (const part of specifier.replace(/^\.\//, '').split('/')) {
    if (part === '..') base.pop()
    else if (part !== '.') base.push(part)
  }
  return base.join('/')
}

/** Transpile one ``@/``-aliased TypeScript module graph for direct import. */
async function moduleUrl(path) {
  if (moduleUrls.has(path)) return moduleUrls.get(path)
  const source = await readFile(new URL(`../src/${path}.ts`, import.meta.url), 'utf8')
  let { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  })
  for (const [, specifier] of outputText.matchAll(/from ['"]([^'"]+)['"]/g)) {
    const url = specifier.startsWith('@/')
      ? await moduleUrl(specifier.slice(2))
      : specifier.startsWith('.')
        ? await moduleUrl(relativeModulePath(path, specifier))
        : import.meta.resolve(specifier)
    outputText = outputText.replaceAll(`'${specifier}'`, JSON.stringify(url))
      .replaceAll(`"${specifier}"`, JSON.stringify(url))
  }
  const url = `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
  moduleUrls.set(path, url)
  return url
}

const { IncrementalTimelineReducer } = await import(await moduleUrl('features/chat/timeline/reducer'))
const { selectTimelineWindow, timelineWindowStart } = await import(await moduleUrl('utils/timelineWindow'))

function parseArgs(argv) {
  const options = { pages: null, repeat: 3 }
  for (let index = 0; index < argv.length; index += 1) {
    if (argv[index] === '--pages') options.pages = argv[++index]
    else if (argv[index] === '--repeat') options.repeat = Number(argv[++index])
  }
  if (!options.pages) throw new Error('--pages <export directory> is required')
  return options
}

/** Read and parse one exported page the way the client's fetch path does. */
async function loadPage(directory, entry) {
  const raw = await readFile(join(directory, entry.file), 'utf8')
  const started = performance.now()
  const parsed = JSON.parse(raw)
  return { parsed, parseMs: performance.now() - started, bytes: Buffer.byteLength(raw) }
}

/**
 * Waterfall one strategy: pages are serial requests, so each contributes its
 * server time plus its client parse time before the next one starts.
 */
async function hydrate(directory, entries) {
  const started = performance.now()
  let serverMs = 0
  let parseMs = 0
  let bytes = 0
  let events = []
  for (const entry of entries) {
    const page = await loadPage(directory, entry)
    serverMs += entry.server_ms ?? 0
    parseMs += page.parseMs
    bytes += page.bytes
    // The client appends each batch to a fresh array (`events.value = [...]`)
    // so a re-render never mutates a snapshot it is still rendering.
    events = [...events, ...page.parsed.events]
  }
  return {
    events,
    roundTrips: entries.length,
    bytes,
    serverMs,
    parseMs,
    wallMs: performance.now() - started,
    firstPaintMs: serverMs + parseMs,
  }
}

/** Cost of turning the displayed events into the visible tail window. */
function render(events) {
  const reducer = new IncrementalTimelineReducer()
  const started = performance.now()
  const turns = reducer.reduce(events)
  const reduceMs = performance.now() - started
  const windowStarted = performance.now()
  const visible = selectTimelineWindow(turns, timelineWindowStart(turns.length, null), () => false)
  return { turns: turns.length, visible: visible.length, reduceMs, windowMs: performance.now() - windowStarted }
}

function report(label, strategy, rendered) {
  console.log(`\n${label}`)
  console.log(`  round trips     : ${strategy.roundTrips}`)
  console.log(`  payload         : ${(strategy.bytes / 1e6).toFixed(2)} MB`)
  console.log(`  events parsed   : ${strategy.events.length}`)
  console.log(`  server time     : ${strategy.serverMs.toFixed(0)} ms`)
  console.log(`  JSON parse      : ${strategy.parseMs.toFixed(0)} ms`)
  console.log(`  time to paint   : ${strategy.firstPaintMs.toFixed(0)} ms  (server + parse, serial pages)`)
  console.log(`  wall clock      : ${strategy.wallMs.toFixed(0)} ms`)
  console.log(`  turns / visible : ${rendered.turns} / ${rendered.visible}`)
  console.log(`  timeline reduce : ${rendered.reduceMs.toFixed(1)} ms`)
  console.log(`  tail window     : ${rendered.windowMs.toFixed(2)} ms`)
}

async function main() {
  const options = parseArgs(process.argv.slice(2))
  const manifest = JSON.parse(await readFile(join(options.pages, 'manifest.json'), 'utf8'))
  let rows = null
  for (let attempt = 0; attempt < options.repeat; attempt += 1) {
    // Warm the file cache first; the reported numbers are the last pass.
    const legacy = await hydrate(options.pages, manifest.forward_pages)
    const tail = await hydrate(options.pages, [manifest.tail_page])
    rows = { legacy, tail }
  }
  report('legacy: forward paging until the transcript ends', rows.legacy, render(rows.legacy.events))
  report('tail: one backward page, older pages on demand', rows.tail, render(rows.tail.events))
  const saved = rows.legacy.firstPaintMs / Math.max(rows.tail.firstPaintMs, 0.001)
  console.log(`\ntime to first paint: ${saved.toFixed(1)}x faster; ` +
    `${(rows.legacy.bytes / Math.max(rows.tail.bytes, 1)).toFixed(0)}x less payload`)
}

await main()
