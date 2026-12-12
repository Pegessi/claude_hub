import type {
  AgentRuntimeStatus,
  AgentType,
  ExecutionTarget,
  LaunchEnv,
  SessionKind,
  WorkspaceSessionRole,
} from './taskExecution'

export interface ChatProjectLink {
  tab_id: string
  mode: 'auto' | 'manual' | 'off' | 'managed'
  workspace_id: string | null
  workspace_name: string | null
  project: string | null
}

export interface ChatProjectAssignment {
  mode: 'manual'
  workspace_id: string
  project: string | null
}

export interface TerminalTab {
  id: string
  project_link?: ChatProjectLink | null
  name: string
  shell?: string
  cwd?: string
  solo_mode?: boolean
  agent_type?: AgentType
  session_kind: SessionKind
  target?: ExecutionTarget
  remote_profile_id?: string | null
  remote_cwd?: string | null
  remote_reconnect?: boolean
  env?: LaunchEnv
  port: number
  created_at: string
  is_active: boolean
  workspace_id?: string | null
  workspace_name?: string | null
  workspace_role?: WorkspaceSessionRole | null
  managed_session_id?: string | null
  /** Tab that invoked this one as a Hub subagent (`claude-hub agent run`). */
  parent_tab_id?: string | null
  subagent_id?: string | null
  agent_session_id?: string | null
  cursor_transport?: string
  cursor_data_dir?: string | null
  cursor_cli_version?: string | null
  cursor_transcript_path?: string | null
  cursor_transcript_schema?: string | null
  archived?: boolean
  archived_at?: string | null
  last_viewed_at?: string | null
  is_unread?: boolean
}

export interface TerminalTabCreate {
  name: string
  chat_link?: ChatProjectAssignment
  shell?: string
  cwd?: string
  solo_mode?: boolean
  agent_type?: AgentType
  session_kind?: SessionKind
  target?: ExecutionTarget
  remote_profile_id?: string | null
  remote_cwd?: string | null
  remote_reconnect?: boolean
  env?: LaunchEnv
  agent_session_id?: string
}

export interface TerminalTabUpdate {
  name?: string
  shell?: string
  cwd?: string
  solo_mode?: boolean
  agent_type?: AgentType
  target?: ExecutionTarget
  remote_profile_id?: string | null
  remote_cwd?: string | null
  remote_reconnect?: boolean
  env?: LaunchEnv
}

export interface SwitchEnvRequest {
  env: LaunchEnv
  solo_mode?: boolean
}

export type RemoteTransport = 'normal' | 'pty_gateway'

export interface RemoteProfile {
  id: string
  name: string
  ssh_host: string
  user?: string | null
  port: number
  default_cwd?: string | null
  /** @deprecated use transport + remoteInteractive instead */
  stdin_shell?: boolean
  transport?: RemoteTransport
  /** false/null-absent semantics: only explicit false means browse-only */
  interactive?: boolean | null
}

export interface NetworkAddress {
  address: string
  label: string
}

export interface NetworkAccessInfo {
  hostname: string
  addresses: NetworkAddress[]
}

/**
 * One quota window reported by a provider (`GET /api/quota`).
 *
 * `state` is an open string: known values are `within`, `near`, `over`,
 * `no_limit`, `no_data` and `unknown`. Percentages are null whenever the
 * provider did not report a number; null is not zero.
 */
export interface QuotaLimit {
  /**
   * The provider's own identifier: Codex reports a window name such as
   * `weekly`, MASO reports the upstream endpoint a quota row covers (its
   * `label` carries the model name the panel shows).
   */
  scope: string
  label: string
  state: string
  used_percent: number | null
  remaining_percent: number | null
  resets_at: string | null
}

/**
 * One provider's quota reading. `available: false` means the Hub could not read
 * the provider on this attempt and `message` carries the reason; the request
 * still succeeds so one broken provider never hides another. Failed refreshes
 * may retain historical limits and the original `as_of`, marked `stale: true`.
 */
export interface ProviderQuota {
  provider: string
  available: boolean
  /** Same values as `QuotaLimit.state`, plus `unavailable`. */
  state: string
  message: string
  /** When this reading was taken, not when it was requested. */
  as_of: string | null
  stale: boolean
  limits: QuotaLimit[]
  /** Provider subscription plan, e.g. `pro` or `Enterprise`. */
  plan: string | null
  /** Prepaid credit or USD balance string when reported by the provider. */
  credit_balance: string | null
  /** Whether reaching a limit actually refuses requests. */
  enforcing: boolean | null
  /**
   * A newer reading is being fetched right now; this one is the cached value.
   * Absent until a probe is actually running.
   */
  refreshing?: boolean
}

export interface QuotaResponse {
  providers: ProviderQuota[]
}

export interface TerminalAgentStatus {
  tab_id: string
  tab_name: string
  agent_type: AgentType
  status: AgentRuntimeStatus
  status_text: string
  detail?: string | null
  tmux_session: string
  last_changed_at?: string | null
  sampled_at: string
  /**
   * Inbox contract: a question/approval card is blocked on the user's answer.
   * Optional because an older backend simply does not report it.
   */
  pending_question?: boolean
  /** Human label of what the agent is doing now ("Running pytest -q"). */
  activity?: string | null
  /** When the current activity started, for elapsed-time rendering. */
  activity_since?: string | null
  /** Newest assistant text (≤160 chars) for the row's preview line. */
  last_reply_excerpt?: string | null
  /** When that reply landed. */
  last_reply_at?: string | null
  /** Newest durable turn/reply timestamp for honest sidebar age rendering. */
  last_activity_at?: string | null
  /** Review projection when idle with an open MR, active Task review, or active within 4h. */
  review_state?: 'mr_open' | 'task_review' | 'recent_active' | null
  review_label?: string | null
  review_url?: string | null
}
