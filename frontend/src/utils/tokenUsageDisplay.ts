import type {
  DailyTokenUsagePoint,
  TimelineTurnUsage,
  TokenCounters,
  TokenUsageCoverageState,
  TokenUsageResponse,
  TokenUsageTimeRange,
  TokenUsageWindowSnapshot,
} from '@/types/tokenUsage'

export const TIME_RANGE_OPTIONS: ReadonlyArray<{
  key: TokenUsageTimeRange
  label: string
  shortLabel: string
  chartTitle: string
}> = [
  { key: 'today', label: 'Today', shortLabel: 'Today', chartTitle: '7-Day Trend (Today Focus)' },
  { key: '7d', label: '7d', shortLabel: '7d', chartTitle: '7-Day Daily Trend' },
  { key: '30d', label: '30d', shortLabel: '30d', chartTitle: '30-Day Daily Trend' },
  { key: 'all', label: 'All', shortLabel: 'All', chartTitle: 'All-Time Daily Trend' },
]

export const ZERO_COUNTERS: TokenCounters = Object.freeze({
  input: 0,
  uncached_input: 0,
  cached: 0,
  cache_write: 0,
  output: 0,
  reasoning: 0,
  total: 0,
  gross_total: 0,
})

export function formatCompactTokens(count: number | null | undefined): string {
  if (typeof count !== 'number' || !Number.isFinite(count) || count < 0) return '—'
  if (count === 0) return '0'
  if (count >= 999_950_000) {
    const b = count / 1_000_000_000
    return `${b >= 10 ? b.toFixed(1).replace(/\.0$/, '') : b.toFixed(2).replace(/\.?0+$/, '')}B`
  }
  if (count >= 999_500) {
    const m = count / 1_000_000
    return `${m >= 10 ? m.toFixed(1) : m.toFixed(2).replace(/\.?0+$/, '')}M`
  }
  if (count >= 1_000) {
    const k = count / 1_000
    return `${k >= 100 ? Math.round(k) : k.toFixed(1).replace(/\.0$/, '')}k`
  }
  return Math.round(count).toLocaleString('en-US')
}

export const formatTokenCount = formatCompactTokens

export function formatExactTokens(count: number | null | undefined): string {
  if (typeof count !== 'number' || !Number.isFinite(count) || count < 0) return '—'
  return Math.round(count).toLocaleString('en-US')
}

export function cacheHitPercent(counters: Pick<TokenCounters, 'input' | 'cached'>): number | null {
  if (counters.input <= 0) return null
  return Math.min(100, Math.round((counters.cached / counters.input) * 100))
}

export function usageSharePercent(itemTotal: number, windowTotal: number): number {
  if (
    typeof itemTotal !== 'number' ||
    typeof windowTotal !== 'number' ||
    !Number.isFinite(itemTotal) ||
    !Number.isFinite(windowTotal) ||
    itemTotal <= 0 ||
    windowTotal <= 0
  ) {
    return 0
  }
  return Math.min(100, Math.max(2, Math.round((itemTotal / windowTotal) * 100)))
}

export function coverageBadgeLabel(state: TokenUsageCoverageState): string {
  switch (state) {
    case 'complete':
      return 'Complete'
    case 'partial':
      return 'Partial'
    case 'unavailable':
      return 'Unmetered'
    case 'no_turns':
    default:
      return 'No turns'
  }
}

