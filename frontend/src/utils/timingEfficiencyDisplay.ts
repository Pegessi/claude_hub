import type {
  ComparisonVerdict,
  EfficiencyHealthTone,
  TimingComparisonReport,
  TimingInsightsReport,
  TimingMetricDelta,
  TimingOverviewReport,
} from '@/types/sessionTiming'
import type { TokenUsageResponse, TokenUsageTimeRange } from '@/types/tokenUsage'

export const SIGNIFICANT_WASTE_MS = 20 * 60 * 1000 // 20m avoidable waste threshold
const SHARED_USAGE_TTL_MS = 45_000
const SHARED_TIMING_TTL_MS = 60_000

export function compareDaysForRange(range: TokenUsageTimeRange): number | null {
  if (range === 'today') return 1
  if (range === '7d') return 7
  if (range === '30d') return 30
  return null
}

export function formatDurationCompact(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '—'
  if (ms === 0) return '0s'
  if (ms < 1000) return `${Math.round(ms)}ms`
  const totalSec = ms / 1000
  if (totalSec < 60) {
    return `${totalSec >= 10 ? totalSec.toFixed(1).replace(/\.0$/, '') : totalSec.toFixed(1)}s`
  }
  const totalMin = Math.floor(totalSec / 60)
  const remSec = Math.round(totalSec - totalMin * 60)
  if (totalMin < 60) {
    return remSec > 0 ? `${totalMin}m ${remSec}s` : `${totalMin}m`
  }
  const hours = Math.floor(totalMin / 60)
  const remMin = totalMin - hours * 60
  return remMin > 0 ? `${hours}h ${String(remMin).padStart(2, '0')}m` : `${hours}h`
}

export function formatPercentRate(rate: number | null | undefined, digits = 1): string {
  if (typeof rate !== 'number' || !Number.isFinite(rate)) return '—'
  const pct = rate * 100
  return `${pct.toFixed(digits).replace(/\.0$/, '')}%`
}

export function formatSignedPct(pct: number | null | undefined): string {
  if (typeof pct !== 'number' || !Number.isFinite(pct)) return '—'
  const val = pct * 100
  const sign = val > 0 ? '+' : ''
  return `${sign}${val.toFixed(1).replace(/\.0$/, '')}%`
}

function formatSignedPp(diff: number | null | undefined): string {
  if (typeof diff !== 'number' || !Number.isFinite(diff)) return '—'
  const val = diff * 100
  const sign = val > 0 ? '+' : ''
  return `${sign}${val.toFixed(1).replace(/\.0$/, '')}pp`
}

function formatSignedDecimal(diff: number | null | undefined): string {
  if (typeof diff !== 'number' || !Number.isFinite(diff)) return '—'
  const sign = diff > 0 ? '+' : ''
  return `${sign}${diff.toFixed(2)}`
}

export function formatMetricValue(delta: TimingMetricDelta, value: number | null): string {
  if (value === null || !Number.isFinite(value)) return '—'
  if (delta.unit === 'ms') return formatDurationCompact(value)
  if (delta.unit === 'pct') return formatPercentRate(value)
  if (delta.unit === 'rate' || delta.unit === '%') {
    return value <= 1.0 && delta.unit === 'rate'
      ? formatPercentRate(value)
      : `${value.toFixed(1).replace(/\.0$/, '')}%`
  }
  return Number.isInteger(value) ? String(value) : value.toFixed(2)
}

export function formatMetricChange(delta: TimingMetricDelta): string {
  if (delta.unit === 'pct' && delta.delta !== null && Number.isFinite(delta.delta)) {
    return formatSignedPp(delta.delta)
  }
  if (
    delta.unit === 'ratio' &&
    delta.stat_method !== 'session_clustered_log_bootstrap' &&
    delta.delta !== null &&
    Number.isFinite(delta.delta)
  ) {
    return formatSignedDecimal(delta.delta)
  }
  return formatSignedPct(delta.pct_change)
}

export function formatMetricCi(delta: TimingMetricDelta): string {
  if (
    delta.ci_low === null ||
    delta.ci_high === null ||
    !Number.isFinite(delta.ci_low) ||
    !Number.isFinite(delta.ci_high)
  ) {
    return ''
  }
  if (delta.stat_method === 'session_clustered_log_bootstrap') {
    return `[${formatSignedPct(delta.ci_low)}, ${formatSignedPct(delta.ci_high)}]`
  }
  if (delta.unit === 'pct') {
    return `[${formatSignedPp(delta.ci_low)}, ${formatSignedPp(delta.ci_high)}]`
  }
  return `[${formatSignedDecimal(delta.ci_low)}, ${formatSignedDecimal(delta.ci_high)}]`
}

