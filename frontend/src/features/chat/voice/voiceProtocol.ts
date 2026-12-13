// Pure helpers for Chat voice mode: audio conversion, socket URL and the
// client view of the server's message stream. No DOM or Vue dependencies.

export const VOICE_SAMPLE_RATE = 16000

export type VoiceMode = 'direct' | 'companion'

export interface VoiceOption {
  id: string
  label: string
}

export const VOICE_STORAGE_KEY = 'claude-hub.voice.speaker'
export const VOICE_BACKEND_STORAGE_KEY = 'claude-hub.voice.backend'
export const VOICE_SPEED_STORAGE_KEY = 'claude-hub.voice.speed'
export const VOICE_WAKE_ENABLED_STORAGE_KEY = 'claude-hub.voice.wake.enabled'
export const VOICE_WAKE_WORDS_STORAGE_KEY = 'claude-hub.voice.wake.words'
export const VOICE_WAKE_WINDOW_STORAGE_KEY = 'claude-hub.voice.wake.window'
export const VOICE_FOLLOW_UP_WINDOW_STORAGE_KEY = 'claude-hub.voice.wake.followup'

export const DEFAULT_WAKE_WORDS = ['Ted', 'Hey Ted', 'Fairy'] as const
export const DEFAULT_WAKE_WINDOW_SECONDS = 8
export const DEFAULT_FOLLOW_UP_WINDOW_SECONDS = 10

export type VoiceWakeState = 'off' | 'standby' | 'awake' | 'follow_up'

export interface VoiceWakePolicy {
  enabled: boolean
  wake_words: string[]
  wake_window_seconds: number
  follow_up_window_seconds: number
}

export type VoiceBackendMode = 'auto' | 'cpu'

export interface VoiceBackends {
  asr?: string
  tts?: string
}

export type CompanionLLMSource = 'default' | 'tab' | 'preset' | 'settings'
export type CompanionLLMScope = 'tab' | 'default' | 'env'

export interface CompanionModelOption {
  id: string
  label: string
}

export interface CompanionProviderOption {
  id: string
  source: Exclude<CompanionLLMSource, 'default'>
  preset: string | null
  label: string
  protocol?: string
  base_host: string
  default_model: string
  suggested_models: CompanionModelOption[]
}

export interface CompanionLLMSelection {
  source: CompanionLLMSource
  preset: string | null
  model: string | null
}

export interface CompanionResolvedLLM {
  protocol?: string
  model?: string
  source?: string
}

export interface CompanionLLMState {
  selection: CompanionLLMSelection
  default_selection: CompanionLLMSelection | null
  scope: CompanionLLMScope
  resolved: CompanionResolvedLLM | null
  providers: CompanionProviderOption[]
}

export type VoiceBargeInAction = 'ignore' | 'stop' | 'send' | 'confirm'

export interface VoicePendingText { callId: string; text: string; unconfirmed?: boolean }

export type VoiceStatus =
  | 'off'
  | 'connecting'
  | 'loading'
  | 'listening'
  | 'transcribing'
  | 'thinking'
  | 'speaking'
  | 'error'

export interface VoiceLine {
  role: 'user' | 'assistant' | 'relay'
  text: string
  ok?: boolean
  state?: string
  turnId?: string
}

export interface VoiceRound {
  id: number
  lines: VoiceLine[]
}

export interface VoiceViewState {
  status: VoiceStatus
  lines: VoiceLine[]
  userSpeaking: boolean
  workerRunning: boolean | null
  model: string | null
  companionLlm: CompanionLLMState | null
  mode: VoiceMode
  replyTurnId: string | null
  error: string | null
  candidate: string | null
  backends: VoiceBackends | null
  wakeState: VoiceWakeState
  wakePolicy: VoiceWakePolicy
  matchedWakeWord: string | null
}

