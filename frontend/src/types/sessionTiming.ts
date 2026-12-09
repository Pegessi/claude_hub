export type TimingSeverity = 'high' | 'medium' | 'low'
export type TimingTimeRange = 'today' | '7d' | '30d' | 'all'
export type ComparisonVerdict =
  | 'improved'
  | 'regressed'
  | 'neutral'
  | 'insufficient_data'
  | 'confounded'

export type EfficiencyHealthTone = 'steady' | 'attention' | 'regressed' | 'confounded'

export interface LatencyStatsMs {
  count: number
  total_ms: number
  avg_ms: number
  p50_ms: number
  p90_ms: number
  max_ms: number
}

export interface PhaseBreakdownMs {
  llm_wait_ms: number
  llm_thinking_ms: number
  llm_output_ms: number
  llm_total_ms: number
  tool_shell_ms: number
  tool_file_ms: number
  tool_external_ms: number
  tool_total_ms: number
  subagent_wait_ms: number
  context_condense_ms: number
  retry_reconnect_ms: number
  unattributed_overhead_ms: number
  agent_active_ms: number
  human_approval_wait_ms: number
  turn_wall_ms: number
  tool_cumulative_ms: number
  tool_failed_ms: number
  rework_agent_ms: number
}

export interface CacheLatencyCorrelation {
  metered_turns: number
  overall_cache_hit_rate: number | null
  low_cache_turns: number
  high_cache_turns: number
  low_cache_avg_step_wait_ms: number | null
  high_cache_avg_step_wait_ms: number | null
  low_to_high_ratio: number | null
  threshold_rate: number
}

export interface ProviderTimingSummary {
  provider: string
  sessions: number
  turns: number
  completed_turns: number
  failed_turns: number
  cancelled_turns: number
  phases: PhaseBreakdownMs
  ttft: LatencyStatsMs
  turn_duration: LatencyStatsMs
  llm_steps: number
  tool_calls: number
  tool_failed_calls: number
  error_count: number
  reconnect_attempts: number
  condense_count: number
  rework_rate: number
  cache_hit_rate: number | null
}

export interface SessionTimingIndexItem {
  session_id: string
  tab_id: string | null
  title: string
  provider: string
  models: string[]
  surface: 'direct_chat' | 'workspace_session' | 'subagent_chat'
  workspace_id: string | null
  workspace_name: string | null
  archived: boolean
  turns: number
  failed_or_cancelled_turns: number
  agent_active_ms: number
  llm_share: number
  tool_share: number
  rework_share: number
  p50_ttft_ms: number
  error_count: number
  top_bottleneck: string | null
  last_activity_at: string | null
}

export interface TimingOverviewReport {
  schema_version: string
  generated_at: string
  time_range: 'today' | '7d' | '30d' | 'all'
  timezone: string
  start_date: string | null
  end_date: string | null
  sessions_analyzed: number
  sessions_total_matched: number
  turns_total: number
  completed_turns: number
  failed_turns: number
  cancelled_turns: number
  rework_turns: number
  rework_rate: number
  phases: PhaseBreakdownMs
  phase_shares: Record<string, number>
  ttft: LatencyStatsMs
  turn_duration: LatencyStatsMs
  llm_step_wait: LatencyStatsMs
  tool_call_latency: LatencyStatsMs
  total_llm_steps: number
  total_tool_calls: number
  total_tool_failed_calls: number
  tool_parallelism: number
  avg_tools_per_llm_step: number
  cache_correlation: CacheLatencyCorrelation
  by_provider: ProviderTimingSummary[]
  top_sessions: SessionTimingIndexItem[]
}

export interface ForensicEvidenceItem {
  tab_id: string
  session_title: string
  provider: string
  turn_id: string
  metric: string
  snippet: string
}

export interface ActionablePlaybookItem {
  rank: number
  id: string
  priority: TimingSeverity
  category: string
  title: string
  impact_ms: number
  estimated_save_ms: number
  occurrence_count: number
  why: string
  concrete_fix: string
  verification: string
  requires_human_confirmation: boolean
  evidence: ForensicEvidenceItem[]
}

export interface TimingInsightsReport {
  schema_version: string
  generated_at: string
  window: string
  start_date: string | null
  end_date: string | null
  timezone: string
  sessions_scanned: number
  turns_scanned: number
  total_estimated_save_ms: number
  playbooks: ActionablePlaybookItem[]
}

export interface TimingMetricDelta {
  key: string
  label: string
  unit: string
  higher_is_better: boolean
  before: number | null
  after: number | null
  delta: number | null
  pct_change: number | null
  ci_low: number | null
  ci_high: number | null
  p_value: number | null
  stat_method: string
  verdict: ComparisonVerdict
}

export interface WindowQualitySummary {
  goal_review_pass: number
  goal_review_block: number
  goal_review_pass_rate: number | null
  task_review_pass: number
  task_review_fail: number
  task_review_pass_rate: number | null
}

export interface TimingComparisonWindowMeta {
  label: string
  start_date: string
  end_date: string
  sessions: number
  turns: number
  agent_active_ms: number
  provider_shares: Record<string, number>
  quality: WindowQualitySummary
}

export interface TimingComparisonReport {
  schema_version: string
  generated_at: string
  timezone: string
  sample_sufficient: boolean
  provider_mix_tvd: number
  confounded: boolean
  confounding_warnings: string[]
  overall_verdict: ComparisonVerdict
  summary: string
  before: TimingComparisonWindowMeta
  after: TimingComparisonWindowMeta
  macro_deltas: TimingMetricDelta[]
  quality_deltas: TimingMetricDelta[]
  forensic_deltas: TimingMetricDelta[]
}

export interface TimingBundleReport {
  schema_version: string
  generated_at: string
  time_range: TimingTimeRange
  overview: TimingOverviewReport
  insights: TimingInsightsReport
  compare?: TimingComparisonReport | null
}