export function verdictBadgeLabel(verdict: ComparisonVerdict): string {
  switch (verdict) {
    case 'improved':
      return 'Improved'
    case 'regressed':
      return 'Regressed'
    case 'confounded':
      return 'Shifted'
    case 'insufficient_data':
      return 'Low sample'
    case 'neutral':
    default:
      return 'Steady'
  }
}

export function resolvePhaseSplit(overview: TimingOverviewReport | null | undefined): {
  llmPct: number
  toolPct: number
  otherPct: number
} {
  const phases = overview?.phases
  const total = phases?.agent_active_ms ?? 0
  if (!phases || total <= 0) {
    return { llmPct: 0, toolPct: 0, otherPct: 0 }
  }
  const llmPct = Math.min(100, Math.round((phases.llm_total_ms / total) * 100))
  const toolPct = Math.min(100 - llmPct, Math.round((phases.tool_total_ms / total) * 100))
  const otherPct = Math.max(0, 100 - llmPct - toolPct)
  return { llmPct, toolPct, otherPct }
}

export function resolveQualityGuardrailSummary(
  overview: TimingOverviewReport | null | undefined,
  compare: TimingComparisonReport | null | undefined,
  compareDays: number | null = 7,
): {
  primaryValue: string
  tagLabel: string
  subline: string
} {
  const q = compareDays !== null ? compare?.after?.quality : undefined
  const goalTotal = (q?.goal_review_pass ?? 0) + (q?.goal_review_block ?? 0)
  const taskTotal = (q?.task_review_pass ?? 0) + (q?.task_review_fail ?? 0)
  const combinedTotal = goalTotal + taskTotal
  const reworkStr = overview ? `Rework ${formatPercentRate(overview.rework_rate)}` : ''

  if (q && combinedTotal > 0) {
    const passCount = q.goal_review_pass + q.task_review_pass
    const passRate = passCount / combinedTotal
    const parts: string[] = []
    if (goalTotal > 0) parts.push(`Goal ${q.goal_review_pass}P/${q.goal_review_block}B`)
    if (taskTotal > 0) parts.push(`Task ${q.task_review_pass}P/${q.task_review_fail}F`)
    if (reworkStr) parts.push(reworkStr)
    return {
      primaryValue: formatPercentRate(passRate),
      tagLabel: `Review pass (${compareDays}d)`,
      subline: parts.join(' · '),
    }
  }

  if (overview && overview.turns_total > 0) {
    const cleanRate = Math.max(0, 1 - overview.rework_rate)
    return {
      primaryValue: formatPercentRate(cleanRate),
      tagLabel: 'Clean turns',
      subline: `${overview.completed_turns}/${overview.turns_total} completed · ${reworkStr}`,
    }
  }

  return {
    primaryValue: '—',
    tagLabel: 'Quality gate',
    subline: 'No reviewed turns in window',
  }
}

export function deriveEfficiencyStatusBanner(
  overview: TimingOverviewReport | null | undefined,
  insights: TimingInsightsReport | null | undefined,
  compare: TimingComparisonReport | null | undefined,
  compareDays: number | null = 7,
): {
  tone: EfficiencyHealthTone
  badge: string
  headline: string
} {
  if (overview && overview.turns_total === 0) {
    return {
      tone: 'steady',
      badge: 'Idle',
      headline: 'No recorded Agent turns in this time window.',
    }
  }

  const saveMs = insights?.total_estimated_save_ms ?? 0
  const playbookCount = insights?.playbooks?.length ?? 0
  const activeCmp = compareDays !== null ? compare : null
  const spanLabel = `${compareDays ?? 7}-day`

  if (activeCmp?.overall_verdict === 'regressed') {
    const regressedNames = [...(activeCmp.quality_deltas ?? []), ...(activeCmp.macro_deltas ?? [])]
      .filter(d => d.verdict === 'regressed')
      .slice(0, 2)
      .map(d => d.label)
    const detail = regressedNames.length > 0 ? ` (${regressedNames.join(', ')})` : ''
    return {
      tone: 'regressed',
      badge: 'Regression',
      headline: `Confirmed ${spanLabel} regression${detail} under session-clustered 95% CI.`,
    }
  }

  if (activeCmp?.confounded || activeCmp?.overall_verdict === 'confounded') {
    const tvdPct = Math.round((activeCmp?.provider_mix_tvd ?? 0) * 100)
    const wasteTail =
      saveMs >= SIGNIFICANT_WASTE_MS && playbookCount > 0
        ? ` · Top ${Math.min(3, playbookCount)} local bottlenecks (~${formatDurationCompact(saveMs)} saveable) listed below.`
        : ' · Window delta suppressed to prevent false alarms.'
    return {
      tone: 'confounded',
      badge: 'Mix Shifted',
      headline: `Provider mix shifted ${tvdPct}% vs prior ${compareDays ?? 7}d${wasteTail}`,
    }
  }

  if (saveMs >= SIGNIFICANT_WASTE_MS && playbookCount > 0) {
    return {
      tone: 'attention',
      badge: 'Actionable Waste',
      headline: `Latency & review pass rates are steady, with ~${formatDurationCompact(saveMs)} of avoidable wait across ${playbookCount} recurring pattern${playbookCount === 1 ? '' : 's'}.`,
    }
  }

  if (!overview || overview.turns_total === 0) {
    return {
      tone: 'steady',
      badge: 'Idle',
      headline: 'No recorded Agent turns in this time window.',
    }
  }

  return {
    tone: 'steady',
    badge: 'Steady',
    headline: 'Step latency and review pass rates are stable; no major bottlenecks require action.',
  }
}