export function resolveTodayUsage(data: TokenUsageResponse | null | undefined): {
  totals: TokenCounters
  turns: number
  models: number
  date: string
} {
  if (!data) {
    return { totals: ZERO_COUNTERS, turns: 0, models: 0, date: '' }
  }
  const winToday = data.windows?.today
  if (data.today_totals) {
    return {
      totals: data.today_totals,
      turns: typeof data.today_turns === 'number' ? data.today_turns : (winToday?.total_turns ?? 0),
      models:
        typeof data.today_models === 'number'
          ? data.today_models
          : (winToday?.by_model?.length ?? 0),
      date: data.today_date || winToday?.end_date || '',
    }
  }
  if (winToday) {
    return {
      totals: winToday.totals,
      turns: winToday.total_turns,
      models: winToday.by_model.length,
      date: winToday.end_date || data.today_date || '',
    }
  }
  const series = data.daily_series ?? data.windows?.['7d']?.daily_series ?? []
  if (series.length > 0) {
    const targetDate = data.today_date || series[series.length - 1]!.date
    const matched = series.find(pt => pt.date === targetDate) ?? series[series.length - 1]!
    return {
      totals: matched.usage,
      turns: matched.turns,
      models: matched.models,
      date: matched.date,
    }
  }
  return {
    totals: data.totals ?? ZERO_COUNTERS,
    turns: data.total_turns ?? 0,
    models: data.by_model?.length ?? 0,
    date: data.today_date || '',
  }
}

export function resolveGrossTokens(
  counters: Pick<TokenCounters, 'total'> & Partial<Pick<TokenCounters, 'gross_total' | 'input' | 'output'>>,
): number {
  if (typeof counters.gross_total === 'number' && Number.isFinite(counters.gross_total) && counters.gross_total > 0) {
    return counters.gross_total
  }
  const sumInOut = (counters.input ?? 0) + (counters.output ?? 0)
  return sumInOut > 0 ? sumInOut : (counters.total ?? 0)
}

export function formatTriggerBadgeText(
  data: TokenUsageResponse | null | undefined,
  state?: { isLoading?: boolean; error?: string | null },
): string {
  if (state?.isLoading && !data) return 'Loading…'
  if (state?.error && !data) return 'Unavailable'
  if (!data) return 'Inspect'
  const today = resolveTodayUsage(data)
  return `Today ${formatCompactTokens(resolveGrossTokens(today.totals))}`
}

export function formatTriggerTooltip(data: TokenUsageResponse | null | undefined): string {
  if (!data) return 'Token usage analytics'
  const today = resolveTodayUsage(data)
  const allTotals = data.windows?.all?.totals ?? data.totals
  const todayGross = resolveGrossTokens(today.totals)
  const allGross = resolveGrossTokens(allTotals)
  return [
    `Today (${today.date || 'local'}): ${formatCompactTokens(todayGross)} total (${formatCompactTokens(today.totals.total)} effective)`,
    `All-time total: ${formatCompactTokens(allGross)} (${formatCompactTokens(allTotals.total)} effective)`,
  ].join(' · ')
}

export function resolveRangeWindow(
  data: TokenUsageResponse | null | undefined,
  range: TokenUsageTimeRange,
): TokenUsageWindowSnapshot | null {
  if (!data) return null
  const fromWindows = data.windows?.[range]
  if (fromWindows) return fromWindows
  if (range === 'today' && data.today_totals) {
    const todaySeries = (data.daily_series ?? []).filter(pt =>
      data.today_date ? pt.date === data.today_date : false,
    )
    return {
      time_range: 'today',
      start_date: data.today_date || null,
      end_date: data.today_date || null,
      totals: data.today_totals,
      main_totals: data.today_main_totals ?? data.today_totals,
      child_totals: data.today_child_totals ?? ZERO_COUNTERS,
      total_chats: data.total_chats,
      total_tasks: data.total_tasks,
      total_turns: data.today_turns ?? 0,
      metered_turns: data.today_turns ?? 0,
      unmetered_turns: 0,
      coverage: (data.today_turns ?? 0) > 0 ? 'complete' : 'no_turns',
      by_provider: data.by_provider,
      by_model: data.by_model,
      by_chat: data.by_chat,
      by_task: data.by_task,
      child_agents: data.child_agents,
      daily_series: todaySeries,
    }
  }
  return {
    time_range: range,
    start_date: null,
    end_date: data.today_date || null,
    totals: data.totals,
    main_totals: data.main_totals,
    child_totals: data.child_totals,
    total_chats: data.total_chats,
    total_tasks: data.total_tasks,
    total_turns: data.total_turns,
    metered_turns: data.metered_turns,
    unmetered_turns: data.unmetered_turns,
    coverage: data.coverage,
    by_provider: data.by_provider,
    by_model: data.by_model,
    by_chat: data.by_chat,
    by_task: data.by_task,
    child_agents: data.child_agents,
    daily_series: data.daily_series ?? [],
  }
}

