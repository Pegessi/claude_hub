<template>
  <Teleport to="body">
    <div
      class="goal-dialog-backdrop"
      @click.self="close"
    >
      <form
        ref="dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="subagent-settings-title"
        aria-describedby="subagent-settings-subtitle"
        tabindex="-1"
        class="goal-dialog dialog subagent-settings-dialog"
        @submit.prevent="save"
      >
        <header class="goal-dialog-head sa-head">
          <div class="sa-head-top">
            <span class="goal-dialog-eyebrow">Global Settings</span>
            <span
              v-if="loading"
              class="sa-head-pill"
            >Loading…</span>
          </div>
          <h2 id="subagent-settings-title">
            Subagent Priority
          </h2>
          <p
            id="subagent-settings-subtitle"
            class="goal-dialog-subtitle"
          >
            Two-tier global provider and model priority for Workspace tasks, <code>claude-hub agent run</code>, Cross-Review, and lightweight triage. Explicit flags always override.
          </p>
        </header>

        <div class="goal-dialog-body sa-body">
          <!-- Tier switcher -->
          <div
            class="sa-tier-tabs"
            role="tablist"
            aria-label="Priority tiers"
          >
            <button
              type="button"
              role="tab"
              :aria-selected="activeTier === 'primary'"
              :class="['sa-tier-tab', { 'sa-tier-tab--active': activeTier === 'primary' }]"
              data-testid="sa-tier-primary"
              @click="activeTier = 'primary'"
            >
              <span>Primary Tier</span>
              <span class="sa-tier-count">{{ settings.preferred_candidates.length }}</span>
            </button>
            <button
              type="button"
              role="tab"
              :aria-selected="activeTier === 'lightweight'"
              :class="['sa-tier-tab', { 'sa-tier-tab--active': activeTier === 'lightweight' }]"
              data-testid="sa-tier-lightweight"
              @click="activeTier = 'lightweight'"
            >
              <span>Lightweight Tier</span>
              <span class="sa-tier-count">{{ settings.lightweight_candidates.length }}</span>
            </button>
          </div>

          <!-- Active tier queue + candidate builder -->
          <fieldset
            class="sa-section"
            :disabled="loading || saving || loadError"
          >
            <legend class="sa-section-title">
              {{ activeTier === 'primary' ? 'Primary tier priority' : 'Lightweight tier priority' }}
            </legend>
            <p class="sa-note">
              <template v-if="activeTier === 'primary'">
                Used for coding, deep analysis, Workspace tasks, <code>agent run</code>, and heterogeneous Cross-Review (picks the first different-family model). Channels exhausted or below reserve are skipped automatically.
              </template>
              <template v-else>
                Used for Feishu realtime triage, quick read-only lookups, scouting Stage 1, and background lesson extraction. Falls back to the Primary tier when empty.
              </template>
            </p>

            <div
              v-if="activeCandidates.length"
              class="sa-candidate-list"
            >
              <div
                v-for="(candidate, index) in activeCandidates"
                :key="`${activeTier}-${index}-${candidate.provider}-${candidate.model || ''}-${candidate.effort || ''}-${candidate.env_preset || ''}`"
                :class="[
                  'candidate',
                  { 'candidate--skipped': candidateQuota(candidate).willAutoSkip },
                ]"
              >
                <span class="sa-candidate-rank">#{{ index + 1 }}</span>
                <div class="sa-candidate-main">
                  <div class="sa-candidate-identity">
                    <span class="sa-provider-badge">{{ candidateProviderLabel(candidate) }}</span>
                    <span class="sa-candidate-label">{{ candidateModelText(candidate) }}</span>
                    <span
                      v-if="candidateEffortText(candidate)"
                      class="sa-effort-chip"
                    >{{ candidateEffortText(candidate) }}</span>
                    <span
                      v-if="candidateFastEnabled(candidate)"
                      class="sa-fast-chip"
                    >Fast</span>
                    <span
                      v-if="candidate.env_preset"
                      class="sa-env-preset-chip"
                      :data-testid="`sa-candidate-env-preset-${index}`"
                    >{{ envPresetLabelFor(candidate.env_preset) }}</span>
                  </div>
                  <div class="sa-candidate-quota-row">
                    <span
                      v-if="candidateQuota(candidate).state !== 'unknown'"
                      :class="['sa-quota-pill', `sa-quota-pill--${candidateQuota(candidate).tone}`]"
                      :title="candidateQuota(candidate).tooltip"
                      :data-testid="`sa-candidate-quota-${index}`"
                    >
                      {{ candidateQuota(candidate).label }}
                    </span>
                    <span
                      v-if="candidateQuota(candidate).willAutoSkip"
                      class="sa-skip-note"
                    >Auto-skipped</span>
                  </div>
                </div>
                <div class="sa-candidate-controls">
                  <button
                    type="button"
                    class="sa-icon-btn"
                    :disabled="index === 0"
                    :aria-label="`Move subagent ${index + 1} up`"
                    @click="move(index, -1)"
                  >
                    ↑
                  </button>
                  <button
                    type="button"
                    class="sa-icon-btn"
                    :disabled="index === activeCandidates.length - 1"
                    :aria-label="`Move subagent ${index + 1} down`"
                    @click="move(index, 1)"
                  >
                    ↓
                  </button>
                  <button
                    type="button"
                    class="sa-icon-btn sa-icon-btn--remove"
                    :aria-label="`Remove subagent ${index + 1}`"
                    @click="remove(index)"
                  >
                    Remove
                  </button>
                </div>
              </div>
            </div>
            <p
              v-else
              class="sa-empty"
            >
              <template v-if="activeTier === 'primary'">
                No custom primary priority set — using automatic heterogeneous routing.
              </template>
              <template v-else>
                No lightweight models pinned — lightweight work falls back to the Primary tier.
              </template>
            </p>

            <div class="sa-builder">
              <div
                :class="['sa-builder-row', { 'sa-builder-row--with-env-preset': providerSupportsEnvPreset(provider) }]"
              >
                <div class="sa-field">
                  <div class="sa-field-head">
                    <label
                      class="sa-field-label"
                      for="subagent-provider"
                    >Provider</label>
                    <span
                      v-if="currentProviderQuota.state !== 'unknown'"
                      :class="['sa-quota-pill', `sa-quota-pill--${currentProviderQuota.tone}`]"
                      :title="currentProviderQuota.tooltip"
                    >
                      {{ currentProviderQuota.label }}
                    </span>
                  </div>
                  <select
                    id="subagent-provider"
                    v-model="provider"
                    class="sa-control"
                  >
                    <option
                      v-for="item in providers"
                      :key="item.provider"
                      :value="item.provider"
                    >
                      {{ formatProviderOption(item) }}
                    </option>
                  </select>
                </div>

                <div class="sa-field">
                  <label
                    class="sa-field-label"
                    for="subagent-model"
                  >Model</label>
                  <select
                    id="subagent-model"
                    v-model="selectedModelChoice"
                    class="sa-control"
                  >
                    <option value="">
                      Provider default
                    </option>
                    <option
                      v-for="opt in providerModelOptions"
                      :key="opt.id"
                      :value="opt.id"
                    >
                      {{ formatModelOptionLabel(opt) }}
                    </option>
                    <option value="__custom__">
                      Custom model ID…
                    </option>
                  </select>
                </div>

                <div class="sa-field">
                  <label
                    class="sa-field-label"
                    for="subagent-effort"
                  >Effort</label>
                  <select
                    id="subagent-effort"
                    v-model="effort"
                    class="sa-control"
                    :disabled="!effortEnabled"
                  >
                    <option value="">
                      {{ effortDefaultLabel }}
                    </option>
                    <option
                      v-for="item in supportedEfforts"
                      :key="item.id"
                      :value="item.id"
                    >
                      {{ item.label || effortLabel(item.id) }}
                    </option>
                  </select>
                </div>

                <div
                  v-if="providerSupportsEnvPreset(provider)"
                  class="sa-field"
                >
                  <label
                    class="sa-field-label"
                    for="subagent-env-preset"
                  >Env Preset</label>
                  <select
                    id="subagent-env-preset"
                    v-model="envPreset"
                    class="sa-control"
                    data-testid="sa-env-preset"
                  >
                    <option value="">
                      No env preset (provider default)
                    </option>
                    <option
                      v-for="preset in envPresetOptions"
                      :key="preset.id"
                      :value="preset.id"
                    >
                      {{ preset.name }}
                    </option>
                  </select>
                </div>

                <button
                  type="button"
                  class="sa-btn sa-add-btn"
                  :disabled="activeCandidates.length >= MAX_TIER_CANDIDATES || (selectedModelChoice === '__custom__' && !customModel.trim())"
                  @click="add"
                >
                  Add priority
                </button>
              </div>

              <div
                v-if="selectedModelChoice === '__custom__'"
                class="sa-custom-model-row"
              >
                <label
                  class="sa-field-label"
                  for="subagent-custom-model"
                >Custom model ID</label>
                <input
                  id="subagent-custom-model"
                  v-model="customModel"
                  class="sa-control"
                  maxlength="120"
                  placeholder="Enter provider model identifier…"
                >
              </div>

              <div
                v-if="fastSupported"
                class="sa-fast-row"
                data-testid="sa-fast-row"
              >
                <label class="sa-fast-toggle">
                  <input
                    id="subagent-fast"
                    v-model="fast"
                    type="checkbox"
                    data-testid="sa-fast-toggle"
                  >
                  <span>Fast mode</span>
                </label>
              </div>

              <p
                v-if="effortHelperHint"
                class="sa-builder-hint"
              >
                {{ effortHelperHint }}
              </p>
            </div>
          </fieldset>

          <!-- Quota Reserve Guard -->
          <fieldset
            class="sa-section sa-reserve-section"
            :disabled="loading || saving || loadError"
          >
            <div class="sa-reserve-head">
              <div class="sa-reserve-copy">
                <label
                  class="sa-section-title"
                  for="subagent-quota-reserve"
                >Quota Reserve Guard</label>
                <p class="sa-note">
                  Automatic routing skips channels whose remaining quota drops below this threshold so manual capacity stays protected.
                </p>
              </div>
              <div class="sa-reserve-controls">
                <input
                  v-model.number="settings.quota_reserve_percent"
                  type="range"
                  class="sa-reserve-slider"
                  :min="MIN_QUOTA_RESERVE_PERCENT"
                  :max="MAX_QUOTA_RESERVE_PERCENT"
                  step="5"
                  aria-label="Quota reserve slider"
                  data-testid="sa-quota-reserve-slider"
                >
                <div class="sa-reserve-input-wrap">
                  <input
                    id="subagent-quota-reserve"
                    v-model.number="settings.quota_reserve_percent"
                    type="number"
                    class="sa-control sa-reserve-input"
                    :min="MIN_QUOTA_RESERVE_PERCENT"
                    :max="MAX_QUOTA_RESERVE_PERCENT"
                    aria-label="Quota reserve percent"
                    data-testid="sa-quota-reserve-input"
                    @blur="clampReservePercent"
                  >
                  <span class="sa-reserve-unit">%</span>
                </div>
              </div>
            </div>
          </fieldset>

          <div
            v-if="statusMessage"
            class="sa-status-row"
          >
            <p
              class="sa-status"
              :data-error="statusError ? 'true' : 'false'"
              :role="statusError ? 'alert' : 'status'"
            >
              {{ statusMessage }}
            </p>
            <button
              v-if="loadError"
              type="button"
              class="sa-btn"
              :disabled="loading"
              @click="load"
            >
              Retry load
            </button>
          </div>
        </div>

        <footer class="goal-dialog-actions sa-footer">
          <button
            type="button"
            class="goal-dialog-button"
            :disabled="saving"
            @click="close"
          >
            Close
          </button>
          <button
            type="submit"
            class="goal-dialog-button goal-dialog-button--primary"
            :disabled="loading || saving || loadError"
          >
            {{ saving ? 'Saving…' : 'Save priority' }}
          </button>
        </footer>
      </form>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { hydrateModelCatalog, useModelCatalog } from '@/composables/useModelCatalog'
