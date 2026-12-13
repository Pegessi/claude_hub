import { onScopeDispose, ref, shallowRef, type Ref } from 'vue'
import {
  DEFAULT_FOLLOW_UP_WINDOW_SECONDS, DEFAULT_WAKE_WINDOW_SECONDS,
  Pcm16Resampler, defaultWakePolicy, initialVoiceState, normalizeWakeWordsInput,
  pcm16ToFloat32, reduceVoiceMessage, voiceSocketUrl,
  VOICE_BACKEND_STORAGE_KEY, VOICE_FOLLOW_UP_WINDOW_STORAGE_KEY, VOICE_SPEED_STORAGE_KEY,
  VOICE_STORAGE_KEY, VOICE_WAKE_ENABLED_STORAGE_KEY, VOICE_WAKE_WINDOW_STORAGE_KEY,
  VOICE_WAKE_WORDS_STORAGE_KEY,
  type CompanionLLMSource, type CompanionLLMState, type CompanionResolvedLLM,
  type VoiceBackendMode, type VoiceBackends, type VoiceMode, type VoiceOption,
  type VoicePendingText, type VoiceServerMessage, type VoiceViewState, type VoiceWakePolicy,
} from './voiceProtocol'

const CAPTURE_WORKLET = `
class VoiceCapture extends AudioWorkletProcessor {
  constructor() { super(); this.buffer = new Float32Array(1536); this.length = 0 }
  process(inputs) {
    const channel = inputs[0] && inputs[0][0]
    if (channel) {
      this.buffer.set(channel, this.length)
      this.length += channel.length
      if (this.length >= 1536 - 128) {
        this.port.postMessage(this.buffer.slice(0, this.length))
        this.length = 0
      }
    }
    return true
  }
}
registerProcessor('voice-capture', VoiceCapture)
`
const MAX_BUFFERED_BYTES = 128 * 1024
const MAX_PLAYBACK_SECONDS = 30
const CAPABILITIES_TTL_MS = 30000
const ALLOWED_SPEEDS = [1, 1.15, 1.3] as const
const SUPERSEDED_CLOSE_CODE = 4010
// Split/grid panes may stay mounted and active together; only one owns audio.
let releaseActiveAudio: (() => void) | null = null
// A closed panel can remount before its server-side inference has joined.
const recentlyClosedConnections = new Map<string, number>()

interface VoiceCapabilities {
  available: boolean
  reason?: string
  is_dot: boolean
  modes: VoiceMode[]
  backends?: VoiceBackends
  voices?: VoiceOption[]
  cpu_voices?: VoiceOption[]
  llm?: CompanionResolvedLLM
  llm_error?: string
  companion_llm?: CompanionLLMState
  wake_policy?: VoiceWakePolicy
}

export interface UpdateCompanionLLMInput {
  source: CompanionLLMSource
  preset?: string | null
  model?: string | null
  setDefault?: boolean
  clearTabOverride?: boolean
}

export interface UpdateWakePolicyInput {
  enabled?: boolean
  wake_words?: string[] | string
  wake_window_seconds?: number
  follow_up_window_seconds?: number
}

const DUCKED_LEVEL = 0.25
const BARGE_MUTED_LEVEL = 0
const DUCK_DEBOUNCE_MS = 180
const BARGE_MUTE_MS = 420
const DUCK_RESTORE_MS = 2600
const BARGE_IN_NOTICE_MS = 2500
const WAKE_HEARD_NOTICE_MS = 4000

function readStoredVoice(): string {
  try { return localStorage.getItem(VOICE_STORAGE_KEY) || 'default' } catch { return 'default' }
}

function readStoredBackend(): VoiceBackendMode {
  try { return localStorage.getItem(VOICE_BACKEND_STORAGE_KEY) === 'cpu' ? 'cpu' : 'auto' } catch { return 'auto' }
}

function readStoredSpeed(): number {
  try {
    const parsed = Number(localStorage.getItem(VOICE_SPEED_STORAGE_KEY))
    return ALLOWED_SPEEDS.includes(parsed as (typeof ALLOWED_SPEEDS)[number]) ? parsed : 1
  } catch {
    return 1
  }
}

function clampWindowSeconds(value: unknown, fallback: number): number {
  const num = Number(value)
  if (!Number.isFinite(num) || num < 2 || num > 60) return fallback
  return Math.round(num * 100) / 100
}

function readStoredWakePolicy(): VoiceWakePolicy {
  const fallback = defaultWakePolicy()
  try {
    const enabled = localStorage.getItem(VOICE_WAKE_ENABLED_STORAGE_KEY) === 'true'
    const wordsRaw = localStorage.getItem(VOICE_WAKE_WORDS_STORAGE_KEY)
    const wakeWindow = clampWindowSeconds(
      localStorage.getItem(VOICE_WAKE_WINDOW_STORAGE_KEY),
      DEFAULT_WAKE_WINDOW_SECONDS,
    )
    const followUpWindow = clampWindowSeconds(
      localStorage.getItem(VOICE_FOLLOW_UP_WINDOW_STORAGE_KEY),
      DEFAULT_FOLLOW_UP_WINDOW_SECONDS,
    )
    return {
      enabled,
      wake_words: wordsRaw ? normalizeWakeWordsInput(wordsRaw) : fallback.wake_words,
      wake_window_seconds: wakeWindow,
      follow_up_window_seconds: followUpWindow,
    }
  } catch {
    return fallback
  }
}

