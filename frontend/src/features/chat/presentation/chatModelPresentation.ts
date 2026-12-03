import type { StreamCapabilities, StreamModelOption, TerminalTab } from '@/types'
import {
  claudeModelSupportsFast,
  effortLabel as formatCatalogEffortLabel,
  isTruthyFastFlag,
  matchesCatalogModelOption,
} from '@/utils/modelCatalog'

// Providers select models through different environment variables. These keys
// are also used by the pane's existing switch-env action, not just its labels.
const MODEL_ENV_VAR: Record<string, string> = {
  claude: 'ANTHROPIC_MODEL',
  codex: 'CODEX_MODEL',
  // TraeX uses the Codex app-server collaborationMode.settings.model channel.
  traex: 'CODEX_MODEL',
  cursor: 'CURSOR_MODEL',
  maso: 'MASO_MODEL',
  antigravity: 'ANTIGRAVITY_MODEL',
}
const REASONING_EFFORT_ENV: Record<string, string> = {
  codex: 'CODEX_REASONING_EFFORT',
  traex: 'CODEX_REASONING_EFFORT',
}
const FAST_ENV_VAR: Record<string, string> = {
  claude: 'CLAUDE_FAST_MODE',
  codex: 'CODEX_FAST',
}
export const LEGACY_TRAEX_REASONING_EFFORT_ENV = 'TRAEX_REASONING_EFFORT'

type ModelTab = Pick<TerminalTab, 'agent_type' | 'env'>
type ModelCapabilities = Pick<StreamCapabilities, 'available_models' | 'current_model' | 'current_reasoning_effort'> & {
  current_fast?: boolean
}

export interface ChatModelPresentation {
  modelEnvVar: string | null
  reasoningEffortEnvVar: string | null
  fastEnvVar: string | null
  currentModel: string
  modelOptions: StreamModelOption[]
  currentModelOption: StreamModelOption | null
  currentReasoningEffort: string
  supportsFast: boolean
  currentFast: boolean
  combinedModelLabel: string
}

export function effortLabel(effort?: string | null): string {
  return formatCatalogEffortLabel(effort)
}

function selectedReasoningEffort(
  tab: ModelTab | null,
  model: StreamModelOption | null,
  currentModel: string,
  effectiveCurrentModel: string,
  effortEnvVar: string | null,
): string {
  if (tab?.agent_type === 'maso') {
    return model?.supported_reasoning_efforts.find(
      effort => effort.provider_model_id === effectiveCurrentModel,
    )?.id ?? ''
  }
  if (tab?.agent_type === 'cursor') {
    if (
      currentModel === model?.provider_model_id ||
      (model?.fast_provider_model_id && currentModel === model.fast_provider_model_id)
    ) {
      return ''
    }
    return model?.supported_reasoning_efforts.find(
      effort =>
        effort.provider_model_id === currentModel ||
        effort.fast_provider_model_id === currentModel ||
        (Boolean(model.supports_fast) && `${effort.provider_model_id || `${model.id}-${effort.id}`}-fast` === currentModel),
    )?.id ?? ''
  }
  if (!effortEnvVar) return ''
  const selected = tab?.env?.[effortEnvVar]
    ?? (tab?.agent_type === 'traex' ? tab.env?.[LEGACY_TRAEX_REASONING_EFFORT_ENV] : '')
    ?? ''
  if (selected && model && !model.supported_reasoning_efforts.some(effort => effort.id === selected)) return ''
  return selected
}

function resolveChatSupportsFast(
  tab: ModelTab | null,
  model: StreamModelOption | null,
  currentModel: string,
  effectiveCurrentModel: string,
  modelOptions: readonly StreamModelOption[],
): boolean {
  if (model) return Boolean(model.supports_fast)
  if (tab?.agent_type === 'claude') {
    return claudeModelSupportsFast(effectiveCurrentModel || currentModel || 'opus', tab.env)
  }
  if (tab?.agent_type === 'codex' && !currentModel) {
    return Boolean(modelOptions[0]?.supports_fast)
  }
  if (tab?.agent_type === 'cursor') {
    return Boolean(currentModel && currentModel.endsWith('-fast'))
  }
  return false
}