import {
  commitSubagentSettings,
  getCachedSubagentSettings,
  loadSubagentSettings,
  useSubagentEnvPresetOptions,
} from '@/composables/useSubagentSettings'
import type {
  ModelCatalogProviderId,
  ProviderCatalogEntry,
  StreamModelOption,
  SubagentModelPreference,
  SubagentPrioritySettings,
} from '@/types'
import {
  CATALOG_PROVIDERS,
  MAX_QUOTA_RESERVE_PERCENT,
  MAX_TIER_CANDIDATES,
  MIN_QUOTA_RESERVE_PERCENT,
  computeProviderQuotaBadge,
  defaultProviderCatalogEntry,
  effortLabel,
  getModelSupportsFast,
  getSupportedEffortsForModel,
  normalizeQuotaReservePercent,
  normalizeSubagentPrioritySettings,
  providerLabel,
  providerSupportsEnvPreset,
  resolveModelSelection,
  serializeCandidatePreference,
  type QuotaBadgeInfo,
} from '@/utils/modelCatalog'

type PriorityTier = 'primary' | 'lightweight'

function cloneSettings(src: Partial<SubagentPrioritySettings> | null | undefined): SubagentPrioritySettings {
  return normalizeSubagentPrioritySettings(src)
}

const emit = defineEmits<{ close: []; saved: [settings: SubagentPrioritySettings] }>()

