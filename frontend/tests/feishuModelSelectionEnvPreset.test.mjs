import assert from 'node:assert/strict'
import test from 'node:test'
import {
  changeSelect,
  findByTestId,
  harness,
  mountRealtimeSettings,
  mountSettings,
  response,
  settleUi,
} from './feishuBotUiTestHarness.mjs'

/*
 * Coverage for the unified model-selection surface:
 *  - provider-scoped env-preset filtering (a claude-only preset never appears
 *    for, or survives a switch to, codex),
 *  - the env preset actually reaching the persisted PATCH body on both the
 *    Feishu `/ai` panel and the Background/Realtime agent panel.
 */

const capabilities = {
  providers: ['claude', 'codex', 'maso'],
  reasoning_efforts: ['low', 'medium', 'high'],
  provider_reasoning_efforts: { claude: [], codex: ['low', 'high'], maso: ['low', 'high'] },
  provider_models: {},
  provider_model_options: {
    claude: [{ id: 'example-code-model', label: 'Example code model', provider_model_id: 'example-code-model', supported_reasoning_efforts: [] }],
    codex: [{ id: 'gpt-5.4', label: 'GPT 5.4', provider_model_id: 'gpt-5.4' }],
    maso: [{ id: 'flash-model', label: 'Flash model', provider_model_id: 'flash-model' }],
  },
}

function aiStatus(config = {}) {
  return {
    config: {
      enabled: true,
      prefix: '/ai',
      owner_open_id: 'ou_owner_1',
      app_id: 'cli_app_1',
      provider: 'claude',
      model: 'example-code-model',
      reasoning_effort: '',
      env_preset: '',
      cwd: '',
      watch_chats: [],
      poll_interval_seconds: 15,
      max_active_chats: 10,
      max_context_messages: 20,
      ack_emoji: 'OnIt',
      done_emoji: 'DONE',
      footer: '> 🤖 AI 代答，仅供参考',
      reply_in_thread: true,
      send_interim_reply: false,
      ...config,
    },
    token_status: {
      has_token: true, open_id: 'ou_owner_1', user_name: 'Owner', app_id: 'cli_app_1',
      source: 'lark_cli', expires_at: 9999999999, token_expired: false,
      granted_scopes: [], required_send_scope: '', can_send_as_user: true,
      can_react_as_user: true, can_read_messages: true,
      missing_required_scopes: [], missing_recommended_scopes: [],
      auth_login_command: '', remediation_steps: [],
    },
    web_session_status: {},
    poller_status: { running: false },
    capabilities,
  }
}

/** Option ids offered by an env-preset select node. */
function optionValues(node) {
  assert.ok(node, 'expected an env-preset select node')
  return node.options.map(option => option.props?.value)
}

function presetTransport(h, state) {
  h.setTransport(async (url, init = {}) => {
    if (url === '/api/env-presets') {
      return response({ custom_presets: [], builtin_presets: [], hidden_builtin_ids: [] })
    }
    if (url === '/api/workspaces') return response([])
    if (url === '/api/feishu/bot/ai-command') {
      if ((init.method ?? 'GET') === 'GET') return response(state.status)
      state.patch = JSON.parse(init.body)
      state.status = aiStatus({ ...state.status.config, ...state.patch })
      return response(state.status)
    }
    assert.equal(url, '/api/feishu/bot/realtime-events')
    if ((init.method ?? 'GET') === 'GET') return response({ config: state.config })
    state.patch = JSON.parse(init.body)
    state.config = { ...state.config, ...state.patch }
    return response({ config: state.config })
  })
}

