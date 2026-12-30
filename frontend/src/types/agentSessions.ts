import type {
  AgentReportState,
  AgentRuntimeStatus,
  AgentType,
  ExecutionTarget,
  LaunchEnv,
  ManagedSessionStatus,
  ReviewDecision,
  ReviewProfile,
  SessionKind,
  WorkspaceSessionRole,
} from './taskExecution'
import type {
  AcceptanceCheck,
  EvaluationReport,
  GoalPacket,
  ReviewProfileResult,
  WorkspaceAttachmentCreate,
} from './workspace'

export interface EnsureWorkspaceAgentRequest {
  agent_type: AgentType
  session_kind?: SessionKind
  title?: string | null
  role?: WorkspaceSessionRole
  reuse_existing?: boolean
  cwd?: string | null
  solo_mode?: boolean
  target?: ExecutionTarget | null
  remote_profile_id?: string | null
  remote_cwd?: string | null
  remote_reconnect?: boolean | null
  ephemeral?: boolean
  env?: LaunchEnv
}

export interface ManagedSession {
  id: string
  workspace_id: string
  task_id?: string | null
  tab_id: string
  role: WorkspaceSessionRole
  agent_type: AgentType
  session_kind: SessionKind
  status: ManagedSessionStatus
  runtime_status: AgentRuntimeStatus
  current_task_id?: string | null
  queued_count: number
  title: string
  branch?: string | null
  workspace_path: string
  tmux_session: string
  target: ExecutionTarget
  remote_profile_id?: string | null
  remote_cwd?: string | null
  remote_reconnect: boolean
  solo_mode: boolean
  ephemeral: boolean
  env?: LaunchEnv
  remote_forward_port?: number | null
  auto_continue_task_id?: string | null
  auto_continue_attempts?: number
  last_auto_continue_at?: string | null
  prompt_retry_task_id?: string | null
  prompt_retry_attempted_at?: string | null
  created_at: string
  updated_at: string
  last_activity_at?: string | null
}

// ── Structured Chat stream (Layer B observation plane) ───────────────────────

export interface StreamModeOption {
  id: string
  label: string
  description?: string | null
}

export interface StreamModelOption {
  id: string
  label: string
  description?: string | null
  provider_model_id?: string | null
  supports_fast?: boolean
  fast_provider_model_id?: string | null
  default_reasoning_effort?: string | null
  supported_reasoning_efforts: StreamReasoningEffortOption[]
}

export interface StreamReasoningEffortOption {
  id: string
  label?: string | null
  description?: string | null
  provider_model_id?: string | null
  fast_provider_model_id?: string | null
}

export interface StreamCapabilities {
  structured: boolean
  unavailable_reason?: string | null
  /** False when capability discovery is incomplete and must not be reused. */
  metadata_cacheable?: boolean
  adapter_id: string
  schema_version: number
  sources: string[]
  supports_approval_ui: boolean
  supports_tool_timeline: boolean
  supports_images: boolean
  supports_dynamic_modes: boolean
  supports_goals: boolean
  goal_execution_owner: 'provider_native' | 'hub_managed' | null
  goal_usage_quality: ChatGoalUsageQuality
  available_modes: StreamModeOption[]
  current_mode: string | null
  available_models: StreamModelOption[]
  current_model: string | null
  current_reasoning_effort: string | null
  current_fast?: boolean
  recovery_required?: boolean
  quarantined_turn_id?: string | null
}

// ── Chat Goal control plane ────────────────────────────────────────────────

export type ChatGoalStatus =
  | 'active'
  | 'paused'
  | 'blocked'
  | 'usageLimited'
  | 'budgetLimited'
  | 'complete'
  | 'cancelled'
  | 'failed'

export type ChatGoalBlockedReason =
  | 'worker'
  | 'needs_input'
  | 'waiting_subagents'
  | 'plan_approval'
  | 'signal_recovery'
  | 'strict_review'
  | 'strict_review_push'

export type ChatGoalUsageQuality = 'exact' | 'estimated' | 'unavailable'
export type ChatGoalDispatchState = 'idle' | 'pending' | 'dispatched' | 'uncertain'

export interface ChatGoalCheckpoint {
  turn_id: string
  verified_progress: Array<{ item: string; evidence: string }>
  decisions: string[]
  remaining: string[]
  blocker?: string | null
  next_step?: string | null
  created_at: string
}

/** One implementation step of a ``plan_first`` Goal's plan. */
export interface ChatGoalPlanStep {
  title: string
  detail?: string | null
  acceptance?: string | null
}

