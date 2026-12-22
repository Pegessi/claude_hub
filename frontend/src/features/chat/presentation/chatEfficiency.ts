export type EfficiencyBannerReason =
  | 'idle_cache_cold'
  | 'compaction_drift'
  | 'price_cliff_crossed'
  | 'context_heavy_slow'

export interface TabEfficiencySnapshot {
  efficiency_state: string
  advisory_reason: string | null
  last_call_input_tokens: number | null
  first_call_input_tokens: number | null
  peak_call_input_tokens: number | null
  last_call_cache_hit_ratio: number | null
  compaction_count: number
  novel_progress_count: number
  tool_calls_total: number
  unique_call_ratio: number
  err_streak: number
  read_stall_streak: number
  poll_blocked_seconds: number
  poll_time_ratio: number
  avg_recent_step_llm_ms: number | null
  baseline_step_llm_ms: number | null
  idle_seconds: number
  turn_in_flight: boolean
  recent_steps_brief: string[]
  last_activity_wall_at?: number | null
  cache_ttl_seconds?: number | null
  metering_unavailable?: boolean
  model?: string | null
  context_window?: number | null
}

export interface MainChatBannerState {
  should_show: boolean
  reason: EfficiencyBannerReason | null
  reasons: EfficiencyBannerReason[]
  severity: 'none' | 'warning' | 'high'
  headline: string
  detail: string
  cta_label: string
}

export interface TabEfficiencyPayload {
  tab_id: string
  snapshot: TabEfficiencySnapshot
  banner: MainChatBannerState
  predecessor_tab_id: string | null
  successor_tab_ids: string[]
}

export interface HandoffNewTabPayload {
  tab: Record<string, unknown> & { id: string; name?: string }
  source_tab_id: string
  predecessor_tab_id: string
  draft_text: string
  summary_mode: 'deterministic'
  elapsed_ms: number
  draft_bytes: number
}

export interface EfficiencyDismissScope {
  turnKey: string
  dismissedKeys: Set<string>
}

export const DEFAULT_CACHE_TTL_SECONDS = 1200
export const IDLE_REFRESH_MIN_TOKENS = 80_000

export function resolveCacheTtlSeconds(
  snapshot: TabEfficiencySnapshot | null | undefined,
): number {
  const raw = snapshot?.cache_ttl_seconds
  if (typeof raw === 'number' && Number.isFinite(raw) && raw > 0) {
    return raw
  }
  return DEFAULT_CACHE_TTL_SECONDS
}

export function bannerDismissMemberKey(
  banner: Pick<MainChatBannerState, 'reason' | 'severity'> | null | undefined,
): string | null {
  if (!banner || !banner.reason) {
    return null
  }
  return `${banner.reason}:${banner.severity}`
}

export function shouldDisplayEfficiencyBanner(
  banner: MainChatBannerState | null | undefined,
  dismissed: string | Set<string> | EfficiencyDismissScope | null,
  currentTurnKey: string,
): boolean {
  if (!banner || !banner.should_show || !banner.headline) {
    return false
  }
  if (dismissed === null) {
    return true
  }
  if (typeof dismissed === 'string') {
    return dismissed !== currentTurnKey
  }
  const memberKey = bannerDismissMemberKey(banner)
  if (dismissed instanceof Set) {
    return memberKey === null ? true : !dismissed.has(memberKey)
  }
  if (dismissed.turnKey !== currentTurnKey) {
    return true
  }
  return memberKey === null ? true : !dismissed.dismissedKeys.has(memberKey)
}

export function computeIdleCacheRefreshDelayMs(
  snapshot: TabEfficiencySnapshot | null | undefined,
  opts: { active: boolean; turnInFlight: boolean; nowMs?: number },
): number | null {
  if (!opts.active || opts.turnInFlight || !snapshot || snapshot.turn_in_flight) {
    return null
  }
  const tokens = snapshot.last_call_input_tokens ?? 0
  if (tokens < IDLE_REFRESH_MIN_TOKENS) {
    return null
  }
  const ttlSeconds = resolveCacheTtlSeconds(snapshot)
  const nowMs = opts.nowMs ?? Date.now()
  let remainingMs: number
  if (
    typeof snapshot.last_activity_wall_at === 'number' &&
    Number.isFinite(snapshot.last_activity_wall_at) &&
    snapshot.last_activity_wall_at > 0
  ) {
    remainingMs = (snapshot.last_activity_wall_at + ttlSeconds) * 1000 - nowMs
  } else {
    const idleSeconds =
      typeof snapshot.idle_seconds === 'number' && Number.isFinite(snapshot.idle_seconds)
        ? Math.max(0, snapshot.idle_seconds)
        : 0
    remainingMs = (ttlSeconds - idleSeconds) * 1000
  }
  if (remainingMs <= 0) {
    return null
  }
  return Math.ceil(remainingMs) + 1000
}

export function formatEfficiencyMetricsBadge(
  snapshot: TabEfficiencySnapshot | null | undefined,
): string {
  if (!snapshot) return ''
  const parts: string[] = []
  if (typeof snapshot.last_call_input_tokens === 'number' && snapshot.last_call_input_tokens > 0) {
    const k = Math.max(1, Math.round(snapshot.last_call_input_tokens / 1000))
    parts.push(`${k}K`)
  }
  const ttlSeconds = resolveCacheTtlSeconds(snapshot)
  const isIdleCold = snapshot.idle_seconds >= ttlSeconds && !snapshot.turn_in_flight
  if (
    !isIdleCold &&
    typeof snapshot.last_call_cache_hit_ratio === 'number' &&
    Number.isFinite(snapshot.last_call_cache_hit_ratio) &&
    snapshot.last_call_cache_hit_ratio >= 0
  ) {
    const pct = Math.min(100, Math.max(0, Math.round(snapshot.last_call_cache_hit_ratio * 100)))
    parts.push(`${pct}% 缓存`)
  }
  if (isIdleCold) {
    const mins = Math.max(1, Math.floor(snapshot.idle_seconds / 60))
    parts.push(`空闲 ${mins}m`)
  } else if (
    typeof snapshot.avg_recent_step_llm_ms === 'number' &&
    snapshot.avg_recent_step_llm_ms >= 1000
  ) {
    const sec = Math.max(1, Math.round(snapshot.avg_recent_step_llm_ms / 1000))
    parts.push(`${sec}s 首响`)
  }
  if (snapshot.compaction_count >= 2) {
    parts.push(`压缩 ${snapshot.compaction_count} 次`)
  }
  return parts.join(' · ')
}
