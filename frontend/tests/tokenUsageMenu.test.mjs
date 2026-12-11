import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { setImmediate } from 'node:timers'
import test from 'node:test'
import ts from 'typescript'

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

const displaySource = readSource('utils/tokenUsageDisplay.ts')
const displayUrl = moduleUrl(displaySource)
const display = await import(displayUrl)

const effDisplaySource = readSource('utils/timingEfficiencyDisplay.ts')
const effDisplayUrl = moduleUrl(effDisplaySource)
const effDisplay = await import(effDisplayUrl)

const imports = {
  vue: vueUrl,
  '@/utils/tokenUsageDisplay': displayUrl,
  '@/utils/timingEfficiencyDisplay': effDisplayUrl,
}
const rewrite = text =>
  text.replace(/from\s+(['"])([^'"]+)\1/g, (full, _quote, name) =>
    imports[name] ? `from ${JSON.stringify(imports[name])}` : full,
  )

const effPanelSource = readSource('components/TimingEfficiencyPanel.vue')
const effPanelDesc = parse(effPanelSource, { filename: 'TimingEfficiencyPanel.vue' }).descriptor
const effPanelCompiled = compileScript(effPanelDesc, {
  id: 'timing-efficiency-panel',
  genDefaultAs: '__effPanel',
})
const effPanelTemplate = compileTemplate({
  source: effPanelDesc.template.content,
  filename: 'TimingEfficiencyPanel.vue',
  id: 'timing-efficiency-panel',
  compilerOptions: { bindingMetadata: effPanelCompiled.bindings },
}).code
const effPanelUrl = moduleUrl(
  rewrite(
    `${effPanelCompiled.content}\n${effPanelTemplate}\n__effPanel.render = render\nexport default __effPanel`,
  ),
)
imports['@/components/TimingEfficiencyPanel.vue'] = effPanelUrl

const menuSource = readSource('components/TokenUsageMenu.vue')
const { descriptor } = parse(menuSource, { filename: 'TokenUsageMenu.vue' })
const compiled = compileScript(descriptor, { id: 'token-usage-menu', genDefaultAs: '__component' })
const TokenUsageMenu = (
  await import(moduleUrl(rewrite(`${compiled.content}\nexport default __component`)))
).default
const templateCode = compileTemplate({
  source: descriptor.template.content,
  filename: 'TokenUsageMenu.vue',
  id: 'token-usage-menu',
  compilerOptions: { bindingMetadata: compiled.bindings },
}).code
const { render: renderTokenUsageMenu } = await import(moduleUrl(rewrite(templateCode)))

const flush = async () => {
  for (let step = 0; step < 5; step += 1) await new Promise(resolve => setImmediate(resolve))
}

function makeCounters(total, input = total * 2, cached = total, output = Math.round(total * 0.2)) {
  return {
    input,
    uncached_input: Math.max(0, input - cached),
    cached,
    cache_write: 0,
    output,
    reasoning: 0,
    total,
    gross_total: input + output,
  }
}

const sample7dSeries = [
  { date: '2026-11-23', label: '11-23', turns: 8, metered_turns: 8, unmetered_turns: 0, chats: 2, tasks: 1, models: 2, top_model: 'gpt-5.4', usage: makeCounters(120_000_000), main_usage: makeCounters(90_000_000), child_usage: makeCounters(30_000_000) },
  { date: '2026-11-24', label: '11-24', turns: 12, metered_turns: 12, unmetered_turns: 0, chats: 3, tasks: 1, models: 2, top_model: 'gpt-5.4', usage: makeCounters(240_000_000), main_usage: makeCounters(180_000_000), child_usage: makeCounters(60_000_000) },
  { date: '2026-11-25', label: '11-25', turns: 6, metered_turns: 6, unmetered_turns: 0, chats: 2, tasks: 0, models: 1, top_model: 'claude-sonnet-4-6', usage: makeCounters(95_000_000), main_usage: makeCounters(80_000_000), child_usage: makeCounters(15_000_000) },
  { date: '2026-11-26', label: '11-26', turns: 15, metered_turns: 15, unmetered_turns: 0, chats: 4, tasks: 2, models: 3, top_model: 'kimi-k2.5', usage: makeCounters(410_000_000), main_usage: makeCounters(300_000_000), child_usage: makeCounters(110_000_000) },
  { date: '2026-11-27', label: '11-27', turns: 19, metered_turns: 19, unmetered_turns: 0, chats: 4, tasks: 2, models: 3, top_model: 'gpt-5.4', usage: makeCounters(520_000_000), main_usage: makeCounters(380_000_000), child_usage: makeCounters(140_000_000) },
  { date: '2026-11-28', label: '11-28', turns: 22, metered_turns: 22, unmetered_turns: 0, chats: 5, tasks: 3, models: 3, top_model: 'gpt-5.4', usage: makeCounters(880_000_000), main_usage: makeCounters(620_000_000), child_usage: makeCounters(260_000_000) },
  { date: '2026-11-29', label: '11-29', turns: 34, metered_turns: 34, unmetered_turns: 0, chats: 6, tasks: 3, models: 3, top_model: 'gpt-5.4', usage: makeCounters(1_916_300_000), main_usage: makeCounters(1_400_000_000), child_usage: makeCounters(516_300_000) },
]

function buildMockResponse() {
  const todayWindow = {
    time_range: 'today',
    start_date: '2026-11-29',
    end_date: '2026-11-29',
    totals: makeCounters(1_916_300_000),
    main_totals: makeCounters(1_400_000_000),
    child_totals: makeCounters(516_300_000),
    total_chats: 2,
    total_tasks: 1,
    total_turns: 34,
    metered_turns: 34,
    unmetered_turns: 0,
    coverage: 'complete',
    by_provider: [{ provider: 'codex', chats: 2, turns: 34, metered_turns: 34, unmetered_turns: 0, coverage: 'complete', semantics_note: 'Codex note', usage: makeCounters(1_916_300_000) }],
    by_model: [{ model: 'gpt-5.4', provider: 'codex', turns: 34, child_calls: 4, usage: makeCounters(1_916_300_000), main_usage: makeCounters(1_400_000_000), child_usage: makeCounters(516_300_000) }],
    by_chat: [{ chat_id: 'chat-today', session_id: 'sess-today', title: 'Today Sprint Chat', provider: 'codex', model: 'gpt-5.4', surface: 'direct_chat', archived: false, turns: 34, metered_turns: 34, unmetered_turns: 0, coverage: 'complete', coverage_note: 'All 34 turns metered.', usage: makeCounters(1_916_300_000), main_usage: makeCounters(1_400_000_000), child_usage: makeCounters(516_300_000), child_count: 1, children: [], by_model: [] }],
    by_task: [{ task_id: 'task-today', workspace_id: 'ws-1', workspace_name: 'claude_hub', title: 'Today Task', status: 'working', task_mode: 'reviewed', turns: 12, metered_turns: 12, unmetered_turns: 0, coverage: 'complete', coverage_note: 'All 12 turns metered.', usage: makeCounters(640_000_000), worker_usage: makeCounters(500_000_000), reviewer_usage: makeCounters(140_000_000), child_usage: makeCounters(140_000_000), child_count: 1, children: [], by_model: [] }],
    child_agents: [{ id: 'child-today', kind: 'hub_subagent', label: 'Explorer Subagent', provider: 'codex', model: 'gpt-5.4', turns: 4, metered_turns: 4, unmetered_turns: 0, coverage: 'complete', usage: makeCounters(516_300_000) }],
    daily_series: [sample7dSeries[6]],
  }

  const sevenDayWindow = {
    ...todayWindow,
    time_range: '7d',
    start_date: '2026-11-23',
    end_date: '2026-11-29',
    totals: makeCounters(4_181_300_000),
    main_totals: makeCounters(3_050_000_000),
    child_totals: makeCounters(1_131_300_000),
    total_chats: 6,
    total_tasks: 3,
    total_turns: 116,
    metered_turns: 116,
    daily_series: sample7dSeries,
  }

  const thirtyDayWindow = {
    ...sevenDayWindow,
    time_range: '30d',
    start_date: '2026-10-31',
    end_date: '2026-11-29',
    totals: makeCounters(9_450_000_000),
    daily_series: Array.from({ length: 30 }, (_, idx) => ({
      date: `2026-11-${String(idx + 1).padStart(2, '0')}`,
      label: `11-${String(idx + 1).padStart(2, '0')}`,
      turns: 10,
      metered_turns: 10,
      unmetered_turns: 0,
      chats: 3,
      tasks: 1,
      models: 2,
      top_model: 'gpt-5.4',
      usage: makeCounters(315_000_000),
      main_usage: makeCounters(240_000_000),
      child_usage: makeCounters(75_000_000),
    })),
  }

  const allWindow = {
    ...thirtyDayWindow,
    time_range: 'all',
    start_date: null,
    end_date: null,
    totals: makeCounters(14_800_000_000),
  }

  return {
    as_of: '2026-11-29T12:00:00Z',
    time_range: 'all',
    timezone: 'Asia/Shanghai',
    today_date: '2026-11-29',
    today_totals: todayWindow.totals,
    today_main_totals: todayWindow.main_totals,
    today_child_totals: todayWindow.child_totals,
    today_turns: 34,
    today_models: 1,
    ...allWindow,
    daily_series: sample7dSeries,
    windows: {
      today: todayWindow,
      '7d': sevenDayWindow,
      '30d': thirtyDayWindow,
      all: allWindow,
    },
  }
}

test('formatCompactTokens and formatTokenCount format numbers including B units >= 1e9', () => {
  assert.equal(display.formatCompactTokens(0), '0')
  assert.equal(display.formatCompactTokens(950), '950')
  assert.equal(display.formatCompactTokens(1450), '1.4k')
  assert.equal(display.formatCompactTokens(125_400), '125k')
  assert.equal(display.formatCompactTokens(2_340_000), '2.34M')
  assert.equal(display.formatCompactTokens(999_990_000), '1B')
  assert.equal(display.formatCompactTokens(1_000_000_000), '1B')
  assert.equal(display.formatCompactTokens(1_200_000_000), '1.2B')
  assert.equal(display.formatCompactTokens(1_916_300_000), '1.92B')
  assert.equal(display.formatCompactTokens(15_400_000_000), '15.4B')
  assert.equal(display.formatTokenCount(1_916_300_000), '1.92B')
  assert.equal(display.formatExactTokens(125400), '125,400')
  assert.equal(display.coverageBadgeLabel('complete'), 'Complete')
  assert.equal(display.coverageBadgeLabel('partial'), 'Partial')
  assert.equal(display.coverageBadgeLabel('unavailable'), 'Unmetered')
  assert.equal(display.coverageBadgeLabel('no_turns'), 'No turns')
})

test('top-bar trigger badge displays Today usage with B-unit formatting instead of all-time total', () => {
  const payload = buildMockResponse()
  assert.equal(display.formatTriggerBadgeText(null, { isLoading: true }), 'Loading…')
  assert.equal(display.formatTriggerBadgeText(null, { error: 'HTTP 500' }), 'Unavailable')
  assert.equal(display.formatTriggerBadgeText(null), 'Inspect')
  assert.equal(display.formatTriggerBadgeText(payload), 'Today 4.22B')
  assert.match(display.formatTriggerTooltip(payload), /Today \(2026-11-29\): 4\.22B total \(1\.92B effective\)/)
  assert.match(display.formatTriggerTooltip(payload), /All-time total: 32\.6B \(14\.8B effective\)/)
})

test('buildDailyChartGeometry and resolveRangeWindow support Today, 7d default, 30d, and All', () => {
  const payload = buildMockResponse()
  const win7d = display.resolveRangeWindow(payload, '7d')
  assert.equal(win7d.totals.total, 4_181_300_000)
  assert.equal(win7d.totals.gross_total, 9_198_860_000)
  const series7d = display.resolveChartSeries(payload, '7d')
  assert.equal(series7d.length, 7)

  const geom = display.buildDailyChartGeometry(series7d, { todayDate: '2026-11-29' })
  assert.equal(geom.points.length, 7)
  assert.equal(geom.xTicks.length, 7)
  assert.equal(geom.maxTotal, 4_215_860_000)
  assert.equal(geom.points[6].isToday, true)
  assert.equal(geom.points[6].label, 'Today')
  assert.match(geom.linePath, /^M /)
  assert.match(geom.areaPath, /Z$/)

  const geom30d = display.buildDailyChartGeometry(display.resolveChartSeries(payload, '30d'))
  assert.equal(geom30d.points.length, 30)
  assert.ok(geom30d.xTicks.length <= 7)
})

test('mounted TokenUsageMenu defaults to Today trigger badge and 7d daily trend chart with range switching', async () => {
  const payload = buildMockResponse()
  const prevFetch = globalThis.fetch
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    json: async () => payload,
  })

  try {
    let activeEl = null
    const rootDoc = {
      get activeElement() {
        return activeEl
      },
      set activeElement(v) {
        activeEl = v
      },
    }
    const createNode = tag => ({
      tag,
      tagName: String(tag).toUpperCase(),
      props: {},
      children: [],
      parent: null,
      text: '',
      focus() {
        activeEl = vue.toRaw(this)
      },
      hasAttribute(attr) {
        return Boolean(this.props?.[attr] !== undefined && this.props?.[attr] !== false)
      },
      getAttribute(attr) {
        const val = this.props?.[attr]
        return val === undefined || val === null ? null : String(val)
      },
      contains(target) {
        let cur = target
        while (cur) {
          if (cur === this) return true
          cur = cur.parent
        }
        return false
      },
      closest(selector) {
        if (selector !== 'details:not([open])') return null
        const walkUp = node => {
          if (!node) return null
          if (node.tag === 'details' && !node.props?.open) return node
          return walkUp(node.parent)
        }
        return walkUp(this)
      },
      querySelector(selector) {
        if (selector === 'summary') {
          let found = null
          const search = node => {
            for (const ch of node.children || []) {
              if (ch.tag === 'summary') {
                found = ch
                return
              }
              search(ch)
              if (found) return
            }
          }
          search(this)
          return found
        }
        return null
      },
      querySelectorAll() {
        const results = []
        const visit = node => {
          for (const ch of node.children || []) {
            if (
              (ch.tag === 'button' && !ch.props?.disabled) ||
              (ch.tag === 'input' && !ch.props?.disabled) ||
              ch.tag === 'summary' ||
              (ch.props?.tabindex !== undefined && String(ch.props?.tabindex) !== '-1')
            ) {
              results.push(ch)
            }
            visit(ch)
          }
        }
        visit(this)
        return results
      },
      addEventListener() {},
      removeEventListener() {},
      getRootNode() { return rootDoc },
    })
    const renderer = vue.createRenderer({
      createElement: tag => createNode(tag),
      createText: text => ({ tag: '#text', props: {}, children: [], parent: null, text: String(text) }),
      createComment: text => ({ tag: '#comment', props: {}, children: [], parent: null, text: String(text) }),
      setText: (node, text) => { node.text = String(text) },
      setElementText: (el, text) => {
        el.children = [{ tag: '#text', props: {}, children: [], parent: el, text: String(text) }]
      },
      insert: (child, parent, anchor = null) => {
        child.parent = parent
        const idx = anchor ? parent.children.indexOf(anchor) : -1
        if (idx >= 0) parent.children.splice(idx, 0, child)
        else parent.children.push(child)
      },
      remove: child => {
        if (!child.parent) return
        const idx = child.parent.children.indexOf(child)
        if (idx >= 0) child.parent.children.splice(idx, 1)
        child.parent = null
      },
      parentNode: node => node.parent,
      nextSibling: node => {
        if (!node.parent) return null
        const idx = node.parent.children.indexOf(node)
        return idx >= 0 ? (node.parent.children[idx + 1] ?? null) : null
      },
      patchProp: (el, key, _prev, next) => {
        if (next === undefined || next === null) delete el.props[key]
        else el.props[key] = next
      },
      insertStaticContent: (content, parent) => {
        const node = createNode(content.includes('<summary') ? 'summary' : '#static')
        node.parent = parent
        node.text = content
        parent.children.push(node)
        return [node, node]
      },
    })

    const root = createNode('root')
    const app = renderer.createApp({ ...TokenUsageMenu, render: renderTokenUsageMenu })
    app.mount(root)
    await flush()

    const walk = (node, pred, out = []) => {
      if (pred(node)) out.push(node)
      for (const ch of node.children || []) walk(ch, pred, out)
      return out
    }
    const textOf = node => {
      if (node.tag === '#text' || node.tag === '#static') return node.text || ''
      return (node.children || []).map(textOf).join('')
    }

    const badge = walk(root, n => n.props?.['data-testid'] === 'token-usage-trigger-badge')[0]
    assert.ok(badge, 'trigger badge rendered')
    assert.equal(textOf(badge).trim(), 'Inspect')

    // Open modal -> triggers lazy fetch and updates trigger badge to Today 4.22B
    const triggerBtn = walk(root, n => n.props?.class === 'token-usage-summary')[0]
    triggerBtn.props.onClick()
    await flush()
    assert.equal(textOf(badge).trim(), 'Today 4.22B')

    // Verify 7d is active by default and KPI shows 7d gross total (9.2B) alongside Effective (4.18B)
    const btn7d = walk(root, n => n.props?.['data-range'] === '7d')[0]
    assert.equal(btn7d.props['aria-pressed'], true)
    const kpiTotal = walk(root, n => n.props?.['data-testid'] === 'kpi-effective-total')[0]
    assert.equal(textOf(kpiTotal).trim(), '9.2B')

    // Verify SVG chart is rendered with 7 daily points and provider summary strip is visible
    const svg = walk(root, n => n.props?.['data-testid'] === 'token-usage-trend-svg')[0]
    assert.ok(svg, '7d daily trend SVG chart rendered')
    const dots = walk(svg, n => String(n.props?.class || '').includes('chart-point-dot'))
    assert.equal(dots.length, 7)
    const provStrip = walk(root, n => n.props?.['data-testid'] === 'token-usage-provider-strip')[0]
    assert.ok(provStrip, 'provider summary strip rendered')
    assert.match(textOf(provStrip), /codex/i)

    // Switch to Today range -> KPI updates to 4.22B gross total
    const btnToday = walk(root, n => n.props?.['data-range'] === 'today')[0]
    btnToday.props.onClick()
    await flush()
    assert.equal(textOf(kpiTotal).trim(), '4.22B')

    // Switch to All range -> KPI updates to 32.6B gross total
    const btnAll = walk(root, n => n.props?.['data-range'] === 'all')[0]
    btnAll.props.onClick()
    await flush()
    assert.equal(textOf(kpiTotal).trim(), '32.6B')

    // Verify focus trap includes native <summary> elements in By Chat / By Task
    // so pressing Tab on Filter does NOT prematurely wrap to Refresh
    const backdrop = walk(root, n => n.props?.class === 'token-usage-backdrop')[0]
    const dialog = walk(root, n => n.props?.class === 'token-usage-modal')[0]
    const filterInput = walk(dialog, n => n.props?.class === 'token-usage-filter')[0]
    const summaries = walk(dialog, n => n.tag === 'summary')
    assert.ok(backdrop, 'Modal backdrop exists')
    assert.ok(filterInput, 'Filter input exists')
    assert.ok(summaries.length >= 1, 'Chat <summary> row exists')

    const invokeTabKeydown = eventObj => {
      const kd = backdrop.props.onKeydown
      const fn = Array.isArray(kd) ? kd[kd.length - 1] : kd
      if (typeof fn === 'function') {
        fn(eventObj)
      } else {
        throw new Error('Missing onKeydown handler on backdrop')
      }
    }

    // When activeElement is filterInput, pressing Tab must NOT be prevented by trapFocus
    filterInput.focus()
    let preventedFromFilter = false
    invokeTabKeydown({
      key: 'Tab',
      shiftKey: false,
      defaultPrevented: false,
      preventDefault() { preventedFromFilter = true },
      stopPropagation() {},
    })
    assert.equal(preventedFromFilter, false, 'Tab on Filter input must not wrap prematurely')

    // When activeElement is the last <summary>, pressing Tab wraps to the first button (Refresh)
    const lastSummary = summaries[summaries.length - 1]
    lastSummary.focus()
    let preventedOnLastSummary = false
    invokeTabKeydown({
      key: 'Tab',
      shiftKey: false,
      defaultPrevented: false,
      preventDefault() { preventedOnLastSummary = true },
      stopPropagation() {},
    })
    assert.equal(preventedOnLastSummary, true, 'Tab on last summary wraps to first control')
    assert.equal(activeEl?.tag, 'button')

    // And Shift+Tab on the first button wraps back to the last <summary>
    let preventedOnFirstButton = false
    invokeTabKeydown({
      key: 'Tab',
      shiftKey: true,
      defaultPrevented: false,
      preventDefault() { preventedOnFirstButton = true },
      stopPropagation() {},
    })
    assert.equal(preventedOnFirstButton, true, 'Shift+Tab on first control wraps to last summary')
    assert.equal(activeEl, lastSummary)

    app.unmount()
  } finally {
    globalThis.fetch = prevFetch
  }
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

test('timingEfficiencyDisplay derives 4-state low-bandwidth verdicts and Pareto quality guardrails', () => {
  assert.equal(effDisplay.formatDurationCompact(0), '0s')
  assert.equal(effDisplay.formatDurationCompact(18_600), '18.6s')
  assert.equal(effDisplay.formatDurationCompact(98_000), '1m 38s')
  assert.equal(effDisplay.formatDurationCompact(9_600_000), '2h 40m')

  const baseOverview = {
    turns_total: 120,
    completed_turns: 100,
    rework_rate: 0.2,
    phases: {
      llm_total_ms: 65_000,
      tool_total_ms: 23_000,
      agent_active_ms: 100_000,
    },
  }

  const confoundedBanner = effDisplay.deriveEfficiencyStatusBanner(
    baseOverview,
    { total_estimated_save_ms: 3_600_000, playbooks: [{ id: 'p1' }] },
    { overall_verdict: 'confounded', confounded: true, provider_mix_tvd: 0.37 },
  )
  assert.equal(confoundedBanner.tone, 'confounded')
  assert.equal(confoundedBanner.badge, 'Mix Shifted')
  assert.match(confoundedBanner.headline, /37%/)

  const regBanner = effDisplay.deriveEfficiencyStatusBanner(
    baseOverview,
    { total_estimated_save_ms: 0, playbooks: [] },
    {
      overall_verdict: 'regressed',
      confounded: false,
      provider_mix_tvd: 0.04,
      quality_deltas: [{ label: 'Goal Strict Review Pass Rate', verdict: 'regressed' }],
      macro_deltas: [],
    },
  )
  assert.equal(regBanner.tone, 'regressed')
  assert.equal(regBanner.badge, 'Regression')
  assert.match(regBanner.headline, /Goal Strict Review Pass Rate/)

  const wasteBanner = effDisplay.deriveEfficiencyStatusBanner(
    baseOverview,
    { total_estimated_save_ms: 45 * 60 * 1000, playbooks: [{ id: 'p1' }, { id: 'p2' }] },
    { overall_verdict: 'neutral', confounded: false, provider_mix_tvd: 0.05 },
  )
  assert.equal(wasteBanner.tone, 'attention')
  assert.equal(wasteBanner.badge, 'Actionable Waste')

  const qSum = effDisplay.resolveQualityGuardrailSummary(baseOverview, {
    after: {
      quality: {
        goal_review_pass: 44,
        goal_review_block: 42,
        task_review_pass: 355,
        task_review_fail: 305,
      },
    },
  })
  assert.equal(qSum.primaryValue, '53.5%')
  assert.match(qSum.subline, /Goal 44P\/42B/)
  assert.match(qSum.subline, /Task 355P\/305F/)
})

test('TokenUsageMenu switches to Efficiency & Bottlenecks tab with 3 KPIs, Top-3 cap, and collapsed folds', async () => {
  const tokenPayload = buildMockResponse()
  const mockOverview = {
    schema_version: '1.0',
    generated_at: '2026-12-09T12:00:00Z',
    time_range: '7d',
    timezone: 'Asia/Shanghai',
    start_date: '2026-12-03',
    end_date: '2026-12-09',
    sessions_analyzed: 48,
    sessions_total_matched: 48,
    turns_total: 320,
    completed_turns: 270,
    failed_turns: 15,
    cancelled_turns: 35,
    rework_turns: 64,
    rework_rate: 0.2,
    phases: {
      llm_wait_ms: 40_000_000,
      llm_thinking_ms: 15_000_000,
      llm_output_ms: 10_000_000,
      llm_total_ms: 65_000_000,
      tool_shell_ms: 18_000_000,
      tool_file_ms: 3_000_000,
      tool_external_ms: 2_000_000,
      tool_total_ms: 23_000_000,
      subagent_wait_ms: 10_000_000,
      context_condense_ms: 1_000_000,
      retry_reconnect_ms: 500_000,
      unattributed_overhead_ms: 500_000,
      agent_active_ms: 100_000_000,
      human_approval_wait_ms: 0,
      turn_wall_ms: 100_000_000,
      tool_cumulative_ms: 26_000_000,
      tool_failed_ms: 2_000_000,
      rework_agent_ms: 20_000_000,
    },
    phase_shares: {},
    ttft: { count: 320, total_ms: 960_000, avg_ms: 3000, p50_ms: 2400, p90_ms: 6800, max_ms: 25_000 },
    turn_duration: { count: 320, total_ms: 100_000_000, avg_ms: 312_500, p50_ms: 98_000, p90_ms: 590_000, max_ms: 2_400_000 },
    llm_step_wait: { count: 900, total_ms: 20_000_000, avg_ms: 22_200, p50_ms: 18_600, p90_ms: 44_000, max_ms: 120_000 },
    tool_call_latency: { count: 1100, total_ms: 23_000_000, avg_ms: 20_900, p50_ms: 1200, p90_ms: 18_000, max_ms: 60_000 },
    total_llm_steps: 900,
    total_tool_calls: 1107,
    total_tool_failed_calls: 42,
    tool_parallelism: 1.13,
    avg_tools_per_llm_step: 1.23,
    cache_correlation: {
      metered_turns: 280,
      overall_cache_hit_rate: 0.918,
      low_cache_turns: 24,
      high_cache_turns: 256,
      low_cache_avg_step_wait_ms: 41_200,
      high_cache_avg_step_wait_ms: 18_600,
      low_to_high_ratio: 2.22,
      threshold_rate: 0.5,
    },
    by_provider: [],
    top_sessions: [],
  }
  const mockInsights = {
    schema_version: '1.0',
    generated_at: '2026-12-09T12:00:00Z',
    window: '7d',
    start_date: '2026-12-03',
    end_date: '2026-12-09',
    timezone: 'Asia/Shanghai',
    sessions_scanned: 48,
    turns_scanned: 320,
    total_estimated_save_ms: 5_400_000,
    playbooks: [1, 2, 3, 4, 5].map(idx => ({
      rank: idx,
      id: `pb-${idx}`,
      priority: idx <= 2 ? 'high' : 'medium',
      category: 'tool_execution',
      title: `Bottleneck #${idx}`,
      impact_ms: 2_000_000,
      estimated_save_ms: 1_200_000,
      occurrence_count: 10 * idx,
      why: `Root cause ${idx}`,
      concrete_fix: `Apply fix ${idx}`,
      verification: 'Verify metric',
      requires_human_confirmation: true,
      evidence: [],
    })),
  }
  const mockCompare = {
    schema_version: '1.0',
    generated_at: '2026-12-09T12:00:00Z',
    timezone: 'Asia/Shanghai',
    sample_sufficient: true,
    provider_mix_tvd: 0.06,
    confounded: false,
    confounding_warnings: [],
    overall_verdict: 'neutral',
    summary: 'Stable across windows.',
    before: {
      label: 'Prior 7d',
      start_date: '2026-11-26',
      end_date: '2026-12-02',
      sessions: 40,
      turns: 290,
      agent_active_ms: 90_000_000,
      provider_shares: { maso: 0.8 },
      quality: { goal_review_pass: 10, goal_review_block: 8, goal_review_pass_rate: 0.556, task_review_pass: 40, task_review_fail: 30, task_review_pass_rate: 0.571 },
    },
    after: {
      label: 'Recent 7d',
      start_date: '2026-12-03',
      end_date: '2026-12-09',
      sessions: 48,
      turns: 320,
      agent_active_ms: 100_000_000,
      provider_shares: { maso: 0.82 },
      quality: { goal_review_pass: 12, goal_review_block: 8, goal_review_pass_rate: 0.6, task_review_pass: 48, task_review_fail: 32, task_review_pass_rate: 0.6 },
    },
    macro_deltas: [
      {
        key: 'per_step_active_ms',
        label: 'Per-step active latency (GeoMean)',
        unit: 'ms',
        higher_is_better: false,
        before: 24000,
        after: 19560,
        delta: -4440,
        pct_change: -0.185,
        ci_low: -0.26,
        ci_high: -0.1,
        p_value: 0.004,
        stat_method: 'session_clustered_log_bootstrap',
        verdict: 'improved',
      },
      {
        key: 'avg_tools_per_llm_step',
        label: 'Tools / LLM step',
        unit: 'ratio',
        higher_is_better: true,
        before: 1.05,
        after: 1.5,
        delta: 0.45,
        pct_change: 0.4286,
        ci_low: 0.3,
        ci_high: 0.6,
        p_value: 0.002,
        stat_method: 'session_clustered_bootstrap',
        verdict: 'improved',
      },
      {
        key: 'cache_hit_rate',
        label: 'Prompt cache hit rate',
        unit: 'pct',
        higher_is_better: true,
        before: 0.818,
        after: 0.918,
        delta: 0.1,
        pct_change: 0.1222,
        ci_low: 0.04,
        ci_high: 0.16,
        p_value: 0.008,
        stat_method: 'session_clustered_bootstrap',
        verdict: 'improved',
      },
    ],
    quality_deltas: [
      {
        key: 'goal_strict_review_pass_rate',
        label: 'Goal strict review pass rate',
        unit: 'pct',
        higher_is_better: true,
        before: 0.5556,
        after: 0.6,
        delta: 0.0444,
        pct_change: 0.0799,
        ci_low: -0.05,
        ci_high: 0.14,
        p_value: 0.42,
        stat_method: 'bootstrap_rate',
        verdict: 'neutral',
      },
    ],
    forensic_deltas: [],
  }

  const prevFetch = globalThis.fetch
  globalThis.fetch = async url => {
    const u = String(url)
    let body = tokenPayload
    if (u.startsWith('/api/timing/overview')) body = mockOverview
    else if (u.startsWith('/api/timing/insights')) body = mockInsights
    else if (u.startsWith('/api/timing/compare')) body = mockCompare
    return { ok: true, status: 200, json: async () => body }
  }

  try {
    const createNode = tag => ({
      tag,
      tagName: String(tag).toUpperCase(),
      props: {},
      children: [],
      parent: null,
      text: '',
      focus() {},
      hasAttribute(attr) { return Boolean(this.props?.[attr]) },
      getAttribute(attr) { return this.props?.[attr] ?? null },
      contains() { return false },
      closest() { return null },
      querySelector() { return null },
      querySelectorAll() { return [] },
      addEventListener() {},
      removeEventListener() {},
      getRootNode() { return { activeElement: null } },
    })
    const renderer = vue.createRenderer({
      createElement: tag => createNode(tag),
      createText: text => ({ tag: '#text', props: {}, children: [], parent: null, text: String(text) }),
      createComment: text => ({ tag: '#comment', props: {}, children: [], parent: null, text: String(text) }),
      setText: (node, text) => { node.text = String(text) },
      setElementText: (el, text) => { el.children = [{ tag: '#text', props: {}, children: [], parent: el, text: String(text) }] },
      insert: (child, parent, anchor = null) => {
        child.parent = parent
        const idx = anchor ? parent.children.indexOf(anchor) : -1
        if (idx >= 0) parent.children.splice(idx, 0, child)
        else parent.children.push(child)
      },
      remove: child => {
        if (!child.parent) return
        const idx = child.parent.children.indexOf(child)
        if (idx >= 0) child.parent.children.splice(idx, 1)
        child.parent = null
      },
      parentNode: node => node.parent,
      nextSibling: node => {
        if (!node.parent) return null
        const idx = node.parent.children.indexOf(node)
        return idx >= 0 ? (node.parent.children[idx + 1] ?? null) : null
      },
      patchProp: (el, key, _prev, next) => {
        if (next === undefined || next === null) delete el.props[key]
        else el.props[key] = next
      },
      insertStaticContent: (content, parent) => {
        const node = createNode('#static')
        node.parent = parent
        node.text = content
        parent.children.push(node)
        return [node, node]
      },
    })

    const root = createNode('root')
    const app = renderer.createApp({ ...TokenUsageMenu, render: renderTokenUsageMenu })
    app.mount(root)
    await flush()

    const walk = (node, pred, out = []) => {
      if (pred(node)) out.push(node)
      for (const ch of node.children || []) walk(ch, pred, out)
      return out
    }
    const textOf = node => {
      if (!node) return ''
      if (node.tag === '#text' || node.tag === '#static') return node.text || ''
      return (node.children || []).map(textOf).join('')
    }

    const triggerBtn = walk(root, n => n.props?.class === 'token-usage-summary')[0]
    triggerBtn.props.onClick()
    await flush()

    const effTabBtn = walk(root, n => n.props?.['data-surface'] === 'efficiency')[0]
    assert.ok(effTabBtn, 'Efficiency tab button rendered')
    effTabBtn.props.onClick()
    await flush()

    const statusBadge = walk(root, n => n.props?.['data-testid'] === 'efficiency-status-badge')[0]
    assert.equal(textOf(statusBadge).trim(), 'Actionable Waste')
    assert.equal(textOf(walk(root, n => n.props?.['data-testid'] === 'eff-kpi-step-p50')[0]).trim(), '18.6s')
    assert.equal(textOf(walk(root, n => n.props?.['data-testid'] === 'eff-kpi-quality')[0]).trim(), '60%')
    assert.equal(textOf(walk(root, n => n.props?.['data-testid'] === 'eff-kpi-cache')[0]).trim(), '91.8% hit')

    const cards = walk(root, n => n.props?.['data-testid'] === 'efficiency-playbook-card')
    assert.equal(cards.length, 3)

    const cmpFold = walk(root, n => n.props?.['data-testid'] === 'efficiency-compare-fold')[0]
    const detailsFold = walk(root, n => n.props?.['data-testid'] === 'efficiency-details-fold')[0]
    assert.ok(cmpFold && !cmpFold.props.open, 'Compare fold closed by default')
    assert.ok(detailsFold && !detailsFold.props.open, 'Extra details fold closed by default')
    const cmpText = textOf(cmpFold)
    assert.ok(cmpText.includes('91.8%'), 'pct unit renders as 91.8% instead of 0.92')
    assert.ok(cmpText.includes('55.6%'), 'pct unit renders as 55.6% instead of 0.56')
    assert.ok(cmpText.includes('[+4pp, +16pp]'), 'pct CI renders in percentage points (pp)')
    assert.ok(cmpText.includes('[+0.30, +0.60]'), 'ratio CI renders as signed decimal, not %')
    assert.ok(cmpText.includes('[-26%, -10%]'), 'log-bootstrap CI renders as relative %')

    app.unmount()
  } finally {
    globalThis.fetch = prevFetch
  }
})

test('TokenUsageMenu defers /api/token-usage fetch until modal is explicitly opened', async () => {
  effDisplay.invalidateSharedTimingCache()
  const mockBody = buildMockResponse()
  const fetchUrls = []
  const prevFetch = globalThis.fetch
  globalThis.fetch = async url => {
    fetchUrls.push(String(url))
    return {
      ok: true,
      status: 200,
      json: async () => mockBody,
    }
  }
  try {
    const createNode = tag => ({
      tag,
      props: {},
      children: [],
      parent: null,
      text: '',
      focus() {},
      addEventListener() {},
      removeEventListener() {},
      closest() {
        return null
      },
    })
    const renderer = vue.createRenderer({
      createElement: tag => createNode(tag),
      createText: text => {
        const n = createNode('#text')
        n.text = text
        return n
      },
      createComment: () => createNode('#comment'),
      setText: (n, t) => {
        n.text = t
      },
      setElementText: (el, t) => {
        el.text = t
        el.children = []
      },
      insert: (child, parent) => {
        child.parent = parent
        parent.children.push(child)
      },
      remove: child => {
        if (!child.parent) return
        child.parent.children = child.parent.children.filter(c => c !== child)
        child.parent = null
      },
      parentNode: n => n.parent,
      nextSibling: () => null,
      patchProp: (el, key, _prev, next) => {
        if (next === undefined || next === null) delete el.props[key]
        else el.props[key] = next
      },
      insertStaticContent: (content, parent) => {
        const n = createNode('#static')
        n.parent = parent
        n.text = content
        parent.children.push(n)
        return [n, n]
      },
    })

    const walk = (node, pred, out = []) => {
      if (pred(node)) out.push(node)
      for (const ch of node.children || []) walk(ch, pred, out)
      return out
    }

    const root = createNode('div')
    const app = renderer.createApp({ ...TokenUsageMenu, render: renderTokenUsageMenu })
    app.mount(root)
    await new Promise(r => setTimeout(r, 20))

    assert.equal(
      fetchUrls.filter(u => u.includes('/api/token-usage')).length,
      0,
      'Must NOT fetch /api/token-usage on mount or menu open before clicking Token Usage',
    )

    const triggerBtn = walk(root, n => n.props?.class === 'token-usage-summary')[0]
    triggerBtn.props.onClick()
    await new Promise(r => setTimeout(r, 20))

    assert.equal(
      fetchUrls.filter(u => u.includes('/api/token-usage')).length,
      1,
      'Fetches /api/token-usage once modal is opened',
    )

    app.unmount()
  } finally {
    globalThis.fetch = prevFetch
  }
})

test('TimingEfficiencyPanel uses single-pass /api/timing/bundle and passes refresh=true on manual Refresh', async () => {
  effDisplay.invalidateSharedTimingCache()
  const tokenPayload = buildMockResponse()
  const requestedUrls = []
  const prevFetch = globalThis.fetch
  globalThis.fetch = async url => {
    const u = String(url)
    requestedUrls.push(u)
    if (u.startsWith('/api/timing/bundle')) {
      const rng = u.includes('range=today') ? 'today' : '7d'
      return {
        ok: true,
        status: 200,
        json: async () => ({
          schema_version: '1.0',
          generated_at: '2026-12-09T12:00:00Z',
          time_range: rng,
          overview: {
            schema_version: '1.0',
            generated_at: '2026-12-09T12:00:00Z',
            time_range: rng,
            timezone: 'UTC',
            start_date: '2026-12-03',
            end_date: '2026-12-09',
            sessions_analyzed: 5,
            sessions_total_matched: 5,
            turns_total: 20,
            completed_turns: 20,
            failed_turns: 0,
            cancelled_turns: 0,
            rework_turns: 0,
            rework_rate: 0,
            phases: {
              llm_wait_ms: 10000,
              llm_thinking_ms: 0,
              llm_output_ms: 5000,
              llm_total_ms: 15000,
              tool_shell_ms: 5000,
              tool_file_ms: 0,
              tool_external_ms: 0,
              tool_total_ms: 5000,
              subagent_wait_ms: 0,
              context_condense_ms: 0,
              retry_reconnect_ms: 0,
              unattributed_overhead_ms: 0,
              agent_active_ms: 20000,
              human_approval_wait_ms: 0,
              turn_wall_ms: 20000,
              tool_cumulative_ms: 5000,
              tool_failed_ms: 0,
              rework_agent_ms: 0,
            },
            phase_shares: {},
            ttft: { count: 20, total_ms: 20000, avg_ms: 1000, p50_ms: 900, p90_ms: 1500, max_ms: 2000 },
            turn_duration: { count: 20, total_ms: 20000, avg_ms: 1000, p50_ms: 1000, p90_ms: 1500, max_ms: 2000 },
            llm_step_wait: { count: 20, total_ms: 10000, avg_ms: 500, p50_ms: 500, p90_ms: 800, max_ms: 1000 },
            tool_call_latency: { count: 20, total_ms: 5000, avg_ms: 250, p50_ms: 200, p90_ms: 400, max_ms: 600 },
            total_llm_steps: 20,
            total_tool_calls: 20,
            total_tool_failed_calls: 0,
            tool_parallelism: 1.0,
            avg_tools_per_llm_step: 1.0,
            cache_correlation: {
              metered_turns: 20,
              overall_cache_hit_rate: 0.9,
              low_cache_turns: 0,
              high_cache_turns: 20,
              low_cache_avg_step_wait_ms: null,
              high_cache_avg_step_wait_ms: 500,
              low_to_high_ratio: null,
              threshold_rate: 0.5,
            },
            by_provider: [],
            top_sessions: [],
          },
          insights: {
            schema_version: '1.0',
            generated_at: '2026-12-09T12:00:00Z',
            window: rng,
            start_date: '2026-12-03',
            end_date: '2026-12-09',
            timezone: 'UTC',
            sessions_scanned: 5,
            turns_scanned: 20,
            total_estimated_save_ms: 0,
            playbooks: [],
          },
          compare: null,
        }),
      }
    }
    return { ok: true, status: 200, json: async () => tokenPayload }
  }

  try {
    const createNode = tag => ({
      tag,
      tagName: String(tag).toUpperCase(),
      props: {},
      children: [],
      parent: null,
      text: '',
      focus() {},
      hasAttribute(attr) { return Boolean(this.props?.[attr]) },
      getAttribute(attr) { return this.props?.[attr] ?? null },
      contains() { return false },
      closest() { return null },
      querySelector() { return null },
      querySelectorAll() { return [] },
      addEventListener() {},
      removeEventListener() {},
      getRootNode() { return { activeElement: null } },
    })
    const renderer = vue.createRenderer({
      createElement: tag => createNode(tag),
      createText: text => ({ tag: '#text', props: {}, children: [], parent: null, text: String(text) }),
      createComment: text => ({ tag: '#comment', props: {}, children: [], parent: null, text: String(text) }),
      setText: (node, text) => { node.text = String(text) },
      setElementText: (el, text) => { el.children = [{ tag: '#text', props: {}, children: [], parent: el, text: String(text) }] },
      insert: (child, parent, anchor = null) => {
        child.parent = parent
        const idx = anchor ? parent.children.indexOf(anchor) : -1
        if (idx >= 0) parent.children.splice(idx, 0, child)
        else parent.children.push(child)
      },
      remove: child => {
        if (!child.parent) return
        const idx = child.parent.children.indexOf(child)
        if (idx >= 0) child.parent.children.splice(idx, 1)
        child.parent = null
      },
      parentNode: node => node.parent,
      nextSibling: node => {
        if (!node.parent) return null
        const idx = node.parent.children.indexOf(node)
        return idx >= 0 ? (node.parent.children[idx + 1] ?? null) : null
      },
      patchProp: (el, key, _prev, next) => {
        if (next === undefined || next === null) delete el.props[key]
        else el.props[key] = next
      },
      insertStaticContent: (content, parent) => {
        const node = createNode('#static')
        node.parent = parent
        node.text = content
        parent.children.push(node)
        return [node, node]
      },
    })

    const walk = (node, pred, out = []) => {
      if (pred(node)) out.push(node)
      for (const ch of node.children || []) walk(ch, pred, out)
      return out
    }

    const root = createNode('root')
    const app = renderer.createApp({ ...TokenUsageMenu, render: renderTokenUsageMenu })
    app.mount(root)
    await flush()

    const triggerBtn = walk(root, n => n.props?.class === 'token-usage-summary')[0]
    triggerBtn.props.onClick()
    await flush()
    assert.deepEqual(requestedUrls, ['/api/token-usage'])

    // Explicit Refresh on Token Usage sends ?refresh=true
    const refreshBtn = walk(root, n => n.props?.['aria-label'] === 'Refresh usage analytics')[0]
    refreshBtn.props.onClick()
    await flush()
    assert.ok(requestedUrls.includes('/api/token-usage?refresh=true'))

    // Switch to Efficiency tab -> single /api/timing/bundle?range=7d request (no 3-way serial fan-out)
    requestedUrls.length = 0
    const effTabBtn = walk(root, n => n.props?.['data-surface'] === 'efficiency')[0]
    effTabBtn.props.onClick()
    await flush()
    assert.deepEqual(requestedUrls, ['/api/timing/bundle?range=7d'])

    // Switch range to Today -> single /api/timing/bundle?range=today request
    requestedUrls.length = 0
    const todayBtn = walk(root, n => n.props?.['data-range'] === 'today')[0]
    todayBtn.props.onClick()
    await flush()
    assert.deepEqual(requestedUrls, ['/api/timing/bundle?range=today'])

    // Explicit Refresh on Efficiency sends &refresh=true
    requestedUrls.length = 0
    refreshBtn.props.onClick()
    await flush()
    assert.deepEqual(requestedUrls, ['/api/timing/bundle?range=today&refresh=true'])

    app.unmount()
  } finally {
    globalThis.fetch = prevFetch
  }
})

test('TimingEfficiencyPanel exposes recency, active/stale badges, provider split and forensic evidence', async () => {
  effDisplay.invalidateSharedTimingCache()
  const recency = {
    window_end: '2026-12-09T12:00:00Z',
    active_24h_turns: 3,
    active_24h_errors: 2,
    active_24h_single_steps: 4,
    latest_issue_at: '2026-12-09T11:40:00Z',
    active_playbooks: ['batch-maso-exec-single-calls'],
    stale_playbooks: ['replace-sync-polling-with-async'],
  }
  const kpis = {
    serial_single_steps: 11,
    serial_inter_step_wait_ms: 900_000,
    serial_code_mode_steps: 7,
    serial_residual_steps: 4,
    serial_residual_inter_step_wait_ms: 300_000,
    maso_exec_calls: 8611,
    maso_exec_single_call_steps: 4256,
    maso_exec_unbatched_inner_calls: 4094,
    maso_exec_polling_calls: 441,
    maso_exec_polling_ms: 600_000,
    maso_exec_payload_errors: 40,
    interrupted_turn_count: 5,
    interrupted_turn_sunk_ms: 1_413_110,
    noncompleted_turn_sunk_ms: 9_000_000,
    provider_retry_stall_ms: 3_600_000,
    queue_stall_count: 8,
    queue_stall_ms: 307_196,
    queue_waiting_count: 2,
    queue_waiting_ms: 725_298_245,
    liveness_attention_events: 10,
    first_turn_sessions: 4,
    first_turn_prompt_chars_p90: 5887,
    first_turn_prompt_chars_max: 12_522,
    first_turn_token_sessions: 1,
    first_turn_uncached_per_step_max: 120_000,
    context_condensing_events: 129,
    context_bloat_turns: 304,
    active_24h_sunk_ms: 3_333_000,
    active_24h_single_steps: 467,
  }
  const mockBundle = {
    schema_version: '1.0',
    generated_at: '2026-12-09T12:00:00Z',
    time_range: '7d',
    overview: {
      schema_version: '1.0',
      generated_at: '2026-12-09T12:00:00Z',
      time_range: '7d',
      timezone: 'Asia/Shanghai',
      start_date: '2026-12-03',
      end_date: '2026-12-09',
      sessions_analyzed: 48,
      sessions_total_matched: 48,
      turns_total: 320,
      completed_turns: 270,
      failed_turns: 15,
      cancelled_turns: 35,
      rework_turns: 64,
      rework_rate: 0.2,
      phases: {
        llm_wait_ms: 40_000_000,
        llm_thinking_ms: 15_000_000,
        llm_output_ms: 10_000_000,
        llm_total_ms: 65_000_000,
        tool_shell_ms: 18_000_000,
        tool_file_ms: 3_000_000,
        tool_external_ms: 2_000_000,
        tool_total_ms: 23_000_000,
        subagent_wait_ms: 10_000_000,
        context_condense_ms: 1_000_000,
        retry_reconnect_ms: 500_000,
        unattributed_overhead_ms: 500_000,
        agent_active_ms: 100_000_000,
        human_approval_wait_ms: 0,
        turn_wall_ms: 100_000_000,
        tool_cumulative_ms: 26_000_000,
        tool_failed_ms: 2_000_000,
        rework_agent_ms: 20_000_000,
      },
      phase_shares: {},
      ttft: { count: 320, total_ms: 960_000, avg_ms: 3000, p50_ms: 2400, p90_ms: 6800, max_ms: 25_000 },
      turn_duration: { count: 320, total_ms: 100_000_000, avg_ms: 312_500, p50_ms: 98_000, p90_ms: 590_000, max_ms: 2_400_000 },
      llm_step_wait: { count: 900, total_ms: 20_000_000, avg_ms: 22_222, p50_ms: 18_600, p90_ms: 44_000, max_ms: 120_000 },
      tool_call_latency: { count: 1100, total_ms: 23_000_000, avg_ms: 20_909, p50_ms: 1200, p90_ms: 18_000, max_ms: 60_000 },
      total_llm_steps: 900,
      total_tool_calls: 1107,
      total_tool_failed_calls: 42,
      tool_parallelism: 1.13,
      avg_tools_per_llm_step: 1.23,
      cache_correlation: {
        metered_turns: 280,
        overall_cache_hit_rate: 0.918,
        low_cache_turns: 24,
        high_cache_turns: 256,
        low_cache_avg_step_wait_ms: 41_200,
        high_cache_avg_step_wait_ms: 18_600,
        low_to_high_ratio: 2.22,
        threshold_rate: 0.5,
      },
      by_provider: [],
      top_sessions: [],
    },
    insights: {
      schema_version: '1.0',
      generated_at: '2026-12-09T12:00:00Z',
      window: '7d',
      start_date: '2026-12-03',
      end_date: '2026-12-09',
      timezone: 'Asia/Shanghai',
      sessions_scanned: 53,
      turns_scanned: 948,
      total_estimated_save_ms: 40_000_000,
      recency,
      kpis,
      playbooks: [
        {
          rank: 1,
          id: 'batch-maso-exec-single-calls',
          priority: 'high',
          category: 'tool_execution',
          title: 'Batch MASO single-call exec steps',
          impact_ms: 51_072_000,
          estimated_save_ms: 22_982_400,
          occurrence_count: 4256,
          active_24h_occurrences: 7,
          active_24h_impact_ms: 21_000_000,
          active_24h_by_provider: { maso: 7 },
          provider_occurrences: { maso: 9 },
          last_seen_at: '2026-12-09T11:40:00Z',
          why: 'Code Mode round trips',
          concrete_fix: 'Batch exec',
          verification: 'maso_exec_single_call_steps',
          requires_human_confirmation: true,
          evidence: [{ tab_id: 'tab-1', detail: 'exec' }],
        },
        {
          rank: 2,
          id: 'replace-sync-polling-with-async',
          priority: 'medium',
          category: 'tool_execution',
          title: 'Replace sync polling',
          impact_ms: 5_000_000,
          estimated_save_ms: 1_000_000,
          occurrence_count: 12,
          active_24h_occurrences: 0,
          active_24h_impact_ms: 0,
          active_24h_by_provider: {},
          provider_occurrences: { codex: 12 },
          last_seen_at: '2026-12-04T02:00:00Z',
          why: 'polling',
          concrete_fix: 'async',
          verification: 'sync_polling_ms',
          requires_human_confirmation: true,
          evidence: [],
        },
      ],
      maso_exec_patterns: [
        {
          tab_id: 'tab-1',
          turn_id: 'turn-1',
          session_title: 'maso-1',
          provider: 'maso',
          exec_calls: 9,
          single_call_exec: 7,
          serial_inner_calls: 2,
          polling_exec: 1,
        },
      ],
      exec_polling: [],
      interrupted_turns: [
        {
          tab_id: 'tab-1',
          turn_id: 'turn-9',
          session_title: 'maso-1',
          provider: 'maso',
          sunk_ms: 332_550,
          cause: 'Turn interrupted because its backend runtime was no longer available',
          system_caused: true,
          started_at: '2026-12-09T07:45:00Z',
          last_at: '2026-12-09T07:51:00Z',
        },
      ],
      turn_retry_stalls: [],
      queue_stalls: [
        {
          tab_id: 'tab-queue-1',
          session_title: 'queue-1',
          provider: 'maso',
          state: 'uncertain',
          waiting_reason: 'scheduled_run',
          stall_ms: 307_196,
          created_at: '2026-12-09T10:00:00Z',
          ongoing: true,
          blocks_queue: false,
        },
      ],
      liveness_attention: [
        { kind: 'task_stalled', at: '2026-12-09T07:54:47Z', task_id: 'task-1', detail: 'stalled' },
      ],
      first_turn_injection: [
        {
          tab_id: 'tab-1',
          session_title: 'maso-1',
          provider: 'maso',
          prompt_chars: 40_000,
          prompt_tokens: 0,
          uncached_input_tokens: 0,
          uncached_per_step: 0,
          steps: 0,
          attachments: 0,
          origin: 'scheduled_task',
          basis: 'prompt_chars',
          detail: 'repeated prompt',
        },
      ],
      context_pressure: [],
    },
    compare: null,
  }

  const prevFetch = globalThis.fetch
  globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => mockBundle })
  try {
    const createNode = tag => ({
      tag,
      tagName: String(tag).toUpperCase(),
      props: {},
      children: [],
      parent: null,
      text: '',
      focus() {},
      hasAttribute(attr) { return Boolean(this.props?.[attr]) },
      getAttribute(attr) { return this.props?.[attr] ?? null },
      contains() { return false },
      closest() { return null },
      querySelector() { return null },
      querySelectorAll() { return [] },
      addEventListener() {},
      removeEventListener() {},
      getRootNode() { return { activeElement: null } },
    })
    const renderer = vue.createRenderer({
      createElement: tag => createNode(tag),
      createText: text => ({ tag: '#text', props: {}, children: [], parent: null, text: String(text) }),
      createComment: text => ({ tag: '#comment', props: {}, children: [], parent: null, text: String(text) }),
      setText: (node, text) => { node.text = String(text) },
      setElementText: (el, text) => { el.children = [{ tag: '#text', props: {}, children: [], parent: el, text: String(text) }] },
      insert: (child, parent, anchor = null) => {
        child.parent = parent
        const idx = anchor ? parent.children.indexOf(anchor) : -1
        if (idx >= 0) parent.children.splice(idx, 0, child)
        else parent.children.push(child)
      },
      remove: child => {
        if (!child.parent) return
        const idx = child.parent.children.indexOf(child)
        if (idx >= 0) child.parent.children.splice(idx, 1)
        child.parent = null
      },
      parentNode: node => node.parent,
      nextSibling: node => {
        if (!node.parent) return null
        const idx = node.parent.children.indexOf(node)
        return idx >= 0 ? (node.parent.children[idx + 1] ?? null) : null
      },
      patchProp: (el, key, _prev, next) => {
        if (next === undefined || next === null) delete el.props[key]
        else el.props[key] = next
      },
      insertStaticContent: (content, parent) => {
        const node = createNode('#static')
        node.parent = parent
        node.text = content
        parent.children.push(node)
        return [node, node]
      },
    })

    const walk = (node, pred, out = []) => {
      if (pred(node)) out.push(node)
      for (const ch of node.children || []) walk(ch, pred, out)
      return out
    }
    const textOf = node => {
      if (!node) return ''
      if (node.tag === '#text' || node.tag === '#static') return node.text || ''
      return (node.children || []).map(textOf).join('')
    }
    const byTestId = id => walk(root, n => n.props?.['data-testid'] === id)

    const panel = (await import(effPanelUrl)).default
    const root = createNode('root')
    const app = renderer.createApp(panel, { selectedRange: '7d', refreshSeq: 0 })
    app.mount(root)
    await flush()

    // 1. The recency strip answers "is this still happening?" without opening any fold.
    const strip = byTestId('efficiency-recency-strip')[0]
    assert.ok(strip, 'recency strip rendered')
    const stripText = textOf(strip)
    assert.match(stripText, /1 active bottleneck/)
    assert.match(stripText, /3 turn\(s\)/)
    assert.match(stripText, /2 error\(s\)/)
    assert.match(stripText, /4 single-tool step\(s\)/)
    assert.match(stripText, /sunk/)

    // 2. Active vs stale is visible per playbook, with the provider split beside it.
    const activeBadge = byTestId('efficiency-playbook-active-badge')[0]
    const staleBadge = byTestId('efficiency-playbook-stale-badge')[0]
    assert.ok(activeBadge, 'fresh playbook carries an Active-24h badge')
    assert.match(textOf(activeBadge), /Active 24h · 7x/)
    assert.ok(staleBadge, 'a playbook with no hit in the last day says so')
    assert.match(textOf(staleBadge), /No hit in 24h/)
    const chips = walk(root, n => n.props?.class === 'playbook-provider-chip').map(textOf)
    assert.ok(chips.includes('maso 9 (7 24h)'), `provider chip shows window and 24h hits: ${chips.join(',')}`)
    assert.ok(chips.includes('codex 12'), 'inactive provider chip keeps the window count only')

    // 3. The forensic fold is collapsed by default but already carries the evidence.
    const fold = byTestId('efficiency-forensic-fold')[0]
    assert.ok(fold, 'forensic fold rendered')
    assert.ok(!fold.props.open, 'forensic fold is collapsed by default')
    const foldText = textOf(fold)
    for (const expected of [
      'MASO exec calls',
      '8611',
      'Single-call exec',
      '4256',
      'Serial residual steps',
      '4 of 11',
      'Turn-1 uncached / step',
      '120,000 tok',
      'Interrupted turns sunk',
      'Inbox head-of-line stalls',
      'uncertain',
      'parked',
      'Liveness attention (task stall alerts)',
      'task_stalled',
      'Oversized fixed injection',
      '40,000 chars',
    ]) {
      assert.ok(foldText.includes(expected), `forensic fold shows ${expected}`)
    }
    app.unmount()
  } finally {
    globalThis.fetch = prevFetch
    effDisplay.invalidateSharedTimingCache()
  }
})
