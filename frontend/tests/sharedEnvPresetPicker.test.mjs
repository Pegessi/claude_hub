import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const read = async path => readFile(new URL(path, import.meta.url), 'utf8')
const picker = await read('../src/components/EnvPresetSelect.vue')
const agentFields = await read('../src/components/AgentConfigFields.vue')
const taskDialog = await read('../src/components/TaskCreateDialog.vue')
const taskFlow = await read('../src/composables/useTaskCreateFlow.ts')
const dotEditor = await read('../src/features/dot/DotExecutionEditor.vue')
const scheduledPanel = await read('../src/features/scheduled-tasks/ScheduledTasksPanel.vue')
const scheduledFlow = await read('../src/features/scheduled-tasks/useScheduledTasksPanel.ts')
const launchPresets = await read('../src/composables/useLaunchEnvPresets.ts')

/*
 * Contract of the shared Environment Preset picker: one no-op option, an empty
 * selection that really clears the launch env, provider filtering with a reset on
 * every surface that lets the provider change, the accessible names browser
 * checks rely on, and the Manage button styling living with the button.
 */

/** Compile the preset guard so its rule is exercised, not just grepped. */
async function guardModule() {
  const source = await read('../src/utils/envPresetGuard.ts')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
  })
  const withDeps = outputText.replace(
    /from\s+['"]@\/composables\/useLaunchEnvPresets['"]/,
    `from ${JSON.stringify('data:text/javascript,' + encodeURIComponent(
      'export const envPresetSupportsProvider = () => true',
    ))}`,
  )
  return import(`data:text/javascript;base64,${Buffer.from(withDeps).toString('base64')}`)
}

test('the shared picker offers exactly one "no preset" option', () => {
  assert.match(picker, /!\(props\.allowEmpty && preset\.id === 'none'\)/)
})

test('a stored "none" preset displays as the empty option', () => {
  // "none" is the built-in no-preset id the backend accepts; rendering it while
  // the option list hides it would leave the control blank.
  assert.match(picker, /const selectValue = computed\([\s\S]{0,200}props\.modelValue === 'none'/)
  assert.match(picker, /:value="selectValue"/)
})

test('AgentConfigFields keeps one no-op option and clears the launch env on an empty pick', () => {
  assert.match(agentFields, /:allow-empty="false"/)
  assert.match(agentFields, /if \(!presetId\) \{[\s\S]*?emit\('update:envText', ''\)/)
  assert.match(agentFields, /:select-class="selectClass"/)
  assert.ok(agentFields.includes(':field-class="`acf-field ${fieldClass}`"'))
})

test('the Manage button styling lives with the button, not the parent', () => {
  assert.match(picker, /\.env-manage-button\.btn \{/)
  assert.match(picker, /\.env-manage-button \{/)
  assert.doesNotMatch(agentFields, /\.env-manage-button\.btn \{/)
})

test('the picker keeps a caller-provided accessible name', () => {
  assert.match(picker, /:aria-label="ariaLabel \|\| label \|\| 'Environment preset'"/)
  assert.ok(dotEditor.includes(':aria-label="\'Dot environment preset\'"'))
})

test('task creation and scheduled tasks reset an incompatible preset on a provider switch', () => {
  assert.match(taskDialog, /:provider="form\.agent_type"/)
  assert.match(scheduledPanel, /:provider="draft\.agent_type"/)
  for (const source of [taskFlow, scheduledFlow]) {
    assert.match(source, /resetIncompatibleEnvPreset\(/)
  }
  // The scheduled draft hydrates provider and preset together, so the reset must
  // be synchronous to avoid clobbering startCreate()/startEdit().
  assert.match(scheduledFlow, /watch\(\s*\(\) => draft\.agent_type[\s\S]*?flush: 'sync'[\s\S]*?\)/)
  // ...and it must be registered after the draft exists: reading draft.agent_type
  // eagerly inside a temporal dead zone throws during setup.
  assert.ok(
    scheduledFlow.indexOf('const draft = reactive({') < scheduledFlow.indexOf('() => draft.agent_type'),
    'the provider watcher must be registered after the draft declaration',
  )
})

test('the reset rule clears an incompatible preset and keeps a generic one', async () => {
  const { resetIncompatibleEnvPreset } = await guardModule()
  const claudeOnly = (id, provider) => !(id === 'volcengine-coding-plan' && provider !== 'claude')
  const draft = { agent_type: 'codex', env_preset: 'volcengine-coding-plan' }
  assert.equal(resetIncompatibleEnvPreset(draft, claudeOnly), true)
  assert.equal(draft.env_preset, '')

  const generic = { agent_type: 'codex', env_preset: 'local-proxy-7890' }
  assert.equal(resetIncompatibleEnvPreset(generic, () => true), false)
  assert.equal(generic.env_preset, 'local-proxy-7890')

  const empty = { agent_type: 'codex', env_preset: '' }
  assert.equal(resetIncompatibleEnvPreset(empty, () => false), false)

  // Real catalogue rule: ANTHROPIC-only presets are claude-only, proxies are not.
  assert.match(launchPresets, /const PROVIDER_ENV_NAMESPACES/)
})

test('every remaining preset picker delegates to the shared component', () => {
  const surfaces = {
    AgentConfigFields: '../src/components/AgentConfigFields.vue',
    TaskCreateDialog: '../src/components/TaskCreateDialog.vue',
    SubagentSettingsDialog: '../src/components/SubagentSettingsDialog.vue',
    DotExecutionEditor: '../src/features/dot/DotExecutionEditor.vue',
    ScheduledTasksPanel: '../src/features/scheduled-tasks/ScheduledTasksPanel.vue',
  }
  return (async () => {
    for (const [name, file] of Object.entries(surfaces)) {
      const source = await read(file)
      assert.ok(source.includes('EnvPresetSelect'), `${name} must use the shared preset picker`)
      assert.ok(source.includes(':provider='), `${name} must filter presets by provider`)
      assert.doesNotMatch(source, /v-for="preset in envPresets"/, `${name} must not hand-write the option list`)
      assert.doesNotMatch(source, /v-for="preset in envPresetOptions"/, `${name} must not hand-write the option list`)
    }
  })()
})
