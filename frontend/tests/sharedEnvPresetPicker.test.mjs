import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const read = path => readFileSync(new URL(path, import.meta.url), 'utf8')
const picker = read('../src/components/EnvPresetSelect.vue')
const agentFields = read('../src/components/AgentConfigFields.vue')
const taskDialog = read('../src/components/TaskCreateDialog.vue')
const taskFlow = read('../src/composables/useTaskCreateFlow.ts')

/*
 * Contract of the shared Environment Preset picker: one no-op option, an empty
 * selection that really clears the launch env, provider filtering on every
 * surface that still accepted a hand-written dropdown, and the Manage button
 * styling living with the button it styles.
 */

test('the shared picker offers exactly one "no preset" option', () => {
  // "none" is the built-in empty preset. When allowEmpty renders its own empty
  // option, the built-in must be filtered out or the dropdown shows two choices
  // that look different but behave identically.
  assert.match(picker, /!\(props\.allowEmpty && preset\.id === 'none'\)/)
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

test('task creation filters presets by provider and resets an incompatible pick', () => {
  assert.match(taskDialog, /:provider="form\.agent_type"/)
  assert.match(
    taskFlow,
    /watch\(\(\) => taskForm\.agent_type[\s\S]*?envPresetSupportsProvider\(\s*taskForm\.env_preset,\s*taskForm\.agent_type,?\s*\)[\s\S]*?taskForm\.env_preset = ''/,
  )
})

test('every remaining preset picker delegates to the shared component', () => {
  const surfaces = {
    AgentConfigFields: '../src/components/AgentConfigFields.vue',
    TaskCreateDialog: '../src/components/TaskCreateDialog.vue',
    SubagentSettingsDialog: '../src/components/SubagentSettingsDialog.vue',
    DotExecutionEditor: '../src/features/dot/DotExecutionEditor.vue',
    ScheduledTasksPanel: '../src/features/scheduled-tasks/ScheduledTasksPanel.vue',
  }
  for (const [name, file] of Object.entries(surfaces)) {
    const source = read(file)
    assert.ok(source.includes('EnvPresetSelect'), `${name} must use the shared preset picker`)
    assert.ok(source.includes(':provider='), `${name} must filter presets by provider`)
    assert.doesNotMatch(source, /v-for="preset in envPresets"/, `${name} must not hand-write the option list`)
    assert.doesNotMatch(source, /v-for="preset in envPresetOptions"/, `${name} must not hand-write the option list`)
  }
})
