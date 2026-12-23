export type FeishuBotSource = 'stored' | 'environment' | 'invalid_environment'
export type FeishuPairingOwnerKind = 'oauth' | 'local'
export type FeishuBotConnectionStatus = 'connected' | 'connecting' | 'failed' | 'stopped'
export type FeishuBotMode = 'single' | 'per_channel'
export const MAX_BOT_CHANNELS = 8
/** Where a Bot talks to Feishu: a private one-to-one conversation or a group chat. */
export type FeishuChatType = 'p2p' | 'group'
/**
 * A group's Feishu form. ``topic`` marks a group that is itself in topic
 * (thread) form; a group switched to that form can still report ``group``, so
 * this only drives an advisory reply hint, never routing.
 */
export type FeishuChatMode = 'group' | 'topic' | 'p2p'

export interface FeishuActiveBinding {
  pairing_id: string
  state: 'active'
  bot_id?: string
  app_id?: string
  tab_id: string
  workspace_id: string | null
  created_at: string
  expires_at?: string | null
  is_mine: boolean
  owner_kind: FeishuPairingOwnerKind
  chat_id: string | null
  /** Absent in responses from before group binding shipped, which always meant p2p. */
  chat_type?: FeishuChatType
  /** Group name recorded at bind time, so a bound view can name its target without a group read. */
  chat_name?: string | null
  /** Group member open_id owning this isolated per_channel group binding, when claimed/provisioned. */
  member_open_id?: string | null
}

/**
 * One Feishu group this Bot is a member of, reported by the Bot's own token.
 *
 * ``chat_mode`` is the server's raw value: ``topic`` for a group that Feishu has
 * switched to thread form, ``group`` otherwise, and possibly absent. Counts
 * arrive as integers.
 */
export interface FeishuBotChat {
  chat_id: string
  name: string | null
  chat_mode: FeishuChatMode | null
  /** Resolved by the server: a 話題 group can still report ``chat_mode='group'``. */
  is_topic_mode?: boolean
  user_count: number | null
  bot_count: number | null
}

export interface FeishuBotChatsResponse {
  chats: FeishuBotChat[]
  revision: number
}

export interface FeishuPairingClaim {
  pairing_id: string
  state: 'claimed'
  bot_id: string
  app_id: string
  tab_id: string
  workspace_id: string | null
  chat_id: string
  created_at: string
  expires_at: string
}

export interface FeishuBotSummary {
  bot_id: string
  name: string
  feishu_name: string | null
  feishu_avatar_url: string | null
  app_id: string
  source: FeishuBotSource
  enabled: boolean
  credentials_editable: boolean
  deletable: boolean
  revision: number
  generation: number
  configured: boolean
  app_secret_configured: boolean
  connection_status: FeishuBotConnectionStatus
  updated_at: string | null
  mode?: FeishuBotMode
  system_prompt?: string | null
  workspace_id?: string | null
  binding: FeishuActiveBinding | null
  bindings?: FeishuActiveBinding[]
  my_claims: FeishuPairingClaim[]
}

export function botMode(bot: FeishuBotSummary | null | undefined): FeishuBotMode {
  return bot?.mode === 'per_channel' ? 'per_channel' : 'single'
}

export function botBindings(bot: FeishuBotSummary | null | undefined): FeishuActiveBinding[] {
  if (!bot) return []
  if (Array.isArray(bot.bindings) && bot.bindings.length > 0) return bot.bindings
  return bot.binding ? [bot.binding] : []
}

export interface FeishuBotPoolResponse {
  pool_revision: number
  bots: FeishuBotSummary[]
  pool_editable: boolean
  deprecated_env: string[]
  focus_bot_id: string | null
}

export interface FeishuPairStartResponse {
  bot_id: string
  revision: number
  code: string
  expires_at: string
}

