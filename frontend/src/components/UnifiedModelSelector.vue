<template>
  <div
    ref="rootRef"
    :class="[
      'ums',
      `ums--${mode}`,
      { 'ums--compact': compact, 'ums--disabled': disabled, 'ums--open': open },
    ]"
    :data-testid="testId('root')"
  >
    <div
      v-if="mode === 'embedded' && label"
      class="ums__label-row"
    >
      <label
        class="ums__label"
        :for="triggerId"
      >{{ label }}</label>
      <span
        v-if="visibleQuotaBadge"
        :class="['ums__quota-pill', `ums__quota-pill--${visibleQuotaBadge.tone}`]"
        :title="visibleQuotaBadge.tooltip"
        :data-testid="testId('quota')"
      >
        {{ visibleQuotaBadge.label }}
      </span>
    </div>

    <div class="ums__control-wrap">
      <button
        :id="triggerId"
        ref="triggerRef"
        type="button"
        class="ums__trigger"
        role="combobox"
        :aria-expanded="open"
        :aria-controls="listboxId"
        aria-haspopup="listbox"
        :aria-label="label || 'Model'"
        :disabled="disabled"
        :data-testid="testId('trigger')"
        @click="toggleOpen"
        @keydown="onTriggerKeydown"
      >
        <span class="ums__trigger-main">
          <span
            class="ums__model-name"
            :class="{ 'ums__model-name--placeholder': !resolved.baseModelId }"
          >
            {{ displayModelLabel }}
          </span>
          <span
            v-if="resolved.isCustomModel"
            class="ums__chip ums__chip--custom"
          >Custom</span>
          <span
            v-if="resolved.effort"
            class="ums__chip ums__chip--effort"
            :data-testid="testId('effort-chip')"
          >
            {{ effortLabel(resolved.effort) }}
          </span>
          <span
            v-if="resolved.fast"
            class="ums__chip ums__chip--fast"
            :data-testid="testId('fast-chip')"
          >
            Fast
          </span>
          <span
            v-if="mode === 'inline' && visibleQuotaBadge"
            :class="['ums__quota-pill', `ums__quota-pill--${visibleQuotaBadge.tone}`]"
            :title="visibleQuotaBadge.tooltip"
            :data-testid="testId('quota')"
          >
            {{ visibleQuotaBadge.label }}
          </span>
        </span>
        <span class="ums__trigger-icons">
          <span
            v-if="hasExplicitSelection && !disabled"
            class="ums__clear"
            role="button"
            tabindex="-1"
            title="Reset to provider default"
            aria-label="Reset model to default"
            @click.stop="clearSelection"
          >×</span>
          <svg
            class="ums__chevron"
            :class="{ 'ums__chevron--open': open }"
            viewBox="0 0 16 16"
            width="13"
            height="13"
            aria-hidden="true"
          >
            <path
              fill="currentColor"
              d="M4.2 6.2 8 10l3.8-3.8-.9-.9L8 8.2 5.1 5.3z"
            />
          </svg>
        </span>
      </button>

      <!-- Popover panel -->
      <div
        v-if="open"
        class="ums__popover"
        role="dialog"
        :aria-label="`${providerEntry.label} model picker`"
        :data-testid="testId('popover')"
        @keydown.esc.stop.prevent="closeAndRestoreFocus"
      >
        <div class="ums__search-bar">
          <input
            ref="searchInputRef"
            v-model="searchQuery"
            type="text"
            class="ums__search-input"
            :placeholder="allowCustom ? 'Search models or enter custom ID…' : 'Search models…'"
            aria-label="Search models"
            :data-testid="testId('search')"
            @keydown="onSearchKeydown"
          >
          <button
            v-if="!providersOverride"
            type="button"
            class="ums__icon-btn"
            :disabled="catalogLoading"
            title="Refresh live catalog"
            aria-label="Refresh live model catalog"
            @click="refreshCatalog"
          >
            <span
              class="ums__refresh-glyph"
              :class="{ 'ums__refresh-glyph--spin': catalogLoading }"
              aria-hidden="true"
            >↻</span>
          </button>
        </div>

        <div
          v-if="catalogError && !providersOverride"
          class="ums__alert"
          role="alert"
        >
          <span>{{ catalogError }}</span>
          <button
            type="button"
            class="ums__retry-btn"
            @click="refreshCatalog"
          >
            Retry
          </button>
        </div>

        <div
          v-if="catalogLoading && modelOptions.length === 0"
          class="ums__status"
          role="status"
        >
          Loading {{ providerEntry.label }} models…
        </div>

        <div
          :id="listboxId"
          ref="listboxRef"
          class="ums__list"
          role="listbox"
          :aria-label="`${providerEntry.label} models`"
        >
          <button
            v-for="(item, idx) in navigableRows"
            :key="item.key"
            type="button"
            role="option"
            :aria-selected="item.selected"
            :class="[
              'ums__option',
              {
                'ums__option--active': idx === activeIndex,
                'ums__option--selected': item.selected,
                'ums__option--custom': item.kind === 'custom',
              },
            ]"
            :data-testid="item.kind === 'custom' ? testId('custom-option') : undefined"
            @mouseenter="activeIndex = idx"
            @click="commitRow(item)"
          >
            <span
              class="ums__option-check"
              aria-hidden="true"
            >{{ item.selected ? '✓' : '' }}</span>
            <span class="ums__option-body">
              <span class="ums__option-title">
                <span>{{ item.label }}</span>
                <span class="ums__option-badges">
                  <span
                    v-if="item.supportsFast"
                    class="ums__option-fast-badge"
                  >Fast</span>
                  <span
                    v-if="item.defaultEffort"
                    class="ums__option-hint"
                  >Default: {{ effortLabel(item.defaultEffort) }}</span>
                </span>
              </span>
              <span
                v-if="item.subtitle"
                class="ums__option-sub"
              >{{ item.subtitle }}</span>
            </span>
          </button>

          <div
            v-if="navigableRows.length === 0"
            class="ums__empty"
          >
            No matching models.
          </div>
        </div>

        <!-- Reasoning effort column/bar inside popover -->
        <div
          v-if="popoverEfforts.length > 0"
          class="ums__popover-efforts"
        >
          <div class="ums__effort-header">
            <span class="ums__effort-title">Reasoning effort</span>
            <span
              v-if="resolved.defaultEffort"
              class="ums__effort-default"
            >
              Default: {{ effortLabel(resolved.defaultEffort) }}
            </span>
          </div>
          <div
            class="ums__effort-pills"
            role="radiogroup"
            aria-label="Reasoning effort"
          >
            <button
              type="button"
              role="radio"
              :aria-checked="!resolved.effort"
              :class="['ums__effort-pill', { 'ums__effort-pill--active': !resolved.effort }]"
              @click="selectEffort('')"
            >
              Default
            </button>
            <button
              v-for="eff in popoverEfforts"
              :key="eff.id"
              type="button"
              role="radio"
              :aria-checked="resolved.effort === eff.id"
              :class="['ums__effort-pill', { 'ums__effort-pill--active': resolved.effort === eff.id }]"
              @click="selectEffort(eff.id)"
            >
              {{ eff.label || effortLabel(eff.id) }}
            </button>
          </div>
        </div>

        <!-- Fast mode toggle inside popover when the selected model supports Fast -->
        <div
          v-if="resolved.supportsFast"
          class="ums__popover-fast"
          :data-testid="testId('popover-fast-section')"
        >
          <div class="ums__fast-row">
            <span class="ums__fast-title">Fast mode</span>
            <button
              type="button"
              role="switch"
              :aria-checked="resolved.fast"
              :class="['ums__fast-switch', { 'ums__fast-switch--active': resolved.fast }]"
              :data-testid="testId('popover-fast-toggle')"
              @click="toggleFast"
            >
              <span class="ums__fast-switch-thumb" />
              <span class="ums__fast-switch-label">{{ resolved.fast ? 'On' : 'Off' }}</span>
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Inline quick effort pills in embedded mode when efforts are valid for the chosen model -->
    <div
      v-if="mode === 'embedded' && inlineEfforts.length > 0"
      class="ums__inline-efforts"
      role="radiogroup"
      :aria-label="`${providerEntry.label} reasoning effort`"
      :data-testid="testId('effort-group')"
    >
      <span class="ums__inline-effort-label">Effort</span>
      <div class="ums__effort-pills">
        <button
          type="button"
          role="radio"
          :disabled="disabled"
          :aria-checked="!resolved.effort"
          :class="['ums__effort-pill', { 'ums__effort-pill--active': !resolved.effort }]"
          @click="selectEffort('')"
        >
          Default<template v-if="resolved.defaultEffort">
            ({{ effortLabel(resolved.defaultEffort) }})
          </template>
        </button>
        <button
          v-for="eff in inlineEfforts"
          :key="eff.id"
          type="button"
          role="radio"
          :disabled="disabled"
          :aria-checked="resolved.effort === eff.id"
          :class="['ums__effort-pill', { 'ums__effort-pill--active': resolved.effort === eff.id }]"
          @click="selectEffort(eff.id)"
        >
          {{ eff.label || effortLabel(eff.id) }}
        </button>
      </div>
    </div>

    <!-- Inline Fast mode toggle in embedded mode when the chosen model supports Fast -->
    <div
      v-if="mode === 'embedded' && resolved.supportsFast"
      class="ums__inline-fast"
      :data-testid="testId('fast-group')"
    >
      <span class="ums__inline-effort-label">Fast</span>
      <button
        type="button"
        role="switch"
        :disabled="disabled"
        :aria-checked="resolved.fast"
        :class="['ums__fast-pill', { 'ums__fast-pill--active': resolved.fast }]"
        :data-testid="testId('fast-toggle')"
        @click="toggleFast"
      >
        <span>{{ resolved.fast ? 'Fast On' : 'Fast Off' }}</span>
      </button>
    </div>

    <!-- Optional integrated env-preset picker -->
    <div
      v-if="showEnvPreset && mode === 'embedded'"
      class="ums__preset-field"
    >
      <label
        class="ums__label"
        :for="`${uid}-preset`"
      >Environment Preset</label>
      <select
        :id="`${uid}-preset`"
        class="ums__preset-select"
        :value="envPreset"
        :disabled="disabled"
        :data-testid="testId('env-preset')"
        @change="emit('update:envPreset', ($event.target as HTMLSelectElement).value)"
      >
        <option value="">
          Default environment
        </option>
        <option
          v-for="preset in envPresets"
          :key="preset.id"
          :value="preset.id"
        >
          {{ preset.name }}
        </option>
      </select>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useLaunchEnvPresets } from '@/composables/useLaunchEnvPresets'
