<template>
  <section
    class="realtime-agent"
    data-testid="feishu-realtime-agent-settings"
  >
    <h4>Background execution agent</h4>
    <p>Checks messages in temporary, read-only sessions. Sends useful summaries and reply drafts without interrupting Dot.</p>
    <div
      v-if="error"
      role="alert"
    >
      {{ error }}
    </div>
    <div class="realtime-agent__fields">
      <ModelSelectionFields
        class="realtime-agent__model-fields"
        :provider="draft.provider"
        :providers="providers"
        :model="selectedModel"
        :models="models"
        :model-extra-options="modelExtraOptions"
        :effort="draft.reasoning_effort"
        :efforts="efforts"
        :env-preset="draft.env_preset"
        empty-model-label="Automatic (live catalog)"
        :disabled="disabled"
        provider-test-id="feishu-realtime-provider"
        model-test-id="feishu-realtime-model"
        effort-test-id="feishu-realtime-effort"
        env-preset-test-id="feishu-realtime-env-preset"
        @update:provider="changeProvider"
        @update:model="changeModel"
        @update:effort="changeEffort"
        @update:env-preset="changeEnvPreset"
      />
      <label>
        <span>Workspace</span>
        <select
          v-model="draft.workspace_id"
          class="ch-input"
          :disabled="disabled"
          aria-label="Workspace"
          data-testid="feishu-realtime-workspace"
        >
          <option value="">Configured default workspace</option>
          <option
            v-if="draft.workspace_id && !workspaces.some(item => item.id === draft.workspace_id)"
            :value="draft.workspace_id"
          >{{ draft.workspace_id }} (current)</option>
          <option
            v-for="workspace in workspaces"
            :key="workspace.id"
            :value="workspace.id"
          >{{ workspace.name }}</option>
        </select>
      </label>
    </div>
    <div class="realtime-agent__actions">
      <button
        type="button"
        class="ch-btn"
        :disabled="disabled || uncertain"
        @click="save"
      >
        Save execution agent
      </button>
      <button
        type="button"
        class="ch-btn ch-btn--ghost"
        :disabled="busy"
        @click="load"
      >
        Reload execution settings
      </button>
      <span
        v-if="saved"
        data-testid="feishu-realtime-agent-saved"
      >Execution agent saved.</span>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import ModelSelectionFields from '@/components/ModelSelectionFields.vue'
import { envPresetSupportsProvider } from '@/composables/useLaunchEnvPresets'
import {
  loadFeishuRealtimeConfig, updateFeishuRealtimeConfig,
  type FeishuAiCommandCapabilities, type FeishuAiCommandProvider,
  type FeishuAiCommandReasoningEffort, type FeishuRealtimeEventConfig,
} from '@/utils/feishuBotConfig'
import { matchesAiModelOption, resolveAiModelOptionsForProvider, resolveEffortsForModel } from './feishuModelOptions'

const props = defineProps<{ capabilities: FeishuAiCommandCapabilities | null }>()
const draft = reactive<FeishuRealtimeEventConfig>({ enabled: false, provider: 'maso', model: '', reasoning_effort: 'high', workspace_id: '', env_preset: '' })
const workspaces = ref<Array<{ id: string; name: string }>>([])
const loaded = ref(false), busy = ref(false), uncertain = ref(false), saved = ref(false), error = ref('')
const controller = new AbortController()
const disabled = computed(() => busy.value || !loaded.value || !props.capabilities)
const providers = computed(() => [...new Set([...(props.capabilities?.providers ?? []), draft.provider])])
const models = computed(() => resolveAiModelOptionsForProvider(props.capabilities, draft.provider))
const currentModel = computed(() => models.value.find(model => matchesAiModelOption(model, draft.model)))
const selectedModel = computed(() => currentModel.value?.id ?? draft.model)
/**
 * A persisted model that is not in the live catalog still has to stay visible,
 * otherwise the dropdown would look empty while the config holds that model.
 */
