import type { TimelineTurnUsage, TokenCounters, TokenUsageCoverageState } from '@/types/tokenUsage'

export function formatTokenCount(count: number | null | undefined): string {
  if (typeof count !== 'number' || !Number.isFinite(count) || count < 0) return '—'
  if (count === 0) return '0'
  if (count >= 1_000_000) {
    const m = count / 1_000_000
    return `${m >= 10 ? m.toFixed(1) : m.toFixed(2).replace(/\.?0+$/, '')}M`
  }
  if (count >= 1_000) {
    const k = count / 1_000
    return `${k >= 100 ? Math.round(k) : k.toFixed(1).replace(/\.0$/, '')}k`
  }
  return count.toLocaleString('en-US')
}

export function formatExactTokens(count: number | null | undefined): string {
  if (typeof count !== 'number' || !Number.isFinite(count) || count < 0) return '—'
  return count.toLocaleString('en-US')
}

export function cacheHitPercent(counters: Pick<TokenCounters, 'input' | 'cached'>): number | null {
  if (counters.input <= 0) return null
  return Math.min(100, Math.round((counters.cached / counters.input) * 100))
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
    `In ${formatTokenCount(usage.input)}`,
  ]
  if (usage.cached > 0) {
    parts.push(`Cache ${formatTokenCount(usage.cached)}`)
  }
  parts.push(`Out ${formatTokenCount(usage.output)}`)
  if (usage.childCount > 0 && usage.childTotal > 0) {
    parts.push(`+${usage.childCount} sub (${formatTokenCount(usage.childTotal)})`)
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