export function resolveChartSeries(
  data: TokenUsageResponse | null | undefined,
  range: TokenUsageTimeRange,
): DailyTokenUsagePoint[] {
  if (!data) return []
  if (range === 'today') {
    const sevenDay = data.windows?.['7d']?.daily_series
    if (sevenDay && sevenDay.length > 0) return sevenDay
    if (data.daily_series && data.daily_series.length > 0) return data.daily_series
    return data.windows?.today?.daily_series ?? []
  }
  const winSeries = data.windows?.[range]?.daily_series
  if (winSeries && winSeries.length > 0) return winSeries
  return data.daily_series ?? []
}

export interface DailyChartCoordinate {
  index: number
  x: number
  y: number
  mainY: number
  date: string
  label: string
  isToday: boolean
  point: DailyTokenUsagePoint
}

export interface DailyChartGeometry {
  width: number
  height: number
  padLeft: number
  padRight: number
  padTop: number
  padBottom: number
  plotWidth: number
  plotHeight: number
  baselineY: number
  maxTotal: number
  avgTotal: number
  totalSum: number
  peakPoint: DailyTokenUsagePoint | null
  points: DailyChartCoordinate[]
  linePath: string
  areaPath: string
  mainLinePath: string
  yTicks: Array<{ y: number; value: number; label: string }>
  xTicks: Array<{ index: number; x: number; label: string; date: string }>
}