function persistWakePolicyToStorage(policy: VoiceWakePolicy) {
  try {
    localStorage.setItem(VOICE_WAKE_ENABLED_STORAGE_KEY, policy.enabled ? 'true' : 'false')
    localStorage.setItem(VOICE_WAKE_WORDS_STORAGE_KEY, policy.wake_words.join(', '))
    localStorage.setItem(VOICE_WAKE_WINDOW_STORAGE_KEY, String(policy.wake_window_seconds))
    localStorage.setItem(VOICE_FOLLOW_UP_WINDOW_STORAGE_KEY, String(policy.follow_up_window_seconds))
  } catch {
    /* storage unavailable */
  }
}

export function useVoiceSession(tabId: () => string, pendingText: Ref<VoicePendingText | null> = ref(null)) {
  const wakePolicy = ref<VoiceWakePolicy>(readStoredWakePolicy())
  const view = ref<VoiceViewState>({
    ...initialVoiceState(),
    wakePolicy: { ...wakePolicy.value },
    wakeState: wakePolicy.value.enabled ? 'standby' : 'off',
  })
  const muted = ref(true)
  const microphoneStarting = ref(false)
  const microphoneError = ref<string | null>(null)
  const inputLevel = ref(0)
  const pushToTalkActive = ref(false)
  const soundEnabled = ref(false)
  const playing = ref(false)
  const connected = ref(false)
  const capabilities = ref<VoiceCapabilities | null>(null)
  const options = ref({ bargeIn: true })
  const bargeInNotice = ref<string | null>(null)
  // Last thing standby actually recognized, so an unmatched wake attempt is visible.
  const wakeHeard = ref<{ text: string; matched: boolean } | null>(null)
  const companionUpdating = ref(false)
  // Speaking voice, engine preference and speed; remembered per browser.
  const voices = ref<VoiceOption[]>([])
  const cpuVoices = ref<VoiceOption[]>([])
  const voice = ref<string>(readStoredVoice())
  const backendMode = ref<VoiceBackendMode>(readStoredBackend())
  const speechSpeed = ref<number>(readStoredSpeed())
  const acknowledgedCallId = ref<string | null>(null)
  const socket = shallowRef<WebSocket | null>(null)
  let context: AudioContext | null = null
  let stream: MediaStream | null = null
  let worklet: AudioWorkletNode | null = null
  let resampler: Pcm16Resampler | null = null
  let pendingAudioRate: number | null = null
  let pendingAudioId: number | null = null
  let ignoreAudio = false
  let playhead = 0
  let generation = 0
  let microphoneGeneration = 0
  let pushToTalkOwnedMic = false
  let supersededByPeer = false
  let cachedCapabilities: { tabId: string; status: VoiceCapabilities; expiresAt: number } | null = null
  let request: AbortController | null = null
  let connectionTimeout: ReturnType<typeof setTimeout> | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let keepaliveTimer: ReturnType<typeof setInterval> | null = null
  let connectionTabId: string | null = null
  const sources = new Set<AudioBufferSourceNode>()

  function control(message: object) {
    const ws = socket.value
    if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message))
  }

  // Playback goes through one gain node so sustained speech first ducks (180ms)
  // and then fully silences playback (420ms) to yield the floor immediately,
  // while brief clicks/coughs (<180ms) never dip playback volume.
  let output: GainNode | null = null
  let duckTimer: ReturnType<typeof setTimeout> | undefined
  let muteTimer: ReturnType<typeof setTimeout> | undefined
  let restoreTimer: ReturnType<typeof setTimeout> | undefined
  let bargeInNoticeTimer: ReturnType<typeof setTimeout> | undefined
  let wakeHeardTimer: ReturnType<typeof setTimeout> | undefined
  let isDucked = false

  function playbackOutput(ctx: AudioContext): GainNode {
    if (!output || output.context !== ctx) {
      output = ctx.createGain()
      output.connect(ctx.destination)
    }
    return output
  }

  function setPlaybackLevel(level: number) {
    clearTimeout(duckTimer)
    duckTimer = undefined
    clearTimeout(muteTimer)
    muteTimer = undefined
    clearTimeout(restoreTimer)
    restoreTimer = undefined
    isDucked = level < 1
    if (!output || output.context.state === 'closed') return
    const now = output.context.currentTime
    output.gain.cancelScheduledValues(now)
    output.gain.setTargetAtTime(level, now, 0.025)
  }

  function clearBargeInNotice() {
    clearTimeout(bargeInNoticeTimer)
    bargeInNoticeTimer = undefined
    bargeInNotice.value = null
    clearTimeout(wakeHeardTimer)
    wakeHeardTimer = undefined
    wakeHeard.value = null
  }

  function stopPlayback() {
    setPlaybackLevel(1)
    for (const source of sources) {
      source.onended = null
      try { source.stop() } catch { /* Already finished. */ }
      source.disconnect()
    }
    sources.clear()
    playing.value = false
    playhead = 0
    control({ type: 'playback', playing: false })
  }

  function stopMicrophone(cancelPending = true) {
    microphoneGeneration++
    microphoneStarting.value = false
    pushToTalkActive.value = false
    pushToTalkOwnedMic = false
    inputLevel.value = 0
    muted.value = true
    if (worklet) {
      worklet.port.onmessage = null
      worklet.port.close()
      worklet.disconnect()
    }
    worklet = null
    stream?.getTracks().forEach(track => track.stop())
    stream = null
    resampler = null
    control(cancelPending ? { type: 'mute', muted: true } : { type: 'mute', muted: true, cancel: false })
    view.value = {
      ...view.value,
      userSpeaking: false,
      wakeState: wakePolicy.value.enabled ? 'standby' : 'off',
    }
  }

  function releaseAudio() {
    if (releaseActiveAudio === releaseAudio) releaseActiveAudio = null
    stopMicrophone()
    disableSound()
    const closing = context
    context = null
    void closing?.close().catch(() => undefined)
  }

  function stop(rememberClosure = true) {
    const now = Date.now()
    for (const [id, deadline] of recentlyClosedConnections) {
      if (deadline <= now) recentlyClosedConnections.delete(id)
    }
    // Remember in-flight or connected sockets so rapid mode switches (e.g. Dot <-> Companion)
    // before `ready` arrives can still retry a transient 4009 teardown race.
    if (rememberClosure && connectionTabId && (connected.value || socket.value !== null || request !== null)) {
      recentlyClosedConnections.set(connectionTabId, now + 30000)
    }
    connectionTabId = null
    if (reconnectTimer) clearTimeout(reconnectTimer)
    reconnectTimer = null
    if (keepaliveTimer) clearInterval(keepaliveTimer)
    keepaliveTimer = null
    clearTimeout(duckTimer)
    duckTimer = undefined
    clearTimeout(restoreTimer)
    restoreTimer = undefined
    isDucked = false
    clearBargeInNotice()
    companionUpdating.value = false
    if (pendingText.value) pendingText.value = { ...pendingText.value, unconfirmed: true }
    generation++
    request?.abort()
    request = null
    if (connectionTimeout) clearTimeout(connectionTimeout)
    connectionTimeout = null
    releaseAudio()
    const ws = socket.value
    socket.value = null
    connected.value = false
    pendingAudioRate = null
    pendingAudioId = null
    ignoreAudio = false
    if (ws) {
      ws.onmessage = ws.onclose = ws.onerror = ws.onopen = null
      if (ws.readyState <= WebSocket.OPEN) ws.close(1000)
    }
    view.value = { ...view.value, status: 'off', userSpeaking: false }
  }

  function fail(message: string) {
    cachedCapabilities = null
    stop(false)
    view.value = { ...view.value, status: 'error', error: message }
  }

  async function enableSound() {
    if (!capabilities.value?.available) return false
    const run = generation
    if (releaseActiveAudio !== releaseAudio) releaseActiveAudio?.()
    releaseActiveAudio = releaseAudio
    try {
      const ownContext = context ?? new AudioContext()
      context = ownContext
      await ownContext.resume()
      if (run !== generation || context !== ownContext) return false
      if (ownContext.state !== 'running') throw new Error('Use Sound on to allow audio playback')
      soundEnabled.value = true
      control({ type: 'audio_output', enabled: true })
      return true
    } catch (error) {
      if (run === generation) microphoneError.value = error instanceof Error ? error.message : 'Audio playback unavailable'
      return false
    }
  }

  function disableSound() {
    soundEnabled.value = false
    stopPlayback()
    control({ type: 'audio_output', enabled: false })
  }

  function play(pcm: ArrayBuffer, sampleRate: number, audioId: number | null) {
    if (!context || !soundEnabled.value || context.state !== 'running' || ignoreAudio) return
    if (!Number.isFinite(sampleRate) || sampleRate < 8000 || sampleRate > 192000) return
    // A slow client must never accumulate minutes of stale speech.
    const duration = Math.floor(pcm.byteLength / 2) / sampleRate
    if (Math.max(context.currentTime, playhead) - context.currentTime + duration > MAX_PLAYBACK_SECONDS) {
      interrupt()
      microphoneError.value = 'Audio playback fell behind and was stopped. The reply is still available as text.'
      return
    }
    const samples = pcm16ToFloat32(pcm)
    if (!samples.length) return
    const buffer = context.createBuffer(1, samples.length, sampleRate)
    buffer.copyToChannel(samples, 0)
    const source = context.createBufferSource()
    source.buffer = buffer
    source.connect(playbackOutput(context))
    const startAt = Math.max(context.currentTime, playhead)
    const ownSocket = socket.value
    const ownGeneration = generation
    sources.add(source)
    source.onended = () => {
      if (!sources.delete(source)) return
      source.disconnect()
      if (audioId !== null && socket.value === ownSocket && generation === ownGeneration) control({ type: 'audio_played', id: audioId })
      if (!sources.size) {
        playing.value = false
        // A reply that ends while ducked must not leave the next one quiet.
        setPlaybackLevel(1)
        control({ type: 'playback', playing: false })
      }
    }
    source.start(startAt)
    playhead = startAt + buffer.duration
    if (!playing.value) control({ type: 'playback', playing: true })
    playing.value = true
  }

  function handleMessage(event: MessageEvent, deferFatal = false) {
    if (typeof event.data !== 'string') {
      if (pendingAudioRate !== null && event.data instanceof ArrayBuffer) play(event.data, pendingAudioRate, pendingAudioId)
      pendingAudioRate = null
      pendingAudioId = null
      return
    }
    let message: VoiceServerMessage
    try { message = JSON.parse(event.data) as VoiceServerMessage } catch { return }
    if (message.type === 'error' && message.fatal && message.code === 'superseded') {
      supersededByPeer = true
      if (connectionTabId) recentlyClosedConnections.delete(connectionTabId)
    }
    if (deferFatal && message.type === 'error' && message.fatal) {
      // Read the following close code before deciding whether teardown is retryable.
      view.value = { ...view.value, error: message.message }
      return
    }
    if (message.type === 'pong') return
    if (message.type === 'ready') {
      supersededByPeer = false
      if (connectionTabId) recentlyClosedConnections.delete(connectionTabId)
      if (connectionTimeout) clearTimeout(connectionTimeout)
      connectionTimeout = null
      connected.value = true
      if (keepaliveTimer) clearInterval(keepaliveTimer)
      keepaliveTimer = setInterval(() => {
        if (connected.value) control({ type: 'ping' })
      }, 25000)
      if (capabilities.value) {
        if (message.audio_available !== undefined) capabilities.value.available = message.audio_available
        if (message.companion_llm) capabilities.value.companion_llm = message.companion_llm
        if (message.llm) capabilities.value.llm = message.llm
        if (message.wake_policy) capabilities.value.wake_policy = message.wake_policy
      }
      if (message.wake_policy) {
        wakePolicy.value = {
          enabled: Boolean(message.wake_policy.enabled),
          wake_words: normalizeWakeWordsInput(message.wake_policy.wake_words),
          wake_window_seconds: clampWindowSeconds(message.wake_policy.wake_window_seconds, DEFAULT_WAKE_WINDOW_SECONDS),
          follow_up_window_seconds: clampWindowSeconds(message.wake_policy.follow_up_window_seconds, DEFAULT_FOLLOW_UP_WINDOW_SECONDS),
        }
        persistWakePolicyToStorage(wakePolicy.value)
      } else if (wakePolicy.value.enabled) {
        control({ type: 'wake_policy', ...wakePolicy.value })
      }
      if (!message.backends && capabilities.value?.backends) {
        view.value = { ...view.value, backends: capabilities.value.backends }
      }
      control({ type: 'mute', muted: muted.value })
      control({ type: 'audio_output', enabled: soundEnabled.value })
      voices.value = message.voices ?? []
      if (message.cpu_voices?.length) cpuVoices.value = message.cpu_voices
      const knownVoices = [...voices.value, ...cpuVoices.value]
      const activeBackends = message.backends ?? capabilities.value?.backends
      const gpuActive = backendMode.value === 'auto'
        && Boolean(activeBackends?.tts?.startsWith('service:') || activeBackends?.asr?.startsWith('service:'))
      if (knownVoices.length > 0 && !knownVoices.some(option => option.id === voice.value)) {
        voice.value = voices.value[0]?.id ?? 'default'
      } else if (gpuActive && voice.value === 'fairy_cpu') {
        const gpuFairy = voices.value.find(option => option.id.toLowerCase().includes('fairy'))
        if (gpuFairy) voice.value = gpuFairy.id
      }
      control({ type: 'voice', id: voice.value })
      if (backendMode.value !== 'auto') control({ type: 'backend', mode: backendMode.value })
      if (speechSpeed.value !== 1) control({ type: 'speed', speed: speechSpeed.value })
    }
    if (message.type === 'wake_state') {
      wakePolicy.value = {
        enabled: Boolean(message.enabled),
        wake_words: message.wake_words?.length ? normalizeWakeWordsInput(message.wake_words) : wakePolicy.value.wake_words,
        wake_window_seconds: clampWindowSeconds(message.wake_window_seconds, wakePolicy.value.wake_window_seconds),
        follow_up_window_seconds: clampWindowSeconds(message.follow_up_window_seconds, wakePolicy.value.follow_up_window_seconds),
      }
      persistWakePolicyToStorage(wakePolicy.value)
    }
    if (message.type === 'companion_llm') {
      companionUpdating.value = false
      cachedCapabilities = null
      if (capabilities.value) {
        capabilities.value = {
          ...capabilities.value,
          companion_llm: message.companion_llm,
          llm: message.llm ?? undefined,
        }
      }
    }
    if (message.type === 'error' && !message.fatal) {
      companionUpdating.value = false
    }
    if (message.type === 'delivery' && !message.error && ['queued', 'waiting', 'dispatching', 'accepted', 'completed'].includes(message.state) && message.call_id === pendingText.value?.callId) {
      acknowledgedCallId.value = message.call_id ?? null
      pendingText.value = null
    }
    if ((message.type === 'error' || (message.type === 'delivery' && (message.error || ['failed', 'cancelled'].includes(message.state)))) && message.call_id === pendingText.value?.callId) pendingText.value = null
    if (message.type === 'delivery' && message.state === 'uncertain' && message.call_id === pendingText.value?.callId && pendingText.value) pendingText.value = { ...pendingText.value, unconfirmed: true }
    if (message.type === 'audio') {
      pendingAudioRate = message.sample_rate
      pendingAudioId = typeof message.id === 'number' ? message.id : null
    }
    if (message.type === 'stop_audio') {
      pendingAudioRate = null
      pendingAudioId = null
      stopPlayback()
      // Ordered server ACK: its epoch fence excludes all pre-interrupt audio.
      // Later filler/delivery speech is valid even without a reply_start.
      ignoreAudio = false
    }
    if (message.type === 'vad') {
      const standbyBlocked = view.value.wakePolicy.enabled && view.value.wakeState === 'standby' && !pushToTalkActive.value
      if (message.speaking && options.value.bargeIn && playing.value && !standbyBlocked) {
        clearTimeout(restoreTimer)
        restoreTimer = undefined
        if (!isDucked && !duckTimer) {
          duckTimer = setTimeout(() => {
            duckTimer = undefined
            if (!options.value.bargeIn || !playing.value) return
            setPlaybackLevel(DUCKED_LEVEL)
            muteTimer = setTimeout(() => {
              muteTimer = undefined
              if (options.value.bargeIn && playing.value && view.value.userSpeaking) {
                setPlaybackLevel(BARGE_MUTED_LEVEL)
              }
            }, BARGE_MUTE_MS - DUCK_DEBOUNCE_MS)
          }, DUCK_DEBOUNCE_MS)
        } else if (isDucked && !muteTimer) {
          muteTimer = setTimeout(() => {
            muteTimer = undefined
            if (options.value.bargeIn && playing.value && view.value.userSpeaking) {
              setPlaybackLevel(BARGE_MUTED_LEVEL)
            }
          }, BARGE_MUTE_MS - DUCK_DEBOUNCE_MS)
        }
      } else if (!message.speaking) {
        // Brief click/cough (<180ms): cancel pending duck without ever dipping volume.
        if (duckTimer) {
          clearTimeout(duckTimer)
          duckTimer = undefined
        }
        if (muteTimer) {
          clearTimeout(muteTimer)
          muteTimer = undefined
        }
        if (isDucked) {
          clearTimeout(restoreTimer)
          restoreTimer = setTimeout(() => setPlaybackLevel(1), DUCK_RESTORE_MS)
        }
      }
    }
    if (message.type === 'wake_heard') {
      const heard = typeof message.text === 'string' ? message.text.trim() : ''
      if (heard) {
        clearTimeout(wakeHeardTimer)
        wakeHeard.value = { text: heard, matched: Boolean(message.matched) }
        wakeHeardTimer = setTimeout(() => {
          wakeHeard.value = null
          wakeHeardTimer = undefined
        }, WAKE_HEARD_NOTICE_MS)
      }
    }
    if (message.type === 'barge_in') {
      if (message.action === 'ignore') {
        setPlaybackLevel(1)
        // Standby rejections are expected events, not interruptions worth a notice.
        if (
          message.reason !== 'wake_word_standby' &&
          message.reason !== 'wake_word_unconfirmed' &&
          message.reason !== 'wake_word_ambient'
        ) {
          clearTimeout(bargeInNoticeTimer)
          bargeInNotice.value = 'Background noise ignored'
          bargeInNoticeTimer = setTimeout(() => {
            bargeInNotice.value = null
            bargeInNoticeTimer = undefined
          }, BARGE_IN_NOTICE_MS)
        }
      } else if (message.action === 'confirm') {
        setPlaybackLevel(1)
      }
    }
    if (message.type === 'input_candidate') setPlaybackLevel(1)
    view.value = reduceVoiceMessage(view.value, message)
    if (message.type === 'error' && message.fatal) fail(message.message)
  }

  async function start(mode: VoiceMode = 'direct') {
    stop()
    supersededByPeer = false
    const run = generation
    const id = tabId()
    connectionTabId = id
    view.value = {
      ...initialVoiceState(),
      mode,
      status: 'connecting',
      wakePolicy: { ...wakePolicy.value },
      wakeState: wakePolicy.value.enabled ? 'standby' : 'off',
    }
    microphoneError.value = null
    const abort = new AbortController()
    request = abort
    connectionTimeout = setTimeout(() => {
      if (run === generation) fail('Voice connection timed out. Retry to reconnect.')
    }, 30000)
    async function connect(selectedMode: VoiceMode) {
      if (run !== generation) return
      try {
        const response = await fetch(`/api/voice/tabs/${encodeURIComponent(id)}/ticket`, {
          method: 'POST', credentials: 'same-origin', signal: abort.signal,
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode: selectedMode }),
        })
        if (response.status === 401) throw new Error('Sign in to use voice mode')
        if (!response.ok) throw new Error(`Voice mode unavailable (${response.status})`)
        const body = await response.json() as { ticket?: string }
        if (!body.ticket) throw new Error('Voice mode unavailable')
        if (run !== generation) return
        const ws = new WebSocket(`${voiceSocketUrl(window.location, id)}?ticket=${encodeURIComponent(body.ticket)}`)
        ws.binaryType = 'arraybuffer'
        socket.value = ws
        connectionTabId = id
        const current = () => run === generation && socket.value === ws
        ws.onmessage = event => { if (current()) handleMessage(event, !connected.value) }
        ws.onerror = () => { if (current()) fail('Voice connection failed. Retry to reconnect.') }
        ws.onclose = event => {
          if (!current()) return
          if (event?.code === SUPERSEDED_CLOSE_CODE || supersededByPeer) {
            // Another window/session explicitly took over this Chat's voice connection;
            // never auto-retry to avoid ping-pong takeover loops.
            recentlyClosedConnections.delete(id)
            fail(view.value.error ?? 'Voice mode was opened in another window or session.')
            return
          }
          if (event?.code === 4009 && !connected.value && (recentlyClosedConnections.get(id) ?? 0) > Date.now()) {
            // Retry only our own recent teardown, with a fresh one-use ticket.
            // The original 30-second deadline and generation still own this attempt.
            socket.value = null
            view.value = { ...view.value, status: 'connecting', error: null }
            reconnectTimer = setTimeout(() => { reconnectTimer = null; void connect(selectedMode) }, 250)
            return
          }
          fail(pendingText.value
            ? 'Delivery unconfirmed; it may already have arrived. Check this Chat before resending.'
            : view.value.error ?? 'Voice connection closed. Retry to reconnect.')
        }
      } catch (error) {
        if (run === generation) fail(error instanceof Error ? error.message : 'Voice connection unavailable')
      }
    }
    try {
      let status: VoiceCapabilities
      if (cachedCapabilities && cachedCapabilities.tabId === id && cachedCapabilities.expiresAt > Date.now()) {
        status = { ...cachedCapabilities.status }
      } else {
        const statusResponse = await fetch(`/api/voice/status?tab_id=${encodeURIComponent(id)}`, { credentials: 'same-origin', signal: abort.signal })
        if (!statusResponse.ok) throw new Error(`Voice status unavailable (${statusResponse.status})`)
        status = await statusResponse.json() as VoiceCapabilities
        if (run !== generation) return
        cachedCapabilities = { tabId: id, status: { ...status }, expiresAt: Date.now() + CAPABILITIES_TTL_MS }
      }
      capabilities.value = status
      if (status.cpu_voices?.length) cpuVoices.value = status.cpu_voices
      if (status.wake_policy) {
        wakePolicy.value = {
          enabled: Boolean(status.wake_policy.enabled),
          wake_words: normalizeWakeWordsInput(status.wake_policy.wake_words),
          wake_window_seconds: clampWindowSeconds(status.wake_policy.wake_window_seconds, DEFAULT_WAKE_WINDOW_SECONDS),
          follow_up_window_seconds: clampWindowSeconds(status.wake_policy.follow_up_window_seconds, DEFAULT_FOLLOW_UP_WINDOW_SECONDS),
        }
        persistWakePolicyToStorage(wakePolicy.value)
      }
      const selectedMode = mode
      if (!status.modes.includes(selectedMode)) throw new Error('This conversation mode is unavailable')
      view.value = {
        ...view.value,
        mode: selectedMode,
        model: selectedMode === 'companion' ? (status.llm?.model ?? status.companion_llm?.resolved?.model ?? view.value.model) : null,
        companionLlm: status.companion_llm ?? view.value.companionLlm,
        backends: status.backends ?? view.value.backends,
        wakePolicy: { ...wakePolicy.value },
        wakeState: wakePolicy.value.enabled ? 'standby' : 'off',
      }
      await connect(selectedMode)
    } catch (error) {
      if (run === generation) fail(error instanceof Error ? error.message : 'Voice connection unavailable')
    }
  }

  async function setWakePolicy(input: UpdateWakePolicyInput): Promise<boolean> {
    cachedCapabilities = null
    const next: VoiceWakePolicy = {
      enabled: input.enabled !== undefined ? Boolean(input.enabled) : wakePolicy.value.enabled,
      wake_words: input.wake_words !== undefined
        ? normalizeWakeWordsInput(input.wake_words)
        : wakePolicy.value.wake_words,
      wake_window_seconds: input.wake_window_seconds !== undefined
        ? clampWindowSeconds(input.wake_window_seconds, wakePolicy.value.wake_window_seconds)
        : wakePolicy.value.wake_window_seconds,
      follow_up_window_seconds: input.follow_up_window_seconds !== undefined
        ? clampWindowSeconds(input.follow_up_window_seconds, wakePolicy.value.follow_up_window_seconds)
        : wakePolicy.value.follow_up_window_seconds,
    }
    wakePolicy.value = next
    persistWakePolicyToStorage(next)
    view.value = {
      ...view.value,
      wakePolicy: { ...next },
      wakeState: next.enabled ? (view.value.wakeState === 'off' ? 'standby' : view.value.wakeState) : 'off',
    }
    const ws = socket.value
    if (connected.value && ws?.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'wake_policy', ...next }))
      return true
    }
    try {
      const response = await fetch('/api/voice/wake-policy', {
        method: 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(next),
      })
      if (!response.ok) return false
      const body = await response.json().catch(() => ({})) as { wake_policy?: VoiceWakePolicy }
      if (body.wake_policy) {
        wakePolicy.value = {
          enabled: Boolean(body.wake_policy.enabled),
          wake_words: normalizeWakeWordsInput(body.wake_policy.wake_words),
          wake_window_seconds: clampWindowSeconds(body.wake_policy.wake_window_seconds, next.wake_window_seconds),
          follow_up_window_seconds: clampWindowSeconds(body.wake_policy.follow_up_window_seconds, next.follow_up_window_seconds),
        }
        persistWakePolicyToStorage(wakePolicy.value)
        view.value = {
          ...view.value,
          wakePolicy: { ...wakePolicy.value },
          wakeState: wakePolicy.value.enabled ? 'standby' : 'off',
        }
      }
      return true
    } catch {
      return false
    }
  }

  async function setCompanionLLM(input: UpdateCompanionLLMInput): Promise<boolean> {
    cachedCapabilities = null
    const payload = {
      source: input.source,
      preset: input.source === 'preset' ? (input.preset ?? null) : null,
      model: input.model?.trim() ? input.model.trim() : null,
      set_default: Boolean(input.setDefault),
      clear_tab_override: Boolean(input.clearTabOverride),
    }
    const ws = socket.value
    if (connected.value && ws?.readyState === WebSocket.OPEN) {
      companionUpdating.value = true
      ws.send(JSON.stringify({ type: 'companion_llm', ...payload }))
      return true
    }
    companionUpdating.value = true
    try {
      const response = await fetch('/api/voice/companion-llm', {
        method: 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tab_id: tabId(), ...payload }),
      })
      const body = await response.json().catch(() => ({})) as {
        detail?: string
        llm?: CompanionResolvedLLM | null
        companion_llm?: CompanionLLMState
      }
      if (!response.ok) {
        view.value = { ...view.value, error: body.detail || `Companion model update failed (${response.status})` }
        return false
      }
      if (body.companion_llm) {
        view.value = {
          ...view.value,
          model: body.llm?.model ?? body.companion_llm.resolved?.model ?? view.value.model,
          companionLlm: body.companion_llm,
          error: null,
        }
        if (capabilities.value) {
          capabilities.value = {
            ...capabilities.value,
            companion_llm: body.companion_llm,
            llm: body.llm ?? undefined,
          }
        }
      }
      if (view.value.status === 'error' && view.value.mode === 'companion') {
        await start('companion')
      }
      return true
    } catch (error) {
      view.value = { ...view.value, error: error instanceof Error ? error.message : 'Companion model update failed' }
      return false
    } finally {
      companionUpdating.value = false
    }
  }

  async function startMicrophone() {
    if (!connected.value || !muted.value || microphoneStarting.value || !capabilities.value?.available) return
    microphoneError.value = null
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      microphoneError.value = 'Microphone access needs HTTPS or localhost. Text chat remains available.'
      return
    }
    const run = generation
    const micRun = ++microphoneGeneration
    const current = () => run === generation && micRun === microphoneGeneration
    microphoneStarting.value = true
    let ownStream: MediaStream | null = null
    let ownWorklet: AudioWorkletNode | null = null
    try {
      // Unlock output within the click gesture, before requesting permission.
      const outputReady = enableSound()
      ownStream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      })
      if (!current()) return
      if (!await outputReady || !context) throw new Error('Audio context unavailable')
      const ownContext = context
      const moduleUrl = URL.createObjectURL(new Blob([CAPTURE_WORKLET], { type: 'application/javascript' }))
      try { await ownContext.audioWorklet.addModule(moduleUrl) } finally { URL.revokeObjectURL(moduleUrl) }
      if (!current()) return
      ownWorklet = new AudioWorkletNode(ownContext, 'voice-capture')
      ownContext.createMediaStreamSource(ownStream).connect(ownWorklet)
      // Keep the capture graph rendering; this processor emits silence.
      ownWorklet.connect(ownContext.destination)
      resampler = new Pcm16Resampler(ownContext.sampleRate)
      ownWorklet.port.onmessage = (event: MessageEvent<Float32Array>) => {
        const ws = socket.value
        if (!current() || !ws || ws.readyState !== WebSocket.OPEN || muted.value || !resampler) return
        if (!options.value.bargeIn && playing.value) {
          inputLevel.value = 0
          return
        }
        if (ws.bufferedAmount > MAX_BUFFERED_BYTES) {
          stopMicrophone()
          microphoneError.value = 'The connection is too slow for live audio. Microphone stopped; retry when it improves.'
          return
        }
        const data = event.data
        if (data.length) {
          let sumSq = 0
          for (let i = 0; i < data.length; i++) sumSq += data[i] * data[i]
          const next = Math.min(1, Math.sqrt(sumSq / data.length) * 6)
          const decayed = Math.max(next, inputLevel.value * 0.6)
          inputLevel.value = decayed < 0.01 ? 0 : Math.round(decayed * 1000) / 1000
        }
        const pcm = resampler.push(data)
        if (pcm.length) ws.send(pcm.buffer)
      }
      stream = ownStream
      worklet = ownWorklet
      ownStream = null
      ownWorklet = null
      muted.value = false
      control({ type: 'mute', muted: false })
    } catch (error) {
      if (current()) microphoneError.value = error instanceof DOMException && error.name === 'NotAllowedError'
        ? 'Microphone permission was denied. You can still type, or allow access and try again.'
        : error instanceof Error ? error.message : 'Microphone unavailable'
    } finally {
      ownWorklet?.port.close()
      ownWorklet?.disconnect()
      ownStream?.getTracks().forEach(track => track.stop())
      if (current()) microphoneStarting.value = false
    }
  }

  function sendText(text: string) {
    const ws = socket.value
    const trimmed = text.trim()
    if (!connected.value || !ws || ws.readyState !== WebSocket.OPEN || !trimmed || pendingText.value) return false
    if (ws.bufferedAmount > MAX_BUFFERED_BYTES) {
      view.value = { ...view.value, error: 'Connection busy. Your message has not been sent.' }
      return false
    }
    // Plain HTTP Hub pages allow text but do not expose randomUUID.
    const callId = typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `voice-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`
    pendingText.value = { callId, text: trimmed }
    ws.send(JSON.stringify({ type: 'text', text: trimmed, call_id: callId }))
    return true
  }

  function interrupt() {
    ignoreAudio = true
    pendingAudioRate = null
    pendingAudioId = null
    stopPlayback()
    control({ type: 'interrupt' })
  }

  function confirmCandidate() {
    if (view.value.candidate && sendText(view.value.candidate)) view.value = { ...view.value, candidate: null }
  }

  function dismissCandidate() { view.value = { ...view.value, candidate: null } }

  function takeCandidate(): string | null {
    const text = view.value.candidate
    if (text) view.value = { ...view.value, candidate: null }
    return text
  }

  async function beginPushToTalk() {
    if (!connected.value || !capabilities.value?.available || pushToTalkActive.value) return
    pushToTalkActive.value = true
    if (view.value.wakePolicy.enabled) {
      control({ type: 'ptt', active: true })
      if (view.value.wakeState === 'standby') {
        view.value = { ...view.value, wakeState: 'awake' }
      }
    }
    if (muted.value && !microphoneStarting.value) {
      pushToTalkOwnedMic = true
      await startMicrophone()
      if (!pushToTalkActive.value && pushToTalkOwnedMic) {
        pushToTalkOwnedMic = false
        stopMicrophone()
      }
    } else {
      pushToTalkOwnedMic = false
    }
  }

  function endPushToTalk() {
    if (!pushToTalkActive.value && muted.value && !microphoneStarting.value) return
    const shouldStopMic = pushToTalkOwnedMic
    const wasStarting = microphoneStarting.value
    pushToTalkActive.value = false
    pushToTalkOwnedMic = false
    control(view.value.wakePolicy.enabled ? { type: 'flush', bypass_wake: true } : { type: 'flush' })
    if (view.value.wakePolicy.enabled) {
      control({ type: 'ptt', active: false })
    }
    if (shouldStopMic && (!muted.value || wasStarting)) {
      stopMicrophone(wasStarting)
    }
  }

  onScopeDispose(() => {
    clearTimeout(duckTimer)
    clearTimeout(restoreTimer)
    clearBargeInNotice()
    stop()
  })
  function setVoice(id: string) {
    voice.value = id
    try { localStorage.setItem(VOICE_STORAGE_KEY, id) } catch { /* storage unavailable */ }
    control({ type: 'voice', id })
  }
  function setBackendMode(mode: VoiceBackendMode) {
    const normalized: VoiceBackendMode = mode === 'cpu' ? 'cpu' : 'auto'
    backendMode.value = normalized
    try { localStorage.setItem(VOICE_BACKEND_STORAGE_KEY, normalized) } catch { /* storage unavailable */ }
    control({ type: 'backend', mode: normalized })
  }
  function setSpeechSpeed(speed: number) {
    const normalized = ALLOWED_SPEEDS.includes(speed as (typeof ALLOWED_SPEEDS)[number]) ? speed : 1
    speechSpeed.value = normalized
    try { localStorage.setItem(VOICE_SPEED_STORAGE_KEY, String(normalized)) } catch { /* storage unavailable */ }
    control({ type: 'speed', speed: normalized })
  }

  return {
    voices, cpuVoices, voice, setVoice,
    backendMode, setBackendMode, speechSpeed, setSpeechSpeed,
    wakePolicy, setWakePolicy,
    inputLevel, pushToTalkActive, beginPushToTalk, endPushToTalk,
    bargeInNotice, wakeHeard, companionUpdating, setCompanionLLM,
    view, muted, microphoneStarting, microphoneError, soundEnabled, connected, capabilities,
    playing, options, pendingText, acknowledgedCallId, start, stop, startMicrophone, stopMicrophone,
    enableSound, disableSound, sendText, interrupt, confirmCandidate, dismissCandidate, takeCandidate,
  }
}