export type VoiceServerMessage =
  | {
    type: 'ready'
    sample_rate: number
    mode?: VoiceMode
    audio_available?: boolean
    llm?: CompanionResolvedLLM
    companion_llm?: CompanionLLMState
    voices?: VoiceOption[]
    cpu_voices?: VoiceOption[]
    backends?: VoiceBackends
    wake_policy?: VoiceWakePolicy
    wake_state?: VoiceWakeState
  }
  | { type: 'companion_llm'; llm?: CompanionResolvedLLM | null; companion_llm: CompanionLLMState }
  | {
    type: 'wake_state'
    state: VoiceWakeState
    enabled: boolean
    wake_words?: string[]
    wake_window_seconds?: number
    follow_up_window_seconds?: number
    expires_in?: number
    matched_wake_word?: string
    reason?: string
  }
  | { type: 'backends'; backends: VoiceBackends }
  | { type: 'history'; lines: VoiceLine[] }
  | { type: 'reply_start'; turn_id: string }
  | { type: 'delivery'; state: string; call_id?: string; message_id?: string; text?: string; error?: string; waiting_reason?: string }
  | { type: 'state'; state: VoiceStatus }
  | { type: 'vad'; speaking: boolean }
  | { type: 'barge_in'; action: VoiceBargeInAction; reason?: string }
  // Standby diagnostics: what the wake pipeline actually recognized.
  | { type: 'wake_heard'; text: string; matched: boolean; source?: string; state?: VoiceWakeState; reason?: string }
  | { type: 'transcript'; role: 'user'; text: string; call_id?: string }
  | { type: 'input_candidate'; text: string }
  | { type: 'reply'; text: string; turn_id?: string }
  | { type: 'audio'; sample_rate: number; id?: number }
  | { type: 'relay'; ok: boolean; text: string; error?: string; state?: string }
  | { type: 'worker'; running: boolean }
  | { type: 'stop_audio' }
  | { type: 'pong' }
  | { type: 'error'; message: string; fatal?: boolean; call_id?: string; code?: string }

export const MAX_VOICE_LINES = 40