const dialog = ref<HTMLFormElement | null>(null)
const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
const returnFocus = opener?.closest('details')?.querySelector('summary') ?? opener

const loading = ref(false)
const saving = ref(false)
const loadError = ref(false)
const statusMessage = ref('')
const statusError = ref(false)

const { options: envPresetOptions, labelFor: envPresetLabelFor } = useSubagentEnvPresetOptions()
const modelCatalog = useModelCatalog()
const cachedProviders = modelCatalog.providers.value
const activeTier = ref<PriorityTier>('primary')
const providers = ref<ProviderCatalogEntry[]>(
  cachedProviders.length > 0 ? [...cachedProviders] : CATALOG_PROVIDERS.map(defaultProviderCatalogEntry),
)
const settings = ref<SubagentPrioritySettings>(cloneSettings(getCachedSubagentSettings()))

const provider = ref<ModelCatalogProviderId>('codex')
const selectedModelChoice = ref('')
const customModel = ref('')
const effort = ref('')
const fast = ref(false)
const envPreset = ref('')

let activeLoad: AbortController | null = null
let activeSave: AbortController | null = null

const activeCandidates = computed<SubagentModelPreference[]>({
  get: () => (activeTier.value === 'primary' ? settings.value.preferred_candidates : settings.value.lightweight_candidates),
  set: (next) => {
    if (activeTier.value === 'primary') {
      settings.value.preferred_candidates = next
    } else {
      settings.value.lightweight_candidates = next
    }
  },
})

