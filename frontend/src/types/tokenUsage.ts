export type TokenUsageCoverageState = 'complete' | 'partial' | 'unavailable' | 'no_turns'
export type TokenUsageTimeRange = 'today' | '7d' | '30d' | 'all'

export interface TokenCounters {
  input: number
  uncached_input: number
  cached: number
  cache_write: number
  output: number
  reasoning: number
  total: number
  gross_total: number
}

export interface ModelTokenUsage {
  model: string
  provider: string
  turns: number
  child_calls: number
  usage: TokenCounters
  main_usage: TokenCounters
  child_usage: TokenCounters
}

export interface ChildAgentUsageItem {
  id: string
  kind: 'hub_subagent' | 'native_subthread' | 'task_reviewer'
  label: string
  provider: string
  model?: string | null
  status?: string | null
  parent_chat_id?: string | null
  parent_task_id?: string | null
  turn_id?: string | null
  turns: number
  metered_turns: number
  unmetered_turns: number
  coverage: TokenUsageCoverageState
  usage: TokenCounters
}

export interface ChatTokenUsageSummary {
  chat_id: string
  session_id: string
  title: string
  provider: string
  model?: string | null
  surface: 'direct_chat' | 'workspace_session' | 'subagent_chat'
  workspace_id?: string | null
  workspace_name?: string | null
  archived: boolean
  parent_chat_id?: string | null
  updated_at?: string | null
  turns: number
  metered_turns: number
  unmetered_turns: number
  coverage: TokenUsageCoverageState
  coverage_note: string
  usage: TokenCounters
  main_usage: TokenCounters
  child_usage: TokenCounters
  child_count: number
  children: ChildAgentUsageItem[]
  by_model: ModelTokenUsage[]
}

export interface TaskTokenUsageSummary {
  task_id: string
  workspace_id: string
  workspace_name: string
  title: string
  status: string
  task_mode: string
  session_id?: string | null
  review_session_id?: string | null
  source_tab_id?: string | null
  updated_at?: string | null
  turns: number
  metered_turns: number
  unmetered_turns: number
  coverage: TokenUsageCoverageState
  coverage_note: string
  usage: TokenCounters
  worker_usage: TokenCounters
  reviewer_usage: TokenCounters
  child_usage: TokenCounters
  child_count: number
  children: ChildAgentUsageItem[]
  by_model: ModelTokenUsage[]
}

export interface ProviderCoverageSummary {
  provider: string
  chats: number
  turns: number
  metered_turns: number
  unmetered_turns: number
  coverage: TokenUsageCoverageState
  semantics_note: string
  usage: TokenCounters
}

export interface DailyTokenUsagePoint {
  date: string
  label: string
  turns: number
  metered_turns: number
  unmetered_turns: number
  chats: number
  tasks: number
  models: number
  top_model?: string | null
  usage: TokenCounters
  main_usage: TokenCounters
  child_usage: TokenCounters
  by_model?: ModelTokenUsage[]
}

export interface TokenUsageWindowSnapshot {
  time_range: TokenUsageTimeRange
  start_date?: string | null
  end_date?: string | null
  totals: TokenCounters
  main_totals: TokenCounters
  child_totals: TokenCounters
  total_chats: number
  total_tasks: number
  total_turns: number
  metered_turns: number
  unmetered_turns: number
  coverage: TokenUsageCoverageState
  by_provider: ProviderCoverageSummary[]
  by_model: ModelTokenUsage[]
  by_chat: ChatTokenUsageSummary[]
  by_task: TaskTokenUsageSummary[]
  child_agents: ChildAgentUsageItem[]
  daily_series: DailyTokenUsagePoint[]
}

export interface TokenUsageResponse {
  as_of: string
  time_range?: TokenUsageTimeRange
  timezone?: string
  today_date?: string
  today_totals?: TokenCounters
  today_main_totals?: TokenCounters
  today_child_totals?: TokenCounters
  today_turns?: number
  today_models?: number
  totals: TokenCounters
  main_totals: TokenCounters
  child_totals: TokenCounters
  total_chats: number
  total_tasks: number
  total_turns: number
  metered_turns: number
  unmetered_turns: number
  coverage: TokenUsageCoverageState
  by_provider: ProviderCoverageSummary[]
  by_model: ModelTokenUsage[]
  by_chat: ChatTokenUsageSummary[]
  by_task: TaskTokenUsageSummary[]
  child_agents: ChildAgentUsageItem[]
  daily_series?: DailyTokenUsagePoint[]
  windows?: Record<string, TokenUsageWindowSnapshot>
}

/** Normalized per-turn usage attached to ``TimelineTurn.usage`` in the Chat timeline. */
export interface TimelineTurnUsage {
  input: number
  uncachedInput: number
  cached: number
  cacheWrite: number
  output: number
  reasoning: number
  total: number
  grossTotal: number
  source: string
  model: string | null
  childTotal: number
  childInput: number
  childCached: number
  childOutput: number
  childCount: number
}
