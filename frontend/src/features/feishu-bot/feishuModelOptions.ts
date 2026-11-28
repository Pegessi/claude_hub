import type {
  FeishuAiCommandCapabilities,
  FeishuAiCommandModelOption,
  FeishuAiCommandProvider,
} from '@/utils/feishuBotConfig'
import {
  PROVIDER_METADATA,
  effortLabelWithId,
  matchesCatalogModelOption,
  resolveVariantModelIdForOption,
} from '@/utils/modelCatalog'

export function aiEffortLabel(effort: string): string {
  return effortLabelWithId(effort)
}

export function matchesAiModelOption(option: FeishuAiCommandModelOption, modelId: string): boolean {
  return matchesCatalogModelOption(
    {
      id: option.id,
      provider_model_id: option.provider_model_id,
      supported_reasoning_efforts: option.supported_reasoning_efforts ?? [],
    },
    modelId,
  )
}

export function resolveVariantModelId(
  provider: FeishuAiCommandProvider,
  option: FeishuAiCommandModelOption,
  effort: string,
): string {
  return resolveVariantModelIdForOption(
    provider,
    {
      id: option.id,
      provider_model_id: option.provider_model_id,
      default_reasoning_effort: option.default_reasoning_effort,
      supported_reasoning_efforts: option.supported_reasoning_efforts ?? [],
    },
    effort,
  )
}

const DEFAULT_PROVIDER_EFFORTS: Record<FeishuAiCommandProvider, string[]> = {
  claude: [],
  codex: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
  traex: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
  maso: ['default', 'none', 'low', 'medium', 'high', 'xhigh', 'max'],
  cursor: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'],
  antigravity: [],
}

// Provider models are supplied by the authenticated capabilities response.
const DEFAULT_PROVIDER_MODEL_OPTIONS: Record<FeishuAiCommandProvider, FeishuAiCommandModelOption[]> = {
  claude: [],
  codex: [],
  traex: [],
  maso: [],
  cursor: [],
  antigravity: [],
}

export function resolveAiModelOptionsForProvider(
  capabilities: FeishuAiCommandCapabilities | null,
  provider: FeishuAiCommandProvider,
): FeishuAiCommandModelOption[] {
  const rich = capabilities?.provider_model_options?.[provider]
  if (Array.isArray(rich) && rich.length > 0) return rich
  const legacyIds = capabilities?.provider_models?.[provider]
  if (Array.isArray(legacyIds) && legacyIds.length > 0) {
    return legacyIds.map(id => ({ id, label: id, provider_model_id: id }))
  }
  return DEFAULT_PROVIDER_MODEL_OPTIONS[provider] ?? []
}

export function resolveEffortsForModel(
  capabilities: FeishuAiCommandCapabilities | null,
  provider: FeishuAiCommandProvider,
  modelId: string,
  option?: FeishuAiCommandModelOption | null,
): string[] {
  const clean = modelId.trim()
  const effortMode = PROVIDER_METADATA[provider].effort_mode

  if (!clean) {
    // Only ENV_KEY providers (codex, traex) have a separate effort channel when Provider default
    // (model === '') is chosen; model-bound effort providers (maso, cursor) and non-effort
    // providers (claude, antigravity) require a concrete model ID.
    if (effortMode !== 'env_key') {
      return []
    }
    const perProviderDefault = capabilities?.provider_reasoning_efforts?.[provider]
    if (Array.isArray(perProviderDefault)) return perProviderDefault
    return DEFAULT_PROVIDER_EFFORTS[provider] ?? []
  }

  const matched =
    option ??
    resolveAiModelOptionsForProvider(capabilities, provider).find(opt =>
      matchesAiModelOption(opt, clean),
    ) ??
    null
  if (matched && Array.isArray(matched.supported_reasoning_efforts)) {
    if (matched.supported_reasoning_efforts.length > 0) {
      return matched.supported_reasoning_efforts.map(item => item.id)
    }
    if (effortMode !== 'env_key') {
      return []
    }
  }
  const perModel = capabilities?.model_reasoning_efforts?.[clean]
  if (Array.isArray(perModel)) return perModel
  const perProvider = capabilities?.provider_reasoning_efforts?.[provider]
  if (Array.isArray(perProvider)) return perProvider
  return DEFAULT_PROVIDER_EFFORTS[provider] ?? []
}