export interface FeishuBotCreateInput {
  name: string
  app_id: string
  app_secret: string
}
export interface FeishuBotSecretsInput {
  app_secret: string
  expected_revision: number
}
export interface FeishuBotPatchInput {
  name?: string
  enabled?: boolean
  mode?: FeishuBotMode
  system_prompt?: string | null
  workspace_id?: string | null
  expected_revision: number
}
export interface FeishuPairStartInput {
  tab_id: string
  workspace_id?: string | null
  expected_revision: number
}
export interface FeishuPairActivateInput {
  pairing_id: string
  confirm_word: string
  expected_revision: number
}
export interface FeishuGroupBindInput {
  chat_id: string
  tab_id?: string
  expected_revision: number
}

export type FeishuAiCommandProvider =
  | 'claude'
  | 'codex'
  | 'traex'
  | 'maso'
  | 'cursor'
  | 'antigravity'

export type FeishuAiCommandReasoningEffort =
  | ''
  | 'default'
  | 'none'
  | 'minimal'
  | 'low'
  | 'medium'
  | 'high'
  | 'xhigh'
  | 'max'
  | 'ultra'

export interface FeishuAiCommandConfig {
  enabled: boolean
  prefix: string
  owner_open_id: string
  app_id: string
  provider: FeishuAiCommandProvider
  model: string
  reasoning_effort: FeishuAiCommandReasoningEffort
  /** Optional launch env preset id applied below the provider model/effort env keys. */
  env_preset: string
  cwd: string
  watch_chats: string[]
  poll_interval_seconds: number
  max_active_chats: number
  max_context_messages: number
  ack_emoji: string
  done_emoji: string
  footer: string
  reply_in_thread: boolean
  send_interim_reply: boolean
}

export type FeishuAiCommandSendMode = 'user' | 'web_session' | 'bot_fallback' | 'none'

export interface FeishuAiCommandTokenStatus {
  has_token: boolean
  open_id: string | null
  user_name: string | null
  app_id: string | null
  source: string | null
  expires_at: number
  token_expired: boolean
  granted_scopes: string[]
  required_send_scope: string
  can_send?: boolean
  can_send_as_user: boolean
  has_send_as_user_scope?: boolean
  can_send_via_bot?: boolean
  fallback_bot_app_id?: string | null
  send_mode?: FeishuAiCommandSendMode
  has_web_session?: boolean
  web_user_id?: string | null
  web_user_name?: string | null
  can_react_as_user: boolean
  can_read_messages: boolean
  missing_required_scopes: string[]
  missing_recommended_scopes: string[]
  auth_login_command: string
  remediation_steps: string[]
}

export interface FeishuAiCommandPollerStatus {
  running: boolean
  poll_count: number
  last_poll_at: number | null
  last_error: string | null
  commands_detected: number
  commands_succeeded: number
  commands_failed: number
  skipped_count: number
  watermarks_count: number
}

export interface FeishuAiCommandReasoningEffortOption {
  id: string
  label: string
  description?: string
  provider_model_id?: string | null
}

export interface FeishuAiCommandModelOption {
  id: string
  label: string
  description?: string
  provider_model_id?: string | null
  default_reasoning_effort?: string | null
  supported_reasoning_efforts?: FeishuAiCommandReasoningEffortOption[]
}

export interface FeishuAiCommandCapabilities {
  providers: FeishuAiCommandProvider[]
  reasoning_efforts: string[]
  provider_reasoning_efforts?: Record<string, string[]>
  model_reasoning_efforts?: Record<string, string[]>
  provider_models: Record<string, string[]>
  provider_model_options?: Record<string, FeishuAiCommandModelOption[]>
}

export interface FeishuAiCommandStatusResponse {
  config: FeishuAiCommandConfig
  token_status: FeishuAiCommandTokenStatus
  poller_status: FeishuAiCommandPollerStatus
  capabilities: FeishuAiCommandCapabilities
  imported?: boolean
}

export type FeishuAiCommandPatchInput = Partial<FeishuAiCommandConfig>