const currentProvider = computed<ProviderCatalogEntry>(
  () => providers.value.find(item => item.provider === provider.value) ?? defaultProviderCatalogEntry(provider.value),
)

const providerModelOptions = computed<StreamModelOption[]>(() => currentProvider.value.model_options)

const activeModelId = computed(() =>
  selectedModelChoice.value === '__custom__' ? customModel.value.trim() : selectedModelChoice.value.trim(),
)

const supportedEfforts = computed(() =>
  getSupportedEffortsForModel(currentProvider.value, activeModelId.value),
)

const effortEnabled = computed(() => supportedEfforts.value.length > 0)

const fastSupported = computed(() =>
  resolveModelSelection(
    currentProvider.value,
    activeModelId.value,
    effortEnabled.value ? effort.value : '',
    false,
  ).supportsFast || getModelSupportsFast(currentProvider.value, activeModelId.value),
)

const selectedModelOption = computed(() =>
  selectedModelChoice.value && selectedModelChoice.value !== '__custom__'
    ? providerModelOptions.value.find(opt => opt.id === selectedModelChoice.value) ?? null
    : null,
)

const effortDefaultLabel = computed(() => {
  const def = selectedModelOption.value?.default_reasoning_effort
  return def ? `Default (${effortLabel(def)})` : 'Provider default'
})

const effortHelperHint = computed(() => {
  const mode = currentProvider.value.effort_mode
  if ((mode === 'model_variants' || mode === 'model_id_suffix') && !activeModelId.value) {
    return `Select a ${currentProvider.value.label} model to unlock its supported reasoning efforts.`
  }
  return ''
})

const currentProviderQuota = computed(() =>
  computeProviderQuotaBadge(currentProvider.value, settings.value.quota_reserve_percent),
)

watch(provider, () => {
  envPreset.value = ''
  selectedModelChoice.value = ''
  customModel.value = ''
  effort.value = ''
  fast.value = false
})

watch(supportedEfforts, (nextEfforts) => {
  if (effort.value && !nextEfforts.some(item => item.id === effort.value)) {
    effort.value = ''
  }
})

watch(fastSupported, (supported) => {
  if (!supported && fast.value) {
    fast.value = false
  }
})

function providerEntryFor(providerId: ModelCatalogProviderId): ProviderCatalogEntry {
  return providers.value.find(item => item.provider === providerId) ?? defaultProviderCatalogEntry(providerId)
}

function candidateProviderLabel(candidate: SubagentModelPreference): string {
  return providerEntryFor(candidate.provider).label || providerLabel(candidate.provider)
}

function candidateModelText(candidate: SubagentModelPreference): string {
  const resolved = resolveModelSelection(
    providerEntryFor(candidate.provider),
    candidate.model,
    candidate.effort,
    candidate.fast,
  )
  if (resolved.option) return resolved.option.label || resolved.option.id
  return resolved.baseModelId || 'Provider default'
}

function candidateEffortText(candidate: SubagentModelPreference): string {
  const resolved = resolveModelSelection(
    providerEntryFor(candidate.provider),
    candidate.model,
    candidate.effort,
    candidate.fast,
  )
  const effectiveEffort = resolved.effort || candidate.effort || ''
  return effectiveEffort ? effortLabel(effectiveEffort) : ''
}

