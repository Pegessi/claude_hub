import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'
import { effectScope } from 'vue'

async function moduleUrl(path, replacements = []) {
  let source = await readFile(new URL(path, import.meta.url), 'utf8')
  for (const [from, to] of replacements) source = source.replace(from, to)
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 } })
  return `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
}
const protocol = await moduleUrl('../src/features/chat/voice/voiceProtocol.ts')
const sessionModule = await moduleUrl('../src/features/chat/voice/useVoiceSession.ts', [["'vue'", JSON.stringify(import.meta.resolve('vue'))], ["'./voiceProtocol'", JSON.stringify(protocol)]])
const { useVoiceSession } = await import(sessionModule)

let setupSequence = 0

function setup() {
  const requests = [], sockets = [], tracks = [], contexts = [], worklets = [], playbacks = []
  let permissionError = null, delayedPermission = null
  class FakeSocket {
    static OPEN = 1
    readyState = 1
    bufferedAmount = 0
    sent = []
    constructor(url) { this.url = url; sockets.push(this) }
    send(value) { this.sent.push(typeof value === 'string' ? JSON.parse(value) : value) }
    close() { this.readyState = 3 }
    emit(value) { this.onmessage?.({ data: typeof value === 'object' ? JSON.stringify(value) : value }) }
    ready() { this.emit({ type: 'ready', mode: 'companion', audio_available: true }); this.emit({ type: 'state', state: 'listening' }) }
  }
  class FakeContext {
    state = 'running'; sampleRate = 48000; currentTime = 0
    audioWorklet = { addModule: async () => {} }
    constructor() { contexts.push(this) }
    async resume() {}
    async close() { this.state = 'closed' }
    createMediaStreamSource() { return { connect() {} } }
    createBuffer(channels, length, rate) { return { duration: length / rate, copyToChannel() {} } }
    createBufferSource() {
      const source = { connect() {}, disconnect() {}, start(at) { this.startAt = at; playbacks.push(this) }, stop() { this.stopped = true } }
      return source
    }
    levels = []
    createGain() {
      const levels = this.levels
      return { context: this, connect() {}, gain: { cancelScheduledValues() {}, setTargetAtTime(level) { levels.push(level) } } }
    }
  }
  class FakeWorklet {
    port = { onmessage: null, close() {} }
    connect() {}
    disconnect() {}
    constructor() { worklets.push(this) }
  }
  const originals = Object.fromEntries(['fetch', 'WebSocket', 'AudioContext', 'AudioWorkletNode', 'window', 'navigator', 'localStorage'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]))
  const install = (key, value) => Object.defineProperty(globalThis, key, { value, writable: true, configurable: true })
  const storage = new Map()
  install('localStorage', {
    getItem: key => storage.has(key) ? storage.get(key) : null,
    setItem: (key, value) => { storage.set(key, String(value)) },
  })
  install('window', { isSecureContext: true, location: { protocol: 'http:', host: 'localhost:5292' } })
  install('WebSocket', FakeSocket); install('AudioContext', FakeContext); install('AudioWorkletNode', FakeWorklet)
  install('navigator', { mediaDevices: { getUserMedia: async () => {
    if (permissionError) throw permissionError
    if (delayedPermission) await delayedPermission
    const track = { stopped: false, stop() { this.stopped = true } }; tracks.push(track)
    return { getTracks: () => [track] }
  } } })
  install('fetch', async (url, init) => {
    requests.push({ url, init })
    return { ok: true, json: async () => url.includes('/status') ? { available: true, is_dot: false, modes: ['direct', 'companion'] } : { ticket: 'test-ticket' } }
  })
  let tab = `first-${++setupSequence}`
  const scope = effectScope()
  const session = scope.run(() => useVoiceSession(() => tab))
  return {
    session, requests, sockets, tracks, contexts, worklets, playbacks,
    audio(id, seconds = 1) {
      const ws = sockets.at(-1)
      ws.emit({ type: 'audio', sample_rate: 16000, id })
      ws.onmessage?.({ data: new Int16Array(16000 * seconds).buffer })
      return playbacks.at(-1)
    },
    finish(source) {
      contexts.at(-1).currentTime = source.startAt + source.buffer.duration
      source.onended?.()
    },
    anotherSession: () => scope.run(() => useVoiceSession(() => 'other')),

    tab: value => { tab = value },
    deny: () => { permissionError = new DOMException('denied', 'NotAllowedError') },
    delayPermission: promise => { delayedPermission = promise },
    async connect(mode = 'companion') { await session.start(mode); sockets.at(-1).ready() },
    cleanup() { scope.stop(); for (const [key, value] of Object.entries(originals)) { if (value) Object.defineProperty(globalThis, key, value); else delete globalThis[key] } },
  }
}

test('opening text mode never acquires a microphone; explicit stop releases hardware', async () => {
  const env = setup()
  try {
    await env.connect()
    assert.equal(env.tracks.length, 0)
    assert.equal(env.session.muted.value, true)
    assert.deepEqual(JSON.parse(env.requests[1].init.body), { mode: 'companion' })
    await env.session.startMicrophone()
    assert.equal(env.session.muted.value, false)
    env.session.stopMicrophone()
    assert.equal(env.tracks[0].stopped, true)
    assert.equal(env.session.connected.value, true)
    assert.ok(env.sockets[0].sent.some(message => message.type === 'mute' && message.muted))
  } finally { env.cleanup() }
})

test('denied microphone permission leaves text chat available and draft waits for receipt', async () => {
  const env = setup()
  try {
    await env.connect(); env.deny()
    await env.session.startMicrophone()
    assert.match(env.session.microphoneError.value, /permission was denied/)
    assert.equal(env.session.connected.value, true)
    assert.equal(env.session.sendText('Keep this decision'), true)
    assert.equal(env.session.sendText('duplicate'), false)
    const pending = env.session.pendingText.value
    env.sockets[0].emit({ type: 'transcript', role: 'user', text: pending.text, call_id: pending.callId })
    assert.notEqual(env.session.pendingText.value, null, 'transcript alone does not prove delivery')
    env.sockets[0].emit({ type: 'delivery', state: 'accepted', text: pending.text, call_id: pending.callId })
    assert.equal(env.session.pendingText.value, null)
  } finally { env.cleanup() }
})

test('switching Chat and late permission completion cannot attach the old microphone or socket', async () => {
  const env = setup()
  try {
    await env.connect()
    let resolvePermission
    env.delayPermission(new Promise(resolve => { resolvePermission = resolve }))
    const starting = env.session.startMicrophone()
    const oldMessage = env.sockets[0].onmessage
    env.session.stop(); env.tab('second'); await env.connect('direct')
    resolvePermission(); await starting
    assert.equal(env.tracks[0].stopped, true)
    assert.equal(env.session.muted.value, true)
    oldMessage({ data: JSON.stringify({ type: 'reply', text: 'stale reply' }) })
    assert.equal(env.session.view.value.lines.length, 0)
    assert.match(env.sockets[1].url, /second/)
  } finally { env.cleanup() }
})

test('socket close releases hardware and slow transports stop capture without closing text', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.startMicrophone()
    env.sockets[0].bufferedAmount = 200000
    env.worklets[0].port.onmessage({ data: new Float32Array(4096) })
    assert.equal(env.tracks[0].stopped, true)
    assert.equal(env.session.connected.value, true)
    env.sockets[0].bufferedAmount = 0
    await env.session.startMicrophone()
    env.sockets[0].onclose()
    assert.equal(env.tracks[1].stopped, true)
    assert.equal(env.contexts.at(-1).state, 'closed')
    assert.equal(env.session.view.value.status, 'error')
  } finally { env.cleanup() }
})


test('two simultaneously active panes transfer microphone ownership and keep text connections', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.startMicrophone()
    const second = env.anotherSession()
    await second.start('direct'); env.sockets.at(-1).ready()
    await second.startMicrophone()
    assert.equal(env.session.muted.value, true)
    assert.equal(env.session.soundEnabled.value, false)
    assert.equal(env.session.connected.value, true)
    assert.equal(second.muted.value, false)
    assert.equal(env.tracks.filter(track => !track.stopped).length, 1)
    second.stop()
    assert.equal(env.tracks.filter(track => !track.stopped).length, 0)
  } finally { env.cleanup() }
})

test('transcription followed by rejected delivery preserves the unacknowledged message', async () => {
  const env = setup()
  try {
    await env.connect()
    env.session.sendText('Keep the draft')
    const pending = env.session.pendingText.value
    env.sockets[0].emit({ type: 'transcript', role: 'user', text: pending.text, call_id: pending.callId })
    assert.ok(env.session.pendingText.value)
    env.sockets[0].emit({ type: 'delivery', state: 'failed', error: 'Queue unavailable', call_id: pending.callId })
    assert.equal(env.session.pendingText.value, null)
    assert.equal(env.session.acknowledgedCallId.value, null)
    assert.equal(env.session.view.value.lines.at(-1).ok, false)
  } finally { env.cleanup() }
})

test('a late status request after close cannot create a ticket or socket for a new Chat', async () => {
  const env = setup()
  try {
    const normalFetch = globalThis.fetch
    let releaseStatus
    const status = new Promise(resolve => { releaseStatus = resolve })
    globalThis.fetch = async (url, options) => url.includes('first') && url.includes('/status') ? status : normalFetch(url, options)
    const oldStart = env.session.start('companion')
    env.session.stop(); env.tab('second'); await env.connect('direct')
    releaseStatus({ ok: true, json: async () => ({ available: true, is_dot: false, modes: ['direct', 'companion'] }) })
    await oldStart
    assert.equal(env.sockets.length, 1)
    assert.match(env.sockets[0].url, /second/)
    assert.equal(env.requests.some(request => request.url.includes('first') && request.url.includes('ticket')), false)
  } finally { env.cleanup() }
})


test('plain HTTP can still send text when secure-context randomUUID is absent', async () => {
  const env = setup()
  const original = Object.getOwnPropertyDescriptor(crypto, 'randomUUID')
  Object.defineProperty(crypto, 'randomUUID', { value: undefined, configurable: true })
  try {
    await env.connect()
    window.isSecureContext = false
    assert.equal(env.session.sendText('Text without microphone'), true)
    assert.match(env.session.pendingText.value.callId, /^voice-/)
    await env.session.startMicrophone()
    assert.match(env.session.microphoneError.value, /HTTPS or localhost/)
    assert.equal(env.session.connected.value, true)
  } finally {
    if (original) Object.defineProperty(crypto, 'randomUUID', original)
    else delete crypto.randomUUID
    env.cleanup()
  }
})


test('interrupt drops audio before the server ACK and allows following ephemeral speech', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.enableSound()
    const audio = () => {
      env.sockets[0].emit({ type: 'audio', sample_rate: 16000 })
      env.sockets[0].onmessage({ data: new Int16Array(1600).buffer })
    }
    audio()
    assert.equal(env.playbacks.length, 1)
    env.session.interrupt()
    env.sockets[0].emit({ type: 'reply_start', turn_id: 'arrived-before-interrupt-ack' })
    audio()
    assert.equal(env.playbacks.length, 1, 'late pre-ACK audio must stay suppressed')
    env.sockets[0].emit({ type: 'stop_audio' })
    audio()
    assert.equal(env.playbacks.length, 2, 'valid filler/receipt after ACK does not need reply_start')
  } finally { env.cleanup() }
})

test('a recent local close retries 4009 with a fresh ticket and never replays the input', async () => {
  const env = setup()
  try {
    await env.connect()
    env.session.sendText('Unconfirmed input')
    await env.session.start('direct')
    const busy = env.sockets.at(-1)
    busy.emit({ type: 'error', fatal: true, message: 'Voice mode is already open for this Chat' })
    busy.onclose({ code: 4009 })
    await new Promise(resolve => setTimeout(resolve, 280))
    assert.equal(env.sockets.length, 3)
    env.sockets.at(-1).ready()
    assert.equal(env.session.connected.value, true)
    assert.equal(env.requests.filter(request => request.url.endsWith('/ticket')).length, 3)
    assert.equal(env.sockets.at(-1).sent.some(message => message.type === 'text'), false)
    assert.equal(env.session.pendingText.value.text, 'Unconfirmed input')
  } finally { env.cleanup() }
})

test('4009 from another session does not retry, and stopping an eligible retry cancels it', async () => {
  const env = setup()
  try {
    await env.session.start()
    env.sockets[0].emit({ type: 'error', fatal: true, message: 'Voice mode is already open for this Chat' })
    env.sockets[0].onclose({ code: 4009 })
    assert.equal(env.session.view.value.status, 'error')
    await new Promise(resolve => setTimeout(resolve, 280))
    assert.equal(env.sockets.length, 1)
    await env.connect()
    await env.session.start('direct')
    env.sockets.at(-1).onclose({ code: 4009 })
    env.session.stop()
    await new Promise(resolve => setTimeout(resolve, 280))
    assert.equal(env.sockets.length, 3)
    assert.equal(env.session.view.value.status, 'off')
  } finally { env.cleanup() }
})


test('audio completion is acknowledged exactly once, only after natural playback ends', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.enableSound()
    const source = env.audio(41)
    assert.equal(env.sockets[0].sent.some(message => message.type === 'audio_played'), false)
    assert.equal(env.session.playing.value, true)
    const ended = source.onended
    env.finish(source)
    assert.deepEqual(env.sockets[0].sent.filter(message => message.type === 'audio_played'), [{ type: 'audio_played', id: 41 }])
    assert.equal(env.session.playing.value, false)
    ended()
    assert.equal(env.sockets[0].sent.filter(message => message.type === 'audio_played').length, 1)
  } finally { env.cleanup() }
})

test('stopped speech never acknowledges completion even if its old ended callback fires', async () => {
  for (const stopping of ['interrupt', 'disableSound', 'server', 'stop']) {
    const env = setup()
    try {
      await env.connect(); await env.session.enableSound()
      const source = env.audio(42)
      const ended = source.onended
      if (stopping === 'server') env.sockets[0].emit({ type: 'stop_audio' })
      else env.session[stopping]()
      assert.equal(source.stopped, true, stopping)
      assert.equal(source.onended, null, stopping)
      ended()
      assert.equal(env.sockets[0].sent.some(message => message.type === 'audio_played'), false, stopping)
      assert.equal(env.session.playing.value, false, stopping)
    } finally { env.cleanup() }
  }
})

test('a callback from the previous connection cannot acknowledge or finish new playback', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.enableSound()
    const oldSource = env.audio(1)
    const oldEnded = oldSource.onended
    const oldSocket = env.sockets[0]
    await env.connect('direct'); await env.session.enableSound()
    const newSource = env.audio(1)
    oldEnded()
    assert.equal(env.sockets.some(ws => ws.sent.some(message => message.type === 'audio_played')), false)
    assert.equal(env.session.playing.value, true)
    env.finish(newSource)
    assert.equal(oldSocket.sent.some(message => message.type === 'audio_played'), false)
    assert.deepEqual(env.sockets[1].sent.filter(message => message.type === 'audio_played'), [{ type: 'audio_played', id: 1 }])
  } finally { env.cleanup() }
})

test('a 72-second response plays fully when each segment follows its completion acknowledgement', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.enableSound()
    for (let id = 1; id <= 12; id++) {
      const source = env.audio(id, 6)
      assert.equal(env.playbacks.length, id, `segment ${id} must begin`)
      assert.equal(env.sockets[0].sent.filter(message => message.type === 'audio_played').length, id - 1)
      env.finish(source)
      assert.deepEqual(env.sockets[0].sent.filter(message => message.type === 'audio_played').at(-1), { type: 'audio_played', id })
    }
    assert.equal(env.contexts[0].currentTime, 72)
    assert.equal(env.session.microphoneError.value, null)
    assert.equal(env.sockets[0].sent.some(message => message.type === 'interrupt'), false)
    assert.equal(env.playbacks.some(source => source.stopped), false)
  } finally { env.cleanup() }
})

test('raw voice activity debounces brief clicks, ducks sustained speech, and never submits an input candidate', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.enableSound()
    const source = env.audio(51)
    // A brief <180ms click/cough must never dip playback gain.
    env.sockets[0].emit({ type: 'vad', speaking: true })
    assert.deepEqual(env.contexts[0].levels, [])
    await new Promise(resolve => setTimeout(resolve, 40))
    env.sockets[0].emit({ type: 'vad', speaking: false })
    await new Promise(resolve => setTimeout(resolve, 180))
    assert.deepEqual(env.contexts[0].levels, [], 'brief noise burst must not duck playback')

    // Sustained speech (>=180ms) ducks playback instead of stopping it.
    env.sockets[0].emit({ type: 'vad', speaking: true })
    await new Promise(resolve => setTimeout(resolve, 200))
    assert.deepEqual(env.contexts[0].levels, [0.25])
    env.sockets[0].emit({ type: 'input_candidate', text: 'Something heard from the room' })
    assert.deepEqual(env.contexts[0].levels, [0.25, 1])
    env.sockets[0].emit({ type: 'vad', speaking: false })
    assert.equal(env.session.playing.value, true)
    assert.equal(source.stopped, undefined)
    assert.equal(env.session.view.value.candidate, 'Something heard from the room')
    assert.equal(env.sockets[0].sent.some(message => ['text', 'interrupt', 'audio_played'].includes(message.type)), false)
    env.finish(source)
    assert.deepEqual(env.sockets[0].sent.filter(message => message.type === 'audio_played'), [{ type: 'audio_played', id: 51 }])
  } finally { env.cleanup() }
})

test('a reply that ends while ducked restores full volume for the next reply', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.enableSound()
    const source = env.audio(61)
    env.sockets[0].emit({ type: 'vad', speaking: true })
    await new Promise(resolve => setTimeout(resolve, 200))
    assert.deepEqual(env.contexts[0].levels, [0.25])
    env.finish(source)
    assert.equal(env.session.playing.value, false)
    assert.equal(env.contexts[0].levels.at(-1), 1)
  } finally { env.cleanup() }
})

test('barge_in ignore cancels pending duck, restores playback gain immediately, and shows a transient notice', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.enableSound()
    env.audio(71)
    env.sockets[0].emit({ type: 'vad', speaking: true })
    await new Promise(resolve => setTimeout(resolve, 200))
    assert.deepEqual(env.contexts[0].levels, [0.25])
    env.sockets[0].emit({ type: 'barge_in', action: 'ignore', reason: 'noise' })
    assert.equal(env.contexts[0].levels.at(-1), 1)
    assert.equal(env.session.bargeInNotice.value, 'Background noise ignored')

    // Standby wake rejections explain themselves in the standby hint, so they do
    // not raise the interruption notice.
    env.session.bargeInNotice.value = null
    env.sockets[0].emit({ type: 'barge_in', action: 'ignore', reason: 'wake_word_unconfirmed' })
    assert.equal(env.session.bargeInNotice.value, null)
    env.sockets[0].emit({ type: 'barge_in', action: 'ignore', reason: 'wake_word_ambient' })
    assert.equal(env.session.bargeInNotice.value, null)
    env.sockets[0].emit({ type: 'barge_in', action: 'ignore', reason: 'echo' })
    assert.equal(env.session.bargeInNotice.value, 'Background noise ignored')

    // Also cancels a pending duckTimer before 180ms elapses.
    const countBefore = env.contexts[0].levels.length
    env.sockets[0].emit({ type: 'vad', speaking: true })
    env.sockets[0].emit({ type: 'barge_in', action: 'ignore', reason: 'echo' })
    await new Promise(resolve => setTimeout(resolve, 210))
    assert.equal(env.contexts[0].levels.slice(countBefore).includes(0.25), false)
  } finally { env.cleanup() }
})

test('sustained speech (>=420ms) fully silences playback to yield the floor and restores on ignore', async () => {
  const env = setup()
  try {
    await env.connect(); await env.session.enableSound()
    env.audio(81)
    env.sockets[0].emit({ type: 'vad', speaking: true })
    await new Promise(resolve => setTimeout(resolve, 210))
    assert.deepEqual(env.contexts[0].levels, [0.25])
    await new Promise(resolve => setTimeout(resolve, 250))
    assert.deepEqual(env.contexts[0].levels, [0.25, 0])
    env.sockets[0].emit({ type: 'barge_in', action: 'ignore', reason: 'side_talk' })
    assert.equal(env.contexts[0].levels.at(-1), 1)
  } finally { env.cleanup() }
})

test('setCompanionLLM switches model live over WebSocket and falls back to PUT when disconnected', async () => {
  const env = setup()
  try {
    const normalFetch = globalThis.fetch
    globalThis.fetch = async (url, init) => {
      if (url === '/api/voice/companion-llm') {
        env.requests.push({ url, init })
        const body = JSON.parse(init.body)
        return {
          ok: true,
          json: async () => ({
            llm: { protocol: 'openai', model: body.model, source: `preset:${body.preset}` },
            companion_llm: {
              selection: { source: body.source, preset: body.preset, model: body.model },
              default_selection: null,
              scope: 'tab',
              resolved: { protocol: 'openai', model: body.model, source: `preset:${body.preset}` },
              providers: [],
            },
          }),
        }
      }
      return normalFetch(url, init)
    }

    await env.connect('companion')
    const socket = env.sockets[0]
    const okLive = await env.session.setCompanionLLM({
      source: 'preset',
      preset: 'custom-day1',
      model: 'model_api/fast-reasoning',
      setDefault: true,
      clearTabOverride: true,
    })
    assert.equal(okLive, true)
    assert.deepEqual(socket.sent.at(-1), {
      type: 'companion_llm',
      source: 'preset',
      preset: 'custom-day1',
      model: 'model_api/fast-reasoning',
      set_default: true,
      clear_tab_override: true,
    })
    socket.emit({
      type: 'companion_llm',
      llm: { protocol: 'anthropic', model: 'model_api/fast-reasoning', source: 'preset:custom-day1' },
      companion_llm: {
        selection: { source: 'preset', preset: 'custom-day1', model: 'model_api/fast-reasoning' },
        default_selection: { source: 'preset', preset: 'custom-day1', model: 'model_api/fast-reasoning' },
        scope: 'default',
        resolved: { protocol: 'anthropic', model: 'model_api/fast-reasoning', source: 'preset:custom-day1' },
        providers: [],
      },
    })
    assert.equal(env.session.view.value.model, 'model_api/fast-reasoning')
    assert.equal(env.session.companionUpdating.value, false)

    // When stopped/disconnected, setCompanionLLM uses PUT /api/voice/companion-llm.
    env.session.stop()
    const okPut = await env.session.setCompanionLLM({
      source: 'preset',
      preset: 'custom-dpsk',
      model: 'deepseek-flash',
    })
    assert.equal(okPut, true)
    assert.equal(env.requests.some(r => r.url === '/api/voice/companion-llm' && r.init?.method === 'PUT'), true)
    assert.equal(env.session.view.value.model, 'deepseek-flash')
  } finally { env.cleanup() }
})

test('offered voices are listed, unknown stored voices fall back, and selection is sent', async () => {
  const env = setup()
  try {
    await env.session.start('direct')
    const socket = env.sockets.at(-1)
    socket.emit({ type: 'ready', mode: 'direct', audio_available: true, voices: [{ id: 'default', label: 'Serena' }, { id: 'fairy_d', label: 'D' }] })
    assert.deepEqual(env.session.voices.value.map(v => v.id), ['default', 'fairy_d'])
    assert.equal(env.session.voice.value, 'default')
    assert.deepEqual(socket.sent.filter(m => m.type === 'voice'), [{ type: 'voice', id: 'default' }])
    env.session.setVoice('fairy_d')
    assert.equal(env.session.voice.value, 'fairy_d')
    assert.deepEqual(socket.sent.filter(m => m.type === 'voice').at(-1), { type: 'voice', id: 'fairy_d' })
  } finally { env.cleanup() }
})

test('only confirming a candidate sends it; dismissing or a busy send keeps it out of the Chat', async () => {
  const env = setup()
  try {
    await env.connect()
    const socket = env.sockets[0]
    socket.emit({ type: 'input_candidate', text: 'Discard this background speech' })
    env.session.dismissCandidate()
    assert.equal(env.session.view.value.candidate, null)
    assert.equal(socket.sent.some(message => message.type === 'text'), false)
    socket.emit({ type: 'input_candidate', text: 'Please keep this decision' })
    socket.bufferedAmount = 200000
    env.session.confirmCandidate()
    assert.equal(env.session.view.value.candidate, 'Please keep this decision')
    assert.equal(socket.sent.some(message => message.type === 'text'), false)
    socket.bufferedAmount = 0
    env.session.confirmCandidate()
    env.session.confirmCandidate()
    const sent = socket.sent.filter(message => message.type === 'text')
    assert.equal(sent.length, 1)
    assert.equal(sent[0].text, 'Please keep this decision')
    assert.ok(sent[0].call_id)
    assert.equal(env.session.view.value.candidate, null)
    assert.equal(env.session.pendingText.value.text, sent[0].text)
  } finally { env.cleanup() }
})

test('backend mode and speech speed persist in localStorage and send control messages', async () => {
  const env = setup()
  try {
    await env.connect()
    const socket = env.sockets[0]
    assert.equal(env.session.backendMode.value, 'auto')
    assert.equal(env.session.speechSpeed.value, 1)
    assert.equal(socket.sent.some(m => m.type === 'backend' || m.type === 'speed'), false)

    env.session.setBackendMode('cpu')
    assert.equal(env.session.backendMode.value, 'cpu')
    assert.equal(globalThis.localStorage.getItem('claude-hub.voice.backend'), 'cpu')
    assert.deepEqual(socket.sent.filter(m => m.type === 'backend'), [{ type: 'backend', mode: 'cpu' }])

    env.session.setSpeechSpeed(1.15)
    assert.equal(env.session.speechSpeed.value, 1.15)
    assert.equal(globalThis.localStorage.getItem('claude-hub.voice.speed'), '1.15')
    assert.deepEqual(socket.sent.filter(m => m.type === 'speed'), [{ type: 'speed', speed: 1.15 }])

    const restored = env.anotherSession()
    await restored.start('direct')
    const secondSocket = env.sockets.at(-1)
    secondSocket.ready()
    assert.equal(restored.backendMode.value, 'cpu')
    assert.equal(restored.speechSpeed.value, 1.15)
    assert.deepEqual(secondSocket.sent.filter(m => m.type === 'backend'), [{ type: 'backend', mode: 'cpu' }])
    assert.deepEqual(secondSocket.sent.filter(m => m.type === 'speed'), [{ type: 'speed', speed: 1.15 }])
  } finally { env.cleanup() }
})

test('push-to-talk flushes utterance on release, restores mute when started from muted, and meters input level', async () => {
  const env = setup()
  try {
    await env.connect()
    const socket = env.sockets[0]
    assert.equal(env.session.muted.value, true)
    await env.session.beginPushToTalk()
    assert.equal(env.session.pushToTalkActive.value, true)
    assert.equal(env.session.muted.value, false)

    const samples = new Float32Array(1536).fill(0.2)
    env.worklets.at(-1).port.onmessage({ data: samples })
    assert.ok(env.session.inputLevel.value > 0.5)

    env.session.endPushToTalk()
    assert.equal(env.session.pushToTalkActive.value, false)
    assert.equal(env.session.muted.value, true)
    assert.equal(env.session.inputLevel.value, 0)
    assert.deepEqual(socket.sent.filter(m => m.type === 'flush'), [{ type: 'flush' }])
    assert.deepEqual(
      socket.sent.filter(m => m.type === 'mute').at(-1),
      { type: 'mute', muted: true, cancel: false },
      'push-to-talk release preserves flushed utterance generation',
    )

    await env.session.startMicrophone()
    assert.equal(env.session.muted.value, false)
    await env.session.beginPushToTalk()
    env.session.endPushToTalk()
    assert.equal(env.session.muted.value, false, 'already unmuted microphone remains open after push-to-talk flush')
    assert.equal(socket.sent.filter(m => m.type === 'flush').length, 2)
  } finally { env.cleanup() }
})

test('takeCandidate extracts and clears candidate for editing without sending, and mode switch reuses cached status', async () => {
  const env = setup()
  try {
    await env.connect('direct')
    const socket = env.sockets[0]
    socket.emit({ type: 'input_candidate', text: 'Draft to refine first' })
    assert.equal(env.session.view.value.candidate, 'Draft to refine first')
    assert.equal(env.session.takeCandidate(), 'Draft to refine first')
    assert.equal(env.session.view.value.candidate, null)
    assert.equal(socket.sent.some(m => m.type === 'text'), false)

    const statusCallsBefore = env.requests.filter(r => r.url.includes('/status')).length
    assert.equal(statusCallsBefore, 1)
    await env.connect('companion')
    const statusCallsAfter = env.requests.filter(r => r.url.includes('/status')).length
    assert.equal(statusCallsAfter, 1, 'same-tab mode switch reuses cached capabilities')
    assert.equal(env.requests.filter(r => r.url.endsWith('/ticket')).length, 2)
  } finally { env.cleanup() }
})

test('cpuVoices populate from ready/status and preserve stored CPU voice selection across reconnect', async () => {
  const env = setup()
  try {
    env.session.setVoice('kokoro_zh')
    await env.session.start('companion')
    const socket = env.sockets[0]
    socket.emit({
      type: 'ready',
      mode: 'companion',
      audio_available: true,
      voices: [{ id: 'default', label: 'Serena' }, { id: 'zzz_fairy', label: 'Fairy · S1-Ultra' }],
      cpu_voices: [
        { id: 'fairy_cpu', label: 'Fairy · Lite (CPU)' },
        { id: 'kokoro_zh', label: 'Kokoro · Xiaoxiao (CPU)' },
      ],
      backends: { asr: 'cpu', tts: 'cpu' },
    })
    socket.emit({ type: 'state', state: 'listening' })
    assert.equal(env.session.cpuVoices.value.length, 2)
    assert.equal(env.session.cpuVoices.value[0].id, 'fairy_cpu')
    assert.equal(env.session.voice.value, 'kokoro_zh', 'valid CPU voice id is kept instead of resetting to default')
    assert.deepEqual(socket.sent.filter(m => m.type === 'voice').at(-1), { type: 'voice', id: 'kokoro_zh' })
  } finally { env.cleanup() }
})

test('stored fairy_cpu voice automatically upgrades to GPU Fairy voice when auto engine connects to GPU service', async () => {
  const env = setup()
  try {
    env.session.setVoice('fairy_cpu')
    await env.session.start('direct')
    const socket = env.sockets[0]
    socket.emit({
      type: 'ready',
      mode: 'direct',
      audio_available: true,
      voices: [{ id: 'zzz_fairy', label: 'Fairy · S1-Ultra' }, { id: 'serena', label: 'Serena' }],
      cpu_voices: [
        { id: 'fairy_cpu', label: 'Fairy · Lite (CPU)' },
        { id: 'kokoro_zh', label: 'Kokoro · Xiaoxiao (CPU)' },
      ],
      backends: { asr: 'service:Qwen3-ASR-1.7B', tts: 'service:qwen3-tts-fairy' },
    })
    assert.equal(env.session.voice.value, 'zzz_fairy')
    assert.deepEqual(socket.sent.filter(m => m.type === 'voice').at(-1), { type: 'voice', id: 'zzz_fairy' })
  } finally { env.cleanup() }
})

test('Dot tab honors companion mode without forcing direct and populates companion LLM state', async () => {
  const env = setup()
  try {
    env.tab('dot')
    const normalFetch = globalThis.fetch
    globalThis.fetch = async (url, init) => {
      if (url.includes('/status')) {
        env.requests.push({ url, init })
        return {
          ok: true,
          json: async () => ({
            available: true,
            is_dot: true,
            modes: ['direct', 'companion'],
            llm: { protocol: 'anthropic', model: 'model_api/fast-reasoning', source: 'preset:custom-day1' },
            companion_llm: {
              selection: { source: 'preset', preset: 'custom-day1', model: 'model_api/fast-reasoning' },
              default_selection: { source: 'preset', preset: 'custom-day1', model: 'model_api/fast-reasoning' },
              scope: 'default',
              resolved: { protocol: 'anthropic', model: 'model_api/fast-reasoning', source: 'preset:custom-day1' },
              providers: [],
            },
          }),
        }
      }
      return normalFetch(url, init)
    }

    await env.session.start('companion')
    assert.equal(env.session.capabilities.value?.is_dot, true)
    assert.equal(env.session.view.value.mode, 'companion')
    assert.equal(env.session.view.value.model, 'model_api/fast-reasoning')
    assert.deepEqual(JSON.parse(env.requests.filter(r => r.url.endsWith('/ticket')).at(-1).init.body), { mode: 'companion' })
    const socket = env.sockets.at(-1)
    socket.ready()
    assert.equal(env.session.connected.value, true)
    assert.equal(env.session.view.value.mode, 'companion')

    await env.session.start('direct')
    assert.equal(env.session.view.value.mode, 'direct')
    assert.deepEqual(JSON.parse(env.requests.filter(r => r.url.endsWith('/ticket')).at(-1).init.body), { mode: 'direct' })
  } finally { env.cleanup() }
})

test('rapid mode switch before ready still retries a transient 4009 teardown race', async () => {
  const env = setup()
  try {
    await env.session.start('direct')
    assert.equal(env.session.connected.value, false)
    await env.session.start('companion')
    const secondSocket = env.sockets.at(-1)
    secondSocket.emit({ type: 'error', fatal: true, message: 'Voice mode is already open for this Chat' })
    secondSocket.onclose({ code: 4009 })
    assert.equal(env.session.view.value.status, 'connecting')
    await new Promise(resolve => setTimeout(resolve, 280))
    assert.equal(env.sockets.length, 3)
    env.sockets.at(-1).ready()
    assert.equal(env.session.connected.value, true)
    assert.equal(env.session.view.value.mode, 'companion')
  } finally { env.cleanup() }
})

test('superseded connection (4010 / code=superseded) releases audio and never auto-retries', async () => {
  const env = setup()
  try {
    await env.connect('companion')
    await env.session.startMicrophone()
    assert.equal(env.session.muted.value, false)
    const activeSocket = env.sockets.at(-1)
    activeSocket.emit({
      type: 'error',
      fatal: true,
      code: 'superseded',
      message: 'Voice mode was opened in another window or session.',
    })
    activeSocket.onclose?.({ code: 4010 })
    assert.equal(env.session.view.value.status, 'error')
    assert.match(env.session.view.value.error, /another window or session/)
    assert.equal(env.session.muted.value, true)
    assert.equal(env.tracks[0].stopped, true)
    await new Promise(resolve => setTimeout(resolve, 300))
    assert.equal(env.sockets.length, 1, 'evicted socket must never auto-reconnect')

    // Even during a pre-ready handshake with recentlyClosedConnections set, 4010 must not retry.
    await env.connect('companion')
    await env.session.start('direct')
    const preReadySocket = env.sockets.at(-1)
    preReadySocket.emit({
      type: 'error',
      fatal: true,
      code: 'superseded',
      message: 'Voice mode was opened in another window or session.',
    })
    preReadySocket.onclose?.({ code: 4010 })
    assert.equal(env.session.view.value.status, 'error')
    await new Promise(resolve => setTimeout(resolve, 300))
    assert.equal(env.sockets.length, 3, '4010 during handshake must never auto-retry')
  } finally { env.cleanup() }
})

test('wake-word mode persists policy, blocks VAD ducking in standby, and bypasses standby on push-to-talk', async () => {
  const env = setup()
  try {
    await env.connect('companion')
    await env.session.enableSound()
    await env.session.setWakePolicy({
      enabled: true,
      wake_words: ['Ted', 'Hey Ted', 'Fairy'],
      wake_window_seconds: 6,
      follow_up_window_seconds: 12,
    })
    assert.equal(env.session.view.value.wakePolicy.enabled, true)
    assert.equal(env.session.view.value.wakeState, 'standby')
    assert.ok(env.sockets[0].sent.some(m => m.type === 'wake_policy' && m.enabled === true))

    // While in Standby, raw VAD speaking must NOT duck playback volume.
    env.audio(91)
    env.sockets[0].emit({ type: 'vad', speaking: true })
    await new Promise(resolve => setTimeout(resolve, 220))
    assert.deepEqual(env.contexts[0].levels, [], 'standby ambient speech must not duck TTS playback')
    env.sockets[0].emit({ type: 'vad', speaking: false })

    // Server transitions to awake -> VAD speaking ducks playback normally.
    env.sockets[0].emit({ type: 'wake_state', state: 'awake', enabled: true, matched_wake_word: 'Ted' })
    assert.equal(env.session.view.value.wakeState, 'awake')
    env.sockets[0].emit({ type: 'vad', speaking: true })
    await new Promise(resolve => setTimeout(resolve, 220))
    assert.deepEqual(env.contexts[0].levels, [0.25])
    env.sockets[0].emit({ type: 'vad', speaking: false })

    // Return to standby, then use push-to-talk to bypass wake word.
    env.sockets[0].emit({ type: 'wake_state', state: 'standby', enabled: true, reason: 'timeout' })
    assert.equal(env.session.view.value.wakeState, 'standby')
    await env.session.beginPushToTalk()
    assert.equal(env.session.view.value.wakeState, 'awake')
    assert.ok(env.sockets[0].sent.some(m => m.type === 'ptt' && m.active === true))
    env.session.endPushToTalk()
    assert.ok(env.sockets[0].sent.some(m => m.type === 'flush' && m.bypass_wake === true))
    assert.ok(env.sockets[0].sent.some(m => m.type === 'ptt' && m.active === false))
  } finally { env.cleanup() }
})

test('standby shows what the wake pipeline heard and clears it after the notice window', async () => {
  const env = setup()
  try {
    await env.connect('companion')
    await env.session.setWakePolicy({ enabled: true, wake_words: ['Hey Ted', 'Fairy'] })
    assert.equal(env.session.wakeHeard.value, null)

    // Unmatched ambient speech surfaces the transcript so users can troubleshoot.
    env.sockets[0].emit({
      type: 'wake_heard',
      text: '今天中午吃什么',
      matched: false,
      source: 'asr',
      reason: 'wake_word_standby',
    })
    assert.deepEqual(env.session.wakeHeard.value, { text: '今天中午吃什么', matched: false })

    // A keyword match replaces the notice and does not change the wake state.
    env.sockets[0].emit({ type: 'wake_heard', text: 'Fairy', matched: true, source: 'kws' })
    assert.deepEqual(env.session.wakeHeard.value, { text: 'Fairy', matched: true })
    assert.equal(env.session.view.value.wakeState, 'standby')

    // Empty payloads are ignored instead of rendering an empty bubble.
    env.sockets[0].emit({ type: 'wake_heard', text: '   ', matched: false })
    assert.deepEqual(env.session.wakeHeard.value, { text: 'Fairy', matched: true })

    await new Promise(resolve => setTimeout(resolve, 4200))
    assert.equal(env.session.wakeHeard.value, null)

    // Stopping the session clears the diagnostic as well.
    env.sockets[0].emit({ type: 'wake_heard', text: 'Fairy', matched: true })
    await env.session.stop()
    assert.equal(env.session.wakeHeard.value, null)
  } finally { env.cleanup() }
})

test('keyword-spotter wake transitions arrive with reason=keyword and keep the awake window', async () => {
  const env = setup()
  try {
    await env.connect('companion')
    await env.session.setWakePolicy({ enabled: true, wake_words: ['Hey Ted', 'Fairy'] })
    env.sockets[0].emit({
      type: 'wake_state',
      state: 'awake',
      enabled: true,
      matched_wake_word: 'Fairy',
      reason: 'keyword',
      expires_in: 8,
    })
    assert.equal(env.session.view.value.wakeState, 'awake')
    assert.equal(env.session.view.value.matchedWakeWord, 'Fairy')
    env.sockets[0].emit({ type: 'wake_state', state: 'standby', enabled: true, reason: 'timeout' })
    assert.equal(env.session.view.value.wakeState, 'standby')
    assert.equal(env.session.view.value.matchedWakeWord, null)
  } finally { env.cleanup() }
})