export function buildDailyChartGeometry(
  series: ReadonlyArray<DailyTokenUsagePoint>,
  options?: { width?: number; height?: number; todayDate?: string },
): DailyChartGeometry {
  const width = options?.width ?? 640
  const height = options?.height ?? 164
  const padLeft = 46
  const padRight = 16
  const padTop = 14
  const padBottom = 26
  const plotWidth = Math.max(1, width - padLeft - padRight)
  const plotHeight = Math.max(1, height - padTop - padBottom)
  const baselineY = padTop + plotHeight

  if (!series || series.length === 0) {
    return {
      width,
      height,
      padLeft,
      padRight,
      padTop,
      padBottom,
      plotWidth,
      plotHeight,
      baselineY,
      maxTotal: 0,
      avgTotal: 0,
      totalSum: 0,
      peakPoint: null,
      points: [],
      linePath: '',
      areaPath: '',
      mainLinePath: '',
      yTicks: [
        { y: padTop, value: 0, label: '0' },
        { y: padTop + plotHeight / 2, value: 0, label: '0' },
        { y: baselineY, value: 0, label: '0' },
      ],
      xTicks: [],
    }
  }

  let maxTotal = 0
  let totalSum = 0
  let peakPoint: DailyTokenUsagePoint | null = null
  for (const pt of series) {
    const val = Math.max(0, pt.usage ? resolveGrossTokens(pt.usage) : 0)
    totalSum += val
    if (val > maxTotal || peakPoint === null) {
      if (val > maxTotal) maxTotal = val
      const peakVal = peakPoint?.usage ? resolveGrossTokens(peakPoint.usage) : 0
      if (peakPoint === null || val > peakVal) {
        peakPoint = pt
      }
    }
  }
  const avgTotal = Math.round(totalSum / series.length)
  const domainMax = maxTotal > 0 ? maxTotal : 1
  const todayStr = options?.todayDate || series[series.length - 1]!.date

  const points: DailyChartCoordinate[] = series.map((pt, index) => {
    const ratioX = series.length === 1 ? 0.5 : index / (series.length - 1)
    const x = Number((padLeft + ratioX * plotWidth).toFixed(1))
    const val = Math.max(0, pt.usage ? resolveGrossTokens(pt.usage) : 0)
    const mainVal = Math.max(0, pt.main_usage ? resolveGrossTokens(pt.main_usage) : 0)
    const y = Number((baselineY - (val / domainMax) * plotHeight).toFixed(1))
    const mainY = Number((baselineY - (Math.min(val, mainVal) / domainMax) * plotHeight).toFixed(1))
    return {
      index,
      x,
      y,
      mainY,
      date: pt.date,
      label: pt.date === todayStr ? 'Today' : pt.label || pt.date.slice(5),
      isToday: pt.date === todayStr,
      point: pt,
    }
  })

  const linePath = points
    .map((p, idx) => `${idx === 0 ? 'M' : 'L'} ${p.x} ${p.y}`)
    .join(' ')
  const mainLinePath = points
    .map((p, idx) => `${idx === 0 ? 'M' : 'L'} ${p.x} ${p.mainY}`)
    .join(' ')
  const firstX = points[0]!.x
  const lastX = points[points.length - 1]!.x
  const areaPath = `${linePath} L ${lastX} ${baselineY} L ${firstX} ${baselineY} Z`

  const midValue = Math.round(maxTotal / 2)
  const yTicks = [
    { y: padTop, value: maxTotal, label: formatCompactTokens(maxTotal) },
    { y: Number((padTop + plotHeight / 2).toFixed(1)), value: midValue, label: formatCompactTokens(midValue) },
    { y: baselineY, value: 0, label: '0' },
  ]

  const xTicks: Array<{ index: number; x: number; label: string; date: string }> = []
  if (points.length <= 8) {
    for (const p of points) {
      xTicks.push({ index: p.index, x: p.x, label: p.label, date: p.date })
    }
  } else {
    const tickCount = 6
    const seenIndices = new Set<number>()
    for (let i = 0; i < tickCount; i += 1) {
      const idx = Math.round((i * (points.length - 1)) / (tickCount - 1))
      if (!seenIndices.has(idx)) {
        seenIndices.add(idx)
        const p = points[idx]!
        xTicks.push({ index: p.index, x: p.x, label: p.label, date: p.date })
      }
    }
  }

  return {
    width,
    height,
    padLeft,
    padRight,
    padTop,
    padBottom,
    plotWidth,
    plotHeight,
    baselineY,
    maxTotal,
    avgTotal,
    totalSum,
    peakPoint,
    points,
    linePath,
    areaPath,
    mainLinePath,
    yTicks,
    xTicks,
  }
}

function asNonNegativeInt(val: unknown): number {
  return typeof val === 'number' && Number.isFinite(val) && val >= 0 ? Math.floor(val) : 0
}