function resolveChatActiveFast(
  tab: ModelTab | null,
  model: StreamModelOption | null,
  currentModel: string,
  supportsFast: boolean,
  fastEnvVar: string | null,
  capabilities: ModelCapabilities | null,
): boolean {
  if (!supportsFast) return false
  if (tab?.agent_type === 'cursor') {
    if (currentModel) {
      return Boolean(
        model?.fast_provider_model_id === currentModel ||
        model?.supported_reasoning_efforts.some(eff => eff.fast_provider_model_id === currentModel) ||
        currentModel.endsWith('-fast'),
      )
    }
    return Boolean(capabilities?.current_fast)
  }
  if (fastEnvVar) {
    if (tab?.env && fastEnvVar in tab.env) {
      return isTruthyFastFlag(tab.env[fastEnvVar])
    }
    return Boolean(capabilities?.current_fast)
  }
  return false
}

/** Derive picker text and selection without owning tab, menu or request state. */
export function presentChatModel(
  tab: ModelTab | null,
  capabilities: ModelCapabilities | null,
): ChatModelPresentation {
  const agentType = tab?.agent_type
  const modelEnvVar = agentType ? MODEL_ENV_VAR[agentType] ?? null : null
  const reasoningEffortEnvVar = agentType ? REASONING_EFFORT_ENV[agentType] ?? null : null
  const fastEnvVar = agentType ? FAST_ENV_VAR[agentType] ?? null : null
  const currentModel = modelEnvVar ? tab?.env?.[modelEnvVar] ?? '' : ''
  const modelOptions = capabilities?.available_models ?? []
  const effectiveCurrentModel = currentModel && currentModel !== 'auto'
    ? currentModel : capabilities?.current_model ?? ''
  const currentModelOption = modelOptions.find(model =>
    matchesCatalogModelOption(model, effectiveCurrentModel),
  ) ?? null
  // Codex-family providers report an effective thread model. Cursor instead
  // exposes an explicit Auto row; unknown custom model ids remain visible.
  const currentModelLabel = currentModelOption?.label
    ?? (currentModel || (modelOptions.some(model => model.id === 'auto') ? 'Auto' : 'default'))
  const currentReasoningEffort = selectedReasoningEffort(
    tab, currentModelOption, currentModel, effectiveCurrentModel, reasoningEffortEnvVar,
  )
  const supportsFast = resolveChatSupportsFast(
    tab, currentModelOption, currentModel, effectiveCurrentModel, modelOptions,
  )
  const currentFast = resolveChatActiveFast(
    tab, currentModelOption, currentModel, supportsFast, fastEnvVar, capabilities,
  )
  const currentReasoningEffortLabel = effortLabel(
    currentReasoningEffort || capabilities?.current_reasoning_effort || currentModelOption?.default_reasoning_effort,
  )
  const combinedModelLabel = currentModelOption?.supported_reasoning_efforts.length
    ? `${currentModelLabel} · ${currentReasoningEffortLabel}` : currentModelLabel
  return {
    modelEnvVar,
    reasoningEffortEnvVar,
    fastEnvVar,
    currentModel,
    modelOptions,
    currentModelOption,
    currentReasoningEffort,
    supportsFast,
    currentFast,
    combinedModelLabel,
  }
}

/** Empty explicit selection continues to match the provider's Auto row. */
export function isChatModelActive(model: StreamModelOption, presentation: ChatModelPresentation): boolean {
  if (model.id === 'auto') return presentation.currentModel === '' || presentation.currentModel === 'auto'
  return presentation.currentModelOption?.id === model.id
}

export function isChatModelEffortActive(
  model: StreamModelOption,
  effort: string,
  presentation: ChatModelPresentation,
): boolean {
  return isChatModelActive(model, presentation) && presentation.currentReasoningEffort === effort
}

export function defaultModelReasoningEffortLabel(
  model: StreamModelOption,
  currentReasoningEffort?: string | null,
): string {
  return effortLabel(currentReasoningEffort ?? model.default_reasoning_effort)
}

export function filterChatModels(models: StreamModelOption[], query: string): StreamModelOption[] {
  const q = query.trim().toLowerCase()
  if (!q) return models
  return models.filter(model => model.id.toLowerCase().includes(q) || model.label.toLowerCase().includes(q))
}