export function normalizeWakeWordsInput(raw: string | readonly string[] | null | undefined): string[] {
  const parts = typeof raw === 'string'
    ? raw.split(/[,，;；/|\n\r]+/)
    : Array.isArray(raw)
      ? raw.flatMap(item => typeof item === 'string' ? item.split(/[,，;；/|\n\r]+/) : [])
      : []
  const out: string[] = []
  const seen = new Set<string>()
  for (const part of parts) {
    const cleaned = part.replace(/^[\s,，.。!！?？:：;；、~～—\-'"]+|[\s,，.。!！?？:：;；、~～—\-'"]+$/g, '').replace(/\s+/g, ' ').trim()
    if (!cleaned || cleaned.length > 48) continue
    const key = cleaned.toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    out.push(cleaned)
    if (out.length >= 16) break
  }
  return out.length > 0 ? out : [...DEFAULT_WAKE_WORDS]
}

export function defaultWakePolicy(): VoiceWakePolicy {
  return {
    enabled: false,
    wake_words: [...DEFAULT_WAKE_WORDS],
    wake_window_seconds: DEFAULT_WAKE_WINDOW_SECONDS,
    follow_up_window_seconds: DEFAULT_FOLLOW_UP_WINDOW_SECONDS,
  }
}

export function voiceWakeStateLabel(state: VoiceWakeState): string {
  switch (state) {
    case 'standby': return 'Standby'
    case 'awake': return 'Awake'
    case 'follow_up': return 'Follow-up'
    case 'off': return 'Off'
  }
}

export function initialVoiceState(): VoiceViewState {
  return {
    status: 'off',
    lines: [],
    userSpeaking: false,
    workerRunning: null,
    model: null,
    companionLlm: null,
    mode: 'direct',
    replyTurnId: null,
    error: null,
    candidate: null,
    backends: null,
    wakeState: 'off',
    wakePolicy: defaultWakePolicy(),
    matchedWakeWord: null,
  }
}

export function voiceSocketUrl(location: { protocol: string; host: string }, tabId: string): string {
  const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${scheme}//${location.host}/api/voice/tabs/${encodeURIComponent(tabId)}/ws`
}

export function shortCompanionModel(model: string | null | undefined): string {
  if (!model) return ''
  const trimmed = model.trim()
  const slash = trimmed.lastIndexOf('/')
  return slash >= 0 && slash < trimmed.length - 1 ? trimmed.slice(slash + 1) : trimmed
}

export function companionProviderId(
  selection: Pick<CompanionLLMSelection, 'source' | 'preset'> | null | undefined,
  providers: CompanionProviderOption[],
): string | null {
  if (!selection || selection.source === 'default') return null
  if (selection.source === 'tab') return providers.some(p => p.source === 'tab') ? 'tab' : null
  if (selection.source === 'settings') return providers.some(p => p.source === 'settings') ? 'settings' : null
  if (selection.source === 'preset' && selection.preset) {
    const needle = selection.preset.trim()
    const exact = providers.find(p => p.source === 'preset' && p.preset === needle)
    if (exact) return exact.id
    const byLabel = providers.find(p => p.source === 'preset' && p.label.toLowerCase() === needle.toLowerCase())
    return byLabel ? byLabel.id : `preset:${needle}`
  }
  return null
}

export function companionSelectionsMatch(
  current: CompanionLLMSelection | null | undefined,
  defaultSelection: CompanionLLMSelection | null | undefined,
  providers: CompanionProviderOption[] = [],
): boolean {
  if (!current || !defaultSelection || defaultSelection.source === 'default') return false
  if (current.source === 'default') return true
  if (current.source !== defaultSelection.source) return false
  const currentId = companionProviderId(current, providers)
  const defaultId = companionProviderId(defaultSelection, providers)
  if (current.source === 'preset') {
    if ((currentId ?? current.preset) !== (defaultId ?? defaultSelection.preset)) return false
  }
  const provider = currentId ? providers.find(item => item.id === currentId) : undefined
  const currentModel = current.model || provider?.default_model || null
  const defaultModel = defaultSelection.model || provider?.default_model || null
  return currentModel === defaultModel
}

function pushLine(lines: VoiceLine[], line: VoiceLine): VoiceLine[] {
  const next = [...lines, line]
  return next.length > MAX_VOICE_LINES ? next.slice(next.length - MAX_VOICE_LINES) : next
}

export function reduceVoiceMessage(state: VoiceViewState, message: VoiceServerMessage): VoiceViewState {
  switch (message.type) {
    case 'ready': {
      const nextWakePolicy = message.wake_policy
        ? {
          enabled: Boolean(message.wake_policy.enabled),
          wake_words: normalizeWakeWordsInput(message.wake_policy.wake_words),
          wake_window_seconds: Number.isFinite(message.wake_policy.wake_window_seconds)
            ? message.wake_policy.wake_window_seconds
            : state.wakePolicy.wake_window_seconds,
          follow_up_window_seconds: Number.isFinite(message.wake_policy.follow_up_window_seconds)
            ? message.wake_policy.follow_up_window_seconds
            : state.wakePolicy.follow_up_window_seconds,
        }
        : state.wakePolicy
      const nextWakeState: VoiceWakeState = message.wake_state
        ?? (nextWakePolicy.enabled ? (state.wakeState === 'off' ? 'standby' : state.wakeState) : 'off')
      return {
        ...state,
        model: message.llm?.model ?? message.companion_llm?.resolved?.model ?? null,
        companionLlm: message.companion_llm ?? state.companionLlm,
        mode: message.mode ?? state.mode,
        backends: message.backends ?? state.backends,
        wakePolicy: nextWakePolicy,
        wakeState: nextWakeState,
        error: null,
      }
    }
    case 'companion_llm':
      return {
        ...state,
        model: message.llm?.model ?? message.companion_llm.resolved?.model ?? state.model,
        companionLlm: message.companion_llm,
        error: null,
      }
    case 'wake_state': {
      const nextPolicy: VoiceWakePolicy = {
        enabled: Boolean(message.enabled),
        wake_words: message.wake_words?.length ? normalizeWakeWordsInput(message.wake_words) : state.wakePolicy.wake_words,
        wake_window_seconds: typeof message.wake_window_seconds === 'number' && Number.isFinite(message.wake_window_seconds)
          ? message.wake_window_seconds
          : state.wakePolicy.wake_window_seconds,
        follow_up_window_seconds: typeof message.follow_up_window_seconds === 'number' && Number.isFinite(message.follow_up_window_seconds)
          ? message.follow_up_window_seconds
          : state.wakePolicy.follow_up_window_seconds,
      }
      return {
        ...state,
        wakeState: message.state,
        wakePolicy: nextPolicy,
        matchedWakeWord: message.matched_wake_word ?? (message.state === 'standby' || message.state === 'off' ? null : state.matchedWakeWord),
      }
    }
    case 'backends':
      return { ...state, backends: message.backends }
    case 'history':
      return { ...state, lines: message.lines.slice(-MAX_VOICE_LINES), replyTurnId: null }
    case 'reply_start':
      return { ...state, replyTurnId: message.turn_id }
    case 'delivery': {
      const ok = !message.error && !['failed', 'cancelled', 'uncertain'].includes(message.state)
      if (state.mode === 'companion' && ok) return state
      return {
        ...state,
        lines: pushLine(state.lines, {
          role: 'relay',
          ok,
          text: message.error ?? `${message.state}${message.waiting_reason ? ` — ${message.waiting_reason}` : ''}${message.text ? `: ${message.text}` : ''}`,
        }),
      }
    }
    case 'state':
      return { ...state, status: message.state }
    case 'vad':
      return { ...state, userSpeaking: message.speaking }
    case 'barge_in':
      return state
    case 'wake_heard':
      return state
    case 'transcript':
      return { ...state, lines: pushLine(state.lines, { role: 'user', text: message.text }) }
    case 'input_candidate':
      return { ...state, candidate: message.text }
    case 'reply': {
      const last = state.lines[state.lines.length - 1]
      const turnId = message.turn_id ?? state.replyTurnId ?? undefined
      if (last?.role === 'assistant' && last.turnId === turnId) {
        const lines = [...state.lines]
        lines[lines.length - 1] = { ...last, text: `${last.text} ${message.text}`.trim() }
        return { ...state, lines }
      }
      return { ...state, lines: pushLine(state.lines, { role: 'assistant', text: message.text, ...(turnId ? { turnId } : {}) }) }
    }
    case 'relay':
      return {
        ...state,
        lines: pushLine(state.lines, {
          role: 'relay',
          ok: message.ok,
          ...(message.state ? { state: message.state } : {}),
          text: message.ok ? message.text : `${message.text} (${message.error ?? 'failed'})`,
        }),
      }
    case 'worker':
      return { ...state, workerRunning: message.running }
    case 'error':
      return { ...state, error: message.message, status: message.fatal ? 'error' : state.status }
    default:
      return state
  }
}

/** Group flat transcript lines into Q&A turns so Companion mode can show the latest turn cleanly. */
export function groupVoiceRounds(lines: VoiceLine[]): VoiceRound[] {
  const rounds: VoiceRound[] = []
  let current: VoiceLine[] = []
  for (const line of lines) {
    if (line.role === 'user' && current.some(item => item.role !== 'user')) {
      rounds.push({ id: rounds.length, lines: current })
      current = [line]
    } else {
      current.push(line)
    }
  }
  if (current.length > 0) {
    rounds.push({ id: rounds.length, lines: current })
  }
  return rounds
}

/** Streaming downsampler from the AudioContext rate to 16 kHz PCM16. */
export class Pcm16Resampler {
  private readonly ratio: number
  private position = 0
  private carry: Float32Array = new Float32Array(0)

  constructor(readonly inputRate: number, readonly outputRate = VOICE_SAMPLE_RATE) {
    if (inputRate < outputRate) throw new Error('Input sample rate must be at least 16 kHz')
    this.ratio = inputRate / outputRate
  }

  push(input: Float32Array): Int16Array {
    const samples = new Float32Array(this.carry.length + input.length)
    samples.set(this.carry)
    samples.set(input, this.carry.length)
    const out: number[] = []
    let position = this.position
    // Average each output window to low-pass before decimation.
    while (position + this.ratio <= samples.length) {
      const start = Math.floor(position)
      const end = Math.min(samples.length, Math.floor(position + this.ratio))
      let sum = 0
      for (let i = start; i < end; i++) sum += samples[i]
      const value = end > start ? sum / (end - start) : samples[start]
      const clamped = Math.max(-1, Math.min(1, value))
      out.push(clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff)
      position += this.ratio
    }
    const consumed = Math.floor(position)
    this.carry = samples.slice(consumed)
    this.position = position - consumed
    return Int16Array.from(out, Math.round)
  }
}

export function pcm16ToFloat32(buffer: ArrayBuffer): Float32Array<ArrayBuffer> {
  const view = new DataView(buffer)
  const out = new Float32Array(Math.floor(buffer.byteLength / 2))
  for (let i = 0; i < out.length; i++) out[i] = view.getInt16(i * 2, true) / 0x8000
  return out
}

export function voiceStatusLabel(status: VoiceStatus): string {
  switch (status) {
    case 'off': return 'Off'
    case 'connecting': return 'Connecting…'
    case 'loading': return 'Loading voice models…'
    case 'listening': return 'Listening'
    case 'transcribing': return 'Recognizing…'
    case 'thinking': return 'Thinking…'
    case 'speaking': return 'Speaking'
    case 'error': return 'Unavailable'
  }
}