export function parseTimelineTurnUsage(
  rawUsage: unknown,
  fallbackModel?: unknown,
): TimelineTurnUsage | null {
  if (!rawUsage || typeof rawUsage !== 'object' || Array.isArray(rawUsage)) return null
  const record = rawUsage as Record<string, unknown>

  const mainRec =
    record.main && typeof record.main === 'object' && !Array.isArray(record.main)
      ? (record.main as Record<string, unknown>)
      : record

  const mainInput = asNonNegativeInt(mainRec.input)
  const mainCached = asNonNegativeInt(mainRec.cached)
  const mainCacheWrite = asNonNegativeInt(mainRec.cache_write)
  const mainOutput = asNonNegativeInt(mainRec.output)
  const mainReasoning = asNonNegativeInt(mainRec.reasoning)
  const mainTotal =
    mainInput || mainOutput
      ? Math.max(0, mainInput - mainCached) + mainOutput
      : asNonNegativeInt(mainRec.total)

  let childInput = 0
  let childCached = 0
  let childCacheWrite = 0
  let childOutput = 0
  let childReasoning = 0
  let childTotal = 0
  let childCount = 0

  const childrenRec =
    record.children && typeof record.children === 'object' && !Array.isArray(record.children)
      ? (record.children as Record<string, unknown>)
      : null
  if (childrenRec) {
    childInput = asNonNegativeInt(childrenRec.input)
    childCached = asNonNegativeInt(childrenRec.cached)
    childCacheWrite = asNonNegativeInt(childrenRec.cache_write)
    childOutput = asNonNegativeInt(childrenRec.output)
    childReasoning = asNonNegativeInt(childrenRec.reasoning)
    childTotal =
      childInput || childOutput
        ? Math.max(0, childInput - childCached) + childOutput
        : asNonNegativeInt(childrenRec.total)
    const byThread = childrenRec.by_thread
    if (byThread && typeof byThread === 'object' && !Array.isArray(byThread)) {
      childCount = Object.keys(byThread as Record<string, unknown>).length
    } else if (childTotal > 0 || childInput > 0 || childOutput > 0) {
      childCount = 1
    }
  }

  const input = mainInput + childInput
  const cached = mainCached + childCached
  const cacheWrite = mainCacheWrite + childCacheWrite
  const output = mainOutput + childOutput
  const reasoning = mainReasoning + childReasoning
  const uncachedInput = Math.max(0, input - cached)
  const total = mainTotal + childTotal
  const grossTotal = input + output > 0 ? input + output : total

  if (input === 0 && cached === 0 && cacheWrite === 0 && output === 0 && reasoning === 0 && total === 0) {
    return null
  }

  const rawModel = typeof record.model === 'string' && record.model.trim()
    ? record.model.trim()
    : typeof fallbackModel === 'string' && fallbackModel.trim()
      ? fallbackModel.trim()
      : null
  const source = typeof record.source === 'string' && record.source.trim()
    ? record.source.trim()
    : 'provider'

  return {
    input,
    uncachedInput,
    cached,
    cacheWrite,
    output,
    reasoning,
    total,
    grossTotal,
    source,
    model: rawModel,
    childTotal,
    childInput,
    childCached,
    childOutput,
    childCount,
  }
}

export function formatTurnUsageCompact(usage: TimelineTurnUsage): string {
  const parts: string[] = [
    `In ${formatCompactTokens(usage.input)}`,
  ]
  if (usage.cached > 0) {
    parts.push(`Cache ${formatCompactTokens(usage.cached)}`)
  }
  parts.push(`Out ${formatCompactTokens(usage.output)}`)
  if (usage.childCount > 0 && usage.childTotal > 0) {
    parts.push(`+${usage.childCount} sub (${formatCompactTokens(usage.childTotal)})`)
  }
  return parts.join(' · ')
}

export function formatTurnUsageTooltip(usage: TimelineTurnUsage): string {
  const lines: string[] = []
  if (usage.model) {
    lines.push(`Model: ${usage.model} (${usage.source})`)
  } else {
    lines.push(`Source: ${usage.source}`)
  }
  lines.push(`Effective total (uncached in + out): ${formatExactTokens(usage.total)} tokens`)
  lines.push(`Gross total (all in + out): ${formatExactTokens(usage.grossTotal)} tokens`)
  lines.push(`Input: ${formatExactTokens(usage.input)} (uncached: ${formatExactTokens(usage.uncachedInput)}, cache read: ${formatExactTokens(usage.cached)}${usage.cacheWrite > 0 ? `, cache write: ${formatExactTokens(usage.cacheWrite)}` : ''})`)
  lines.push(`Output: ${formatExactTokens(usage.output)}${usage.reasoning > 0 ? ` (reasoning: ${formatExactTokens(usage.reasoning)})` : ''}`)
  if (usage.childCount > 0) {
    lines.push(`Child-agent work (${usage.childCount}): ${formatExactTokens(usage.childTotal)} effective tokens (in ${formatExactTokens(usage.childInput)}, cache ${formatExactTokens(usage.childCached)}, out ${formatExactTokens(usage.childOutput)})`)
  }
  return lines.join('\n')
}