const ROOT = '/api/feishu/bot/bots'
const AI_COMMAND_ROOT = '/api/feishu/bot/ai-command'
const ERROR_CODES = new Set([
  'bot_revision_conflict', 'bot_pool_unavailable', 'bot_operation_busy',
  'hub_access_required', 'app_id_already_in_pool', 'app_id_immutable',
  'feishu_access_control_denied',
  'bot_already_bound', 'chat_already_bound', 'pairing_not_claimed',
  'pairing_confirmation_mismatch', 'pairing_expired', 'pairing_not_owned',
  'bot_disabled', 'bot_not_found', 'pair_code_rate_limited',
  'routing_cleanup_failed',
  'pool_capacity_reached', 'chat_tab_workspace_changed',
  'chat_tab_not_found', 'bot_credentials_read_only',
  'bot_chats_unavailable', 'chat_not_group', 'chat_not_visible',
  'invalid_bot_request', 'bot_occupied', 'tab_occupied',
  'bot_has_active_bindings', 'chat_tab_create_failed',
  'invalid_ai_command_config',
])

export class FeishuBotRequestError extends Error {
  readonly status: number
  readonly code: string | null
  constructor(status: number, code: string | null, message: string) {
    super(message)
    this.name = 'FeishuBotRequestError'
    this.status = status
    this.code = code
  }
}

function fixedMessage(status: number, code: string | null, detailMessage: string | null = null): string {
  if (status === 400 || status === 422) {
    if (code === 'chat_not_group') return 'Choose a group chat. A private conversation cannot be bound this way.'
    if (code === 'chat_not_visible') return 'This Bot cannot see that group. Add the Bot to the group and reload the group list.'
    if (code === 'invalid_ai_command_config') {
      if (detailMessage && detailMessage.length <= 240) return detailMessage
      return 'Invalid Personal /ai configuration. Check the provider, model, and reasoning effort fields.'
    }
    return 'The Bot request was rejected. Check the fields and try again.'
  }
  if (status === 401) return 'Sign in to use the Feishu Bot pool.'
  if (status === 403) {
    if (code === 'pairing_not_owned') return 'This pairing claim belongs to another authorized operator.'
    return 'You do not have permission to perform this Bot operation.'
  }
  if (status === 404) {
    if (code === 'chat_tab_not_found') return 'This Chat no longer exists or is archived. Choose an active local Chat before pairing.'
    return 'This Bot no longer exists. Reload the Bot pool.'
  }
  if (status === 410) return 'The Hub Bot API has changed. Refresh this page or update the UI.'
  if (status === 429) return 'Too many pairing codes were requested. Wait and try again.'
  if (status === 502) {
    if (code === 'feishu_access_control_denied') {
      return 'Feishu blocked this app with access-control policy 21001. Ask the app administrator to check Open API logs and contact Feishu support.'
    }
    if (code === 'bot_chats_unavailable') {
      return 'Feishu could not list the groups for this Bot. Wait a moment and load the groups again.'
    }
    return 'Feishu could not validate these credentials. Check them and try again.'
  }
  if (status === 500) {
    if (code === 'routing_cleanup_failed') return 'The Bot may have changed, but routing cleanup failed. Reload the pool before another action.'
    return 'The Bot operation may have changed the pool. Reload before another action.'
  }
  if (status === 503) {
    if (code === 'bot_operation_busy') return 'Another Bot operation is in progress. Wait and try again.'
    if (code === 'chat_tab_create_failed') return 'Hub could not create a new Chat for this group. Try again.'
    return 'The Bot pool is unavailable or damaged. Check the Hub configuration.'
  }
  if (status === 409) {
    if (code === 'pool_capacity_reached') return `Bot, channel (${MAX_BOT_CHANNELS} per Bot), or pairing capacity has been reached. Release an active channel, remove an unused Bot, or wait for pending pairing attempts to expire.`
    if (code === 'chat_tab_workspace_changed') return 'This Chat changed workspace. Let the current pairing attempt expire, then generate a new code for this Chat.'
    if (code === 'bot_credentials_read_only') return 'This Bot uses environment credentials. Change them in the Hub environment instead.'
    if (code === 'bot_revision_conflict') return 'This Bot changed. Reload it before trying again.'
    if (code === 'app_id_already_in_pool') return 'A Bot with this App ID already exists.'
    if (code === 'app_id_immutable') return 'A Bot App ID cannot be changed. Delete it and create another Bot.'
    if (code === 'bot_already_bound') return 'This Bot already has an active Feishu channel. Disconnect it before switching mode or connecting another Chat.'
    if (code === 'bot_occupied') return 'This Bot is already connected to another Chat. Disconnect active channels before switching mode or rebinding.'
    if (code === 'bot_has_active_bindings') return 'This Bot has an active Feishu channel. Disconnect it before switching serving mode.'
    if (code === 'tab_occupied') return 'This Chat is already connected to another Bot. Disconnect it first.'
    if (code === 'chat_already_bound') return 'This Chat is already connected to another Bot.'
    if (code === 'pairing_not_claimed') return 'Send the pairing code to the Bot before activating it.'
    if (code === 'pairing_confirmation_mismatch') return 'The confirmation word does not match. Read it from your Feishu conversation and try again.'
    if (code === 'pairing_expired') return 'This pairing attempt expired. Generate a new code.'
    if (code === 'bot_disabled') return 'Enable this Bot before pairing it.'
    return 'The Bot pool changed. Reload it before trying again.'
  }
  return 'The Feishu Bot request failed. Try again.'
}

