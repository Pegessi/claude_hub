<template>
  <!--
    Single shared implementation of the "Environment Preset" dropdown.

    Every model/execution configuration surface (AgentConfigFields, UnifiedModelSelector,
    TaskCreateDialog, DotExecutionEditor, the Feishu /ai dialog and the Feishu
    Background Agent settings) renders THIS component instead of hand-writing
    its own <select>, so the option list, provider filtering, stale-value
    handling and the Manage entry point stay identical everywhere.

    Public interface:
      v-model            preset id ('' clears the selection)
    Props:
      provider           when set, only presets compatible with it are offered
      label              field label; hidden when empty
      hint               helper text under the control
      manageable         show the "Manage" button (opens EnvPresetManager)
      allowEmpty         offer a "no preset" option (default true)
  -->
  <div
    :class="['env-preset-select', { 'env-preset-select--disabled': disabled }]"
    :data-testid="rootTestId"
  >
    <label
      v-if="label"
      class="eps-label"
      :class="labelClass"
      :for="selectId"
    >{{ label }}</label>
    <div class="eps-row">
      <select
        :id="selectId"
        class="eps-select"
        :class="selectClass"
        :value="modelValue"
        :disabled="disabled"
        :aria-label="label || 'Environment preset'"
        :data-testid="testId"
        @change="onSelect(($event.target as HTMLSelectElement).value)"
      >
        <option
          v-if="allowEmpty"
          value=""
        >
          {{ emptyLabel }}
        </option>
        <option
          v-if="unavailableValue"
          :value="unavailableValue"
        >
          {{ unavailableValue }} (unavailable)
        </option>
        <option
          v-for="preset in visiblePresets"
          :key="preset.id"
          :value="preset.id"
        >
          {{ preset.name }}
        </option>
      </select>
      <button
        v-if="manageable"
        type="button"
        :class="manageButtonClass"
        :disabled="disabled"
        data-testid="env-preset-manage"
        @click="openManager"
      >
        Manage
      </button>
    </div>
    <p
      v-if="hint"
      class="eps-hint"
      :class="hintClass"
    >
      {{ hint }}
    </p>
    <EnvPresetManager
      v-if="manageable"
      :model-value="modelValue"
      :visible="managerOpen"
      @update:model-value="onSelect"
      @close="closeManager"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import EnvPresetManager from '@/components/EnvPresetManager.vue'
import {
  presetSupportsProvider,
  useLaunchEnvPresets,
} from '@/composables/useLaunchEnvPresets'

const props = withDefaults(defineProps<{
  modelValue: string
  provider?: string | null
  label?: string
  hint?: string
  disabled?: boolean
  manageable?: boolean
  allowEmpty?: boolean
  emptyLabel?: string
  selectClass?: string
  labelClass?: string
  hintClass?: string
  manageButtonClass?: string
  testId?: string
  rootTestId?: string
}>(), {
  provider: null,
  label: 'Environment Preset',
  hint: '',
  disabled: false,
  manageable: false,
  allowEmpty: true,
  emptyLabel: 'Default environment',
  selectClass: '',
  labelClass: '',
  hintClass: '',
  manageButtonClass: '',
  testId: 'env-preset-select',
  rootTestId: undefined,
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
  (e: 'change', value: string): void
}>()

const { envPresets } = useLaunchEnvPresets()

const uid = `eps-${Math.random().toString(36).slice(2, 9)}`
const selectId = `${uid}-select`
const managerOpen = ref(false)

const visiblePresets = computed(() =>
  envPresets.value.filter(preset => presetSupportsProvider(preset, props.provider)),
)

/**
 * A saved value that the provider filter (or a deleted preset) no longer
 * offers must stay visible, otherwise the dropdown would silently appear
 * empty while the configuration still holds that preset.
 */
const unavailableValue = computed(() => {
  const current = (props.modelValue || '').trim()
  if (!current || current === 'none') return ''
  if (visiblePresets.value.some(preset => preset.id === current)) return ''
  return current
})

function onSelect(value: string) {
  emit('update:modelValue', value)
  emit('change', value)
}

function openManager() {
  if (props.disabled) return
  managerOpen.value = true
}

function closeManager() {
  managerOpen.value = false
}
</script>

<style scoped>
.env-preset-select {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.env-preset-select--disabled {
  opacity: 0.6;
}

.eps-label {
  display: block;
  color: var(--ch-color-text-muted);
  font-size: var(--ch-font-size-sm);
  font-weight: 500;
}

.eps-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.eps-select {
  flex: 1 1 auto;
  min-width: 0;
  height: 36px;
  padding: 0 12px;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-md);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: var(--ch-font-size-md);
  font-family: var(--ch-font-sans);
  box-sizing: border-box;
  cursor: pointer;
  transition: border-color var(--ch-motion-fast), box-shadow var(--ch-motion-fast);
}

.eps-select:hover {
  border-color: var(--ch-color-border-hover);
}

.eps-select:focus,
.eps-select:focus-visible {
  outline: none;
  border-color: var(--ch-color-accent);
  box-shadow: 0 0 0 3px var(--ch-color-accent-ring);
}

@media (any-pointer: coarse) {
  .eps-select {
    font-size: max(var(--ch-font-size-md), var(--ch-editable-font-min, 16px));
  }
}

.eps-hint {
  margin: 0;
  color: var(--ch-color-text-muted);
  font-size: var(--ch-font-size-xs);
  line-height: 1.4;
}
</style>