let cachedTokenUsage: TokenUsageResponse | null = null
let cachedTokenUsageAt = 0
let inflightTokenUsage: Promise<TokenUsageResponse> | null = null
let usageFetchGen = 0
let lastUsageFetchRef: unknown = null

function syncUsageFetchIdentity(): void {
  if (lastUsageFetchRef !== globalThis.fetch) {
    lastUsageFetchRef = globalThis.fetch
    cachedTokenUsage = null
    cachedTokenUsageAt = 0
    inflightTokenUsage = null
    usageFetchGen = 0
  }
}

export function peekSharedTokenUsage(): TokenUsageResponse | null {
  syncUsageFetchIdentity()
  if (cachedTokenUsage && Date.now() - cachedTokenUsageAt < SHARED_USAGE_TTL_MS) {
    return cachedTokenUsage
  }
  return null
}

export function fetchSharedTokenUsage(force = false): Promise<TokenUsageResponse> {
  syncUsageFetchIdentity()
  if (!force && cachedTokenUsage && Date.now() - cachedTokenUsageAt < SHARED_USAGE_TTL_MS) {
    return Promise.resolve(cachedTokenUsage)
  }
  if (!force && inflightTokenUsage) {
    return inflightTokenUsage
  }
  const myGen = ++usageFetchGen
  const url = force ? '/api/token-usage?refresh=true' : '/api/token-usage'
  let p: Promise<TokenUsageResponse> | null = null
  p = (async () => {
    try {
      const resp = await fetch(url, { credentials: 'same-origin' })
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`)
      }
      const parsed = (await resp.json()) as TokenUsageResponse
      if (myGen === usageFetchGen) {
        cachedTokenUsage = parsed
        cachedTokenUsageAt = Date.now()
      }
      return parsed
    } finally {
      if (inflightTokenUsage === p) {
        inflightTokenUsage = null
      }
    }
  })()
  inflightTokenUsage = p
  return p
}

interface TimedRangeEntry {
  at: number
  overview: TimingOverviewReport
  insights: TimingInsightsReport
}

interface TimedCompareEntry {
  at: number
  report: TimingComparisonReport
}

const sharedTimingRangeCache = new Map<TokenUsageTimeRange, TimedRangeEntry>()
const sharedCompareByDays = new Map<number, TimedCompareEntry>()
let lastTimingFetchRef: unknown = null

export function invalidateSharedTimingCache(): void {
  sharedTimingRangeCache.clear()
  sharedCompareByDays.clear()
}

export function useSharedTimingCache() {
  function syncFetchIdentity(): void {
    if (lastTimingFetchRef !== globalThis.fetch) {
      lastTimingFetchRef = globalThis.fetch
      sharedTimingRangeCache.clear()
      sharedCompareByDays.clear()
    }
  }

  function getRangeHit(
    range: TokenUsageTimeRange,
  ): { overview: TimingOverviewReport; insights: TimingInsightsReport } | null {
    const hit = sharedTimingRangeCache.get(range)
    if (!hit) return null
    if (Date.now() - hit.at >= SHARED_TIMING_TTL_MS) {
      sharedTimingRangeCache.delete(range)
      return null
    }
    return { overview: hit.overview, insights: hit.insights }
  }

  function setRangeHit(
    range: TokenUsageTimeRange,
    ov: TimingOverviewReport,
    ins: TimingInsightsReport,
  ): void {
    sharedTimingRangeCache.set(range, { at: Date.now(), overview: ov, insights: ins })
  }

  function getCompareHit(days: number): TimingComparisonReport | null {
    const hit = sharedCompareByDays.get(days)
    if (!hit) return null
    if (Date.now() - hit.at >= SHARED_TIMING_TTL_MS) {
      sharedCompareByDays.delete(days)
      return null
    }
    return hit.report
  }

  function setCompareHit(days: number, report: TimingComparisonReport): void {
    sharedCompareByDays.set(days, { at: Date.now(), report })
  }

  return {
    getRangeHit,
    setRangeHit,
    getCompareHit,
    setCompareHit,
    clearAll: invalidateSharedTimingCache,
    syncFetchIdentity,
  }
}
