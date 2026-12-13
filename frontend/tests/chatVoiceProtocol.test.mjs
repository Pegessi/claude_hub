import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/features/chat/voice/voiceProtocol.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
})
const voice = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)

test('voice socket URL follows page scheme and encodes the tab id', () => {
  assert.equal(
    voice.voiceSocketUrl({ protocol: 'https:', host: 'hub.example' }, 'a/b'),
    'wss://hub.example/api/voice/tabs/a%2Fb/ws',
  )
  assert.equal(
    voice.voiceSocketUrl({ protocol: 'http:', host: '[::1]:5173' }, 'tab'),
    'ws://[::1]:5173/api/voice/tabs/tab/ws',
  )
})

test('reducer merges streamed reply sentences and records relays', () => {
  let state = voice.initialVoiceState()
  for (const message of [
    { type: 'ready', sample_rate: 16000, llm: { model: 'fast' } },
    { type: 'state', state: 'listening' },
    { type: 'transcript', role: 'user', text: '进展如何' },
    { type: 'reply', text: '测试通过了。' },
    { type: 'reply', text: '要合并吗？' },
    { type: 'relay', ok: true, text: '合并到 main' },
    { type: 'relay', ok: false, text: '推送', error: 'backlog' },
    { type: 'worker', running: true },
  ]) state = voice.reduceVoiceMessage(state, message)
  assert.equal(state.model, 'fast')
  assert.equal(state.status, 'listening')
  assert.equal(state.workerRunning, true)
  assert.deepEqual(state.lines, [
    { role: 'user', text: '进展如何' },
    { role: 'assistant', text: '测试通过了。 要合并吗？' },
    { role: 'relay', ok: true, text: '合并到 main' },
    { role: 'relay', ok: false, text: '推送 (backlog)' },
  ])
  const failed = voice.reduceVoiceMessage(state, { type: 'error', message: 'boom', fatal: true })
  assert.equal(failed.status, 'error')
  assert.equal(voice.reduceVoiceMessage(state, { type: 'error', message: 'soft' }).status, 'listening')
})

test('reducer keeps a bounded transcript', () => {
  let state = voice.initialVoiceState()
  for (let i = 0; i < voice.MAX_VOICE_LINES + 5; i++) {
    state = voice.reduceVoiceMessage(state, { type: 'transcript', role: 'user', text: `t${i}` })
  }
  assert.equal(state.lines.length, voice.MAX_VOICE_LINES)
  assert.equal(state.lines[0].text, 't5')
})

test('resampler converts 48 kHz float chunks to 16 kHz PCM16 without drift', () => {
  const resampler = new voice.Pcm16Resampler(48000)
  let total = 0
  const chunk = new Float32Array(1000).fill(0.5)
  for (let i = 0; i < 48; i++) total += resampler.push(chunk).length
  assert.ok(Math.abs(total - 16000) <= 1, `expected ~16000 samples, got ${total}`)
  const out = new voice.Pcm16Resampler(44100).push(new Float32Array(4410).fill(-2))
  assert.ok(out.length >= 1599 && out.length <= 1600)
  assert.equal(out[0], -32768)
  assert.throws(() => new voice.Pcm16Resampler(8000))
})

test('PCM16 decoding round-trips little-endian samples', () => {
  const pcm = new Int16Array([0, 16384, -32768, 32767])
  const floats = voice.pcm16ToFloat32(pcm.buffer)
  assert.deepEqual(Array.from(floats).map(v => Math.round(v * 1000) / 1000), [0, 0.5, -1, 1])
})

test('restored history is bounded and replies remain separated by their originating turn', () => {
  let state = voice.reduceVoiceMessage(voice.initialVoiceState(), {
    type: 'history', lines: [{ role: 'assistant', text: 'Earlier decision' }],
  })
  for (const message of [
    { type: 'reply_start', turn_id: 'one' },
    { type: 'reply', text: 'First', turn_id: 'one' },
    { type: 'reply', text: 'continued', turn_id: 'one' },
    { type: 'reply_start', turn_id: 'two' },
    { type: 'reply', text: 'Second', turn_id: 'two' },
  ]) state = voice.reduceVoiceMessage(state, message)
  assert.deepEqual(state.lines.map(line => line.text), ['Earlier decision', 'First continued', 'Second'])
  state = voice.reduceVoiceMessage(state, { type: 'delivery', state: 'queued', text: 'work request' })
  assert.equal(state.lines.at(-1).text, 'queued: work request')
})


test('queued waiting explains its blocker and uncertain delivery never looks successful', () => {
  let state = voice.reduceVoiceMessage(voice.initialVoiceState(), { type: 'delivery', state: 'waiting', waiting_reason: 'Handle the active Goal', text: 'Please continue' })
  assert.match(state.lines.at(-1).text, /Handle the active Goal/)
  state = voice.reduceVoiceMessage(state, { type: 'delivery', state: 'uncertain', text: 'Please continue' })
  assert.equal(state.lines.at(-1).ok, false)
})