import { useModelCatalog } from '@/composables/useModelCatalog'
import type {
  ModelCatalogProviderId,
  ProviderCatalogEntry,
  StreamModelOption,
} from '@/types'
import {
  computeProviderQuotaBadge,
  defaultProviderCatalogEntry,
  effortLabel,
  filterModelOptions,
  isCatalogProvider,
  resolveModelSelection,
} from '@/utils/modelCatalog'

interface NavigableRow {
  key: string
  kind: 'default' | 'model' | 'custom'
  modelId: string
  label: string
  subtitle: string
  defaultEffort: string | null
  supportsFast: boolean
  selected: boolean
}

const props = withDefaults(defineProps<{
  provider: ModelCatalogProviderId | string
  modelValue: string
  effort?: string
  fast?: boolean
  mode?: 'inline' | 'embedded'
  label?: string
  placeholder?: string
  disabled?: boolean
  eager?: boolean
  providersOverride?: ProviderCatalogEntry[]
  quotaReservePercent?: number
  showQuota?: boolean
  showEnvPreset?: boolean
  envPreset?: string
  allowCustom?: boolean
  compact?: boolean
  testIdPrefix?: string
}>(), {
  effort: '',
  fast: false,
  mode: 'embedded',
  label: 'Model',
  placeholder: 'Provider default',
  disabled: false,
  eager: false,
  providersOverride: undefined,
  quotaReservePercent: undefined,
  showQuota: true,
  showEnvPreset: false,
  envPreset: '',
  allowCustom: true,
  compact: false,
  testIdPrefix: '',
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
  (e: 'update:effort', value: string): void
  (e: 'update:fast', value: boolean): void
  (e: 'update:envPreset', value: string): void
  (e: 'select', payload: { model: string; effort: string; fast: boolean; resolvedModel: string }): void
}>()

const catalog = useModelCatalog()
const { envPresets } = useLaunchEnvPresets()

const uid = `ums-${Math.random().toString(36).slice(2, 9)}`
const triggerId = `${uid}-trigger`
const listboxId = `${uid}-listbox`

const rootRef = ref<HTMLElement | null>(null)
const triggerRef = ref<HTMLButtonElement | null>(null)
const searchInputRef = ref<HTMLInputElement | null>(null)
const listboxRef = ref<HTMLElement | null>(null)

const open = ref(false)
const searchQuery = ref('')
const activeIndex = ref(0)

function testId(suffix: string): string | undefined {
  return props.testIdPrefix ? `${props.testIdPrefix}-${suffix}` : undefined
}

const normalizedProvider = computed<ModelCatalogProviderId>(() =>
  isCatalogProvider(props.provider) ? props.provider : 'codex',
)

const providerEntry = computed<ProviderCatalogEntry>(() => {
  if (props.providersOverride) {
    const found = props.providersOverride.find(item => item.provider === normalizedProvider.value)
    if (found) return found
  }
  return catalog.providerFor(normalizedProvider.value) ?? defaultProviderCatalogEntry(normalizedProvider.value)
})

const catalogLoading = computed(() => catalog.loading.value)
const catalogError = computed(() => catalog.error.value)

const modelOptions = computed<StreamModelOption[]>(() => providerEntry.value.model_options)

const resolved = computed(() =>
  resolveModelSelection(providerEntry.value, props.modelValue, props.effort, props.fast),
)

const quotaBadge = computed(() =>
  computeProviderQuotaBadge(
    providerEntry.value,
    props.quotaReservePercent ?? catalog.quotaReservePercent.value,
    resolved.value.resolvedModelId || resolved.value.baseModelId || null,
  ),
)

const visibleQuotaBadge = computed(() => {
  if (!props.showQuota) return null
  if (quotaBadge.value.state === 'unknown') return null
  return quotaBadge.value
})

const displayModelLabel = computed(() => {
  if (resolved.value.option) return resolved.value.option.label || resolved.value.option.id
  if (resolved.value.baseModelId) return resolved.value.baseModelId
  return props.placeholder
})

const hasExplicitSelection = computed(() =>
  Boolean(resolved.value.baseModelId || resolved.value.effort || resolved.value.fast),
)

const filteredModels = computed(() =>
  filterModelOptions(modelOptions.value, searchQuery.value),
)

const navigableRows = computed<NavigableRow[]>(() => {
  const rows: NavigableRow[] = []
  const query = searchQuery.value.trim()

  if (!query || props.placeholder.toLowerCase().includes(query.toLowerCase()) || 'default'.includes(query.toLowerCase())) {
    rows.push({
      key: '__default__',
      kind: 'default',
      modelId: '',
      label: props.placeholder,
      subtitle: `Use ${providerEntry.value.label}'s configured default`,
      defaultEffort: null,
      supportsFast: false,
      selected: !resolved.value.baseModelId,
    })
  }

  for (const opt of filteredModels.value) {
    const subParts: string[] = []
    if (opt.label && opt.label !== opt.id) subParts.push(opt.id)
    if (opt.description) subParts.push(opt.description)
    rows.push({
      key: `model:${opt.id}`,
      kind: 'model',
      modelId: opt.id,
      label: opt.label || opt.id,
      subtitle: subParts.join(' · '),
      defaultEffort: opt.default_reasoning_effort ?? null,
      supportsFast: Boolean(opt.supports_fast),
      selected: resolved.value.baseModelId === opt.id,
    })
  }

  if (props.allowCustom && query) {
    const exactExists = modelOptions.value.some(
      opt => opt.id === query || opt.provider_model_id === query,
    )
    if (!exactExists) {
      rows.push({
        key: `custom:${query}`,
        kind: 'custom',
        modelId: query,
        label: `Use custom ID "${query}"`,
        subtitle: 'Custom model identifier',
        defaultEffort: null,
        supportsFast: false,
        selected: resolved.value.baseModelId === query,
      })
    }
  } else if (props.allowCustom && resolved.value.isCustomModel && resolved.value.baseModelId && !query) {
    rows.push({
      key: `saved-custom:${resolved.value.baseModelId}`,
      kind: 'custom',
      modelId: resolved.value.baseModelId,
      label: resolved.value.baseModelId,
      subtitle: 'Saved custom model ID',
      defaultEffort: null,
      supportsFast: false,
      selected: true,
    })
  }

  return rows
})

const popoverEfforts = computed(() => resolved.value.supportedEfforts)
const inlineEfforts = computed(() => {
  if (resolved.value.supportedEfforts.length === 0) return []
  // Show inline effort pills for env_key always, and for variant/suffix once a model is chosen
  if (providerEntry.value.effort_mode === 'env_key') return resolved.value.supportedEfforts
  return resolved.value.baseModelId ? resolved.value.supportedEfforts : []
})

watch(navigableRows, (rows) => {
  const selectedIdx = rows.findIndex(r => r.selected)
  activeIndex.value = selectedIdx >= 0 ? selectedIdx : 0
})

watch(() => props.provider, () => {
  searchQuery.value = ''
  if (open.value && !props.providersOverride) {
    void catalog.ensureLoaded()
  }
})

async function openPopover() {
  if (props.disabled) return
  open.value = true
  searchQuery.value = ''
  const selectedIdx = navigableRows.value.findIndex(r => r.selected)
  activeIndex.value = selectedIdx >= 0 ? selectedIdx : 0
  if (!props.providersOverride) {
    void catalog.ensureLoaded()
  }
  await nextTick()
  searchInputRef.value?.focus()
}

function closePopover() {
  open.value = false
  searchQuery.value = ''
}

function closeAndRestoreFocus() {
  closePopover()
  void nextTick(() => triggerRef.value?.focus())
}

function toggleOpen() {
  if (open.value) {
    closePopover()
  } else {
    void openPopover()
  }
}

function emitSelection(nextModel: string, nextEffort: string, nextFast = resolved.value.fast) {
  const next = resolveModelSelection(providerEntry.value, nextModel, nextEffort, nextFast)
  emit('update:modelValue', next.baseModelId)
  emit('update:effort', next.effort)
  emit('update:fast', next.fast)
  emit('select', {
    model: next.baseModelId,
    effort: next.effort,
    fast: next.fast,
    resolvedModel: next.resolvedModelId,
  })
}

function commitRow(row: NavigableRow) {
  // Keep compatible effort when switching models; clear incompatible effort
  const nextResolved = resolveModelSelection(providerEntry.value, row.modelId, props.effort, resolved.value.fast)
  let nextEffort = nextResolved.effort
  if (
    providerEntry.value.effort_mode === 'env_key' &&
    nextResolved.option &&
    nextEffort &&
    nextResolved.supportedEfforts.length > 0 &&
    !nextResolved.supportedEfforts.some(e => e.id === nextEffort)
  ) {
    nextEffort = ''
  }
  if (!row.modelId && providerEntry.value.effort_mode !== 'env_key') {
    nextEffort = ''
  }
  emitSelection(row.modelId, nextEffort, nextResolved.fast)
  closeAndRestoreFocus()
}

function selectEffort(effortId: string) {
  if (props.disabled) return
  emitSelection(resolved.value.baseModelId, effortId, resolved.value.fast)
}

function toggleFast() {
  if (props.disabled || !resolved.value.supportsFast) return
  emitSelection(resolved.value.baseModelId, resolved.value.effort, !resolved.value.fast)
}

function clearSelection() {
  if (props.disabled) return
  emitSelection('', '', false)
}

function refreshCatalog() {
  void catalog.refresh()
}

function onTriggerKeydown(event: KeyboardEvent) {
  if (props.disabled) return
  if (event.key === 'ArrowDown' || event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    void openPopover()
  } else if (event.key === 'Escape' && open.value) {
    event.preventDefault()
    closePopover()
  }
}

function scrollActiveIntoView() {
  void nextTick(() => {
    const list = listboxRef.value
    if (!list) return
    const items = list.querySelectorAll<HTMLElement>('[role="option"]')
    items[activeIndex.value]?.scrollIntoView({ block: 'nearest' })
  })
}

function onSearchKeydown(event: KeyboardEvent) {
  const count = navigableRows.value.length
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    if (count > 0) {
      activeIndex.value = (activeIndex.value + 1) % count
      scrollActiveIntoView()
    }
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    if (count > 0) {
      activeIndex.value = (activeIndex.value - 1 + count) % count
      scrollActiveIntoView()
    }
  } else if (event.key === 'Enter') {
    event.preventDefault()
    const row = navigableRows.value[activeIndex.value]
    if (row) commitRow(row)
  } else if (event.key === 'Escape') {
    event.preventDefault()
    closeAndRestoreFocus()
  }
}