function candidateFastEnabled(candidate: SubagentModelPreference): boolean {
  const resolved = resolveModelSelection(
    providerEntryFor(candidate.provider),
    candidate.model,
    candidate.effort,
    candidate.fast,
  )
  return Boolean(resolved.fast || candidate.fast)
}

function candidateQuota(candidate: SubagentModelPreference): QuotaBadgeInfo {
  return computeProviderQuotaBadge(
    providerEntryFor(candidate.provider),
    settings.value.quota_reserve_percent,
    candidate.model,
  )
}

function formatProviderOption(item: ProviderCatalogEntry): string {
  const badge = computeProviderQuotaBadge(item, settings.value.quota_reserve_percent)
  if (badge.state === 'unknown') return item.label
  return `${item.label} (${badge.label})`
}

function formatModelOptionLabel(opt: StreamModelOption): string {
  if (opt.label && opt.label !== opt.id) return `${opt.label} (${opt.id})`
  return opt.id
}

function clampReservePercent() {
  settings.value.quota_reserve_percent = normalizeQuotaReservePercent(settings.value.quota_reserve_percent)
}

function focusableControls() {
  const root = dialog.value
  if (!root) return []
  return [...root.querySelectorAll<HTMLElement>(
    'button:not(:disabled), textarea:not(:disabled), input:not(:disabled), select:not(:disabled)',
  )].filter(el => el.getClientRects().length > 0)
}

function onDocumentKeydown(event: KeyboardEvent) {
  const root = dialog.value
  if (!root) return
  if (event.key === 'Escape') {
    event.preventDefault()
    close()
    return
  }
  if (event.key !== 'Tab') return
  const controls = focusableControls()
  const first = controls[0]
  const last = controls[controls.length - 1]
  if (!first || !last) return
  const active = document.activeElement as HTMLElement | null
  if (!active || !root.contains(active)) {
    event.preventDefault()
    ;(event.shiftKey ? last : first).focus()
    return
  }
  if (event.shiftKey && active === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && active === last) {
    event.preventDefault()
    first.focus()
  }
}

async function load() {
  activeLoad?.abort()
  const controller = new AbortController()
  activeLoad = controller
  loading.value = true
  loadError.value = false
  statusMessage.value = ''
  statusError.value = false
  try {
    const result = await loadSubagentSettings({
      url: '/api/subagents/settings',
      signal: controller.signal,
    })
    if (controller.signal.aborted || result.aborted) return
    if (!result.ok) {
      loadError.value = true
      statusError.value = true
      statusMessage.value = 'Could not load saved subagent priority. Retry before saving changes.'
      return
    }
    settings.value = cloneSettings(result.settings)
    if (result.providers.length > 0) {
      providers.value = result.providers
      if (!result.providers.some((item: ProviderCatalogEntry) => item.provider === provider.value)) {
        provider.value = result.providers[0].provider
      }
    }
  } finally {
    if (activeLoad === controller) loading.value = false
  }
}

function add() {
  if (loadError.value || activeCandidates.value.length >= MAX_TIER_CANDIDATES) return
  if (selectedModelChoice.value === '__custom__' && !customModel.value.trim()) return
  const candidate = serializeCandidatePreference(
    currentProvider.value,
    activeModelId.value,
    effortEnabled.value ? effort.value : '',
    fastSupported.value ? fast.value : false,
    providerSupportsEnvPreset(provider.value) ? envPreset.value : '',
  )
  activeCandidates.value = [...activeCandidates.value, candidate]
  envPreset.value = ''
  selectedModelChoice.value = ''
  customModel.value = ''
  effort.value = ''
  fast.value = false
  statusMessage.value = ''
}

function move(index: number, delta: number) {
  if (loadError.value) return
  const target = index + delta
  const list = [...activeCandidates.value]
  if (target < 0 || target >= list.length) return
  const [item] = list.splice(index, 1)
  list.splice(target, 0, item)
  activeCandidates.value = list
  statusMessage.value = ''
}

function remove(index: number) {
  if (loadError.value) return
  const list = [...activeCandidates.value]
  list.splice(index, 1)
  activeCandidates.value = list
  statusMessage.value = ''
}

