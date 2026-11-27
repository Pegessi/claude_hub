import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const readSource = path => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8')
const moduleUrl = text => {
  const { outputText } = ts.transpileModule(text, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  })
  return `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
}

const displaySource = readSource('utils/tokenUsageDisplay.ts')
const displayUrl = moduleUrl(displaySource)
const display = await import(displayUrl)

test('formatTokenCount and formatExactTokens format numbers honestly', () => {
  assert.equal(display.formatTokenCount(0), '0')
  assert.equal(display.formatTokenCount(950), '950')
  assert.equal(display.formatTokenCount(1450), '1.4k')
  assert.equal(display.formatTokenCount(125_400), '125k')
  assert.equal(display.formatTokenCount(2_340_000), '2.34M')
  assert.equal(display.formatExactTokens(125400), '125,400')
  assert.equal(display.coverageBadgeLabel('complete'), 'Complete')
  assert.equal(display.coverageBadgeLabel('partial'), 'Partial')
  assert.equal(display.coverageBadgeLabel('unavailable'), 'Unmetered')
  assert.equal(display.coverageBadgeLabel('no_turns'), 'No turns')
})

test('cacheHitPercent calculates cache ratio only when input > 0', () => {
  assert.equal(display.cacheHitPercent({ input: 2000, cached: 1500 }), 75)
  assert.equal(display.cacheHitPercent({ input: 0, cached: 0 }), null)
})

test('parseTimelineTurnUsage combines main and child-agent usage without double counting', () => {
  const rawUsage = {
    input: 1000,
    cached: 600,
    cache_write: 100,
    output: 120,
    reasoning: 30,
    total: 520,
    source: 'maso',
    model: 'kimi-k2.5',
    main: {
      input: 1000,
      cached: 600,
      cache_write: 100,
      output: 120,
      reasoning: 30,
      total: 520,
      source: 'maso',
      model: 'kimi-k2.5',
    },
    children: {
      input: 500,
      cached: 200,
      output: 80,
      reasoning: 0,
      total: 380,
      source: 'maso',
      by_thread: {
        'child-1': {
          input: 500,
          cached: 200,
          output: 80,
          reasoning: 0,
          total: 380,
          source: 'maso',
          model: 'deepseek-v3.2',
        },
      },
    },
  }

  const parsed = display.parseTimelineTurnUsage(rawUsage, null)
  assert.ok(parsed)
  assert.equal(parsed.input, 1500)
  assert.equal(parsed.cached, 800)
  assert.equal(parsed.cacheWrite, 100)
  assert.equal(parsed.output, 200)
  assert.equal(parsed.total, 900)
  assert.equal(parsed.childTotal, 380)
  assert.equal(parsed.childCount, 1)
  assert.equal(parsed.model, 'kimi-k2.5')

  assert.match(display.formatTurnUsageCompact(parsed), /In 1\.5k/)
  assert.match(display.formatTurnUsageCompact(parsed), /\+1 sub \(380\)/)
  assert.match(display.formatTurnUsageTooltip(parsed), /Child-agent work \(1\)/)
})