test('reducer tracks active ASR/TTS backends from ready and backends messages', () => {
  assert.equal(voice.VOICE_BACKEND_STORAGE_KEY, 'claude-hub.voice.backend')
  assert.equal(voice.VOICE_SPEED_STORAGE_KEY, 'claude-hub.voice.speed')
  let state = voice.initialVoiceState()
  assert.equal(state.backends, null)
  state = voice.reduceVoiceMessage(state, {
    type: 'ready',
    sample_rate: 16000,
    backends: { asr: 'service:funasr', tts: 'service:cosyvoice' },
  })
  assert.deepEqual(state.backends, { asr: 'service:funasr', tts: 'service:cosyvoice' })
  state = voice.reduceVoiceMessage(state, { type: 'ready', sample_rate: 16000 })
  assert.deepEqual(state.backends, { asr: 'service:funasr', tts: 'service:cosyvoice' })
  state = voice.reduceVoiceMessage(state, {
    type: 'backends',
    backends: { asr: 'cpu:sensevoice', tts: 'cpu:kokoro' },
  })
  assert.deepEqual(state.backends, { asr: 'cpu:sensevoice', tts: 'cpu:kokoro' })
})

test('companion provider helpers and reducer track live model switches and barge_in', () => {
  const providers = [
    {
      id: 'tab',
      source: 'tab',
      preset: null,
      label: 'This Chat',
      base_host: 'ark.cn-beijing.volces.com',
      default_model: 'ark/seed-evolving',
      suggested_models: [{ id: 'ark/seed-evolving', label: 'ark/seed-evolving' }],
    },
    {
      id: 'preset:custom-day1',
      source: 'preset',
      preset: 'custom-day1',
      label: 'day1',
      base_host: 'relay.example.invalid',
      default_model: 'ark/seed-evolving',
      suggested_models: [
        { id: 'model_api/fast-reasoning', label: 'fast-reasoning (Fast · ~280ms)' },
        { id: 'ark/seed-evolving', label: 'ark/seed-evolving' },
      ],
    },
  ]

  assert.equal(voice.shortCompanionModel('model_api/fast-reasoning'), 'fast-reasoning')
  assert.equal(voice.shortCompanionModel('deepseek-flash'), 'deepseek-flash')
  assert.equal(voice.companionProviderId({ source: 'preset', preset: 'day1' }, providers), 'preset:custom-day1')
  assert.equal(
    voice.companionSelectionsMatch(
      { source: 'preset', preset: 'custom-day1', model: 'model_api/fast-reasoning' },
      { source: 'preset', preset: 'day1', model: 'model_api/fast-reasoning' },
      providers,
    ),
    true,
  )
  assert.equal(
    voice.companionSelectionsMatch(
      { source: 'preset', preset: 'custom-day1', model: 'ark/seed-evolving' },
      { source: 'preset', preset: 'custom-day1', model: null },
      providers,
    ),
    true,
  )
  assert.equal(
    voice.companionSelectionsMatch(
      { source: 'preset', preset: 'custom-day1', model: 'openai/qwen3.8-27b' },
      { source: 'preset', preset: 'custom-day1', model: 'model_api/fast-reasoning' },
      providers,
    ),
    false,
  )

  let state = voice.initialVoiceState()
  state = voice.reduceVoiceMessage(state, {
    type: 'ready',
    sample_rate: 16000,
    mode: 'companion',
    llm: { model: 'ark/seed-evolving' },
    companion_llm: {
      selection: { source: 'default', preset: null, model: null },
      default_selection: null,
      scope: 'env',
      resolved: { protocol: 'anthropic', model: 'ark/seed-evolving', source: 'Chat launch env' },
      providers,
    },
  })
  assert.equal(state.model, 'ark/seed-evolving')
  assert.equal(state.companionLlm.scope, 'env')

  state = voice.reduceVoiceMessage(state, { type: 'error', message: 'bad model' })
  assert.equal(state.error, 'bad model')

  state = voice.reduceVoiceMessage(state, {
    type: 'companion_llm',
    llm: { protocol: 'anthropic', model: 'model_api/fast-reasoning', source: 'preset:custom-day1' },
    companion_llm: {
      selection: { source: 'preset', preset: 'custom-day1', model: 'model_api/fast-reasoning' },
      default_selection: { source: 'preset', preset: 'custom-day1', model: 'model_api/fast-reasoning' },
      scope: 'default',
      resolved: { protocol: 'anthropic', model: 'model_api/fast-reasoning', source: 'preset:custom-day1' },
      providers,
    },
  })
  assert.equal(state.model, 'model_api/fast-reasoning')
  assert.equal(state.companionLlm.scope, 'default')
  assert.equal(state.error, null)
  assert.equal(voice.reduceVoiceMessage(state, { type: 'barge_in', action: 'ignore', reason: 'noise' }), state)
})