async function save() {
  if (loading.value || saving.value || loadError.value) return
  clampReservePercent()
  activeSave?.abort()
  const controller = new AbortController()
  activeSave = controller
  saving.value = true
  statusMessage.value = ''
  statusError.value = false
  const payload = cloneSettings(settings.value)
  try {
    let response = await fetch('/api/subagents/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: controller.signal,
    })
    if (controller.signal.aborted) return
    // Graceful compatibility if an older Hub backend rejects new two-tier fields with 422.
    if (response.status === 422) {
      response = await fetch('/api/subagents/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          preferred_candidates: payload.preferred_candidates,
          push_remote_branch: payload.push_remote_branch,
          default_preset: payload.default_preset,
        }),
        signal: controller.signal,
      })
      if (controller.signal.aborted) return
    }
    if (!response.ok) {
      statusError.value = true
      statusMessage.value = 'Could not save subagent priority.'
      return
    }
    const body = await response.json().catch(() => null)
    const committed = commitSubagentSettings(
      {
        ...payload,
        ...(body?.settings ?? {}),
      },
      { broadcast: true, hasReserveConfig: true },
    )
    settings.value = cloneSettings(committed)
    hydrateModelCatalog(providers.value, committed.quota_reserve_percent)
    statusError.value = false
    statusMessage.value = 'Subagent priority saved.'
    emit('saved', cloneSettings(committed))
  } catch {
    if (!controller.signal.aborted) {
      statusError.value = true
      statusMessage.value = 'Could not save subagent priority.'
    }
  } finally {
    if (activeSave === controller) saving.value = false
  }
}

function close() {
  if (saving.value) return
  emit('close')
}

onMounted(() => {
  document.addEventListener('keydown', onDocumentKeydown, true)
  void load()
  void nextTick(() => dialog.value?.focus())
})

onBeforeUnmount(() => {
  activeLoad?.abort()
  activeSave?.abort()
  document.removeEventListener('keydown', onDocumentKeydown, true)
  if (returnFocus instanceof HTMLElement && returnFocus.isConnected) {
    returnFocus.focus({ preventScroll: true })
  }
})
</script>

