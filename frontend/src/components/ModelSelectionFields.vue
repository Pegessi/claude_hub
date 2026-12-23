<template>
  <!--
    Single shared implementation of the full "execution model" field group:
    Provider + Model + Reasoning effort + Fast + Environment Preset.

    It is used by every configuration surface that stores the execution choice as
    discrete scalar fields (the Feishu `/ai` dialog and the Feishu Background
    Agent settings) instead of a launch-env text blob, so the five controls, their
    provider-dependent option lists, their disabled rules and their data-testids
    exist in exactly one place.

    The component is presentational: the caller owns model/effort normalisation
    (variant ids, default effort per provider) and passes the already-resolved
    option lists. `env_preset` filtering by provider is handled here through the
    shared EnvPresetSelect.

    Public interface (discrete v-models):
      v-model:provider     provider id
      v-model:model        logical model id ('' = provider/default model)
      v-model:effort       reasoning effort id ('' = provider default)
      v-model:fast         fast-mode flag (only rendered when supported)
      v-model:env-preset   env preset id ('' = no preset)
  -->
  <div
    :class="['msf', { 'msf--disabled': disabled }]"
    :data-testid="rootTestId"
  >
    <label class="msf-field">
      <span class="msf-label">Provider</span>
      <select
        :value="provider"
        class="msf-select"
        :disabled="disabled"
        aria-label="Provider"
        :data-testid="providerTestId"
        @change="emit('update:provider', ($event.target as HTMLSelectElement).value)"
      >
        <option
          v-for="item in providers"
          :key="item"
          :value="item"
        >{{ providerLabel(item) }}</option>
      </select>
    </label>

    <label class="msf-field">
      <span class="msf-label">Model</span>
      <select
        :value="selectedModel"
        class="msf-select"
        :disabled="disabled"
        aria-label="Model"
        :data-testid="modelTestId"
        @change="emit('update:model', ($event.target as HTMLSelectElement).value)"
      >
        <option value="">
          {{ emptyModelLabel }}
        </option>
        <option
          v-for="extra in modelExtraOptions"
          :key="`extra:${extra.id}`"
          :value="extra.id"
        >{{ extra.label }}</option>
        <option
          v-for="model in models"
          :key="model.id"
          :value="model.id"
        >{{ model.label || model.id }}</option>
      </select>
    </label>

    <label class="msf-field">
      <span class="msf-label">Thinking intensity</span>
      <select
        :value="effort"
        class="msf-select"
        :disabled="disabled || efforts.length === 0"
        aria-label="Thinking intensity"
        :data-testid="effortTestId"
        @change="emit('update:effort', ($event.target as HTMLSelectElement).value)"
      >
        <option value="">
          Provider default
        </option>
        <option
          v-for="item in efforts"
          :key="item"
          :value="item"
        >{{ effortLabelWithId(item) }}</option>
      </select>
    </label>

    <label
      v-if="supportsFast"
      class="msf-field msf-field--fast"
    >
      <span class="msf-label">Fast mode</span>
      <input
        type="checkbox"
        class="msf-checkbox"
        :checked="fast"
        :disabled="disabled"
        aria-label="Fast mode"
        :data-testid="fastTestId"
        @change="emit('update:fast', ($event.target as HTMLInputElement).checked)"
      >
    </label>

    <EnvPresetSelect
      class="msf-field msf-field--preset"
      :model-value="envPreset"
      :provider="provider"
      :disabled="disabled"
      :test-id="envPresetTestId"
      @update:model-value="onEnvPresetChange"
    />
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import EnvPresetSelect from '@/components/EnvPresetSelect.vue'
import { effortLabelWithId, providerLabel } from '@/utils/modelCatalog'

export interface ModelSelectionOption {
  id: string
  label?: string
}

const props = withDefaults(defineProps<{
  provider: string
  model: string
  effort: string
  fast?: boolean
  supportsFast?: boolean
  envPreset?: string
  providers?: string[]
  models?: ModelSelectionOption[]
  efforts?: string[]
  modelExtraOptions?: ModelSelectionOption[]
  emptyModelLabel?: string
  disabled?: boolean
  providerTestId?: string
  modelTestId?: string
  effortTestId?: string
  fastTestId?: string
  envPresetTestId?: string
  rootTestId?: string
}>(), {
  fast: false,
  supportsFast: false,
  envPreset: '',
  providers: () => [],
  models: () => [],
  efforts: () => [],
  modelExtraOptions: () => [],
  emptyModelLabel: 'Provider default',
  disabled: false,
  providerTestId: undefined,
  modelTestId: undefined,
  effortTestId: undefined,
  fastTestId: undefined,
  envPresetTestId: undefined,
  rootTestId: undefined,
})

const emit = defineEmits<{
  (e: 'update:provider', value: string): void
  (e: 'update:model', value: string): void
  (e: 'update:effort', value: string): void
  (e: 'update:fast', value: boolean): void
  (e: 'update:envPreset', value: string): void
}>()

/**
 * The stored model may be a provider variant id (e.g. `model_reasoning_high`)
 * while the dropdown lists logical ids. The caller passes `models` already
 * resolved to the logical id set, so an unmatched stored value keeps its own
 * "current" entry visible via `modelExtraOptions`; here we only avoid rendering
 * a blank selection.
 */
const selectedModel = computed(() => props.model)

function onEnvPresetChange(value: string) {
  emit('update:envPreset', value)
}
</script>

<style scoped>
.msf {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.7rem;
}

.msf--disabled {
  opacity: 0.6;
}

.msf-field {
  display: grid;
  gap: 0.3rem;
  min-width: 0;
}

.msf-label {
  color: var(--ch-color-text-muted);
  font-size: var(--ch-font-size-xs);
  font-weight: 600;
}

.msf-select {
  min-width: 0;
  width: 100%;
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

.msf-select:hover {
  border-color: var(--ch-color-border-hover);
}

.msf-select:focus,
.msf-select:focus-visible {
  outline: none;
  border-color: var(--ch-color-accent);
  box-shadow: 0 0 0 3px var(--ch-color-accent-ring);
}

.msf-field--fast {
  align-content: start;
}

.msf-checkbox {
  width: 16px;
  height: 16px;
  justify-self: start;
  accent-color: var(--ch-color-accent);
  cursor: pointer;
}

@media (max-width: 600px) {
  .msf {
    grid-template-columns: minmax(0, 1fr);
  }

  .msf-select {
    min-height: 44px;
  }
}
</style>