test('groupVoiceRounds groups Q&A turns and preserves relay receipt state', () => {
  let state = voice.initialVoiceState()
  for (const msg of [
    { type: 'ready', sample_rate: 16000, mode: 'companion' },
    { type: 'history', lines: [{ role: 'assistant', text: 'Greeting' }] },
    { type: 'transcript', role: 'user', text: 'First question' },
    { type: 'delivery', state: 'accepted', text: 'First question' },
    { type: 'reply_start', turn_id: 't1' },
    { type: 'reply', text: 'First answer', turn_id: 't1' },
    { type: 'transcript', role: 'user', text: 'Part A' },
    { type: 'transcript', role: 'user', text: 'Part B' },
    { type: 'delivery', state: 'accepted', text: 'Part B' },
    { type: 'reply_start', turn_id: 't2' },
    { type: 'reply', text: 'Second answer', turn_id: 't2' },
    { type: 'relay', ok: true, state: 'queued', text: 'Inspect UI' },
  ]) {
    state = voice.reduceVoiceMessage(state, msg)
  }

  const rounds = voice.groupVoiceRounds(state.lines)
  assert.equal(rounds.length, 3)
  assert.deepEqual(rounds[0].lines.map(l => l.text), ['Greeting'])
  assert.deepEqual(rounds[1].lines.map(l => l.text), ['First question', 'First answer'])
  assert.deepEqual(rounds[2].lines, [
    { role: 'user', text: 'Part A' },
    { role: 'user', text: 'Part B' },
    { role: 'assistant', text: 'Second answer', turnId: 't2' },
    { role: 'relay', ok: true, state: 'queued', text: 'Inspect UI' },
  ])
})

test('wake-word policy normalization and reducer track standby, awake, and follow_up states', () => {
  assert.deepEqual(
    voice.normalizeWakeWordsInput('  Ted, Hey Ted , ted / Fairy ; 菲莉  '),
    ['Ted', 'Hey Ted', 'Fairy', '菲莉'],
  )
  assert.deepEqual(voice.normalizeWakeWordsInput('   '), ['Ted', 'Hey Ted', 'Fairy'])
  assert.equal(voice.voiceWakeStateLabel('standby'), 'Standby')
  assert.equal(voice.voiceWakeStateLabel('awake'), 'Awake')
  assert.equal(voice.voiceWakeStateLabel('follow_up'), 'Follow-up')
  assert.equal(voice.voiceWakeStateLabel('off'), 'Off')

  let state = voice.initialVoiceState()
  assert.equal(state.wakeState, 'off')
  assert.equal(state.wakePolicy.enabled, false)

  state = voice.reduceVoiceMessage(state, {
    type: 'ready',
    sample_rate: 16000,
    wake_policy: {
      enabled: true,
      wake_words: ['Ted', 'Fairy'],
      wake_window_seconds: 9,
      follow_up_window_seconds: 12,
    },
    wake_state: 'standby',
  })
  assert.equal(state.wakeState, 'standby')
  assert.equal(state.wakePolicy.enabled, true)
  assert.deepEqual(state.wakePolicy.wake_words, ['Ted', 'Fairy'])
  assert.equal(state.wakePolicy.wake_window_seconds, 9)
  assert.equal(state.wakePolicy.follow_up_window_seconds, 12)

  state = voice.reduceVoiceMessage(state, {
    type: 'wake_state',
    state: 'awake',
    enabled: true,
    matched_wake_word: 'Ted',
    reason: 'wake_word',
  })
  assert.equal(state.wakeState, 'awake')
  assert.equal(state.matchedWakeWord, 'Ted')

  state = voice.reduceVoiceMessage(state, {
    type: 'wake_state',
    state: 'follow_up',
    enabled: true,
    reason: 'reply_finished',
  })
  assert.equal(state.wakeState, 'follow_up')
  assert.equal(state.matchedWakeWord, 'Ted')

  state = voice.reduceVoiceMessage(state, {
    type: 'wake_state',
    state: 'standby',
    enabled: true,
    reason: 'timeout',
  })
  assert.equal(state.wakeState, 'standby')
  assert.equal(state.matchedWakeWord, null)
})

test('standby diagnostics (wake_heard) never disturb the wake state machine', () => {
  let state = voice.initialVoiceState()
  state = voice.reduceVoiceMessage(state, {
    type: 'wake_state',
    state: 'standby',
    enabled: true,
    wake_words: ['Ted', 'Fairy'],
  })
  const before = state
  state = voice.reduceVoiceMessage(state, {
    type: 'wake_heard',
    text: '今天中午吃什么',
    matched: false,
    source: 'asr',
    reason: 'wake_word_standby',
  })
  assert.equal(state, before, 'diagnostics are display-only and must not mutate view state')
  assert.equal(state.wakeState, 'standby')

  state = voice.reduceVoiceMessage(state, {
    type: 'wake_heard',
    text: 'Fairy',
    matched: true,
    source: 'kws',
  })
  assert.equal(state.wakeState, 'standby')
  assert.equal(state.matchedWakeWord, null)

  // Keyword-spotter wakes carry reason=keyword and the matched word.
  state = voice.reduceVoiceMessage(state, {
    type: 'wake_state',
    state: 'awake',
    enabled: true,
    matched_wake_word: 'Fairy',
    reason: 'keyword',
    expires_in: 8,
  })
  assert.equal(state.wakeState, 'awake')
  assert.equal(state.matchedWakeWord, 'Fairy')
})