function onDocumentMouseDown(event: MouseEvent) {
  if (!open.value) return
  if (rootRef.value && !rootRef.value.contains(event.target as Node)) {
    closePopover()
  }
}

onMounted(() => {
  document.addEventListener('mousedown', onDocumentMouseDown)
  if (props.eager && !props.providersOverride) {
    void catalog.ensureLoaded()
  }
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocumentMouseDown)
})
</script>

<style scoped>
.ums {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.ums--inline {
  display: inline-flex;
  position: relative;
}

.ums__label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.ums__label {
  color: var(--ch-color-text-muted);
  font-size: var(--ch-font-size-xs);
  font-weight: 600;
}

.ums__control-wrap {
  position: relative;
  min-width: 0;
}

.ums__trigger {
  width: 100%;
  box-sizing: border-box;
  min-height: 36px;
  padding: 6px 10px;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-md);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: var(--ch-font-size-sm);
  font-family: inherit;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  text-align: left;
  cursor: pointer;
  transition: border-color var(--ch-transition-fast, 120ms ease), background var(--ch-transition-fast, 120ms ease);
}

.ums--compact .ums__trigger,
.ums--inline .ums__trigger {
  min-height: 32px;
  padding: 4px 9px;
  font-size: var(--ch-font-size-xs);
}

