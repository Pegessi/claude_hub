import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { setImmediate } from 'node:timers'
import test from 'node:test'
import ts from 'typescript'

// The repo has no DOM test runner, so the display logic is exercised as a real
// module and the component is mounted with Vue's custom renderer (the pattern
// used by feishuBotUiTestHarness.mjs): the compiled setup/lifecycle really
// runs, only painting is skipped.
const require = createRequire(import.meta.url)
const { parse, compileScript, compileTemplate } = require('vue/compiler-sfc')
const vueUrl = import.meta.resolve('vue')
const vue = await import(vueUrl)

const readSource = path => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8')
const moduleUrl = text => {
  const { outputText } = ts.transpileModule(text, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
  })
  return `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
}

const displaySource = readSource('utils/quotaDisplay.ts')
const displayUrl = moduleUrl(displaySource)
const display = await import(displayUrl)
const imports = { vue: vueUrl, '@/utils/quotaDisplay': displayUrl }
const rewrite = text => text.replace(/from\s+(['"])([^'"]+)\1/g, (full, _quote, name) =>
  imports[name] ? `from ${JSON.stringify(imports[name])}` : full)

const menuSource = readSource('components/QuotaMenu.vue')
const { descriptor } = parse(menuSource, { filename: 'QuotaMenu.vue' })
const compiled = compileScript(descriptor, { id: 'quota-menu', genDefaultAs: '__component' })
const QuotaMenu = (await import(moduleUrl(rewrite(`${compiled.content}\nexport default __component`)))).default
const templateCode = compileTemplate({
  source: descriptor.template.content,
  filename: 'QuotaMenu.vue',
  id: 'quota-menu',
  compilerOptions: { bindingMetadata: compiled.bindings },
}).code
const { render: renderQuotaMenu } = await import(moduleUrl(rewrite(templateCode)))

const flush = async () => {
  for (let step = 0; step < 4; step += 1) await new Promise(resolve => setImmediate(resolve))
}

const NOW = Date.parse('2026-05-20T12:00:00Z')
const at = offsetMs => new Date(NOW + offsetMs).toISOString()
const MINUTE = 60_000
const HOUR = 3_600_000
const DAY = 86_400_000

const limit = (overrides = {}) => ({
  scope: 'weekly',
  label: 'Weekly limit',
  state: 'within',
  used_percent: 58,
  remaining_percent: 42,
  resets_at: null,
  ...overrides,
})
const provider = (overrides = {}) => ({
  provider: 'codex',
  available: true,
  state: 'within',
  message: '',
  as_of: at(-5 * MINUTE),
  stale: false,
  limits: [],
  plan: null,
  credit_balance: null,
  enforcing: null,
  ...overrides,
})

// Shaped after a real reading: Codex reports one weekly window plus plan and
// prepaid credit; MASO reports one row per model, two of them uncapped and one
// with nothing to report yet.
const codexProvider = provider({
  limits: [limit({ resets_at: at(2 * DAY) })],
  plan: 'pro',
  credit_balance: '62500.0000000000',
})
const masoProvider = provider({
  provider: 'maso',
  as_of: at(-30_000),
  enforcing: true,
  limits: [
    limit({ scope: 'gpt-example-model-d050a243e4ed', label: 'gpt-example-model-d050a243e4ed', used_percent: 14, remaining_percent: 86 }),
    limit({ scope: 'example-model-69e766ba3b77', label: 'example-model-69e766ba3b77', used_percent: 2, remaining_percent: 98 }),
    limit({ scope: 'example-model-423e08e011d5', label: 'example-model-423e08e011d5', state: 'no_limit', used_percent: null, remaining_percent: null }),
    limit({ scope: 'example-model-70f30bb0c645', label: 'example-model-70f30bb0c645', state: 'no_limit', used_percent: null, remaining_percent: null }),
    limit({ scope: 'example-model-2bc4b63260d0', label: 'example-model-2bc4b63260d0', state: 'no_data', used_percent: null, remaining_percent: null }),
  ],
})
const fullPayload = { providers: [codexProvider, masoProvider] }

const viewOf = (payload, now = NOW) => display.buildQuotaView(payload, now)
const rowsOf = view => Object.fromEntries(view.rows.map(row => [row.key, row]))

test('a reported window shows remaining first, with used and a reset countdown', () => {
  const [codex] = viewOf(fullPayload)
  const weekly = codex.rows[0]
  assert.equal(codex.title, 'Codex')
  assert.equal(codex.statusText, 'Within limit')
  assert.equal(weekly.label, 'Weekly limit')
  assert.equal(weekly.value, '42% left')
  assert.equal(weekly.usedText, '58% used')
  assert.equal(weekly.resetText, 'Resets in 2d')
  assert.equal(weekly.resetTitle, at(2 * DAY))
  assert.equal(weekly.barPercent, 42)
})

test('balance colors distinguish healthy, moderate, low and critical remaining shares', () => {
  const cases = [
    [100, 'healthy'], [86, 'healthy'], [50.1, 'healthy'],
    [50, 'caution'], [39, 'caution'], [20.1, 'caution'],
    [20, 'low'], [15, 'low'], [10.1, 'low'],
    [10, 'critical'], [5, 'critical'], [0, 'critical'], [-5, 'critical'],
  ]
  const [view] = viewOf({ providers: [provider({ limits: cases.map(([remaining], index) =>
    limit({ scope: `window-${index}`, remaining_percent: remaining })) })] })
  assert.deepEqual(view.rows.map(row => row.tone), cases.map(([, tone]) => tone))
  assert.equal(view.state, 'within', 'balance colors must preserve the reported provider status')
})

test('reported warnings keep their severity even with missing or contradictory percentages', () => {
  const [view] = viewOf({ providers: [provider({ limits: [
    limit({ scope: 'near', state: 'near', remaining_percent: 80 }),
    limit({ scope: 'over', state: 'over', remaining_percent: 80 }),
    limit({ scope: 'near-missing', state: 'near', remaining_percent: null }),
    limit({ scope: 'over-missing', state: 'over', remaining_percent: null }),
    limit({ scope: 'unknown', remaining_percent: NaN }),
  ] })] })
  assert.deepEqual(view.rows.map(row => row.tone), ['low', 'critical', 'low', 'critical', 'neutral'])
})

test('a label that describes a limit keeps the identifier in its tooltip', () => {
  // MASO labels an endpoint its catalog does not list as "Unlisted endpoint ·
  // <code>"; the tooltip still has to name the endpoint the provider reported.
  const provider = {
    provider: 'maso',
    as_of: at(-30_000),
    enforcing: true,
    limits: [
      limit({
        scope: 'ep-test-b8c6q',
        label: 'Unlisted endpoint · b8c6q',
        used_percent: 49,
        remaining_percent: 51,
      }),
      limit({ scope: 'ep-test-vfr5s', label: 'example-stable', used_percent: 0, remaining_percent: 100 }),
    ],
  }
  const rows = rowsOf(viewOf({ providers: [provider] })[0])

  assert.equal(rows['ep-test-b8c6q'].label, 'Unlisted endpoint · b8c6q')
  assert.equal(
    rows['ep-test-b8c6q'].labelTitle,
    'Unlisted endpoint · b8c6q (ep-test-b8c6q)',
  )
  // A model name and its endpoint both appear, so either identity is readable.
  assert.equal(rows['ep-test-vfr5s'].labelTitle, 'example-stable (ep-test-vfr5s)')
})

test('a deployment shared by several models keeps every name and its id', () => {
  // Router's ledger keeps one ceiling per deployment, so one row can cover more
  // than one selectable model; the names are the label and the deployment stays
  // the identifier behind it.
  const provider = {
    provider: 'maso',
    as_of: at(-30_000),
    enforcing: true,
    limits: [
      limit({
        scope: 'ep-test-lmdcb',
        label: 'example-model-75c87952ca70 · example-model',
        used_percent: 4,
        remaining_percent: 96,
      }),
    ],
  }
  const rows = rowsOf(viewOf({ providers: [provider] })[0])

  assert.equal(rows['ep-test-lmdcb'].label, 'example-model-75c87952ca70 · example-model')
  assert.equal(
    rows['ep-test-lmdcb'].labelTitle,
    'example-model-75c87952ca70 · example-model (ep-test-lmdcb)',
  )
  assert.equal(rows['ep-test-lmdcb'].value, '96% left')
})

test('a missing percentage never renders as zero and keeps its reason', () => {
  const [, maso] = viewOf(fullPayload)
  const rows = rowsOf(maso)
  assert.equal(rows['example-model-423e08e011d5'].value, 'No limit')
  assert.equal(rows['example-model-2bc4b63260d0'].value, 'No data yet')
  for (const key of ['example-model-423e08e011d5', 'example-model-70f30bb0c645', 'example-model-2bc4b63260d0']) {
    assert.equal(rows[key].remainingPercent, null)
    assert.equal(rows[key].barPercent, null, `${key} must not draw a bar`)
    assert.equal(rows[key].tone, 'neutral')
    assert.equal(rows[key].usedText, '')
    assert.doesNotMatch(rows[key].value, /\d/, `${key} must not show a number`)
  }
})

test('an unrecognized state degrades to Unknown instead of a number or a crash', () => {
  const payload = { providers: [provider({
    state: 'teapot',
    limits: [limit({ scope: 'odd', state: 'teapot', used_percent: null, remaining_percent: null })],
  })] }
  const [view] = viewOf(payload)
  assert.equal(view.state, 'unknown')
  assert.equal(view.statusText, 'Unknown')
  assert.equal(view.rows[0].state, 'unknown')
  assert.equal(view.rows[0].value, 'Unknown')
  assert.equal(view.rows[0].barPercent, null)
})

test('no_limit and no_data win over stray percentages the provider still sent', () => {
  const payload = { providers: [provider({ limits: [
    limit({ scope: 'uncapped', state: 'no_limit', used_percent: 0, remaining_percent: 0 }),
    limit({ scope: 'silent', state: 'no_data', used_percent: 0, remaining_percent: 0 }),
  ] })] }
  const [view] = viewOf(payload)
  assert.deepEqual(view.rows.map(row => row.value), ['No limit', 'No data yet'])
  assert.deepEqual(view.rows.map(row => row.barPercent), [null, null])
  assert.deepEqual(view.rows.map(row => row.tone), ['neutral', 'neutral'])
})

test('a used-only window reports used instead of inventing a remaining share', () => {
  const payload = { providers: [provider({ limits: [
    limit({ scope: 'partial', used_percent: 58, remaining_percent: null }),
  ] })] }
  const [view] = viewOf(payload)
  assert.equal(view.rows[0].value, '58% used')
  assert.equal(view.rows[0].remainingPercent, null)
  assert.equal(view.rows[0].barPercent, null)
})

test('a window with no numbers at all admits the percentage is unavailable', () => {
  const payload = { providers: [provider({ limits: [
    limit({ scope: 'blank', state: 'near', used_percent: null, remaining_percent: null }),
  ] })] }
  const [view] = viewOf(payload)
  assert.equal(view.rows[0].value, 'Percentage unavailable')
  assert.equal(view.rows[0].barPercent, null)
})

test('percentages keep one decimal and the bar stays inside 0-100', () => {
  const payload = { providers: [provider({ limits: [
    limit({ scope: 'fraction', used_percent: 14.26, remaining_percent: 85.74 }),
    limit({ scope: 'overdrawn', state: 'over', used_percent: 140, remaining_percent: -40 }),
  ] })] }
  const rows = viewOf(payload)[0].rows
  assert.equal(rows[0].value, '85.7% left')
  assert.equal(rows[0].usedText, '14.3% used')
  assert.equal(rows[1].value, '-40% left')
  assert.equal(rows[1].barPercent, 0)
})

test('reading age is always stated, including when the provider gave no timestamp', () => {
  assert.equal(viewOf(fullPayload)[0].asOfText, 'Updated 5m ago')
  assert.equal(viewOf(fullPayload)[1].asOfText, 'Updated just now')
  assert.equal(display.formatAsOf(null, NOW), 'Reading time unknown')
  assert.equal(display.formatAsOf(at(-3 * DAY), NOW), 'Updated 3d ago')
  assert.equal(display.formatAsOf('not-a-date', NOW), 'Reading time unknown')
  assert.equal(display.formatAsOf(at(10 * MINUTE), NOW), 'Reading is timestamped in the future')
})

test('a reading just short of a day boundary is not rounded down into looking fresh', () => {
  assert.equal(display.formatAsOf(at(-47 * HOUR), NOW), 'Updated 47h ago')
  assert.equal(display.formatAsOf(at(-89 * DAY), NOW), 'Updated 89d ago')
})

test('a passed or missing reset is not presented as a live countdown', () => {
  assert.equal(display.formatReset(null, NOW), '')
  assert.equal(display.formatReset(at(-MINUTE), NOW), 'Reset time has passed')
  assert.equal(display.formatReset(at(30_000), NOW), 'Resets in under a minute')
  assert.equal(display.formatReset(at(5 * MINUTE), NOW), 'Resets in 5m')
})

test('a stale reading is called out in the provider block and in the headline', () => {
  const [view] = viewOf({ providers: [provider({ stale: true, limits: [limit()] })] })
  assert.match(view.staleNote, /out of date/)
  assert.equal(view.stale, true)
  assert.equal(display.summarizeQuota([view]), 'Lowest 42% left · stale')
})

test('a reading older than the aging threshold is presented as a last known value', () => {
  const old = viewOf({ providers: [provider({ as_of: at(-3 * HOUR), limits: [limit()] })] })[0]
  assert.equal(old.aging, true)
  assert.match(old.agingNote, /last known values, not a live reading/)
  assert.equal(old.staleNote, '', 'an old reading is not the same claim as a stale one')
  assert.equal(display.summarizeQuota([old]), 'Lowest 42% left · last known')

  const fresh = viewOf({ providers: [provider({ as_of: at(-5 * MINUTE), limits: [limit()] })] })[0]
  assert.equal(fresh.aging, false)
  assert.equal(fresh.agingNote, '')
  assert.equal(display.summarizeQuota([fresh]), 'Lowest 42% left')
})

test('the aging threshold is an hour, measured from the reading itself', () => {
  assert.equal(display.AGING_READING_MS, 3_600_000)
  const justUnder = viewOf({ providers: [provider({ as_of: at(-display.AGING_READING_MS + 1000) })] })[0]
  const exactly = viewOf({ providers: [provider({ as_of: at(-display.AGING_READING_MS) })] })[0]
  assert.equal(justUnder.aging, false)
  assert.equal(exactly.aging, true)
})

test('aging never doubles up on a stale reading or invents an age', () => {
  const staleAndOld = viewOf({ providers: [provider({ stale: true, as_of: at(-3 * DAY), limits: [limit()] })] })[0]
  assert.equal(staleAndOld.aging, false, 'stale already makes the stronger claim')
  assert.match(staleAndOld.staleNote, /out of date/)
  assert.equal(staleAndOld.agingNote, '')
  assert.equal(display.summarizeQuota([staleAndOld]), 'Lowest 42% left · stale')

  const undated = viewOf({ providers: [provider({ as_of: null, limits: [limit()] })] })[0]
  assert.equal(undated.aging, false)
  assert.equal(undated.asOfText, 'Reading time unknown')
})

test('only a provider that reported the same timestamp twice counts as unchanged', () => {
  const before = { providers: [
    provider({ as_of: at(-2 * HOUR) }),
    provider({ provider: 'maso', as_of: at(-2 * MINUTE) }),
  ] }
  const after = { providers: [
    provider({ as_of: at(-2 * HOUR) }),
    provider({ provider: 'maso', as_of: at(-1 * MINUTE) }),
  ] }
  assert.deepEqual(display.findUnchangedProviders(before, after), ['codex'])
})

test('an unprovable comparison never claims a provider is unchanged', () => {
  const undated = { providers: [provider({ as_of: null })] }
  assert.deepEqual(display.findUnchangedProviders(undated, undated), [],
    'a missing timestamp means unknown, not unmoved')

  const down = { providers: [provider({ available: false, state: 'unavailable', as_of: null, message: 'Down.' })] }
  assert.deepEqual(display.findUnchangedProviders(down, down), [])

  const first = { providers: [provider({ as_of: at(-2 * HOUR) })] }
  assert.deepEqual(display.findUnchangedProviders(null, first), [], 'a first load has nothing to compare')
  assert.deepEqual(display.findUnchangedProviders(first, null), [])
})

test('an unchanged provider explains why its refresh produced nothing new', () => {
  const views = display.buildQuotaView(fullPayload, NOW, { unchangedProviders: ['codex'] })
  assert.match(views[0].unchangedNote, /^Refresh returned the same reading\./)
  assert.match(views[0].unchangedNote, /Codex only publishes usage after a conversation turn finishes/)
  assert.equal(views[1].unchangedNote, '', 'MASO really does advance, so it must stay unmarked')
})

test('a provider with no known publishing rule gets an honest generic explanation', () => {
  const payload = { providers: [provider({ provider: 'maso', limits: [limit()] })] }
  const [view] = display.buildQuotaView(payload, NOW, { unchangedProviders: ['maso'] })
  assert.match(view.unchangedNote, /has not published a newer one yet/)
  assert.doesNotMatch(view.unchangedNote, /Codex/)
})

test('no refresh comparison means no notice at all', () => {
  assert.equal(viewOf(fullPayload)[0].unchangedNote, '')
  assert.equal(display.buildQuotaView(fullPayload, NOW, { unchangedProviders: [] })[0].unchangedNote, '')
})

test('an unavailable provider shows the backend reason instead of empty rows', () => {
  const [view] = viewOf({ providers: [provider({
    provider: 'maso',
    available: false,
    state: 'unavailable',
    message: 'MASO service is not configured.',
    as_of: null,
    limits: [],
  })] })
  assert.equal(view.state, 'unavailable')
  assert.equal(view.statusText, 'Unavailable')
  assert.equal(view.message, 'MASO service is not configured.')
  assert.equal(view.emptyText, '')
  assert.deepEqual(view.rows, [])
  assert.equal(view.asOfText, 'Reading time unknown')
})

test('an unavailable provider without a reason still explains itself', () => {
  const [view] = viewOf({ providers: [provider({ available: false, state: 'unavailable', message: '' })] })
  assert.equal(view.message, 'This provider did not report any quota.')
})

const notConfigured = (name = 'maso', message = 'This Hub has no MASO service configured.') => provider({
  provider: name,
  available: false,
  state: 'not_configured',
  message,
  as_of: null,
  limits: [],
})

test('a provider this deployment never configured is reported as a fact, not a fault', () => {
  const [view] = viewOf({ providers: [notConfigured()] })
  assert.equal(view.state, 'not_configured')
  assert.equal(view.statusText, 'Not configured')
  assert.equal(view.messageTone, 'neutral')
  assert.equal(view.message, 'This Hub has no MASO service configured.')
  assert.deepEqual(view.rows, [])
  assert.equal(view.emptyText, '')
  assert.equal(view.aging, false)
  assert.equal(view.staleNote, '')
  assert.equal(view.asOfText, '', 'there is no reading to date, so no age line')
})

test('a missing configuration message falls back to a neutral sentence', () => {
  const [view] = viewOf({ providers: [notConfigured('maso', '')] })
  assert.equal(view.message, 'This Hub is not configured for this provider.')
  assert.equal(view.messageTone, 'neutral')
  assert.doesNotMatch(view.message, /fail|error|unavailable|start|set /i,
    'an unconfigured provider must not be described as broken or tell anyone to fix it')
})

test('not configured and unavailable are different states, not two words for one', () => {
  const [quiet] = viewOf({ providers: [notConfigured()] })
  const [broken] = viewOf({ providers: [provider({
    provider: 'maso',
    available: false,
    state: 'unavailable',
    message: 'MASO service did not respond.',
    as_of: null,
  })] })
  assert.notEqual(quiet.state, broken.state)
  assert.notEqual(quiet.statusText, broken.statusText)
  assert.equal(broken.statusText, 'Unavailable')
  assert.equal(broken.messageTone, 'error')
  assert.equal(quiet.messageTone, 'neutral')
})

test('an available provider with no limits says so rather than looking healthy', () => {
  const [view] = viewOf({ providers: [provider({ state: 'no_data', limits: [] })] })
  assert.equal(view.emptyText, 'This provider reported no limits.')
  assert.equal(view.statusText, 'No data')
})

test('enforcement is only claimed when the provider reported it', () => {
  const advisory = viewOf({ providers: [provider({ provider: 'maso', enforcing: false })] })[0]
  const enforced = viewOf({ providers: [provider({ provider: 'maso', enforcing: true })] })[0]
  const silent = viewOf({ providers: [provider({ provider: 'maso', enforcing: null })] })[0]
  assert.ok(advisory.notes.some(note => /does not refuse requests/.test(note)))
  assert.ok(enforced.notes.some(note => /refused once a limit is reached/.test(note)))
  assert.deepEqual(silent.notes, [])
})

test('plan and prepaid credit are shown, and the credit unit is not invented', () => {
  const [codex] = viewOf(fullPayload)
  assert.ok(codex.notes.includes('Plan: pro'))
  assert.ok(codex.notes.includes('Prepaid credit: 62500 (unit not reported)'))

  const [cursorView] = viewOf({
    providers: [provider({
      provider: 'cursor',
      plan: 'Enterprise',
      credit_balance: '$2,055.20 / $5,000',
      enforcing: true,
      limits: [limit({
        scope: 'spend_limit',
        label: 'Spend limit · $2,055.20 / $5,000',
        used_percent: 59,
        remaining_percent: 41,
      })],
    })],
  })
  assert.equal(cursorView.title, 'Cursor')
  assert.deepEqual(cursorView.notes, [
    'Plan: Enterprise',
    'Credit balance: $2,055.20 / $5,000',
    'Requests are refused once a limit is reached.',
  ])
})

test('prepaid credit drops decimal padding without rounding the provider value', () => {
  for (const [raw, expected] of [
    ['62500.0000000000', '62500'], ['0.0000', '0'],
    ['123.4500', '123.45'], ['9007199254740993.1234567890', '9007199254740993.123456789'],
  ]) {
    const view = display.buildProviderView(provider({ credit_balance: raw }), NOW)
    assert.ok(view.notes.includes(`Prepaid credit: ${expected} (unit not reported)`))
  }
})

test('the headline reports the lowest remaining share across providers', () => {
  assert.equal(display.summarizeQuota(viewOf(fullPayload)), 'Lowest 42% left')
})

test('the headline never hides an unavailable provider behind a healthy number', () => {
  const views = viewOf({ providers: [
    codexProvider,
    provider({ provider: 'maso', available: false, state: 'unavailable', message: 'Unreachable.' }),
  ] })
  assert.equal(display.summarizeQuota(views), 'Lowest 42% left · 1 provider unavailable')
})

test('a deployment without MASO reads as healthy, not as one provider down', () => {
  const views = viewOf({ providers: [codexProvider, notConfigured()] })
  assert.equal(display.summarizeQuota(views), 'Lowest 42% left')
})

test('an unconfigured provider is never counted among the failed ones', () => {
  const views = viewOf({ providers: [
    codexProvider,
    notConfigured('maso'),
    provider({ provider: 'other', available: false, state: 'unavailable', message: 'Unreachable.' }),
  ] })
  assert.equal(display.summarizeQuota(views), 'Lowest 42% left · 1 provider unavailable')
})

test('a headline with only unconfigured providers says so instead of raising an alarm', () => {
  assert.equal(display.summarizeQuota(viewOf({ providers: [notConfigured()] })), 'Not configured')
  assert.equal(display.summarizeQuota(viewOf({ providers: [
    notConfigured('codex'), notConfigured('maso'),
  ] })), 'Not configured')
  assert.equal(display.summarizeQuota(viewOf({ providers: [
    notConfigured('maso'),
    provider({ available: false, state: 'unavailable', message: 'Down.' }),
  ] })), 'Unavailable', 'a real outage still shows even next to an unconfigured provider')
})

test('a headline with nothing to measure says so instead of showing a share', () => {
  assert.equal(display.summarizeQuota([]), 'No data')
  assert.equal(display.summarizeQuota(viewOf({ providers: [
    provider({ available: false, state: 'unavailable', message: 'Down.' }),
    provider({ provider: 'maso', available: false, state: 'unavailable', message: 'Down.' }),
  ] })), 'Unavailable')
  assert.equal(display.summarizeQuota(viewOf({ providers: [
    provider({ state: 'no_data', limits: [limit({ state: 'no_data', used_percent: null, remaining_percent: null })] }),
  ] })), 'No data')
})

test('an empty or missing payload renders no provider blocks', () => {
  assert.deepEqual(viewOf({ providers: [] }), [])
  assert.deepEqual(viewOf(null), [])
  assert.deepEqual(viewOf(undefined), [])
})

test('a cached reading that is being refreshed still shows its numbers', () => {
  const view = display.buildProviderView(
    provider({ refreshing: true, limits: [limit()] }), NOW,
  )

  assert.equal(view.refreshing, true)
  assert.equal(view.firstRead, false)
  assert.equal(view.state, 'within')
  assert.equal(view.statusText, 'Within limit')
  assert.equal(view.messageTone, 'error')
  assert.equal(view.rows[0].value, '42% left')
  assert.equal(view.asOfText, 'Updated 5m ago')
})

test('a first read is loading, not an outage', () => {
  const view = display.buildProviderView(provider({
    provider: 'antigravity',
    available: false,
    state: 'no_data',
    message: 'Reading this provider\'s quota for the first time; the card updates.',
    as_of: null,
    refreshing: true,
  }), NOW)

  assert.equal(view.firstRead, true)
  assert.equal(view.refreshing, true)
  assert.equal(view.state, 'no_data', 'a running probe is never reported as unavailable')
  assert.equal(view.statusText, 'Reading')
  assert.equal(view.messageTone, 'neutral', 'progress must not borrow the alarm styling')
  assert.equal(view.asOfText, '', 'a reading that does not exist yet has no age')
  assert.equal(view.emptyText, '')
  assert.equal(view.staleNote, '')
})

test('an outage that is not being retried keeps its alarm', () => {
  const view = display.buildProviderView(
    provider({ available: false, state: 'unavailable', message: 'Unreachable.' }), NOW,
  )

  assert.equal(view.firstRead, false)
  assert.equal(view.refreshing, false)
  assert.equal(view.state, 'unavailable')
  assert.equal(view.messageTone, 'error')
})

test('a headline while every provider is still reading says Loading', () => {
  const views = viewOf({ providers: [
    provider({ available: false, state: 'no_data', as_of: null, refreshing: true }),
    provider({ provider: 'maso', available: false, state: 'no_data', as_of: null, refreshing: true }),
  ] })

  assert.equal(display.summarizeQuota(views), 'Loading')
})

test('the quota endpoint only asks for a fresh reading when requested', () => {
  assert.equal(display.quotaRequestUrl(false), '/api/quota')
  assert.equal(display.quotaRequestUrl(true), '/api/quota?refresh=true')
  assert.equal(display.quotaRequestUrl(false, 'maso'), '/api/quota?provider=maso')
  assert.equal(display.quotaRequestUrl(true, 'antigravity'), '/api/quota?provider=antigravity&refresh=true')
})

function mountMenu(t, { withTemplate = false } = {}) {
  const tree = { tag: 'root', attrs: {}, children: [] }
  const renderer = vue.createRenderer({
    createElement: tag => ({ tag, attrs: {}, children: [] }),
    createText: text => ({ text }),
    createComment: text => ({ comment: text }),
    setText(node, text) { node.text = text },
    setElementText(node, text) { node.text = text },
    patchProp(node, name, _previous, value) { node.attrs[name] = value },
    insert(node, parent, anchor) {
      node.parent = parent
      parent.children ??= []
      const index = anchor ? parent.children.indexOf(anchor) : -1
      if (index >= 0) parent.children.splice(index, 0, node)
      else parent.children.push(node)
    },
    remove(node) { const list = node.parent?.children; if (list) list.splice(list.indexOf(node), 1) },
    parentNode: node => node.parent ?? null,
    nextSibling: node => {
      const siblings = node.parent?.children ?? []
      return siblings[siblings.indexOf(node) + 1] ?? null
    },
  })
  // Behavior cases skip painting; the template cases render the real compiled
  // template into the node tree above, so what a user would read is asserted.
  const app = renderer.createApp({ ...QuotaMenu, render: withTemplate ? renderQuotaMenu : () => null })
  const vm = app.mount(tree)
  let live = true
  const unmount = () => { if (live) { live = false; app.unmount() } }
  t.after(unmount)
  return { state: vm.$.setupState, tree, unmount }
}

/** Every piece of text the rendered tree would put on screen. */
function renderedText(node) {
  const own = typeof node.text === 'string' ? [node.text.trim()] : []
  const children = (node.children ?? []).flatMap(renderedText)
  return [...own, ...children].filter(Boolean)
}

/** Every class the rendered tree would apply, so tone can be asserted. */
function renderedClasses(node) {
  const own = typeof node.attrs?.class === 'string' ? node.attrs.class.split(/\s+/) : []
  const children = (node.children ?? []).flatMap(renderedClasses)
  return [...own, ...children].filter(Boolean)
}

// Component cases run against the real clock, so their payloads are timed
// from it; `fullPayload` is fixed to NOW and is for the pure functions.
const aged = (base, ageMs) => ({ ...base, as_of: new Date(Date.now() - ageMs).toISOString() })
const livePayload = () => ({
  providers: [aged(codexProvider, 4 * MINUTE), aged(masoProvider, MINUTE)],
})

function quotaResponse(payload, url) {
  const key = new URL(url, 'http://test').searchParams.get('provider')
  const reading = payload.providers.find(item => item.provider === key) ?? notConfigured(key)
  return new Response(JSON.stringify({ providers: [reading] }), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  })
}

function fetchHarness(t, initial = livePayload()) {
  const calls = []
  let handler = async url => quotaResponse(initial, url)
  t.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    calls.push({ url, init })
    return handler(url, init)
  })
  return {
    calls,
    set(next) { handler = next },
    setPayload(next) { handler = async url => quotaResponse(next, url) },
  }
}

function deferredReads(http) {
  const pending = new Map()
  http.set((url, init) => new Promise(resolve => {
    const provider = new URL(url, 'http://test').searchParams.get('provider')
    pending.set(provider, { url, init, resolve })
  }))
  return {
    pending,
    resolve(key, payload = livePayload()) {
      const request = pending.get(key)
      request.resolve(quotaResponse(payload, request.url))
    },
    fail(key, detail = 'Quota service is unavailable') {
      pending.get(key).resolve(new Response(JSON.stringify({ detail }), { status: 503 }))
    },
  }
}

const open = state => state.openModal()
const close = state => state.closeModal()

test('the panel starts four requests on first open and reuses them on reopen', async t => {
  const http = fetchHarness(t)
  const { state } = mountMenu(t)
  assert.equal(http.calls.length, 0, 'a closed panel must not call the provider API')
  assert.equal(state.summaryText, 'Not loaded')

  open(state)
  assert.equal(state.isLoading, true)
  await flush()

  assert.deepEqual(http.calls.map(call => call.url), [
    '/api/quota?provider=codex', '/api/quota?provider=maso',
    '/api/quota?provider=cursor', '/api/quota?provider=antigravity',
  ])
  assert.equal(state.isLoading, false)
  assert.equal(state.hasLoadError, false)
  assert.deepEqual(state.providerPanels.map(panel => panel.title), ['Codex', 'MASO', 'Cursor', 'Antigravity'])
  assert.equal(state.providerViews[0].rows[0].value, '42% left')
  assert.equal(state.summaryText, 'Lowest 42% left')

  close(state)
  open(state)
  await flush()
  assert.equal(http.calls.length, 4, 'reopening must reuse readings already loaded')
})

test('Refresh bypasses each provider cache and does not launch duplicates while loading', async t => {
  const http = fetchHarness(t)
  const { state } = mountMenu(t)
  open(state)
  await flush()
  const reads = deferredReads(http)
  state.refreshQuota()
  state.refreshQuota()
  assert.deepEqual(http.calls.slice(4).map(call => call.url), [
    '/api/quota?provider=codex&refresh=true', '/api/quota?provider=maso&refresh=true',
    '/api/quota?provider=cursor&refresh=true', '/api/quota?provider=antigravity&refresh=true',
  ])
  assert.equal(state.providerViews[0].rows[0].value, '42% left', 'refresh must retain existing rows')
  for (const key of display.QUOTA_PROVIDERS) reads.resolve(key)
  await flush()
  assert.equal(state.hasLoadError, false)
})

test('fast providers render before Antigravity returns and keep fixed panel order', async t => {
  const http = fetchHarness(t)
  const reads = deferredReads(http)
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  assert.equal(reads.pending.size, 4, 'requests must start in parallel')
  await vue.nextTick()
  assert.deepEqual(state.providerPanels.map(panel => panel.key), ['codex', 'maso', 'cursor', 'antigravity'])
  assert.equal(renderedText(tree).filter(text => text === 'Loading quota...').length, 4)

  reads.resolve('maso')
  await flush()
  assert.ok(renderedText(tree).includes('86% left'))
  assert.equal(state.providerRequests.maso.loading, false)
  assert.equal(state.providerRequests.antigravity.loading, true)
  assert.match(state.summaryText, /Loading/)
  reads.resolve('codex')
  reads.resolve('cursor')
  await flush()
  assert.ok(renderedText(tree).includes('42% left'))
  assert.deepEqual(state.providerViews.map(view => view.key), ['codex', 'maso', 'cursor'])
  assert.equal(renderedText(tree).filter(text => text === 'Loading quota...').length, 1)

  reads.resolve('antigravity')
  await flush()
  assert.equal(state.isLoading, false)
  assert.deepEqual(state.providerViews.map(view => view.key), ['codex', 'maso', 'cursor', 'antigravity'])
})

test('an unchanged reading notice updates independently and survives a failed refresh', async t => {
  const frozen = '2026-05-20T09:47:05Z'
  const payload = moved => ({ providers: [
    { ...codexProvider, as_of: frozen },
    { ...masoProvider, as_of: new Date(NOW - moved).toISOString() },
  ] })
  const http = fetchHarness(t, payload(4 * MINUTE))
  const { state } = mountMenu(t)
  open(state)
  await flush()
  assert.ok(state.providerViews.every(view => !view.unchangedNote))

  http.setPayload(payload(MINUTE))
  state.refreshQuota()
  await flush()
  assert.match(state.providerViews[0].unchangedNote, /Codex only publishes usage after a conversation turn/)
  assert.equal(state.providerViews[1].unchangedNote, '')

  http.set(async url => url.includes('provider=codex')
    ? new Response(JSON.stringify({ detail: 'Quota service is unavailable' }), { status: 503 })
    : quotaResponse(payload(MINUTE), url))
  state.refreshQuota()
  await flush()
  assert.equal(state.providerRequests.codex.error, 'Could not load quota: Quota service is unavailable')
  assert.match(state.providerViews[0].unchangedNote, /same reading/)
  assert.equal(state.providerViews[0].rows[0].value, '42% left')
  assert.match(state.summaryText, /Refresh failed/)

  http.setPayload({ providers: [{ ...codexProvider, as_of: new Date(NOW).toISOString() }] })
  state.retryQuota('codex')
  await flush()
  assert.equal(http.calls.at(-1).url, '/api/quota?provider=codex&refresh=true')
  assert.equal(state.providerRequests.codex.error, null)
  assert.equal(state.providerViews[0].unchangedNote, '')
})

test('one failed provider retries independently while another is still loading', async t => {
  const http = fetchHarness(t)
  const reads = deferredReads(http)
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  reads.fail('codex')
  reads.resolve('maso')
  await flush()
  assert.ok(renderedText(tree).includes('Could not load quota: Quota service is unavailable'))
  assert.ok(renderedText(tree).includes('Retry'))
  assert.ok(renderedText(tree).includes('86% left'))
  assert.equal(state.providerRequests.antigravity.loading, true)

  state.retryQuota('codex')
  state.retryQuota('codex')
  assert.equal(http.calls.length, 5, 'retry must not restart pending or successful providers')
  assert.equal(http.calls.at(-1).url, '/api/quota?provider=codex', 'retry keeps the initial cache intent')
  reads.resolve('codex')
  reads.resolve('cursor')
  await flush()
  assert.equal(state.providerRequests.codex.error, null)
  assert.equal(state.providerRequests.antigravity.loading, true)
  reads.resolve('antigravity')
  await flush()
  assert.equal(state.isLoading, false)
})

test('an HTTP 200 unavailable reading retries with refresh while another provider remains pending', async t => {
  const http = fetchHarness(t)
  const reads = deferredReads(http)
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  reads.resolve('codex')
  reads.resolve('cursor')
  reads.resolve('maso', { providers: [provider({
    ...masoProvider,
    available: false,
    state: 'unavailable',
    stale: true,
    message: 'MASO quota is unavailable. Showing the last successful reading.',
  })] })
  await flush()
  assert.equal(state.providerRequests.maso.error, null, 'a provider failure is a valid HTTP response')
  assert.equal(state.providerRequests.maso.refresh, false)
  assert.equal(state.providerRequests.antigravity.loading, true)
  assert.ok(renderedText(tree).includes('Retry'), 'the unavailable provider must expose its own retry')
  assert.ok(renderedText(tree).includes('86% left'), 'retained last-successful limits remain visible')
  assert.ok(!renderedText(tree).includes('Showing the previous reading; this refresh failed.'),
    'a valid backend failure keeps its own message instead of an HTTP failure message')

  state.retryQuota('maso')
  state.retryQuota('maso')
  assert.equal(http.calls.length, 5)
  assert.equal(http.calls.at(-1).url, '/api/quota?provider=maso&refresh=true',
    'provider-level retry must bypass the cached unavailable reading')
  reads.resolve('maso')
  await flush()
  assert.equal(state.providerViews.find(view => view.key === 'maso').state, 'within')
  assert.equal(state.providerRequests.antigravity.loading, true)
  assert.ok(!renderedText(tree).includes('Retry'))
  reads.resolve('antigravity')
  await flush()
})

test('not configured and healthy providers do not offer or execute a retry', async t => {
  const http = fetchHarness(t, { providers: [aged(codexProvider, MINUTE), notConfigured('maso')] })
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  await flush()
  assert.ok(!renderedText(tree).includes('Retry'))
  for (const key of display.QUOTA_PROVIDERS) state.retryQuota(key)
  await flush()
  assert.equal(http.calls.length, 4)
})

test('a schema failure takes retry precedence over a previously unavailable reading', async t => {
  const http = fetchHarness(t, { providers: [provider({
    provider: 'maso', available: false, state: 'unavailable', message: 'Unavailable.',
  })] })
  const { state } = mountMenu(t)
  open(state)
  await flush()
  http.set(async () => new Response(JSON.stringify({ providers: [] }), { status: 200 }))
  await state.fetchProviderQuota('maso', false)
  assert.match(state.providerRequests.maso.error, /unexpected provider reading/)
  assert.equal(state.providerViews.find(view => view.key === 'maso').state, 'unavailable')
  state.retryQuota('maso')
  await flush()
  assert.equal(http.calls.at(-1).url, '/api/quota?provider=maso',
    'a schema retry repeats its failed cache intent even when older data was unavailable')
})

test('all first-load failures remain distinct and reopening does not silently retry', async t => {
  const http = fetchHarness(t)
  http.set(async () => { throw new TypeError('Failed to fetch') })
  const { state } = mountMenu(t)
  open(state)
  await flush()
  assert.equal(state.summaryText, 'Load failed')
  assert.deepEqual(state.providerViews, [])
  assert.ok(state.providerPanels.every(panel => panel.error === 'Could not load quota: Failed to fetch'))
  close(state)
  open(state)
  await flush()
  assert.equal(http.calls.length, 4)

  http.setPayload(livePayload())
  for (const key of display.QUOTA_PROVIDERS) state.retryQuota(key)
  await flush()
  assert.equal(state.hasLoadError, false)
  assert.equal(state.providerViews.length, 4)
})

test('a mismatched provider response is rejected without replacing another provider', async t => {
  const http = fetchHarness(t)
  http.set(async url => url.includes('provider=maso')
    ? new Response(JSON.stringify({ providers: [codexProvider] }), { status: 200 })
    : quotaResponse(livePayload(), url))
  const { state } = mountMenu(t)
  open(state)
  await flush()
  assert.match(state.providerRequests.maso.error, /unexpected provider reading/)
  assert.equal(state.providerViews.find(view => view.key === 'codex').rows[0].value, '42% left')
  assert.equal(state.providerViews.find(view => view.key === 'maso'), undefined)
})

test('a superseded response cannot overwrite the newer reading or clear its loading state', async t => {
  const http = fetchHarness(t)
  const reads = deferredReads(http)
  const { state } = mountMenu(t)
  open(state)
  const oldCodex = reads.pending.get('codex')
  void state.fetchProviderQuota('codex', true)
  assert.equal(oldCodex.init.signal.aborted, true)
  oldCodex.resolve(quotaResponse(livePayload(), oldCodex.url))
  await flush()
  assert.equal(state.providerRequests.codex.loading, true)
  assert.equal(state.quota, null)
  reads.resolve('codex', { providers: [provider({ limits: [limit({ remaining_percent: 20 })] })] })
  reads.resolve('maso')
  reads.resolve('cursor')
  reads.resolve('antigravity')
  await flush()
  assert.equal(state.providerViews[0].rows[0].value, '20% left')
})

test('unmount aborts all outstanding requests and ignores their late responses', async t => {
  const http = fetchHarness(t)
  const reads = deferredReads(http)
  const { state, unmount } = mountMenu(t)
  open(state)
  assert.equal(state.isLoading, true)
  unmount()
  for (const key of display.QUOTA_PROVIDERS) {
    assert.equal(reads.pending.get(key).init.signal.aborted, true)
    reads.resolve(key)
  }
  await flush()
  assert.equal(state.quota, null)
  assert.equal(state.hasLoadError, false)
  assert.deepEqual(state.providerViews, [])
})

test('the rendered panel shows every limit honestly, with no invented zero', async t => {
  // The component reads the real clock, so this payload is timed from it.
  const live = {
    providers: [
      {
        ...codexProvider,
        as_of: new Date(Date.now() - 5 * MINUTE - 10_000).toISOString(),
        limits: [{ ...codexProvider.limits[0], resets_at: new Date(Date.now() + 73 * HOUR).toISOString() }],
      },
      { ...masoProvider, as_of: new Date(Date.now() - 47 * HOUR - MINUTE).toISOString(), stale: true, enforcing: false },
    ],
  }
  fetchHarness(t, live)
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  await flush()
  await vue.nextTick()

  const text = renderedText(tree)
  for (const expected of [
    'Codex', 'MASO', 'Weekly limit', '42% left', '58% used', 'Resets in 3d',
    'gpt-example-model-d050a243e4ed', '86% left', 'example-model-423e08e011d5', 'No limit', 'example-model-2bc4b63260d0', 'No data yet',
    'Plan: pro', 'Updated 5m ago', 'Updated 47h ago',
  ]) {
    assert.ok(text.includes(expected), `the panel should show "${expected}"`)
  }
  assert.ok(text.includes('Prepaid credit: 62500 (unit not reported)'))
  assert.ok(text.some(entry => /out of date/.test(entry)), 'a stale reading must be called out on screen')
  assert.ok(text.some(entry => /does not refuse requests/.test(entry)))
  assert.ok(!text.some(entry => entry.includes('0%')), 'no row may render a fabricated 0%')
  assert.ok(!text.includes('Loading quota...'))
  assert.ok(!text.includes('No provider reported quota.'))
})

test('the rendered panel offers a readable failure and a retry control', async t => {
  const http = fetchHarness(t)
  http.set(async () => new Response(JSON.stringify({ detail: 'Quota service is unavailable' }), { status: 503 }))
  const { state, tree } = mountMenu(t, { withTemplate: true })
  assert.ok(renderedText(tree).includes('Not loaded'))

  open(state)
  await flush()
  await vue.nextTick()
  const text = renderedText(tree)
  assert.ok(text.includes('Could not load quota: Quota service is unavailable'))
  assert.ok(text.includes('Retry'))
  assert.ok(text.includes('Load failed'))
})

/** Fake clock + timers so the 2s poll and its 90s ceiling can be driven. */
function pollClock(t) {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 0 })
  return {
    async advance(ms) {
      t.mock.timers.tick(ms)
      await flush()
      await flush()
    },
  }
}

const refreshingThenSettled = () => {
  let settled = false
  return {
    set(next) { settled = next },
    // Every provider answers; only antigravity reports a probe in flight.
    handler: async url => {
      const key = new URL(url, 'http://test').searchParams.get('provider')
      if (key !== 'antigravity') return quotaResponse(livePayload(), url)
      const reading = settled
        ? { ...provider({ provider: 'antigravity', limits: [limit()] }), as_of: new Date(Date.now()).toISOString() }
        : { ...provider({ provider: 'antigravity', limits: [limit()] }), refreshing: true,
            as_of: new Date(Date.now() - MINUTE).toISOString() }
      return new Response(JSON.stringify({ providers: [reading] }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      })
    },
  }
}

test('a background poll lands the newer reading and then stops', async t => {
  const clock = pollClock(t)
  const http = fetchHarness(t)
  const scenario = refreshingThenSettled()
  http.set(scenario.handler)
  const { state } = mountMenu(t)
  open(state)
  await flush()
  assert.equal(http.calls.length, 4, 'the panel opens with one request per provider')
  assert.equal(state.providerViews.find(view => view.key === 'antigravity').refreshing, true)

  await clock.advance(2000)
  assert.equal(http.calls.length, 5, 'one poll for the refreshing provider only')
  assert.match(http.calls[4].url, /provider=antigravity/)
  assert.doesNotMatch(http.calls[4].url, /refresh=true/, 'a poll must not force a probe')

  scenario.set(true)
  await clock.advance(2000)
  const antigravity = state.providerViews.find(view => view.key === 'antigravity')
  assert.equal(antigravity.refreshing, false, 'the polled reading replaced the cached one')
  const settledCalls = http.calls.length
  await clock.advance(10_000)
  assert.equal(http.calls.length, settledCalls, 'nothing is refreshing, so polling stops')
})

test('polling is capped instead of extending its own deadline forever', async t => {
  const clock = pollClock(t)
  const http = fetchHarness(t)
  http.set(refreshingThenSettled().handler) // never settles
  const { state } = mountMenu(t)
  open(state)
  await flush()

  for (let step = 0; step < 60; step += 1) await clock.advance(2000)

  const afterCap = http.calls.length
  // 120s of a permanently refreshing provider: the 90s ceiling allows ~45
  // two-second polls, so this must stay far below the 60 ticks that drove it.
  assert.ok(afterCap <= 4 + 46, `polled ${afterCap - 4} times, expected <= 46`)
  await clock.advance(60_000)
  assert.equal(http.calls.length, afterCap, 'no poll may run after the ceiling')
  assert.equal(state.providerViews.find(view => view.key === 'antigravity').refreshing, true)
})

test('closing and reopening resumes the poll a close interrupted', async t => {
  const clock = pollClock(t)
  const http = fetchHarness(t)
  http.set(refreshingThenSettled().handler)
  const { state } = mountMenu(t)
  open(state)
  await flush()

  await clock.advance(2000)
  const beforeClose = http.calls.length
  assert.equal(beforeClose, 5)

  close(state)
  await clock.advance(10_000)
  assert.equal(http.calls.length, beforeClose, 'a closed panel must not poll')

  open(state)
  await flush()
  assert.equal(http.calls.length, beforeClose, 'reopening reuses the readings it already has')
  await clock.advance(2000)
  assert.equal(http.calls.length, beforeClose + 1, 'reopening resumes the poll')
})

test('a poll is silent: it neither blocks Refresh nor shows progress', async t => {
  const clock = pollClock(t)
  const http = fetchHarness(t)
  const scenario = refreshingThenSettled()
  http.set(scenario.handler)
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  await flush()
  await vue.nextTick()

  const reads = deferredReads(http)
  await clock.advance(2000)
  assert.equal(state.providerRequests.antigravity.loading, false, 'a poll is not a user request')
  assert.equal(state.isLoading, false, 'Refresh must stay available during a poll')
  const text = renderedText(tree)
  assert.ok(text.some(entry => /Checking this provider again/.test(entry)))
  assert.ok(!text.includes('Refreshing quota...'), 'one progress line per card, not two')
  assert.ok(!text.includes('Loading quota...'))

  reads.resolve('antigravity')
  await flush()
})

test('a poll that settles the reading clears a stale unchanged notice', async t => {
  const clock = pollClock(t)
  const frozen = new Date(Date.now() - MINUTE).toISOString()
  let reading = { ...codexProvider, as_of: frozen, refreshing: true }
  const http = fetchHarness(t)
  http.set(async url => {
    const key = new URL(url, 'http://test').searchParams.get('provider')
    const row = key === 'codex' ? reading : provider({ provider: key, as_of: new Date().toISOString() })
    return new Response(JSON.stringify({ providers: [row] }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })
  })
  const { state } = mountMenu(t)
  open(state)
  await flush()

  // A manual Refresh that comes back still refreshing proves nothing yet.
  state.refreshQuota()
  await flush()
  assert.equal(
    state.providerViews.find(view => view.key === 'codex').unchangedNote, '',
    'a cached reading under a running probe is not an unchanged refresh',
  )

  // The poll delivers a genuinely newer reading: no notice may appear.
  reading = { ...codexProvider, as_of: new Date(Date.now()).toISOString() }
  await clock.advance(2000)
  const codex = state.providerViews.find(view => view.key === 'codex')
  assert.equal(codex.refreshing, false)
  assert.equal(codex.unchangedNote, '')
})

test('the rendered panel paints a cached reading and says it is checking again', async t => {
  // The backend answers from its snapshot and starts a background probe, so
  // the card shows real numbers immediately plus the fact that a newer reading
  // is on the way — never an empty "Loading" block.
  const payload = { providers: [
    { ...codexProvider, refreshing: true },
    masoProvider,
  ] }
  const http = fetchHarness(t, payload)
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  await flush()
  await vue.nextTick()

  const text = renderedText(tree)
  assert.ok(text.includes('42% left'), 'the cached reading is shown while a probe runs')
  assert.ok(text.some(entry => /Checking this provider again/.test(entry)))
  const codex = state.providerViews.find(view => view.key === 'codex')
  const maso = state.providerViews.find(view => view.key === 'maso')
  assert.equal(codex.refreshing, true)
  assert.equal(maso.refreshing, false)
  assert.match(state.summaryText, /Lowest 42% left/, 'a running probe is not a failure')

  http.setPayload({ providers: [codexProvider, masoProvider] })
  state.refreshQuota()
  await flush()
  await vue.nextTick()
  assert.equal(state.providerViews.find(view => view.key === 'codex').refreshing, false)
  assert.ok(!renderedText(tree).some(entry => /Checking this provider again/.test(entry)))
})

test('the rendered panel presents a first read as progress, not as an outage', async t => {
  const payload = { providers: [
    {
      provider: 'antigravity', available: false, state: 'no_data', message: '',
      as_of: null, stale: false, limits: [], plan: null, credit_balance: null,
      enforcing: null, refreshing: true,
    },
  ] }
  fetchHarness(t, payload)
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  await flush()
  await vue.nextTick()

  const text = renderedText(tree)
  assert.ok(text.includes('Reading'), 'the badge reports progress')
  assert.ok(!text.includes('Unavailable'), 'a running first probe is not an outage')
  const antigravity = state.providerViews.find(view => view.key === 'antigravity')
  assert.equal(antigravity.firstRead, true)
  assert.equal(antigravity.messageTone, 'neutral')
})

test('the rendered panel tells the user a refresh produced no newer reading', async t => {
  // Reproduces the reported confusion: a two hour old Codex reading that
  // Refresh cannot move.
  const frozen = new Date(Date.now() - 2 * HOUR).toISOString()
  const payload = { providers: [
    { ...codexProvider, as_of: frozen },
    { ...masoProvider, stale: false, as_of: new Date(Date.now() - MINUTE).toISOString() },
  ] }
  const http = fetchHarness(t, payload)
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  await flush()
  await vue.nextTick()

  const beforeRefresh = renderedText(tree)
  assert.ok(beforeRefresh.includes('Updated 2h ago'))
  assert.ok(beforeRefresh.some(entry => /last known values, not a live reading/.test(entry)),
    'an hours-old reading must already be marked as not live')
  assert.ok(!beforeRefresh.some(entry => /same reading/.test(entry)))

  http.setPayload({ providers: [
    { ...codexProvider, as_of: frozen },
    { ...masoProvider, stale: false, as_of: new Date().toISOString() },
  ] })
  state.refreshQuota()
  await flush()
  await vue.nextTick()

  const afterRefresh = renderedText(tree)
  assert.ok(afterRefresh.some(entry => entry === 'Refresh returned the same reading. Codex only '
    + 'publishes usage after a conversation turn finishes, so this will not change until one completes.'),
  'the panel must explain why Refresh changed nothing')
  assert.equal(
    afterRefresh.filter(entry => /same reading/.test(entry)).length,
    1,
    'only the provider that stood still may be marked',
  )
})

test('the rendered panel keeps an unconfigured provider quiet', async t => {
  fetchHarness(t, { providers: [aged(codexProvider, MINUTE), notConfigured()] })
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  await flush()
  await vue.nextTick()

  const text = renderedText(tree)
  const classes = renderedClasses(tree)
  assert.ok(text.includes('Not configured'))
  assert.ok(text.includes('This Hub has no MASO service configured.'))
  assert.ok(classes.includes('quota-badge--not_configured'))
  assert.ok(classes.includes('quota-note--neutral'))
  assert.ok(!classes.includes('quota-note--error'), 'no alarm styling for a deployment fact')
  assert.ok(!classes.includes('quota-badge--unavailable'))
  assert.ok(!text.some(entry => /did not report any quota/.test(entry)))
  assert.ok(!text.includes('Reading time unknown'), 'no missing-reading noise for a provider that has none')
  assert.equal(state.summaryText, 'Lowest 42% left', 'the collapsed entry must not look broken')
})

test('the rendered panel keeps a genuinely failed provider loud', async t => {
  fetchHarness(t, { providers: [aged(codexProvider, MINUTE), provider({
    provider: 'maso',
    available: false,
    state: 'unavailable',
    message: 'MASO service did not respond.',
    as_of: null,
  })] })
  const { state, tree } = mountMenu(t, { withTemplate: true })
  open(state)
  await flush()
  await vue.nextTick()

  const classes = renderedClasses(tree)
  assert.ok(renderedText(tree).includes('Unavailable'))
  assert.ok(renderedText(tree).includes('MASO service did not respond.'))
  assert.ok(classes.includes('quota-badge--unavailable'))
  assert.ok(classes.includes('quota-note--error'), 'a real outage keeps its alarm styling')
  assert.ok(renderedText(tree).includes('Reading time unknown'),
    'a provider that was tried and failed still reports that it has no timestamp')
  assert.equal(state.summaryText, 'Lowest 42% left · 1 provider unavailable')
})

test('the quota entry is mounted in the extensions menu and closes it when opened', () => {
  const actions = readSource('components/AppExtensionActions.vue')
  assert.match(actions, /import QuotaMenu from '@\/components\/QuotaMenu\.vue'/)
  assert.match(actions, /<QuotaMenu\s+@select="emit\('select'\)"\s*\/>/)
})

test('the quota display maps antigravity provider title and opens as a modal dialog', async t => {
  const antigravityProvider = provider({
    provider: 'antigravity',
    as_of: new Date(Date.now() - MINUTE).toISOString(),
    limits: [
      limit({
        scope: 'gemini-weekly',
        label: 'Gemini Models · Weekly limit',
        used_percent: 3,
        remaining_percent: 97,
        resets_at: new Date(Date.now() + 6 * DAY).toISOString(),
      }),
    ],
  })
  fetchHarness(t, { providers: [aged(codexProvider, MINUTE), aged(masoProvider, MINUTE), antigravityProvider] })
  const { state, tree } = mountMenu(t, { withTemplate: true })

  assert.equal(state.isOpen, false)
  assert.ok(!renderedClasses(tree).includes('quota-modal'), 'modal is hidden while closed')

  state.openModal()
  await flush()
  await vue.nextTick()

  assert.equal(state.isOpen, true)
  const classes = renderedClasses(tree)
  const text = renderedText(tree)
  assert.ok(classes.includes('quota-modal-backdrop'))
  assert.ok(classes.includes('quota-modal'))
  assert.ok(text.includes('Antigravity'))
  assert.ok(text.includes('Gemini Models · Weekly limit'))
  assert.ok(text.includes('97% left'))
  assert.ok(text.includes('Close'))

  state.closeModal()
  await vue.nextTick()
  assert.equal(state.isOpen, false)
  assert.ok(!renderedClasses(tree).includes('quota-modal'), 'closing the modal removes the dialog from view')
})

test('windowless enterprise Codex accounts format plan, emptyText and headline without false No data', () => {
  const [withinView] = viewOf({
    providers: [
      provider({
        provider: 'codex',
        available: true,
        state: 'within',
        plan: 'ent26',
        limits: [],
      }),
      notConfigured('maso'),
    ],
  })
  assert.equal(withinView.state, 'within')
  assert.equal(withinView.statusText, 'Within limit')
  assert.equal(withinView.emptyText, 'No fixed rolling-window limits reported for this account.')
  assert.deepEqual(withinView.notes, ['Plan: Enterprise (ent26)'])
  assert.equal(display.summarizeQuota([withinView, viewOf({ providers: [notConfigured('maso')] })[0]]), 'Within limit')

  const [overView] = viewOf({
    providers: [
      provider({
        provider: 'codex',
        available: true,
        state: 'over',
        plan: 'ent26',
        message: 'Spend control limit reached.',
        limits: [],
      }),
    ],
  })
  assert.equal(overView.state, 'over')
  assert.equal(overView.statusText, 'Limit reached')
  assert.equal(overView.message, 'Spend control limit reached.')
  assert.equal(overView.emptyText, '', 'explicit exhaustion reason replaces generic empty-limit copy')
  assert.deepEqual(overView.notes, ['Plan: Enterprise (ent26)'])
  assert.equal(display.summarizeQuota([overView]), 'Limit reached')
  const [masoHealthy] = viewOf({ providers: [masoProvider] })
  assert.equal(
    display.summarizeQuota([overView, masoHealthy]),
    'Lowest 86% left · Limit reached',
    'a windowless exhausted provider is never hidden behind another provider percentage',
  )
})

test('every quota string the user can read is English', () => {
  for (const [name, text] of [['QuotaMenu.vue', menuSource], ['quotaDisplay.ts', displaySource]]) {
    assert.doesNotMatch(text, /[\u3400-\u9fff\u3040-\u30ff]/, `${name} must not ship non-English copy`)
  }
})
