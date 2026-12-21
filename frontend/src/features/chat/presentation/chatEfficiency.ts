export type EfficiencyBannerReason =
  | 'idle_cache_cold'
  | 'compaction_drift'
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
  summary_mode: 'lightweight_refined' | 'deterministic' | 'deterministic_fallback'
  elapsed_ms: number
  draft_bytes: number
}

export function shouldDisplayEfficiencyBanner(
  banner: MainChatBannerState | null | undefined,
  dismissedTurnKey: string | null,
  currentTurnKey: string,
): boolean {
  if (!banner || !banner.should_show || !banner.headline) {
    return false
  }
  if (dismissedTurnKey !== null && dismissedTurnKey === currentTurnKey) {
    return false
  }
  return true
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
  if (snapshot.idle_seconds >= 20 * 60 && !snapshot.turn_in_flight) {
    const mins = Math.max(20, Math.floor(snapshot.idle_seconds / 60))
    parts.push(`空闲 ${mins}m`)
  } else if (
    typeof snapshot.avg_recent_step_llm_ms === 'number' &&
    snapshot.avg_recent_step_llm_ms >= 1000
  ) {
    const sec = Math.max(1, Math.round(snapshot.avg_recent_step_llm_ms / 1000))
    parts.push(`${sec}s/步`)
  }
  if (snapshot.compaction_count >= 2) {
    parts.push(`压缩 ${snapshot.compaction_count} 次`)
  }
  return parts.join(' · ')
}