.ums__trigger:hover:not(:disabled) {
  border-color: var(--ch-color-border-stronger, var(--ch-color-border-strong));
  background: var(--ch-color-surface-hover);
}

.ums__trigger:focus-visible {
  outline: none;
  border-color: var(--ch-color-accent);
  box-shadow: 0 0 0 2px var(--ch-color-accent-ring);
}

.ums__trigger:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.ums__trigger-main {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1 1 auto;
  overflow: hidden;
}

.ums__model-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.ums__model-name--placeholder {
  color: var(--ch-color-text-muted);
  font-weight: 400;
}

.ums__chip {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: var(--ch-radius-full, 999px);
  font-size: 11px;
  font-weight: 600;
  line-height: 1.4;
}

.ums__chip--effort {
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-accent-text, var(--ch-color-accent));
  border: 1px solid var(--ch-color-accent-border);
}

.ums__chip--custom {
  background: var(--ch-color-surface-sunken);
  color: var(--ch-color-text-muted);
  border: 1px solid var(--ch-color-border);
}

.ums__chip--fast {
  background: var(--ch-color-warning-bg, rgba(210, 153, 34, 0.16));
  color: var(--ch-color-warning-text, var(--ch-color-warning, #d29922));
  border: 1px solid var(--ch-color-warning-border, rgba(210, 153, 34, 0.4));
}

.ums__option-badges {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: 0 0 auto;
}

.ums__option-fast-badge {
  padding: 0 5px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.5;
  background: var(--ch-color-warning-bg, rgba(210, 153, 34, 0.14));
  color: var(--ch-color-warning-text, var(--ch-color-warning, #d29922));
  border: 1px solid var(--ch-color-warning-border, rgba(210, 153, 34, 0.35));
}

.ums__popover-fast {
  padding: 8px 10px;
  border-top: 1px solid var(--ch-color-border-muted, var(--ch-color-border));
  background: var(--ch-color-surface-sunken);
}

.ums__fast-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.ums__fast-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-muted);
}

.ums__fast-switch {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 8px 2px 4px;
  border: 1px solid var(--ch-color-border);
  border-radius: 999px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-size: 11px;
  font-weight: 600;
  font-family: inherit;
  cursor: pointer;
}

.ums__fast-switch--active {
  background: var(--ch-color-accent-soft);
  border-color: var(--ch-color-accent-border);
  color: var(--ch-color-accent-text, var(--ch-color-accent));
}

.ums__fast-switch-thumb {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: currentColor;
  opacity: 0.75;
}

.ums__inline-fast {
  display: flex;
  align-items: center;
  gap: 6px;
}

.ums__fast-pill {
  padding: 3px 10px;
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-full, 999px);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-size: 11px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
}

.ums__fast-pill--active {
  background: var(--ch-color-warning-bg, rgba(210, 153, 34, 0.16));
  border-color: var(--ch-color-warning-border, rgba(210, 153, 34, 0.45));
  color: var(--ch-color-warning-text, var(--ch-color-warning, #d29922));
  font-weight: 600;
}

.ums__quota-pill {
  flex: 0 0 auto;
  padding: 1px 7px;
  border-radius: var(--ch-radius-full, 999px);
  font-size: 11px;
  font-weight: 600;
  line-height: 1.4;
  white-space: nowrap;
}

.ums__quota-pill--ok {
  background: var(--ch-color-success-bg);
  color: var(--ch-color-success-text, var(--ch-color-success));
  border: 1px solid var(--ch-color-success-border);
}

.ums__quota-pill--warn {
  background: var(--ch-color-warning-bg);
  color: var(--ch-color-warning-text, var(--ch-color-warning));
  border: 1px solid var(--ch-color-warning-border);
}

.ums__quota-pill--danger {
  background: var(--ch-color-danger-bg);
  color: var(--ch-color-danger-text, var(--ch-color-danger));
  border: 1px solid var(--ch-color-danger-border);
}

.ums__quota-pill--muted {
  background: var(--ch-color-surface-sunken);
  color: var(--ch-color-text-muted);
  border: 1px solid var(--ch-color-border);
}

.ums__trigger-icons {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex: 0 0 auto;
  color: var(--ch-color-text-muted);
}

.ums__clear {
  width: 18px;
  height: 18px;
  border-radius: var(--ch-radius-full, 999px);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 13px;
  line-height: 1;
  color: var(--ch-color-text-muted);
}

.ums__clear:hover {
  background: var(--ch-color-surface-sunken);
  color: var(--ch-color-text);
}

.ums__chevron {
  transition: transform 120ms ease;
}

.ums__chevron--open {
  transform: rotate(180deg);
}

.ums__popover {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  right: 0;
  min-width: 260px;
  max-width: 100%;
  box-sizing: border-box;
  z-index: 60;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-lg, 10px);
  background: var(--ch-color-surface-raised, var(--ch-color-surface));
  box-shadow: var(--ch-shadow-lg, 0 12px 32px rgba(0, 0, 0, 0.24));
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.ums__search-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px;
  border-bottom: 1px solid var(--ch-color-border-muted, var(--ch-color-border));
  background: var(--ch-color-surface-sunken);
}

.ums__search-input {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 30px;
  padding: 4px 8px;
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-sm, 6px);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: var(--ch-font-size-xs);
  font-family: inherit;
}

.ums__search-input:focus-visible {
  outline: none;
  border-color: var(--ch-color-accent);
  box-shadow: 0 0 0 2px var(--ch-color-accent-ring);
}

.ums__icon-btn {
  flex: 0 0 auto;
  width: 30px;
  height: 30px;
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-sm, 6px);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}