async function responseErrorInfo(response: Response): Promise<{ code: string | null, detailMessage: string | null }> {
  try {
    const body = await response.json() as { detail?: unknown }
    const candidate = typeof body.detail === 'string'
      ? body.detail
      : body.detail && typeof body.detail === 'object' && 'code' in body.detail
        ? (body.detail as { code?: unknown }).code
        : null
    const rawMsg = body.detail && typeof body.detail === 'object' && 'message' in body.detail
      ? (body.detail as { message?: unknown }).message
      : null
    const code = typeof candidate === 'string' && ERROR_CODES.has(candidate) ? candidate : null
    const detailMessage = typeof rawMsg === 'string' && rawMsg.trim() ? rawMsg.trim() : null
    return { code, detailMessage }
  } catch { return { code: null, detailMessage: null } }
}

async function requestJson<T>(url: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(url, { ...init, credentials: 'same-origin' })
  if (!response.ok) {
    const { code, detailMessage } = await responseErrorInfo(response)
    throw new FeishuBotRequestError(response.status, code, fixedMessage(response.status, code, detailMessage))
  }
  return await response.json() as T
}

function jsonRequest(method: string, body: unknown, signal?: AbortSignal): RequestInit {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal }
}
function botUrl(botId: string, suffix = ''): string {
  return `${ROOT}/${encodeURIComponent(botId)}${suffix}`
}