const modelExtraOptions = computed(() =>
  draft.model && !currentModel.value ? [{ id: draft.model, label: `${draft.model} (current)` }] : [],
)
const efforts = computed(() => {
  // Automatic realtime selection resolves a reasoning model on the server.
  if (!draft.model && draft.provider === 'maso') {
    return props.capabilities?.provider_reasoning_efforts?.maso ?? ['low', 'medium', 'high']
  }
  return resolveEffortsForModel(props.capabilities, draft.provider, draft.model, currentModel.value)
})
function normalizeEffort() {
  if (!efforts.value.includes(draft.reasoning_effort)) {
    draft.reasoning_effort = (efforts.value.includes('high') ? 'high' : efforts.value[0] ?? '') as FeishuAiCommandReasoningEffort
  }
}
function changeProvider(nextProvider: string) {
  const provider = nextProvider as FeishuAiCommandProvider
  draft.provider = provider
  draft.model = ''
  // A preset scoped to the previous provider cannot follow the switch.
  if (draft.env_preset && !envPresetSupportsProvider(draft.env_preset, provider)) {
    draft.env_preset = ''
  }
  normalizeEffort()
  saved.value = false
}
function changeModel(model: string) {
  draft.model = model
  normalizeEffort()
  saved.value = false
}
function changeEffort(effort: string) {
  draft.reasoning_effort = effort as FeishuAiCommandReasoningEffort
  saved.value = false
}
function changeEnvPreset(preset: string) {
  draft.env_preset = preset
  saved.value = false
}
async function load() {
  if (busy.value) return
  busy.value = true
  saved.value = false
  error.value = ''
  try {
    const [result, response] = await Promise.all([
      loadFeishuRealtimeConfig(controller.signal),
      fetch('/api/workspaces', { credentials: 'same-origin', signal: controller.signal }),
    ])
    if (!response.ok) throw new Error('Could not load workspaces.')
    const choices = await response.json() as Array<{ id: string; name: string }>
    Object.assign(draft, result.config, {
      workspace_id: result.config.workspace_id ?? '',
      env_preset: result.config.env_preset ?? '',
    })
    workspaces.value = choices
    loaded.value = true
    uncertain.value = false
  } catch {
    if (!controller.signal.aborted) error.value = 'Could not load execution settings. Reload to try again.'
  } finally {
    busy.value = false
  }
}
async function save() {
  if (disabled.value || uncertain.value) return
  busy.value = true
  saved.value = false
  error.value = ''
  try {
    const { config } = await updateFeishuRealtimeConfig({
      provider: draft.provider,
      model: currentModel.value?.id ?? draft.model,
      reasoning_effort: draft.reasoning_effort,
      workspace_id: draft.workspace_id,
      env_preset: draft.env_preset,
    }, controller.signal)
    Object.assign(draft, config, {
      workspace_id: config.workspace_id ?? '',
      env_preset: config.env_preset ?? '',
    })
    saved.value = true
  } catch {
    if (!controller.signal.aborted) {
      uncertain.value = true
      error.value = 'Could not confirm the save. Your draft is retained. Reload execution settings before retrying.'
    }
  } finally {
    busy.value = false
  }
}
watch(draft, () => { saved.value = false }, { flush: 'sync' })
onMounted(load)
onUnmounted(() => controller.abort())
</script>

<style scoped>
.realtime-agent { margin-top: 0.8rem; }
.realtime-agent h4 { margin: 0 0 0.4rem; }
.realtime-agent p { margin: 0 0 0.8rem; color: var(--ch-color-text-muted); }
.realtime-agent__fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.7rem; }
/* The shared model/execution field group owns its own 2-column layout. */
.realtime-agent__model-fields { grid-column: 1 / -1; }
.realtime-agent__fields label { display: grid; gap: 0.3rem; min-width: 0; }
.realtime-agent__fields select { min-width: 0; width: 100%; }
.realtime-agent__actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; margin-top: 0.8rem; }
@media (max-width: 600px) {
  .realtime-agent__fields { grid-template-columns: minmax(0, 1fr); }
  .realtime-agent__fields select, .realtime-agent__actions button { min-height: 44px; }
}
</style>