.ums__icon-btn:hover:not(:disabled) {
  color: var(--ch-color-text);
  background: var(--ch-color-surface-hover);
}

.ums__icon-btn:focus-visible {
  outline: none;
  box-shadow: 0 0 0 2px var(--ch-color-accent-ring);
}

.ums__refresh-glyph--spin {
  display: inline-block;
  animation: ums-spin 0.8s linear infinite;
}

@keyframes ums-spin {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}

.ums__alert {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 10px;
  font-size: var(--ch-font-size-xs);
  background: var(--ch-color-danger-bg);
  color: var(--ch-color-danger-text, var(--ch-color-danger));
  border-bottom: 1px solid var(--ch-color-danger-border);
}

.ums__retry-btn {
  border: 1px solid var(--ch-color-danger-border);
  border-radius: var(--ch-radius-sm, 6px);
  background: transparent;
  color: inherit;
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}

.ums__status,
.ums__empty {
  padding: 10px 12px;
  font-size: var(--ch-font-size-xs);
  color: var(--ch-color-text-muted);
}

.ums__list {
  max-height: 220px;
  overflow-y: auto;
  padding: 4px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.ums__option {
  width: 100%;
  border: 0;
  border-radius: var(--ch-radius-sm, 6px);
  background: transparent;
  color: var(--ch-color-text);
  padding: 6px 8px;
  display: flex;
  align-items: flex-start;
  gap: 8px;
  text-align: left;
  cursor: pointer;
  font-family: inherit;
}

.ums__option--active,
.ums__option:hover {
  background: var(--ch-color-surface-hover);
}

.ums__option--selected {
  background: var(--ch-color-accent-soft);
}

.ums__option:focus-visible {
  outline: none;
  box-shadow: 0 0 0 2px var(--ch-color-accent-ring);
}

.ums__option-check {
  width: 14px;
  flex: 0 0 14px;
  color: var(--ch-color-accent);
  font-weight: 700;
  font-size: 12px;
  line-height: 1.4;
}

.ums__option-body {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1 1 auto;
}

.ums__option-title {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 6px;
  font-size: var(--ch-font-size-xs);
  font-weight: 500;
  word-break: break-word;
}

.ums__option-hint {
  flex: 0 0 auto;
  font-size: 10px;
  color: var(--ch-color-text-subtle, var(--ch-color-text-muted));
  font-weight: 500;
}

.ums__option-sub {
  font-size: 11px;
  color: var(--ch-color-text-muted);
  word-break: break-word;
}

.ums__popover-efforts {
  padding: 8px 10px;
  border-top: 1px solid var(--ch-color-border-muted, var(--ch-color-border));
  background: var(--ch-color-surface-sunken);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.ums__effort-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.ums__effort-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-muted);
}