<style scoped>
.goal-dialog-backdrop { position: fixed; inset: 0; z-index: 900; display: grid; place-items: center; padding: 16px; background: var(--ch-color-backdrop, rgba(9, 10, 14, 0.68)); }
.dialog { width: min(680px, 100%); max-height: min(88dvh, 780px); display: flex; flex-direction: column; overflow: hidden; border: 1px solid var(--ch-color-border-strong); border-radius: var(--ch-radius-xl, 12px); background: var(--ch-color-surface); color: var(--ch-color-text); box-shadow: var(--ch-shadow-lg, 0 24px 64px rgba(0, 0, 0, 0.45)); }
.sa-head { display: grid; gap: 4px; padding: 16px 20px 12px; border-bottom: 1px solid var(--ch-color-border-muted); flex-shrink: 0; }
.sa-head-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.goal-dialog-eyebrow { font-size: 11px; font-weight: 700; letter-spacing: 0.06em; text-transform: uppercase; color: var(--ch-color-accent); }
.sa-head-pill { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: var(--ch-color-surface-raised); color: var(--ch-color-text-muted); border: 1px solid var(--ch-color-border-muted); }
.sa-head h2 { margin: 0; font-size: 18px; line-height: 1.25; color: var(--ch-color-text-strong); }
.goal-dialog-subtitle { margin: 0; color: var(--ch-color-text-muted); font-size: 12.5px; line-height: 1.45; }
.sa-body { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; padding: 14px 20px; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; min-height: 0; }
.sa-tier-tabs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px; padding: 4px; border: 1px solid var(--ch-color-border-muted); border-radius: var(--ch-radius-lg, 10px); background: var(--ch-color-surface-sunken); }
.sa-tier-tab { min-height: 36px; padding: 6px 12px; border: 1px solid transparent; border-radius: var(--ch-radius-md, 8px); background: transparent; color: var(--ch-color-text-muted); font: inherit; font-size: 12.5px; font-weight: 600; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 8px; transition: background 120ms ease, color 120ms ease, border-color 120ms ease; }
.sa-tier-tab:hover { color: var(--ch-color-text); background: var(--ch-color-surface-hover); }
.sa-tier-tab--active { background: var(--ch-color-surface); border-color: var(--ch-color-border-strong); color: var(--ch-color-text-strong); box-shadow: var(--ch-shadow-xs, 0 1px 2px rgba(0, 0, 0, 0.08)); }
.sa-tier-count { font-family: var(--ch-font-mono); font-size: 11px; padding: 1px 7px; border-radius: 999px; background: var(--ch-color-surface-sunken); color: var(--ch-color-text-muted); border: 1px solid var(--ch-color-border-muted); }
.sa-tier-tab--active .sa-tier-count { background: var(--ch-color-accent-soft); border-color: var(--ch-color-accent-border); color: var(--ch-color-accent-text, var(--ch-color-accent)); }
.sa-section { margin: 0; padding: 12px; border: 1px solid var(--ch-color-border-muted); border-radius: var(--ch-radius-lg, 10px); background: var(--ch-color-surface-sunken); display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; min-width: 0; }
.sa-section-title { float: left; width: 100%; margin: 0; padding: 0; font-size: 12px; font-weight: 650; color: var(--ch-color-text-strong); }
.sa-note, .sa-empty, .sa-builder-hint { margin: 0; font-size: 12px; line-height: 1.45; color: var(--ch-color-text-muted); }
.sa-candidate-list { display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; min-width: 0; }
.candidate { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 10px; align-items: center; padding: 8px 10px; border: 1px solid var(--ch-color-border-muted); border-radius: var(--ch-radius-md, 8px); background: var(--ch-color-surface); font-size: 12px; min-width: 0; }
.candidate--skipped { border-color: var(--ch-color-warning-border); background: var(--ch-color-warning-bg); }
.sa-candidate-rank { font-family: var(--ch-font-mono); font-size: 11px; font-weight: 700; color: var(--ch-color-accent); padding: 2px 6px; border-radius: 4px; background: var(--ch-color-accent-soft); }
.sa-candidate-main { display: flex; flex-direction: column; gap: 4px; min-width: 0; max-width: 100%; }
.sa-candidate-identity { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; min-width: 0; max-width: 100%; }
.sa-provider-badge { flex: 0 0 auto; font-size: 11px; font-weight: 650; padding: 1px 7px; border-radius: 999px; background: var(--ch-color-surface-sunken); border: 1px solid var(--ch-color-border); color: var(--ch-color-text); }
.sa-candidate-label { min-width: 0; max-width: 100%; overflow-wrap: anywhere; word-break: break-word; font-weight: 550; color: var(--ch-color-text-strong); }
.sa-effort-chip { flex: 0 0 auto; font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 999px; background: var(--ch-color-accent-soft); border: 1px solid var(--ch-color-accent-border); color: var(--ch-color-accent-text, var(--ch-color-accent)); }
.sa-env-preset-chip { min-width: 0; max-width: 100%; overflow-wrap: anywhere; word-break: break-word; font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 999px; background: var(--ch-color-surface-sunken); border: 1px solid var(--ch-color-border); color: var(--ch-color-text-muted); }
.sa-fast-chip { flex: 0 0 auto; font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 999px; background: var(--ch-color-warning-bg, rgba(210, 153, 34, 0.16)); border: 1px solid var(--ch-color-warning-border, rgba(210, 153, 34, 0.4)); color: var(--ch-color-warning-text, var(--ch-color-warning, #d29922)); }
.sa-fast-row { display: flex; align-items: center; }
.sa-fast-toggle { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; font-weight: 600; color: var(--ch-color-text); cursor: pointer; }
.sa-candidate-quota-row { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.sa-quota-pill { flex: 0 0 auto; padding: 1px 7px; border-radius: 999px; font-size: 10.5px; font-weight: 600; line-height: 1.4; white-space: nowrap; }
.sa-quota-pill--ok { background: var(--ch-color-success-bg); color: var(--ch-color-success-text, var(--ch-color-success)); border: 1px solid var(--ch-color-success-border); }
.sa-quota-pill--warn { background: var(--ch-color-warning-bg); color: var(--ch-color-warning-text, var(--ch-color-warning)); border: 1px solid var(--ch-color-warning-border); }
.sa-quota-pill--danger { background: var(--ch-color-danger-bg); color: var(--ch-color-danger-text, var(--ch-color-danger)); border: 1px solid var(--ch-color-danger-border); }
.sa-quota-pill--muted { background: var(--ch-color-surface-sunken); color: var(--ch-color-text-muted); border: 1px solid var(--ch-color-border); }
.sa-skip-note { font-size: 10.5px; font-weight: 650; color: var(--ch-color-warning-text, var(--ch-color-warning)); }
.sa-candidate-controls { display: flex; align-items: center; gap: 6px; }
.sa-icon-btn { min-height: 30px; min-width: 30px; padding: 0 8px; border: 1px solid var(--ch-color-border-strong); border-radius: var(--ch-radius-sm, 6px); background: var(--ch-color-surface-control); color: var(--ch-color-text); font: inherit; font-size: 11.5px; font-weight: 600; cursor: pointer; }
.sa-icon-btn:hover:not(:disabled) { background: var(--ch-color-surface-control-hover); }
.sa-icon-btn--remove:hover:not(:disabled) { border-color: var(--ch-color-danger); color: var(--ch-color-danger); }
.sa-icon-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.sa-builder { display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; padding-top: 8px; border-top: 1px solid var(--ch-color-border-muted); min-width: 0; }
.sa-builder-row { display: grid; grid-template-columns: minmax(120px, 1.05fr) minmax(150px, 1.35fr) minmax(115px, 1fr) auto; gap: 8px; align-items: end; min-width: 0; }
.sa-builder-row--with-env-preset { grid-template-columns: minmax(0, 1fr) minmax(0, 1.3fr) minmax(0, 0.8fr) minmax(0, 1.3fr) auto; }
.sa-field { display: grid; gap: 4px; min-width: 0; }
.sa-field-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; min-width: 0; }
.sa-field-label { font-size: 11px; font-weight: 600; color: var(--ch-color-text-muted); }
.sa-control { width: 100%; min-width: 0; min-height: 36px; box-sizing: border-box; padding: 6px 10px; border: 1px solid var(--ch-color-border-strong); border-radius: var(--ch-radius-md, 8px); background: var(--ch-color-surface); color: var(--ch-color-text); font: inherit; font-size: 12.5px; }
.sa-btn { min-height: 36px; padding: 6px 12px; border: 1px solid var(--ch-color-border-strong); border-radius: var(--ch-radius-md, 8px); background: var(--ch-color-surface-control); color: var(--ch-color-text); font: inherit; font-size: 12px; font-weight: 600; cursor: pointer; white-space: nowrap; }
.sa-btn:hover:not(:disabled) { background: var(--ch-color-surface-control-hover); }
.sa-btn:disabled { opacity: 0.55; cursor: not-allowed; }
.sa-custom-model-row { display: grid; gap: 4px; min-width: 0; }
.sa-reserve-head { display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap; min-width: 0; }
.sa-reserve-copy { display: grid; gap: 3px; flex: 1 1 240px; min-width: 0; }
.sa-reserve-copy .sa-section-title { float: none; width: auto; }
.sa-reserve-controls { display: flex; align-items: center; gap: 10px; flex: 0 1 auto; min-width: 0; }
.sa-reserve-slider { width: 110px; min-width: 0; accent-color: var(--ch-color-accent-strong); cursor: pointer; }
.sa-reserve-input-wrap { display: inline-flex; align-items: center; gap: 4px; }
.sa-reserve-input { width: 64px; text-align: right; font-family: var(--ch-font-mono); }
.sa-reserve-unit { font-size: 12px; font-weight: 600; color: var(--ch-color-text-muted); }
.sa-status-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; min-width: 0; }
.sa-status { margin: 0; font-size: 12px; font-weight: 600; color: var(--ch-color-text-muted); min-width: 0; overflow-wrap: anywhere; }
.sa-status[data-error='true'] { color: var(--ch-color-danger-text, var(--ch-color-danger)); }
.sa-footer { display: flex; align-items: center; justify-content: flex-end; gap: 8px; padding: 12px 20px; border-top: 1px solid var(--ch-color-border-muted); background: var(--ch-color-surface-raised); flex-shrink: 0; }
.goal-dialog-button { min-height: 38px; padding: 8px 14px; border: 1px solid var(--ch-color-border-strong); border-radius: var(--ch-radius-md, 8px); background: var(--ch-color-surface-control); color: var(--ch-color-text); font: inherit; font-size: 12.5px; font-weight: 600; cursor: pointer; }
.goal-dialog-button--primary { border-color: var(--ch-color-accent-strong); background: var(--ch-color-accent-strong); color: var(--ch-color-on-accent, var(--ch-color-text-inverse)); }
.goal-dialog-button:disabled { opacity: 0.55; cursor: not-allowed; }
.dialog :is(button, input, select, textarea):focus-visible { outline: 2px solid var(--ch-color-accent-ring); outline-offset: 2px; }
@media (max-width: 640px), (pointer: coarse) {
  .sa-head { padding: 12px 16px 8px; gap: 2px; }
  .sa-body { padding: 10px 16px; gap: 8px; }
  .sa-section { padding: 10px; gap: 8px; }
  .sa-builder { gap: 8px; padding-top: 6px; }
  .sa-builder-row, .sa-builder-row--with-env-preset { grid-template-columns: minmax(0, 1fr); gap: 6px; }
  .candidate { grid-template-columns: auto minmax(0, 1fr); padding: 6px 8px; gap: 6px; }
  .sa-candidate-controls { grid-column: 1 / -1; justify-content: flex-end; }
  .sa-reserve-controls { width: 100%; justify-content: space-between; }
  .sa-reserve-slider { flex: 1 1 auto; width: auto; }
  .sa-footer { padding: 10px 16px calc(10px + env(safe-area-inset-bottom, 0px)); }
  .goal-dialog-button, .sa-btn, .sa-control, .sa-icon-btn, .sa-tier-tab { min-height: 44px; min-width: 44px; }
}
</style>