export function loadFeishuBotPool(signal?: AbortSignal): Promise<FeishuBotPoolResponse> {
  return requestJson(ROOT, { signal })
}
export function createFeishuBot(input: FeishuBotCreateInput, signal?: AbortSignal): Promise<FeishuBotPoolResponse> {
  return requestJson(ROOT, jsonRequest('POST', input, signal))
}
export function replaceFeishuBotSecrets(botId: string, input: FeishuBotSecretsInput, signal?: AbortSignal): Promise<FeishuBotPoolResponse> {
  return requestJson(botUrl(botId, '/secrets'), jsonRequest('PUT', input, signal))
}
export function updateFeishuBot(botId: string, input: FeishuBotPatchInput, signal?: AbortSignal): Promise<FeishuBotPoolResponse> {
  return requestJson(botUrl(botId), jsonRequest('PATCH', input, signal))
}
export function deleteFeishuBot(botId: string, expectedRevision: number, signal?: AbortSignal): Promise<FeishuBotPoolResponse> {
  return requestJson(botUrl(botId), jsonRequest('DELETE', { expected_revision: expectedRevision }, signal))
}
export function startFeishuPairing(botId: string, input: FeishuPairStartInput, signal?: AbortSignal): Promise<FeishuPairStartResponse> {
  return requestJson(botUrl(botId, '/pair/start'), jsonRequest('POST', input, signal))
}
export function activateFeishuPairing(botId: string, input: FeishuPairActivateInput, signal?: AbortSignal): Promise<FeishuBotPoolResponse> {
  return requestJson(botUrl(botId, '/pair/activate'), jsonRequest('POST', input, signal))
}
export function disconnectFeishuPairing(
  botId: string,
  expectedRevision: number,
  signal?: AbortSignal,
  pairingId?: string,
): Promise<FeishuBotPoolResponse> {
  const body = pairingId
    ? { expected_revision: expectedRevision, pairing_id: pairingId }
    : { expected_revision: expectedRevision }
  return requestJson(botUrl(botId, '/pairing'), jsonRequest('DELETE', body, signal))
}
/** Groups the Bot itself is a member of. The Bot's token is used server-side only. */
export function listBotChats(botId: string, signal?: AbortSignal): Promise<FeishuBotChatsResponse> {
  return requestJson(botUrl(botId, '/chats'), { signal })
}
export function bindBotGroup(botId: string, input: FeishuGroupBindInput, signal?: AbortSignal): Promise<FeishuBotPoolResponse> {
  return requestJson(botUrl(botId, '/bindings/group'), jsonRequest('POST', input, signal))
}

export function loadFeishuAiCommand(signal?: AbortSignal): Promise<FeishuAiCommandStatusResponse> {
  return requestJson(AI_COMMAND_ROOT, { signal })
}
export function updateFeishuAiCommand(input: FeishuAiCommandPatchInput, signal?: AbortSignal): Promise<FeishuAiCommandStatusResponse> {
  return requestJson(AI_COMMAND_ROOT, jsonRequest('PATCH', input, signal))
}
export function importFeishuAiCommandToken(
  input: { app_id?: string; open_id?: string } = {},
  signal?: AbortSignal,
): Promise<FeishuAiCommandStatusResponse> {
  return requestJson(`${AI_COMMAND_ROOT}/import-token`, jsonRequest('POST', input, signal))
}
export function dryRunFeishuAiCommand(
  input: { text: string; chat_id?: string; thread_id?: string | null; context_messages?: string[] },
  signal?: AbortSignal,
): Promise<{ dry_run: Record<string, unknown>; token_status: FeishuAiCommandTokenStatus }> {
  return requestJson(`${AI_COMMAND_ROOT}/dry-run`, jsonRequest('POST', input, signal))
}

export interface FeishuRealtimeEventConfig {
  enabled: boolean
  provider: FeishuAiCommandProvider
  model: string
  reasoning_effort: FeishuAiCommandReasoningEffort
  workspace_id: string
  /**
   * Optional launch env preset id for the background agent's launches. Validated
   * server-side (unknown ids are rejected with 422) and injected at launch, below
   * the provider model/effort env keys.
   */
  env_preset: string
}

export function loadFeishuRealtimeConfig(signal?: AbortSignal): Promise<{ config: FeishuRealtimeEventConfig }> {
  return requestJson('/api/feishu/bot/realtime-events', { signal })
}

export function updateFeishuRealtimeConfig(
  input: Pick<
    FeishuRealtimeEventConfig,
    'provider' | 'model' | 'reasoning_effort' | 'workspace_id' | 'env_preset'
  >,
  signal?: AbortSignal,
): Promise<{ config: FeishuRealtimeEventConfig }> {
  return requestJson('/api/feishu/bot/realtime-events', jsonRequest('PATCH', input, signal))
}