/** One helper/sub-agent the approved plan proposes, with its model. */
export interface ChatGoalPlanHelper {
  provider: string
  model: string
  role?: string | null
}

/** The execution budget the user approves before any helper agent launches. */
export interface ChatGoalPlanBudget {
  helpers: ChatGoalPlanHelper[]
  max_parallelism: number
  duration_estimate?: string | null
}

/** Validated, Hub-managed plan for a ``plan_first`` Goal. */
export interface ChatGoalPlan {
  summary: string
  steps: ChatGoalPlanStep[]
  budget: ChatGoalPlanBudget
}

export interface ChatGoalStrictReviewFinding {
  severity: 'P0' | 'P1' | 'P2' | 'P3'
  file?: string | null
  summary: string
  fix?: string | null
}

export interface ChatGoalStrictReviewRound {
  cycle?: number
  round_number: number
  worker_turn_id: string
  reviewer_subagent_id?: string | null
  reviewer_tab_id?: string | null
  reviewer_provider: string
  reviewer_model?: string | null
  reviewed_scope?: string | null
  reviewed_head_sha?: string | null
  verdict: 'PASS' | 'BLOCK'
  summary: string
  findings: ChatGoalStrictReviewFinding[]
  created_at: string
}

export type StrictReviewPreset = 'standard' | 'cross_review_slim' | 'readonly_brief' | 'mr_slim' | 'bug_only'
export type ModelCatalogProviderId = 'maso' | 'codex' | 'claude' | 'cursor' | 'traex' | 'antigravity'
export type ProviderEffortMode = 'env_key' | 'model_variants' | 'model_id_suffix' | 'none'

export interface SubagentModelPreference {
  provider: ModelCatalogProviderId
  model: string | null
  effort: string | null
  fast?: boolean
  env_preset?: string | null
}
export type CrossReviewCandidate = SubagentModelPreference

export interface SubagentPrioritySettings {
  preferred_candidates: SubagentModelPreference[]
  lightweight_candidates: SubagentModelPreference[]
  quota_reserve_percent: number
  push_remote_branch: boolean
  default_preset: 'cross_review_slim' | 'readonly_brief'
}

export interface CatalogQuotaLimit {
  scope: string
  label: string
  state: string
  used?: number | null
  remaining?: number | null
  used_percent?: number | null
  remaining_percent?: number | null
  resets_at?: string | null
}

export interface CatalogQuotaSummary {
  state: string
  available: boolean
  stale: boolean
  enforcing?: boolean | null
  plan?: string | null
  credit_balance?: string | null
  limits: CatalogQuotaLimit[]
}

export interface ProviderCatalogEntry {
  provider: ModelCatalogProviderId
  label: string
  default_model?: string | null
  models: string[]
  model_options: StreamModelOption[]
  supports_effort: boolean
  effort_mode: ProviderEffortMode
  effort_options: string[]
  supports_fast?: boolean
  model_env_key: string | null
  effort_env_key: string | null
  fast_env_key?: string | null
  quota_state: string | null
  quota_summary?: CatalogQuotaSummary | null
}

export interface ModelCatalogResponse {
  providers: ProviderCatalogEntry[]
  quota_reserve_percent?: number
}

export interface StrictReviewOptions {
  strict_review_preset?: StrictReviewPreset
  strict_review_push_branch?: boolean
  strict_review_reviewer?: SubagentModelPreference | null
}