.ums__effort-default {
  font-size: 11px;
  color: var(--ch-color-text-subtle, var(--ch-color-text-muted));
}

.ums__inline-efforts {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.ums__inline-effort-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-muted);
}

.ums__effort-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.ums__effort-pill {
  padding: 3px 9px;
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-full, 999px);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-size: 11px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
  transition: background 120ms ease, border-color 120ms ease, color 120ms ease;
}

.ums__effort-pill:hover:not(:disabled) {
  background: var(--ch-color-surface-hover);
  color: var(--ch-color-text);
}

.ums__effort-pill--active {
  background: var(--ch-color-accent-strong);
  border-color: var(--ch-color-accent-strong);
  color: var(--ch-color-on-accent);
  font-weight: 600;
}

.ums__effort-pill:focus-visible {
  outline: none;
  box-shadow: 0 0 0 2px var(--ch-color-accent-ring);
}

.ums__effort-pill:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.ums__preset-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 2px;
}

.ums__preset-select {
  width: 100%;
  min-height: 34px;
  padding: 5px 8px;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-md);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: var(--ch-font-size-xs);
  font-family: inherit;
}

.ums__preset-select:focus-visible {
  outline: none;
  border-color: var(--ch-color-accent);
  box-shadow: 0 0 0 2px var(--ch-color-accent-ring);
}

@media (max-width: 768px) {
  .ums__trigger,
  .ums__preset-select {
    min-height: 44px;
    font-size: 16px;
  }

  .ums__effort-pill {
    min-height: 34px;
    padding: 5px 11px;
    font-size: 12px;
  }

  .ums__popover {
    min-width: 0;
  }
}
</style>