test('/ai panel offers provider-scoped env presets and persists the selection', async t => {
  const h = harness(t)
  const state = { status: aiStatus(), patch: null }
  presetTransport(h, state)
  const ui = await mountSettings(t, h)
  await ui.openAiCommand()
  await settleUi()

  // claude: the claude-endpoint preset is offered alongside the generic ones.
  const claudeOptions = optionValues(findByTestId(ui.$root, 'feishu-ai-env-preset-select'))
  assert.ok(claudeOptions.includes('volcengine-coding-plan'), 'claude should offer the ANTHROPIC preset')
  assert.ok(claudeOptions.includes('local-proxy-7890'), 'proxy presets are provider-agnostic')
  assert.ok(claudeOptions.includes(''), 'the empty option clears the preset')
  assert.ok(
    !claudeOptions.includes('none'),
    'the built-in "none" must not duplicate the empty option',
  )

  await changeSelect(findByTestId(ui.$root, 'feishu-ai-env-preset-select'), 'volcengine-coding-plan')
  assert.equal(ui.aiEdit.env_preset, 'volcengine-coding-plan')

  await ui.saveAiCommand()
  assert.equal(state.patch.env_preset, 'volcengine-coding-plan', 'the preset id must reach the PATCH body')
  assert.equal(state.patch.provider, 'claude')

  // Switching to codex drops the claude-only preset instead of persisting an unusable pair.
  await changeSelect(findByTestId(ui.$root, 'feishu-ai-provider-select'), 'codex')
  assert.equal(ui.aiEdit.env_preset, '')
  const codexOptions = optionValues(findByTestId(ui.$root, 'feishu-ai-env-preset-select'))
  assert.ok(!codexOptions.includes('volcengine-coding-plan'), 'codex must not offer the ANTHROPIC preset')
  assert.ok(codexOptions.includes('local-proxy-7890'))

  await ui.saveAiCommand()
  assert.equal(state.patch.env_preset, '')
  assert.equal(state.patch.provider, 'codex')
})

test('/ai panel keeps a provider-agnostic preset across a provider switch', async t => {
  const h = harness(t)
  const state = { status: aiStatus({ env_preset: 'local-proxy-7890' }), patch: null }
  presetTransport(h, state)
  const ui = await mountSettings(t, h)
  await ui.openAiCommand()
  await settleUi()

  assert.equal(ui.aiEdit.env_preset, 'local-proxy-7890')
  await changeSelect(findByTestId(ui.$root, 'feishu-ai-provider-select'), 'codex')
  assert.equal(ui.aiEdit.env_preset, 'local-proxy-7890', 'a proxy preset applies to every provider')
})

test('/ai panel normalizes a legacy payload so a later server value wins', async t => {
  const h = harness(t)
  const legacy = aiStatus()
  delete legacy.config.env_preset
  const state = { status: legacy, patch: null }
  presetTransport(h, state)
  const ui = await mountSettings(t, h)
  await ui.openAiCommand()
  await settleUi()

  // A payload written before the field existed must hydrate as a controlled empty
  // string, not undefined.
  assert.equal(ui.aiEdit.env_preset, '')

  // The snapshot from that payload must be normalized too: a reload that carries a
  // preset has to reach the untouched draft. With an undefined snapshot the
  // comparison reported a change and silently kept the stale empty selection, so
  // saving would have cleared a preset configured elsewhere.
  state.status = aiStatus({ ...state.status.config, env_preset: 'volcengine-coding-plan' })
  await ui.openAiCommand()
  await settleUi()
  assert.equal(ui.aiEdit.env_preset, 'volcengine-coding-plan')
})

test('background agent panel persists env_preset and validates it on provider switch', async t => {
  const h = harness(t)
  const state = {
    config: { enabled: true, provider: 'claude', model: '', reasoning_effort: '', workspace_id: '', env_preset: '' },
    patch: null,
  }
  presetTransport(h, state)
  const ui = await mountRealtimeSettings(t, h, capabilities)

  assert.equal(ui.draft.env_preset, '')
  assert.ok(findByTestId(ui.$root, 'feishu-realtime-env-preset'), 'the background agent must expose an env preset picker')

  ui.changeEnvPreset('volcengine-coding-plan')
  assert.equal(ui.draft.env_preset, 'volcengine-coding-plan')
  await ui.save()
  assert.equal(state.patch.env_preset, 'volcengine-coding-plan')
  assert.equal(state.patch.provider, 'claude')

  // claude-only preset + codex selection is incoherent, so it is reset locally.
  ui.changeProvider('codex')
  assert.equal(ui.draft.env_preset, '')
  await ui.save()
  assert.equal(state.patch.env_preset, '')
  assert.equal(state.patch.provider, 'codex')

  ui.changeEnvPreset('socks-proxy-1080')
  ui.changeProvider('maso')
  assert.equal(ui.draft.env_preset, 'socks-proxy-1080', 'a proxy preset survives any provider switch')
})