export interface ChatGoal extends StrictReviewOptions {
  id: string
  tab_id: string
  objective: string
  status: ChatGoalStatus
  /** Explicit cause when status === 'blocked'; absent on older snapshots. */
  blocked_reason?: ChatGoalBlockedReason | null
  /** Absent on older Hub-managed snapshots. */
  execution_owner?: 'provider_native' | 'hub_managed'
  provider_thread_id?: string | null
  provider_goal_created_at?: number | null
  provider_updated_at?: number | null
  provider_status?: string | null
  provider_stop_pending?: boolean
  token_usage: number | null
  usage_quality: ChatGoalUsageQuality
  turns_completed: number
  dispatch_state: ChatGoalDispatchState
  pending_step_id?: string | null
  current_turn_id?: string | null
  completed_turn_ids?: string[]
  checkpoint?: ChatGoalCheckpoint | null
  checkpoint_history?: ChatGoalCheckpoint[]
  checkpoint_warning?: string | null
  status_message?: string | null
  pending_image_count?: number
  pending_input?: string | null
  /** Accepted review-queue receipts, not provider turn identities. */
  review_steer_turn_ids?: string[]
  pending_review_steer?: boolean
  resume_after_turn?: boolean
  /** Additive plan-scope approval; absent on Goals created before it shipped. */
  plan_first?: boolean
  plan_pending?: boolean
  plan?: ChatGoalPlan | null
  /** Turn that produced (or is producing) the plan; keys the plan card. */
  plan_turn_id?: string | null
  /**
   * A dispatched turn carrying the user's own message answered the plan
   * request. It does not distinguish approval from a change request.
   */
  plan_answered?: boolean
  plan_warning?: string | null
  strict_review?: boolean
  strict_review_cycle?: number
  strict_review_rounds?: number
  strict_review_max_rounds?: number
  strict_review_in_progress?: boolean
  strict_review_subagent_id?: string | null
  strict_review_feedback?: string | null
  strict_review_history?: ChatGoalStrictReviewRound[]
  created_at: string
  updated_at: string
  paused_at?: string | null
  completed_at?: string | null
}

export interface ChatGoalCreate extends StrictReviewOptions {
  attachments?: (WorkspaceAttachmentCreate & { preview_is_original?: boolean })[]
  objective: string
  client_request_id: string
  /** Optional: plan the scope and budget before the first implementing turn. */
  plan_first?: boolean
  /** Optional: require an independent cross-model review gate before completing. */
  strict_review?: boolean
}

export type AgentStreamEventType =
  | 'turn_started'
  | 'turn_completed'
  | 'text_delta'
  | 'thinking_delta'
  | 'tool_call_started'
  | 'tool_call_completed'
  | 'approval_required'
  | 'approval_resolved'
  | 'error'
  | 'status'

export interface AgentStreamEvent {
  stream_sequence: number
  session_id: string
  tab_id: string
  agent_type: AgentType
  type: AgentStreamEventType
  run_epoch?: number | null
  turn_id?: string | null
  message_id?: string | null
  call_id?: string | null
  payload: Record<string, unknown>
  created_at: string
  redacted: boolean
}

export interface AgentStreamHistoryDetail {
  turn_id: string
  first_sequence: number
  last_sequence: number
  event_count: number
}

export interface AgentStreamEventPage {
  events: AgentStreamEvent[]
  next_sequence: number
  has_more: boolean
  has_older?: boolean
  previous_sequence?: number
  history_details?: AgentStreamHistoryDetail[]
  attributed_tool_ids?: string[]
}

export interface AgentReport {
  id: string
  workspace_id: string
  task_id?: string | null
  session_id: string
  state: AgentReportState
  message: string
  message_en?: string | null
  message_zh?: string | null
  summary_zh?: string | null
  changed_files: string[]
  validation?: string | null
  risks?: string | null
  acceptance_check?: AcceptanceCheck[]
  evaluation_report?: EvaluationReport | null
  review_profiles?: ReviewProfile[]
  profile_results?: ReviewProfileResult[]
  artifact_refs?: string[]
  confidence?: number | null
  requires_human_judgment?: boolean
  requires_human_decision?: boolean
  review_decision: ReviewDecision
  review_reason?: string | null
  risk_level?: string | null
  created_at: string
}

export interface WorkspaceArtifactPreview {
  path: string
  filename: string
  content: string
  size_bytes: number
  truncated: boolean
}

export type WorkspaceMarkdownDocumentSource = 'artifact' | 'changed_file' | 'snapshot' | 'discovered'

export interface WorkspaceMarkdownDocument {
  id: string
  path: string
  label: string
  source: WorkspaceMarkdownDocumentSource
  task_id?: string | null
  report_id?: string | null
  session_id?: string | null
  size_bytes?: number | null
  updated_at?: string | null
}

export interface AgentReportCreate {
  state: AgentReportState
  message: string
  message_en?: string | null
  message_zh?: string | null
  summary_zh?: string | null
  task_id?: string | null
  changed_files?: string[]
  validation?: string | null
  risks?: string | null
  acceptance_check?: AcceptanceCheck[]
  goal_packet?: GoalPacket | null
  evaluation_report?: EvaluationReport | null
  review_profiles?: ReviewProfile[]
  profile_results?: ReviewProfileResult[]
  artifact_refs?: string[]
  confidence?: number | null
  requires_human_judgment?: boolean
  requires_human_decision?: boolean
  review_decision?: ReviewDecision
  review_reason?: string | null
  risk_level?: string | null
}
