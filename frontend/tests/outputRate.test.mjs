import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { createRequire } from 'node:module'
import test from 'node:test'
import ts from 'typescript'

const require = createRequire(import.meta.url)
const root = new URL('../src/', import.meta.url)

/** Load the real module (transpiled, not stubbed) so the tests exercise the
 *  code the pane and the footer actually run. */
function moduleLoader() {
  const urls = new Map()
  function urlFor(path) {
    if (urls.has(path)) return urls.get(path)
    const file = new URL(path, root)
    let { outputText } = ts.transpileModule(require('node:fs').readFileSync(file, 'utf8'), {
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

const load = moduleLoader()

/** Feed a run of deltas. ``arrivedAt`` models the batch clock: a live stream
 *  arrives as it is written (the default), while a hydration replay delivers a
 *  whole span at one instant. */
function stream(tracker, { from, to, everyMs, chars, arrivedAt = null }) {
  for (let at = from; at <= to; at += everyMs) {
    tracker.record('x'.repeat(chars), at, arrivedAt ?? at)
  }
}

test('the estimate keeps prose, Chinese and code inside a tokenizer range', async () => {
  const { estimateTokens, LATIN_CHARS_PER_TOKEN } = await load('features/chat/worklog/outputRate.ts')

  // Reference: cl100k-style tokenizers spend 10-12 tokens on this sentence.
  const english = 'The quick brown fox jumps over the lazy dog.'
  const englishTokens = estimateTokens(english)
  assert.ok(englishTokens >= 9 && englishTokens <= 13, `English prose read ${englishTokens} tokens`)

  // Chinese: one token per character plus the (fullwidth) punctuation.
  const chinese = '你好，世界。今天天气很好，我们一起看看这个方案。'
  const chineseTokens = estimateTokens(chinese)
  assert.ok(chineseTokens >= 18 && chineseTokens <= 30, `Chinese read ${chineseTokens} tokens`)
  // Chinese must never be measured at the Latin rate: 4 characters per token
  // would call a 50 tok/s answer a 12 tok/s one.
  assert.ok(chineseTokens > chinese.length / LATIN_CHARS_PER_TOKEN)

  // Code sits at the Latin rate too, which is what makes it comparable to prose.
  const code = 'for (const item of list) { if (item.length > 3) return item }'
  const codeTokens = estimateTokens(code)
  assert.ok(codeTokens >= 14 && codeTokens <= 22, `code read ${codeTokens} tokens`)

  // Mixed text adds up instead of picking one rate for the whole delta.
  const mixed = 'He said 你好 and left.'
  assert.ok(estimateTokens(mixed) > estimateTokens('He said  and left.'), 'the CJK part is counted')

  // A single character is a fraction of a token: rounding every 1-character
  // delta up would quadruple a character-by-character provider.
  assert.ok(estimateTokens('a') < 1)
  assert.equal(estimateTokens(''), 0)
  // An astral character is one code point, not two UTF-16 units.
  assert.equal(estimateTokens('😀'), 1 / LATIN_CHARS_PER_TOKEN)
  // A CJK extension-B character still costs one token.
  assert.equal(estimateTokens('𠀀'), 1)
})

test('a steady stream reads as its own speed and decays when it stops', async () => {
  const {
    OutputRateTracker, outputRateLabel, OUTPUT_RATE_WINDOW_MS, OUTPUT_RATE_HIDE_BELOW,
  } = await load('features/chat/worklog/outputRate.ts')
  const tracker = new OutputRateTracker()
  const start = 1_000_000
  // 8 ASCII characters every 100ms is 20 tokens per second.
  stream(tracker, { from: start, to: start + OUTPUT_RATE_WINDOW_MS, everyMs: 100, chars: 8 })

  const current = tracker.rate(start + OUTPUT_RATE_WINDOW_MS)
  assert.ok(current, 'a writing turn has a speed')
  assert.ok(
    Math.abs(current.perSecond - 20) < 1.5,
    `expected about 20 tok/s, read ${current.perSecond.toFixed(2)}`,
  )
  assert.match(outputRateLabel(current), /^~\d+ tok\/s$/, 'the phrase is whole tokens with a unit')
  assert.ok(Math.abs(Number.parseInt(outputRateLabel(current).replace(/[^\d]/g, ''), 10) - 20) <= 2)

  // Three seconds after the last delta the window still holds text, and the
  // reading has fallen: it follows the pace instead of freezing at its peak.
  const falling = tracker.rate(start + 7_000)
  assert.ok(falling, 'text written inside the window is still a real average')
  assert.ok(falling.perSecond < current.perSecond, 'an idle turn decays')

  // Past the window there is nothing honest left to print.
  assert.equal(
    tracker.rate(start + OUTPUT_RATE_WINDOW_MS * 2 + 500),
    null,
    'a turn that stopped writing hides its speed',
  )
  assert.ok(OUTPUT_RATE_HIDE_BELOW > 0)
})

test('a hydration replay of old text never reads as an instant burst', async () => {
  const { OutputRateTracker, OUTPUT_RATE_WINDOW_MS } = await load('features/chat/worklog/outputRate.ts')
  const now = 1_000_000
  // A minute of history at 50 tok/s (20 characters every 100ms), delivered in
  // one batch the way a refresh or a tab switch back-fills the transcript.
  const replay = new OutputRateTracker()
  stream(replay, { from: now - 60_000, to: now, everyMs: 100, chars: 20, arrivedAt: now })

  const rate = replay.rate(now)
  assert.ok(rate, 'the last seconds of a live turn are still measurable')
  // Measured over the window, not over the instant the batch arrived: the
  // whole minute in one batch would otherwise read as thousands of tok/s.
  assert.ok(
    Math.abs(rate.perSecond - 50) < 5,
    `a replayed minute must read as its own 50 tok/s, read ${rate.perSecond.toFixed(1)}`,
  )
  // Only the window is retained, so a replay cannot grow the tracker without
  // bound however long the turn was.
  assert.ok(rate.tokens <= (OUTPUT_RATE_WINDOW_MS / 100) * 5 + 5, 'only windowed text is counted')

  // History older than the window is not a speed at all: a refreshed page
  // showing a finished turn must not print one.
  const finished = new OutputRateTracker()
  stream(finished, { from: now - 600_000, to: now - 60_000, everyMs: 100, chars: 20, arrivedAt: now })
  assert.equal(finished.rate(now), null)
  assert.equal(finished.sampleCount, 0, 'stale deltas are dropped on arrival, not retained')
})

test('only this turn\'s writing counts, never a child thread\'s', async () => {
  const { isOutputRateEvent, outputRateText } = await load('features/chat/worklog/outputRate.ts')
  assert.equal(outputRateText({ type: 'text_delta', payload: {} }), null)
  assert.equal(outputRateText({ type: 'text_delta', payload: { text: 'hi' } }), 'hi')
  assert.equal(outputRateText({ type: 'thinking_delta', payload: { text: 'hmm' } }), 'hmm')
  assert.equal(outputRateText({ type: 'turn_started', payload: { summary: 'go' } }), null)
  assert.equal(
    outputRateText({ type: 'text_delta', payload: { text: 'child text', subagent_thread: 'thread-1' } }),
    null,
    'a child thread writes for itself',
  )
  assert.equal(isOutputRateEvent({ type: 'thinking_delta', payload: { subagent_thread: 'thread-1' } }), false)
  assert.equal(
    outputRateText({ type: 'text_delta', payload: { text: 'the whole plan again', snapshot: true } }),
    null,
    'a snapshot restates text the turn already has, so it is not new writing',
  )
})

test('a long continuous stream keeps its own pace instead of sawtoothing', async () => {
  const { OutputRateTracker } = await load('features/chat/worklog/outputRate.ts')
  const tracker = new OutputRateTracker()
  const start = 1_000_000
  // Ten seconds of steady writing, read while it moves: 20 characters every
  // 100ms is 50 tok/s. Past the first window a reading must average four
  // seconds of text, not the 1.5-second floor — restarting the run whenever
  // four seconds have merely *elapsed* would divide 4.0s of retained tokens by
  // 1.5s and make a steady 50 tok/s shout ~137 tok/s every four seconds.
  const checkpoints = [4_200, 5_000, 8_200, 10_000]
  for (let at = start; at <= start + 10_000; at += 100) {
    tracker.record('x'.repeat(20), at, at)
    if (!checkpoints.includes(at - start)) continue
    const rate = tracker.rate(at)
    assert.ok(rate, `a moving stream has a reading at +${at - start}ms`)
    assert.ok(
      Math.abs(rate.perSecond - 50) < 3,
      `at +${at - start}ms the steady 50 tok/s stream read ${rate.perSecond.toFixed(1)}`,
    )
  }
})

test('a compacted history record is not one instant of writing', async () => {
  const { outputRateText } = await load('features/chat/worklog/outputRate.ts')
  // Hydration with compact=true folds adjacent deltas into one payload stamped
  // with the first chunk's own time (services/agent_stream/store.py), so a run
  // of writing would land on a single instant: a spike while that stamp is
  // fresh, a cliff once it ages out of the window.
  assert.equal(
    outputRateText({
      type: 'text_delta',
      payload: { text: 'a minute of prose folded into one record', _history_chunk_count: 240 },
    }),
    null,
    'a multi-chunk record is a run, not a delta',
  )
  assert.equal(
    outputRateText({ type: 'thinking_delta', payload: { text: 'folded reasoning', _history_chunk_count: 2 } }),
    null,
  )
  // A single chunk is still one delta, and live deltas carry no such field.
  assert.equal(
    outputRateText({ type: 'text_delta', payload: { text: 'one chunk', _history_chunk_count: 1 } }),
    'one chunk',
  )
  assert.equal(outputRateText({ type: 'text_delta', payload: { text: 'live text' } }), 'live text')
  // A bogus count is a bogus record, not a licence to drop real text.
  assert.equal(
    outputRateText({ type: 'text_delta', payload: { text: 'odd', _history_chunk_count: 'many' } }),
    'odd',
  )
})

test('a new burst after a pause is measured on its own', async () => {
  const { OutputRateTracker } = await load('features/chat/worklog/outputRate.ts')
  const tracker = new OutputRateTracker()
  const start = 1_000_000
  // Two seconds at 50 tok/s (20 characters every 100ms), then a long tool call.
  stream(tracker, { from: start, to: start + 1_900, everyMs: 100, chars: 20 })
  // A second burst after ten seconds of silence, at the same pace.
  stream(tracker, { from: start + 12_000, to: start + 13_900, everyMs: 100, chars: 20 })

  const rate = tracker.rate(start + 14_000)
  assert.ok(rate, 'the resumed burst has a speed')
  // The silence must not be divided in: the run restarts at the first new
  // delta, so the figure is the new pace and not a diluted one.
  assert.ok(
    Math.abs(rate.perSecond - 50) < 4,
    `expected the resumed pace near 50 tok/s, read ${rate.perSecond.toFixed(1)}`,
  )
})

test('a skewed or future-stamped stream stays finite and printable', async () => {
  const { OutputRateTracker, outputRateLabel } = await load('features/chat/worklog/outputRate.ts')
  const tracker = new OutputRateTracker()
  const now = 1_000_000
  // Every delta claims a write time half a minute ahead of the browser.
  for (let index = 0; index < 10; index += 1) {
    tracker.record('abcdefgh', now + 30_000 + index * 100, now)
  }
  const rate = tracker.rate(now)
  assert.ok(rate, 'clamped future samples still describe writing')
  assert.ok(Number.isFinite(rate.perSecond), 'never Infinity')
  assert.ok(!Number.isNaN(rate.perSecond), 'never NaN')
  assert.match(outputRateLabel(rate), /^~\d+ tok\/s$/, 'a skewed stream never prints a fraction or a unitless number')
})

test('one instant of text folds into one sample, and the window stays bounded', async () => {
  const { OutputRateTracker, OUTPUT_RATE_SAMPLE_MERGE_MS } = await load('features/chat/worklog/outputRate.ts')
  const tracker = new OutputRateTracker()
  const at = 1_000_000
  // A provider that streams one character per event, all flushed in one batch.
  for (let index = 0; index < 5_000; index += 1) tracker.record('a', at, at)
  assert.equal(tracker.sampleCount, 1, 'same-instant deltas share one sample')
  const rate = tracker.rate(at)
  assert.ok(rate)
  assert.equal(rate.tokens, 5_000 / 4, 'folding keeps every character')

  // A 60ms cadence (the backend coalescer's window) stays proportional to the
  // window length rather than to the number of deltas.
  const fast = new OutputRateTracker()
  stream(fast, { from: at, to: at + 4_000, everyMs: 60, chars: 2 })
  assert.ok(
    fast.sampleCount <= 4_000 / OUTPUT_RATE_SAMPLE_MERGE_MS + 1,
    `60ms deltas produced ${fast.sampleCount} samples`,
  )

  // Thirty seconds of the same cadence: the tracker keeps the window, not the
  // turn, so a long answer does not accumulate a sample per delta it ever wrote.
  const longTurn = new OutputRateTracker()
  stream(longTurn, { from: at, to: at + 30_000, everyMs: 60, chars: 2 })
  assert.ok(
    longTurn.sampleCount <= 4_000 / OUTPUT_RATE_SAMPLE_MERGE_MS + 2,
    `a 30s turn held ${longTurn.sampleCount} samples`,
  )
})

test('the rate is never printed as zero', async () => {
  const { OutputRateTracker, outputRateLabel, OUTPUT_RATE_HIDE_BELOW } = await load('features/chat/worklog/outputRate.ts')
  const now = 1_000_000
  // A rate below the threshold is not worth a phrase: "~0 tok/s" claims the
  // model is stuck while it is merely slow.
  const slow = new OutputRateTracker()
  slow.record('ab', now, now)
  const slowRate = slow.rate(now)
  assert.ok(slowRate === null || slowRate.perSecond >= OUTPUT_RATE_HIDE_BELOW)
  // A tracker that never saw a delta has nothing to say, and neither has one
  // asked with a broken clock.
  assert.equal(new OutputRateTracker().rate(now), null)
  assert.equal(new OutputRateTracker().rate(Number.NaN), null)
  assert.ok(
    outputRateLabel({ tokens: 12, perSecond: OUTPUT_RATE_HIDE_BELOW }).startsWith('~1 '),
    'the smallest printable speed is one token per second',
  )
})

test('a provider timestamp without an offset is read as UTC', async () => {
  const { parseServerTimestampMs } = await load('utils/duration.ts')
  // The Hub writes UTC; a naive value must not be read as the client's zone,
  // or the whole window would land hours away from "now".
  assert.equal(
    parseServerTimestampMs('2026-11-10T17:18:49.175424'),
    Date.UTC(2026, 10, 10, 17, 18, 49, 175),
  )
  assert.equal(parseServerTimestampMs('2026-11-10T17:18:49Z'), Date.UTC(2026, 10, 10, 17, 18, 49))
  assert.equal(parseServerTimestampMs('2026-11-10T17:18:49+00:00'), Date.UTC(2026, 10, 10, 17, 18, 49))
  assert.equal(parseServerTimestampMs(''), null)
  assert.equal(parseServerTimestampMs(null), null)
  assert.equal(parseServerTimestampMs('not a timestamp'), null)
})
