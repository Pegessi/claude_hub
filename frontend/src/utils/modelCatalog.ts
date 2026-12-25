import type {
  CatalogQuotaLimit,
  CatalogQuotaSummary,
  ModelCatalogProviderId,
  ModelCatalogResponse,
  ProviderCatalogEntry,
  ProviderEffortMode,
  StreamModelOption,
  StreamReasoningEffortOption,
  SubagentModelPreference,
  SubagentPrioritySettings,
} from '@/types'
import { formatPlanName } from '@/utils/quotaDisplay'

export const CATALOG_PROVIDERS: readonly ModelCatalogProviderId[] = [
  'maso',
  'codex',
  'claude',
  'cursor',
  'traex',
  'antigravity',
] as const

export const ENV_PRESET_PROVIDERS: readonly ModelCatalogProviderId[] = [
  'maso',
  'claude',
  'cursor',
  'traex',
] as const

export function providerSupportsEnvPreset(provider: ModelCatalogProviderId): boolean {
  return ENV_PRESET_PROVIDERS.includes(provider)
}

export const DEFAULT_QUOTA_RESERVE_PERCENT = 15
export const MIN_QUOTA_RESERVE_PERCENT = 0
export const MAX_QUOTA_RESERVE_PERCENT = 50
export const MAX_TIER_CANDIDATES = 8

export interface ProviderMetadata {
  provider: ModelCatalogProviderId
  label: string
  effort_mode: ProviderEffortMode
  supports_effort: boolean
  effort_options: string[]
  supports_fast: boolean
  model_env_key: string | null
  effort_env_key: string | null
  fast_env_key: string | null
}

export const PROVIDER_METADATA: Readonly<Record<ModelCatalogProviderId, ProviderMetadata>> = {
  maso: {
    provider: 'maso',
    label: 'MASO',
    effort_mode: 'model_variants',
    supports_effort: true,
    effort_options: ['low', 'medium', 'high', 'max'],
    supports_fast: false,
    model_env_key: 'MASO_MODEL',
    effort_env_key: null,
    fast_env_key: null,
  },
  codex: {
    provider: 'codex',
    label: 'Codex',
    effort_mode: 'env_key',
    supports_effort: true,
    effort_options: ['low', 'medium', 'high', 'xhigh'],
    supports_fast: true,
    model_env_key: 'CODEX_MODEL',
    effort_env_key: 'CODEX_REASONING_EFFORT',
    fast_env_key: 'CODEX_FAST',
  },
  claude: {
    provider: 'claude',
    label: 'Claude',
    effort_mode: 'none',
    supports_effort: false,
    effort_options: [],
    supports_fast: true,
    model_env_key: 'ANTHROPIC_MODEL',
    effort_env_key: null,
    fast_env_key: 'CLAUDE_FAST_MODE',
  },
  cursor: {
    provider: 'cursor',
    label: 'Cursor',
    effort_mode: 'model_id_suffix',
    supports_effort: true,
    effort_options: ['low', 'medium', 'high', 'xhigh', 'max'],
    supports_fast: true,
    model_env_key: 'CURSOR_MODEL',
    effort_env_key: null,
    fast_env_key: null,
  },
  traex: {
    provider: 'traex',
    label: 'TraeX',
    effort_mode: 'env_key',
    supports_effort: true,
    effort_options: ['low', 'medium', 'high', 'xhigh'],
    supports_fast: false,
    model_env_key: 'CODEX_MODEL',
    effort_env_key: 'CODEX_REASONING_EFFORT',
    fast_env_key: null,
  },
  antigravity: {
    provider: 'antigravity',
    label: 'Antigravity',
    effort_mode: 'none',
    supports_effort: false,
    effort_options: [],
    supports_fast: false,
    model_env_key: 'ANTIGRAVITY_MODEL',
    effort_env_key: null,
    fast_env_key: null,
  },
}

const EFFORT_LABELS: Record<string, string> = {
  default: 'Default',
  none: 'None',
  minimal: 'Minimal',
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  xhigh: 'Extra High',
  max: 'Max',
  ultra: 'Ultra',
}

const CURSOR_KNOWN_SUFFIXES = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'] as const

export type QuotaBadgeState =
  | 'within'
  | 'near'
  | 'below_reserve'
  | 'over'
  | 'no_limit'
  | 'stale'
  | 'unknown'

export interface QuotaBadgeInfo {
  state: QuotaBadgeState
  remainingPercent: number | null
  usedPercent: number | null
  label: string
  tooltip: string
  willAutoSkip: boolean
  tone: 'ok' | 'warn' | 'danger' | 'muted'
}

export interface ResolvedModelSelection {
  baseModelId: string
  effort: string
  fast: boolean
  supportsFast: boolean
  resolvedModelId: string
  option: StreamModelOption | null
  isCustomModel: boolean
  defaultEffort: string | null
  supportedEfforts: StreamReasoningEffortOption[]
}

export function isTruthyFastFlag(value: unknown): boolean {
  if (typeof value === 'boolean') return value
  if (typeof value === 'number') return value === 1
  if (typeof value === 'string') {
    return ['1', 'true', 'yes', 'on', 'y', 'fast'].includes(value.trim().toLowerCase())
  }
  return false
}

export function claudeModelSupportsFast(modelId: string | null | undefined, env?: Readonly<Record<string, string>> | null): boolean {
  if (env) {
    const baseUrl = (env.ANTHROPIC_BASE_URL || env.anthropic_base_url || '').trim().toLowerCase()
    if (baseUrl && !baseUrl.includes('anthropic.com')) return false
  }
  const clean = (modelId ?? '').trim().toLowerCase()
  if (!clean || clean === 'default' || clean === 'opus') return true
  return /opus-4[-.]8|opus-5/i.test(clean)
}

export function isCatalogProvider(value: string | null | undefined): value is ModelCatalogProviderId {
  return Boolean(value && value in PROVIDER_METADATA)
}

export function providerLabel(provider: string | null | undefined): string {
  if (!provider) return ''
  if (isCatalogProvider(provider)) return PROVIDER_METADATA[provider].label
  return provider
}

export function effortLabel(effort: string | null | undefined): string {
  const clean = (effort ?? '').trim()
  if (!clean) return 'Default'
  const lower = clean.toLowerCase()
  if (EFFORT_LABELS[lower]) return EFFORT_LABELS[lower]
  return clean
    .split(/[_-]+/)
    .filter(Boolean)
    .map(part => part[0].toUpperCase() + part.slice(1))
    .join(' ')
}

export function effortLabelWithId(effort: string): string {
  const clean = effort.trim()
  if (!clean) return 'Default'
  const lower = clean.toLowerCase()
  const display = EFFORT_LABELS[lower]
  return display ? `${display} (${clean})` : clean
}

export function defaultProviderCatalogEntry(provider: ModelCatalogProviderId): ProviderCatalogEntry {
  const meta = PROVIDER_METADATA[provider]
  return {
    provider: meta.provider,
    label: meta.label,
    default_model: null,
    models: [],
    model_options: [],
    supports_effort: meta.supports_effort,
    effort_mode: meta.effort_mode,
    effort_options: [...meta.effort_options],
    supports_fast: meta.supports_fast,
    model_env_key: meta.model_env_key,
    effort_env_key: meta.effort_env_key,
    fast_env_key: meta.fast_env_key,
    quota_state: null,
    quota_summary: null,
  }
}

export function normalizeQuotaReservePercent(value: unknown, fallback = DEFAULT_QUOTA_RESERVE_PERCENT): number {
  if (typeof value !== 'number' && typeof value !== 'string') return fallback
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) return fallback
  return Math.max(MIN_QUOTA_RESERVE_PERCENT, Math.min(MAX_QUOTA_RESERVE_PERCENT, Math.round(parsed)))
}

function normalizeEffortOption(raw: unknown): StreamReasoningEffortOption | null {
  if (typeof raw === 'string') {
    const id = raw.trim()
    return id ? { id, label: effortLabel(id) } : null
  }
  if (!raw || typeof raw !== 'object') return null
  const record = raw as Record<string, unknown>
  const id = typeof record.id === 'string' ? record.id.trim() : ''
  if (!id) return null
  const label = typeof record.label === 'string' && record.label.trim() ? record.label.trim() : effortLabel(id)
  const description = typeof record.description === 'string' ? record.description : null
  const providerModelId =
    typeof record.provider_model_id === 'string' && record.provider_model_id.trim()
      ? record.provider_model_id.trim()
      : null
  const fastProviderModelId =
    typeof record.fast_provider_model_id === 'string' && record.fast_provider_model_id.trim()
      ? record.fast_provider_model_id.trim()
      : null
  return {
    id,
    label,
    description,
    provider_model_id: providerModelId,
    ...(fastProviderModelId ? { fast_provider_model_id: fastProviderModelId } : {}),
  }
}

function normalizeModelOption(raw: unknown): StreamModelOption | null {
  if (typeof raw === 'string') {
    const id = raw.trim()
    if (!id) return null
    return {
      id,
      label: id,
      description: null,
      provider_model_id: id,
      supports_fast: false,
      default_reasoning_effort: null,
      supported_reasoning_efforts: [],
    }
  }
  if (!raw || typeof raw !== 'object') return null
  const record = raw as Record<string, unknown>
  const id = typeof record.id === 'string' ? record.id.trim() : ''
  if (!id) return null
  const label = typeof record.label === 'string' && record.label.trim() ? record.label.trim() : id
  const providerModelId =
    typeof record.provider_model_id === 'string' && record.provider_model_id.trim()
      ? record.provider_model_id.trim()
      : id
  const fastProviderModelId =
    typeof record.fast_provider_model_id === 'string' && record.fast_provider_model_id.trim()
      ? record.fast_provider_model_id.trim()
      : null
  const supportsFast = Boolean(record.supports_fast) || Boolean(fastProviderModelId)
  const defaultEffort =
    typeof record.default_reasoning_effort === 'string' && record.default_reasoning_effort.trim()
      ? record.default_reasoning_effort.trim()
      : null
  const rawEfforts = Array.isArray(record.supported_reasoning_efforts)
    ? record.supported_reasoning_efforts
    : []
  const seenEfforts = new Set<string>()
  const supportedEfforts: StreamReasoningEffortOption[] = []
  for (const item of rawEfforts) {
    const normalized = normalizeEffortOption(item)
    if (normalized && !seenEfforts.has(normalized.id)) {
      seenEfforts.add(normalized.id)
      supportedEfforts.push(normalized)
    }
  }
  return {
    id,
    label,
    description: typeof record.description === 'string' ? record.description : null,
    provider_model_id: providerModelId,
    supports_fast: supportsFast,
    ...(fastProviderModelId ? { fast_provider_model_id: fastProviderModelId } : {}),
    default_reasoning_effort: defaultEffort,
    supported_reasoning_efforts: supportedEfforts,
  }
}

/**
 * Build rich StreamModelOption[] from a flat legacy models: string[] list.
 * Groups MASO `_reasoning_<effort>` variants and Cursor `-<effort>` suffixes onto
 * their base model when the base model is also present in the list.
 */
export function synthesizeModelOptionsFromIds(
  provider: ModelCatalogProviderId,
  rawIds: readonly string[],
  providerEffortOptions: readonly string[] = [],
): StreamModelOption[] {
  const cleanIds: string[] = []
  const seen = new Set<string>()
  for (const item of rawIds) {
    const id = typeof item === 'string' ? item.trim() : ''
    if (id && !seen.has(id)) {
      seen.add(id)
      cleanIds.push(id)
    }
  }
  if (cleanIds.length === 0) return []

  const idSet = new Set(cleanIds)
  const meta = PROVIDER_METADATA[provider]

  if (meta.effort_mode === 'model_variants') {
    const grouped = new Map<string, StreamModelOption>()
    const consumedVariants = new Set<string>()

    for (const id of cleanIds) {
      const match = id.match(/^(.+)_reasoning_([a-z0-9_-]+)$/i)
      if (match && idSet.has(match[1])) {
        consumedVariants.add(id)
      }
    }

    for (const id of cleanIds) {
      if (consumedVariants.has(id)) continue
      grouped.set(id, {
        id,
        label: id,
        description: null,
        provider_model_id: id,
        default_reasoning_effort: null,
        supported_reasoning_efforts: [],
      })
    }

    for (const id of cleanIds) {
      if (!consumedVariants.has(id)) continue
      const match = id.match(/^(.+)_reasoning_([a-z0-9_-]+)$/i)
      if (!match) continue
      const baseId = match[1]
      const effortId = match[2].toLowerCase()
      const base = grouped.get(baseId)
      if (!base) continue
      if (!base.supported_reasoning_efforts.some(item => item.id === effortId)) {
        base.supported_reasoning_efforts.push({
          id: effortId,
          label: effortLabel(effortId),
          provider_model_id: id,
        })
      }
    }
    return [...grouped.values()]
  }

  if (meta.effort_mode === 'model_id_suffix') {
    const grouped = new Map<string, StreamModelOption>()
    const consumedSuffixes = new Set<string>()
    const suffixPattern = new RegExp(`^(.+)-(${CURSOR_KNOWN_SUFFIXES.join('|')})(-fast)?$`, 'i')
    const stemCounts = new Map<string, number>()

    for (const id of cleanIds) {
      const match = id.match(suffixPattern)
      if (match) {
        stemCounts.set(match[1], (stemCounts.get(match[1]) ?? 0) + 1)
      }
    }

    for (const id of cleanIds) {
      if (id.endsWith('-fast') && idSet.has(id.slice(0, -5))) {
        consumedSuffixes.add(id)
        continue
      }
      const match = id.match(suffixPattern)
      if (match && (idSet.has(match[1]) || (stemCounts.get(match[1]) ?? 0) >= 2)) {
        consumedSuffixes.add(id)
      }
    }

    for (const id of cleanIds) {
      if (consumedSuffixes.has(id)) continue
      const fastPairId = idSet.has(`${id}-fast`) ? `${id}-fast` : null
      grouped.set(id, {
        id,
        label: id,
        description: null,
        provider_model_id: id,
        supports_fast: Boolean(fastPairId),
        ...(fastPairId ? { fast_provider_model_id: fastPairId } : {}),
        default_reasoning_effort: null,
        supported_reasoning_efforts: [],
      })
    }

    for (const id of cleanIds) {
      if (!consumedSuffixes.has(id)) continue
      const match = id.match(suffixPattern)
      if (!match) continue
      const baseId = match[1]
      const effortId = match[2].toLowerCase()
      const isFast = Boolean(match[3])
      let base = grouped.get(baseId)
      if (!base) {
        base = {
          id: baseId,
          label: baseId,
          description: null,
          provider_model_id: isFast ? `${baseId}-${effortId}` : id,
          supports_fast: isFast,
          ...(isFast ? { fast_provider_model_id: id } : {}),
          default_reasoning_effort: effortId,
          supported_reasoning_efforts: [],
        }
        grouped.set(baseId, base)
      }
      if (isFast) {
        base.supports_fast = true
        if (!base.fast_provider_model_id || effortId === 'medium' || (effortId === 'high' && !base.fast_provider_model_id.endsWith('-medium-fast'))) {
          base.fast_provider_model_id = id
        }
      } else if (effortId === 'medium' || (effortId === 'high' && base.default_reasoning_effort !== 'medium')) {
        base.default_reasoning_effort = effortId
        base.provider_model_id = id
      }
      const existingEffort = base.supported_reasoning_efforts.find(item => item.id === effortId)
      if (!existingEffort) {
        base.supported_reasoning_efforts.push({
          id: effortId,
          label: effortLabel(effortId),
          provider_model_id: isFast ? `${baseId}-${effortId}` : id,
          ...(isFast ? { fast_provider_model_id: id } : {}),
        })
      } else if (isFast) {
        existingEffort.fast_provider_model_id = id
      } else {
        existingEffort.provider_model_id = id
      }
    }
    return [...grouped.values()]
  }

  const sharedEfforts: StreamReasoningEffortOption[] =
    meta.effort_mode === 'env_key'
      ? (providerEffortOptions.length > 0 ? providerEffortOptions : meta.effort_options).map(id => ({
          id,
          label: effortLabel(id),
        }))
      : []

  return cleanIds.map(id => ({
    id,
    label: id,
    description: null,
    provider_model_id: id,
    supports_fast: provider === 'claude' ? claudeModelSupportsFast(id) : provider === 'codex',
    default_reasoning_effort: null,
    supported_reasoning_efforts: sharedEfforts.map(item => ({ ...item })),
  }))
}

function normalizeQuotaLimit(raw: unknown): CatalogQuotaLimit | null {
  if (!raw || typeof raw !== 'object') return null
  const record = raw as Record<string, unknown>
  const scope = typeof record.scope === 'string' ? record.scope : ''
  const label = typeof record.label === 'string' ? record.label : scope
  const state = typeof record.state === 'string' ? record.state : 'unknown'
  const numOrNull = (v: unknown): number | null =>
    typeof v === 'number' && Number.isFinite(v) ? v : null
  const used = numOrNull(record.used) ?? numOrNull(record.used_percent)
  const remaining = numOrNull(record.remaining) ?? numOrNull(record.remaining_percent)
  return {
    scope,
    label,
    state,
    used,
    remaining,
    used_percent: numOrNull(record.used_percent) ?? used,
    remaining_percent: numOrNull(record.remaining_percent) ?? remaining,
    resets_at: typeof record.resets_at === 'string' ? record.resets_at : null,
  }
}

export function normalizeQuotaSummary(raw: unknown): CatalogQuotaSummary | null {
  if (!raw || typeof raw !== 'object') return null
  const record = raw as Record<string, unknown>
  const state = typeof record.state === 'string' ? record.state : 'unknown'
  const limits = Array.isArray(record.limits)
    ? record.limits.map(normalizeQuotaLimit).filter((item): item is CatalogQuotaLimit => item !== null)
    : []
  const summary: CatalogQuotaSummary = {
    state,
    available: typeof record.available === 'boolean'
      ? record.available
      : state !== 'over' && state !== 'not_configured' && state !== 'unknown',
    stale: Boolean(record.stale),
    enforcing: typeof record.enforcing === 'boolean' ? record.enforcing : null,
    limits,
  }
  if (typeof record.plan === 'string' && record.plan.trim()) {
    summary.plan = record.plan.trim()
  }
  if (typeof record.credit_balance === 'string' && record.credit_balance.trim()) {
    summary.credit_balance = record.credit_balance.trim()
  }
  return summary
}

export function normalizeProviderCatalogEntry(raw: unknown): ProviderCatalogEntry | null {
  if (!raw || typeof raw !== 'object') return null
  const record = raw as Record<string, unknown>
  const rawProvider = typeof record.provider === 'string' ? record.provider.trim().toLowerCase() : ''
  if (!isCatalogProvider(rawProvider)) return null

  const meta = PROVIDER_METADATA[rawProvider]
  const rawEffortMode = typeof record.effort_mode === 'string' ? record.effort_mode.trim() : ''
  const effortMode: ProviderEffortMode =
    rawEffortMode === 'env_key' ||
    rawEffortMode === 'model_variants' ||
    rawEffortMode === 'model_id_suffix' ||
    rawEffortMode === 'none'
      ? rawEffortMode
      : meta.effort_mode

  const rawModels = Array.isArray(record.models)
    ? record.models.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())).map(s => s.trim())
    : []

  const rawEffortOptions = Array.isArray(record.effort_options)
    ? record.effort_options.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())).map(s => s.trim())
    : []

  const rawModelOptions = Array.isArray(record.model_options)
    ? record.model_options.map(normalizeModelOption).filter((item): item is StreamModelOption => item !== null)
    : []

  const modelOptions =
    rawModelOptions.length > 0
      ? rawModelOptions
      : synthesizeModelOptionsFromIds(rawProvider, rawModels, rawEffortOptions)

  const models =
    rawModels.length > 0
      ? rawModels
      : modelOptions.map(option => option.id)

  const derivedEffortOptions =
    rawEffortOptions.length > 0
      ? rawEffortOptions
      : (() => {
          const collected: string[] = []
          for (const opt of modelOptions) {
            for (const eff of opt.supported_reasoning_efforts) {
              if (!collected.includes(eff.id)) collected.push(eff.id)
            }
          }
          if (collected.length > 0) return collected
          return effortMode === 'none' ? [] : [...meta.effort_options]
        })()

  const supportsEffort =
    typeof record.supports_effort === 'boolean'
      ? record.supports_effort || effortMode === 'model_variants' || effortMode === 'model_id_suffix'
      : effortMode !== 'none'

  const quotaSummary = normalizeQuotaSummary(record.quota_summary)
  const quotaState =
    typeof record.quota_state === 'string' && record.quota_state.trim()
      ? record.quota_state.trim()
      : quotaSummary?.state ?? null

  const defaultModel =
    typeof record.default_model === 'string' && record.default_model.trim()
      ? record.default_model.trim()
      : null

  const supportsFast =
    typeof record.supports_fast === 'boolean'
      ? record.supports_fast || modelOptions.some(opt => Boolean(opt.supports_fast))
      : meta.supports_fast || modelOptions.some(opt => Boolean(opt.supports_fast))

  const fastEnvKey =
    typeof record.fast_env_key === 'string'
      ? record.fast_env_key
      : record.fast_env_key === null
        ? null
        : meta.fast_env_key

  return {
    provider: rawProvider,
    label: typeof record.label === 'string' && record.label.trim() ? record.label.trim() : meta.label,
    default_model: defaultModel,
    models,
    model_options: modelOptions,
    supports_effort: effortMode === 'none' ? false : supportsEffort,
    effort_mode: effortMode,
    effort_options: effortMode === 'none' ? [] : derivedEffortOptions,
    supports_fast: supportsFast,
    model_env_key:
      typeof record.model_env_key === 'string'
        ? record.model_env_key
        : record.model_env_key === null
          ? null
          : meta.model_env_key,
    effort_env_key:
      typeof record.effort_env_key === 'string'
        ? record.effort_env_key
        : record.effort_env_key === null
          ? null
          : meta.effort_env_key,
    fast_env_key: fastEnvKey,
    quota_state: quotaState,
    quota_summary: quotaSummary,
  }
}

export function normalizeModelCatalogResponse(raw: unknown): ModelCatalogResponse {
  if (!raw || typeof raw !== 'object') {
    return {
      providers: CATALOG_PROVIDERS.map(defaultProviderCatalogEntry),
      quota_reserve_percent: DEFAULT_QUOTA_RESERVE_PERCENT,
    }
  }
  const record = raw as Record<string, unknown>
  const rawProviders = Array.isArray(record.providers) ? record.providers : []
  const normalized: ProviderCatalogEntry[] = []
  const seen = new Set<ModelCatalogProviderId>()
  for (const item of rawProviders) {
    const entry = normalizeProviderCatalogEntry(item)
    if (entry && !seen.has(entry.provider)) {
      seen.add(entry.provider)
      normalized.push(entry)
    }
  }
  return {
    providers: normalized,
    quota_reserve_percent: normalizeQuotaReservePercent(
      record.quota_reserve_percent ?? (record.settings as Record<string, unknown> | undefined)?.quota_reserve_percent,
    ),
  }
}

/** Merge a `/api/quota` payload into normalized provider entries when `quota_summary` is missing. */
export function mergeQuotaIntoProviders(
  providers: readonly ProviderCatalogEntry[],
  quotaPayload: unknown,
): ProviderCatalogEntry[] {
  if (!quotaPayload || typeof quotaPayload !== 'object') return [...providers]
  const rawList = Array.isArray((quotaPayload as Record<string, unknown>).providers)
    ? ((quotaPayload as Record<string, unknown>).providers as unknown[])
    : []
  const byProvider = new Map<string, CatalogQuotaSummary>()
  for (const item of rawList) {
    if (!item || typeof item !== 'object') continue
    const rec = item as Record<string, unknown>
    const key = typeof rec.provider === 'string' ? rec.provider.trim().toLowerCase() : ''
    if (!key) continue
    const summary = normalizeQuotaSummary(rec)
    if (summary) byProvider.set(key, summary)
  }
  return providers.map(entry => {
    if (entry.quota_summary) return entry
    const merged = byProvider.get(entry.provider === 'traex' ? 'codex' : entry.provider)
    if (!merged) return entry
    return {
      ...entry,
      quota_state: entry.quota_state ?? merged.state,
      quota_summary: merged,
    }
  })
}

export function matchesCatalogModelOption(
  option: Pick<StreamModelOption, 'id' | 'provider_model_id' | 'fast_provider_model_id' | 'supports_fast' | 'supported_reasoning_efforts'>,
  modelId: string | null | undefined,
): boolean {
  const clean = (modelId ?? '').trim()
  if (!clean) return false
  if (option.id === clean || option.provider_model_id === clean || option.fast_provider_model_id === clean) return true
  if (option.supported_reasoning_efforts?.some(eff => eff.provider_model_id === clean || eff.fast_provider_model_id === clean)) {
    return true
  }
  if (option.supports_fast && clean.endsWith('-fast')) {
    const stem = clean.slice(0, -5)
    if (option.id === stem || option.provider_model_id === stem) return true
    return Boolean(option.supported_reasoning_efforts?.some(eff => eff.provider_model_id === stem || `${option.id}-${eff.id}` === stem))
  }
  return false
}

export function findCatalogModelOption(
  options: readonly StreamModelOption[],
  modelId: string | null | undefined,
): { option: StreamModelOption; matchedEffort: string | null; matchedFast: boolean } | null {
  const clean = (modelId ?? '').trim()
  if (!clean) return null
  for (const option of options) {
    if (option.id === clean) {
      const exactVariant = option.supported_reasoning_efforts.find(
        eff => eff.provider_model_id === clean && option.id !== option.provider_model_id,
      )
      return { option, matchedEffort: exactVariant?.id ?? null, matchedFast: false }
    }
    const matched = option.supported_reasoning_efforts.find(eff => eff.provider_model_id === clean)
    if (matched) {
      return { option, matchedEffort: matched.id, matchedFast: false }
    }
    const matchedFastEffort = option.supported_reasoning_efforts.find(eff => eff.fast_provider_model_id === clean)
    if (matchedFastEffort) {
      return { option, matchedEffort: matchedFastEffort.id, matchedFast: true }
    }
    if (option.provider_model_id === clean) {
      return { option, matchedEffort: option.default_reasoning_effort ?? null, matchedFast: false }
    }
    if (option.fast_provider_model_id === clean) {
      return { option, matchedEffort: option.default_reasoning_effort ?? null, matchedFast: true }
    }
  }
  // Fallback for Cursor `<stem>-fast` or `<stem>-<effort>-fast` when matched against a fast-capable option
  if (clean.endsWith('-fast')) {
    const withoutFast = clean.slice(0, -5)
    for (const option of options) {
      if (!option.supports_fast) continue
      if (option.id === withoutFast || option.provider_model_id === withoutFast) {
        return { option, matchedEffort: option.default_reasoning_effort ?? null, matchedFast: true }
      }
      const matched = option.supported_reasoning_efforts.find(
        eff => eff.provider_model_id === withoutFast || `${option.id}-${eff.id}` === withoutFast,
      )
      if (matched) {
        return { option, matchedEffort: matched.id, matchedFast: true }
      }
    }
  }
  // Fallback for MASO `<base>_reasoning_<effort>` when backend option omitted provider_model_id
  const variantMatch = clean.match(/^(.+)_reasoning_([a-z0-9_-]+)$/i)
  if (variantMatch) {
    const [, baseId, effortId] = variantMatch
    const baseOption = options.find(opt => opt.id === baseId || opt.provider_model_id === baseId)
    if (baseOption) {
      const normalizedEffort = effortId.toLowerCase()
      const validEffort = baseOption.supported_reasoning_efforts.find(e => e.id.toLowerCase() === normalizedEffort)
      if (validEffort) {
        return { option: baseOption, matchedEffort: validEffort.id, matchedFast: false }
      }
    }
  }
  return null
}

export function getSupportedEffortsForModel(
  providerEntry: Pick<ProviderCatalogEntry, 'provider' | 'effort_mode' | 'effort_options' | 'model_options'>,
  modelId: string | null | undefined,
): StreamReasoningEffortOption[] {
  if (providerEntry.effort_mode === 'none') return []
  const clean = (modelId ?? '').trim()
  const matched = clean ? findCatalogModelOption(providerEntry.model_options, clean) : null

  if (matched) {
    if (matched.option.supported_reasoning_efforts.length > 0) {
      return matched.option.supported_reasoning_efforts
    }
    if (providerEntry.effort_mode === 'model_variants' || providerEntry.effort_mode === 'model_id_suffix') {
      return []
    }
  }

  if (providerEntry.effort_mode === 'env_key') {
    const fallbackEfforts =
      providerEntry.effort_options.length > 0
        ? providerEntry.effort_options
        : PROVIDER_METADATA[providerEntry.provider].effort_options
    return fallbackEfforts.map(id => ({ id, label: effortLabel(id) }))
  }

  // Variant/suffix providers require a known model with variants; never invent bogus suffixes.
  return []
}

export function resolveVariantModelIdForOption(
  provider: ModelCatalogProviderId,
  option: Pick<StreamModelOption, 'id' | 'provider_model_id' | 'default_reasoning_effort' | 'supported_reasoning_efforts'>,
  effort: string | null | undefined,
): string {
  const cleanEffort = (effort ?? '').trim()
  const mode = PROVIDER_METADATA[provider].effort_mode
  if (mode === 'model_variants' || mode === 'model_id_suffix') {
    if (cleanEffort) {
      const matched = option.supported_reasoning_efforts?.find(item => item.id === cleanEffort)
      if (matched?.provider_model_id) return matched.provider_model_id
    }
    const defaultEff = option.default_reasoning_effort
    if (defaultEff) {
      const fallback = option.supported_reasoning_efforts?.find(item => item.id === defaultEff)
      if (fallback?.provider_model_id) return fallback.provider_model_id
    }
  }
  return option.provider_model_id || option.id
}

export function getModelSupportsFast(
  providerEntry: ProviderCatalogEntry,
  modelId: string | null | undefined,
): boolean {
  const clean = (modelId ?? '').trim()
  if (clean) {
    const found = findCatalogModelOption(providerEntry.model_options, clean)
    if (found) return Boolean(found.option.supports_fast)
    if (providerEntry.provider === 'claude') return claudeModelSupportsFast(clean)
    if (providerEntry.provider === 'cursor') return clean.endsWith('-fast')
    return false
  }
  if (providerEntry.fast_env_key) {
    const defId = providerEntry.default_model || providerEntry.model_options[0]?.id || ''
    if (defId) {
      const defOpt = providerEntry.model_options.find(opt => opt.id === defId)
      if (defOpt) return Boolean(defOpt.supports_fast)
    }
    if (providerEntry.provider === 'claude') return true
    if (providerEntry.provider === 'codex') {
      return providerEntry.model_options.length === 0 || Boolean(providerEntry.model_options[0]?.supports_fast)
    }
  }
  return false
}

export function resolveModelSelection(
  providerEntry: ProviderCatalogEntry,
  rawModel: string | null | undefined,
  rawEffort: string | null | undefined,
  rawFast: boolean | string | null | undefined = false,
): ResolvedModelSelection {
  const cleanModel = (rawModel ?? '').trim()
  const cleanEffort = (rawEffort ?? '').trim()
  const found = cleanModel ? findCatalogModelOption(providerEntry.model_options, cleanModel) : null
  const option = found?.option ?? null
  const baseModelId = option ? option.id : cleanModel
  const supportedEfforts = getSupportedEffortsForModel(providerEntry, baseModelId)
  const isCustomModel = Boolean(cleanModel && !option)

  let effectiveEffort = ''
  if (providerEntry.effort_mode === 'none') {
    effectiveEffort = ''
  } else if (providerEntry.effort_mode === 'env_key') {
    effectiveEffort = cleanEffort
    if (
      effectiveEffort &&
      supportedEfforts.length > 0 &&
      !supportedEfforts.some(e => e.id === effectiveEffort)
    ) {
      effectiveEffort = ''
    }
  } else {
    // model_variants / model_id_suffix:
    // 1. An explicit variant/suffixed ID (`found.matchedEffort`) defines its own effort.
    // 2. Unknown custom models (`!option`) have 0 advertised variants, so clear stale effort.
    if (found?.matchedEffort) {
      effectiveEffort = found.matchedEffort
    } else if (!option) {
      effectiveEffort = ''
    } else if (cleanEffort && supportedEfforts.some(e => e.id === cleanEffort)) {
      effectiveEffort = cleanEffort
    } else {
      effectiveEffort = ''
    }
  }

  let supportsFast = option
    ? Boolean(option.supports_fast)
    : getModelSupportsFast(providerEntry, cleanModel)
  if (
    option &&
    providerEntry.effort_mode === 'model_id_suffix' &&
    effectiveEffort &&
    option.supported_reasoning_efforts.some(e => Boolean(e.fast_provider_model_id))
  ) {
    const effOpt = option.supported_reasoning_efforts.find(e => e.id === effectiveEffort)
    supportsFast = Boolean(effOpt?.fast_provider_model_id)
  }
  const requestedFast = Boolean(found?.matchedFast) || isTruthyFastFlag(rawFast)
  const effectiveFast = supportsFast ? requestedFast : false

  let resolvedModelId = baseModelId
  if (option && (providerEntry.effort_mode === 'model_variants' || providerEntry.effort_mode === 'model_id_suffix')) {
    if (effectiveEffort) {
      const effOpt = option.supported_reasoning_efforts.find(e => e.id === effectiveEffort)
      if (providerEntry.effort_mode === 'model_id_suffix' && effectiveFast) {
        resolvedModelId =
          effOpt?.fast_provider_model_id ||
          effOpt?.provider_model_id ||
          option.fast_provider_model_id ||
          option.provider_model_id ||
          option.id
      } else if (effOpt?.provider_model_id) {
        resolvedModelId = effOpt.provider_model_id
      } else if (providerEntry.effort_mode === 'model_variants') {
        resolvedModelId = `${option.provider_model_id || option.id}_reasoning_${effectiveEffort}`
      } else {
        resolvedModelId = `${option.provider_model_id || option.id}-${effectiveEffort}`
      }
    } else if (providerEntry.effort_mode === 'model_id_suffix' && effectiveFast) {
      resolvedModelId = option.fast_provider_model_id || option.provider_model_id || option.id
    } else {
      resolvedModelId = option.provider_model_id || option.id
    }
  }

  return {
    baseModelId,
    effort: effectiveEffort,
    fast: effectiveFast,
    supportsFast,
    resolvedModelId,
    option,
    isCustomModel,
    defaultEffort: option?.default_reasoning_effort ?? null,
    supportedEfforts,
  }
}

export function readModelSelectionFromEnv(
  providerEntry: ProviderCatalogEntry,
  envMap: Readonly<Record<string, string>> | null | undefined,
): ResolvedModelSelection {
  const env = envMap ?? {}
  const modelKey = providerEntry.model_env_key
  const effortKey = providerEntry.effort_env_key
  const fastKey = providerEntry.fast_env_key ?? PROVIDER_METADATA[providerEntry.provider]?.fast_env_key ?? null

  let rawModel = modelKey ? (env[modelKey] ?? '') : ''
  let rawEffort = effortKey ? (env[effortKey] ?? '') : ''
  const rawFast = fastKey ? (env[fastKey] ?? '') : ''

  // Legacy compatibility for TraeX presets using either CODEX_* or TRAEX_* keys
  if (providerEntry.provider === 'traex') {
    if (!rawModel) rawModel = env.CODEX_MODEL || env.TRAEX_MODEL || ''
    if (!rawEffort) rawEffort = env.CODEX_REASONING_EFFORT || env.TRAEX_REASONING_EFFORT || ''
  }

  return resolveModelSelection(providerEntry, rawModel, rawEffort, rawFast)
}

export function materializeProviderEnvUpdates(
  providerEntry: ProviderCatalogEntry,
  rawModel: string | null | undefined,
  rawEffort: string | null | undefined,
  rawFast: boolean | string | null | undefined = false,
): Record<string, string> {
  const resolved = resolveModelSelection(providerEntry, rawModel, rawEffort, rawFast)
  const updates: Record<string, string> = {}
  if (providerEntry.model_env_key) {
    updates[providerEntry.model_env_key] = resolved.resolvedModelId
  }
  if (providerEntry.effort_env_key) {
    updates[providerEntry.effort_env_key] = resolved.effort
  }
  const fastKey = providerEntry.fast_env_key ?? PROVIDER_METADATA[providerEntry.provider]?.fast_env_key ?? null
  if (fastKey) {
    updates[fastKey] = resolved.fast ? '1' : ''
  }
  if (providerEntry.provider === 'traex') {
    if (!resolved.resolvedModelId) {
      updates.CODEX_MODEL = ''
      updates.TRAEX_MODEL = ''
    }
    if (!resolved.effort) {
      updates.CODEX_REASONING_EFFORT = ''
      updates.TRAEX_REASONING_EFFORT = ''
    }
  }
  return updates
}

function formatEnvAssignmentValue(value: string): string {
  if (!value) return ''
  if (/^\s|\s$|['"\n\r]/.test(value)) {
    return `'${value.replace(/'/g, "'\"'\"'")}'`
  }
  return value
}

/**
 * Non-destructively update specific keys inside raw KEY=VALUE env text.
 * Preserves comments, blank lines, quoting on unrelated keys, and deduplicates
 * repeated assignments (including `export KEY=...`) for updated keys.
 */
export function updateEnvTextLines(
  envText: string,
  updates: Readonly<Record<string, string>>,
): string {
  const targetKeys = new Set(Object.keys(updates))
  if (targetKeys.size === 0) return envText

  const sourceLines = envText ? envText.split(/\r?\n/) : []
  const outputLines: string[] = []
  const emitted = new Set<string>()
  const assignRe = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=/

  for (const line of sourceLines) {
    const match = line.match(assignRe)
    if (!match || !targetKeys.has(match[1])) {
      outputLines.push(line)
      continue
    }
    const key = match[1]
    if (emitted.has(key)) continue
    emitted.add(key)
    const nextValue = (updates[key] ?? '').trim()
    if (nextValue) {
      outputLines.push(`${key}=${formatEnvAssignmentValue(nextValue)}`)
    }
  }

  for (const [key, rawValue] of Object.entries(updates)) {
    if (emitted.has(key)) continue
    const nextValue = (rawValue ?? '').trim()
    if (nextValue) {
      outputLines.push(`${key}=${formatEnvAssignmentValue(nextValue)}`)
    }
  }

  return outputLines.join('\n')
}

export function applyModelSelectionToEnvText(
  providerEntry: ProviderCatalogEntry,
  envText: string,
  rawModel: string | null | undefined,
  rawEffort: string | null | undefined,
  rawFast: boolean | string | null | undefined = false,
): string {
  const updates = materializeProviderEnvUpdates(providerEntry, rawModel, rawEffort, rawFast)
  return updateEnvTextLines(envText, updates)
}

export function serializeCandidatePreference(
  providerEntry: ProviderCatalogEntry,
  rawModel: string | null | undefined,
  rawEffort: string | null | undefined,
  rawFast: boolean | string | null | undefined = false,
  rawEnvPreset?: string | null,
): SubagentModelPreference {
  const resolved = resolveModelSelection(providerEntry, rawModel, rawEffort, rawFast)
  const fastField = resolved.fast ? { fast: true } : {}
  const envPreset = rawEnvPreset?.trim()
  const envPresetField = envPreset ? { env_preset: envPreset } : {}
  if (providerEntry.effort_mode === 'none') {
    return {
      provider: providerEntry.provider,
      model: resolved.baseModelId || null,
      effort: null,
      ...fastField,
      ...envPresetField,
    }
  }
  if (providerEntry.effort_mode === 'env_key') {
    return {
      provider: providerEntry.provider,
      model: resolved.baseModelId || null,
      effort: resolved.effort || null,
      ...fastField,
      ...envPresetField,
    }
  }
  // model_variants / model_id_suffix: effort requires a concrete model
  if (!resolved.baseModelId) {
    return {
      provider: providerEntry.provider,
      model: null,
      effort: null,
      ...fastField,
      ...envPresetField,
    }
  }
  return {
    provider: providerEntry.provider,
    model: resolved.baseModelId,
    effort: resolved.effort || null,
    ...fastField,
    ...envPresetField,
  }
}

function canonicalModelBaseKey(raw: string | null | undefined): string {
  const clean = (raw ?? '').trim().toLowerCase()
  if (!clean) return ''
  return clean
    .replace(/-fast$/i, '')
    .replace(/(?:[_-](?:reasoning|thinking))(?:[_-][a-z0-9]+)?$/i, '')
    .replace(/-(?:low|medium|high|xhigh|max|ultra)$/i, '')
}

export function computeProviderQuotaBadge(
  providerEntry:
    | (Pick<ProviderCatalogEntry, 'provider' | 'label' | 'quota_state' | 'quota_summary'> &
        Partial<Pick<ProviderCatalogEntry, 'default_model' | 'model_options' | 'models'>>)
    | null
    | undefined,
  reservePercent = DEFAULT_QUOTA_RESERVE_PERCENT,
  modelId?: string | null,
): QuotaBadgeInfo {
  const reserve = normalizeQuotaReservePercent(reservePercent)
  if (!providerEntry) {
    return {
      state: 'unknown',
      remainingPercent: null,
      usedPercent: null,
      label: 'Unknown',
      tooltip: 'Quota status unavailable',
      willAutoSkip: false,
      tone: 'muted',
    }
  }

  const summary = providerEntry.quota_summary ?? null
  let rawState = (summary?.state || providerEntry.quota_state || '').trim().toLowerCase()

  // Extract matching model limit first (for per-model endpoint quotas like MASO),
  // otherwise fall back to the most constrained provider-wide limit.
  let minRemaining: number | null = null
  let correspondingUsed: number | null = null
  let constrainingLimit: CatalogQuotaLimit | null = null
  const effectiveModelId =
    modelId && modelId.trim()
      ? modelId
      : providerEntry.provider === 'maso'
        ? providerEntry.default_model ||
          providerEntry.model_options?.[0]?.id ||
          providerEntry.models?.[0] ||
          null
        : modelId
  const requestedBase = canonicalModelBaseKey(effectiveModelId)

  let candidateLimits = summary?.limits ?? []
  if (summary?.limits?.length) {
    if (requestedBase || providerEntry.provider === 'antigravity' || providerEntry.provider === 'maso') {
      let matched = requestedBase
        ? summary.limits.filter((limit) => {
            const labelBase = canonicalModelBaseKey(limit.label)
            const scopeBase = canonicalModelBaseKey(limit.scope)
            return labelBase === requestedBase || scopeBase === requestedBase
          })
        : []
      if (matched.length === 0 && providerEntry.provider === 'antigravity') {
        const isThirdParty = ['claude', 'gpt', '3p', 'sonnet', 'opus'].some(tag =>
          requestedBase.includes(tag),
        )
        const groupTags = isThirdParty ? ['3p', 'claude', 'gpt', 'third'] : ['gemini']
        matched = summary.limits.filter((limit) => {
          const haystack = `${limit.scope} ${limit.label}`.toLowerCase()
          return groupTags.some(tag => haystack.includes(tag))
        })
      }
      if (matched.length > 0) {
        candidateLimits = matched
        // Reflect the matched model/group's own state rather than inheriting an unrelated model's 'over'
        if (matched.every(item => (item.state ?? '').toLowerCase() === 'no_limit')) {
          rawState = 'no_limit'
        } else if (matched.some(item => (item.state ?? '').toLowerCase() === 'over')) {
          rawState = 'over'
        } else if (matched.some(item => (item.state ?? '').toLowerCase() === 'near')) {
          rawState = 'near'
        } else if (matched.some(item => (item.state ?? '').toLowerCase() === 'within')) {
          rawState = 'within'
        } else {
          rawState = 'unknown'
        }
      } else if (providerEntry.provider === 'maso' || providerEntry.provider === 'antigravity') {
        // Unlisted or unmeasured MASO/Antigravity model shouldn't falsely inherit another model's 0% quota or 'over' aggregate state
        candidateLimits = []
        rawState = 'unknown'
      }
    }
    if (providerEntry.provider === 'cursor' && candidateLimits.length > 1) {
      const hasSpendHeadroom = candidateLimits.some((limit) => {
        if (limit.scope !== 'spend_limit' && limit.scope !== 'on_demand') return false
        if ((limit.state ?? '').toLowerCase() === 'over') return false
        const rem = limit.remaining ?? limit.remaining_percent ?? (
          limit.used != null ? Math.max(0, 100 - limit.used)
            : limit.used_percent != null ? Math.max(0, 100 - limit.used_percent) : null
        )
        return rem === null || rem > 0
      })
      const filtered = candidateLimits.filter((limit) => {
        if (limit.scope === 'team_pool' && (limit.state ?? '').toLowerCase() !== 'over') {
          return false
        }
        if (limit.scope === 'included' && hasSpendHeadroom) {
          return false
        }
        return true
      })
      if (filtered.length > 0) {
        candidateLimits = filtered
        if (filtered.every(item => (item.state ?? '').toLowerCase() === 'no_limit')) {
          rawState = 'no_limit'
        } else if (filtered.some(item => (item.state ?? '').toLowerCase() === 'over')) {
          rawState = 'over'
        } else if (filtered.some(item => (item.state ?? '').toLowerCase() === 'near')) {
          rawState = 'near'
        } else if (filtered.some(item => (item.state ?? '').toLowerCase() === 'within')) {
          rawState = 'within'
        }
      }
    }
    for (const limit of candidateLimits) {
      const rem = limit.remaining ?? limit.remaining_percent ?? (
        limit.used != null ? Math.max(0, 100 - limit.used)
          : limit.used_percent != null ? Math.max(0, 100 - limit.used_percent) : null
      )
      const used = limit.used ?? limit.used_percent ?? (rem != null ? Math.max(0, 100 - rem) : null)
      if (rem !== null && (minRemaining === null || rem < minRemaining)) {
        minRemaining = rem
        correspondingUsed = used
        constrainingLimit = limit
      }
    }
  }

  const hasUnmeasuredNearLimit = candidateLimits.some((limit) => {
    if ((limit.state ?? '').toLowerCase() !== 'near') return false
    const rem = limit.remaining ?? limit.remaining_percent ?? (
      limit.used != null ? Math.max(0, 100 - limit.used)
        : limit.used_percent != null ? Math.max(0, 100 - limit.used_percent) : null
    )
    return rem === null
  })

  const roundedRem = minRemaining !== null ? Math.max(0, Math.min(100, Math.round(minRemaining))) : null
  const resetSuffix = constrainingLimit?.resets_at ? ` · resets ${constrainingLimit.resets_at}` : ''
  const formattedPlan = !constrainingLimit?.label && summary?.plan ? formatPlanName(summary.plan) : ''
  const limitContext = constrainingLimit?.label
    ? `${constrainingLimit.label}${resetSuffix}`
    : formattedPlan
      ? `${providerEntry.label} · ${formattedPlan}`
      : providerEntry.label
  const quotaEnforced =
    summary?.enforcing !== false &&
    !(
      providerEntry.provider === 'maso' &&
      summary !== null &&
      summary.limits.length > 0 &&
      summary.enforcing !== true
    )

  if (rawState === 'not_configured') {
    return {
      state: 'over',
      remainingPercent: roundedRem,
      usedPercent: correspondingUsed,
      label: 'Not configured',
      tooltip: `${providerEntry.label} is not configured — auto-routing will skip it`,
      willAutoSkip: true,
      tone: 'danger',
    }
  }

  if (summary?.stale || rawState === 'stale') {
    return {
      state: 'stale',
      remainingPercent: roundedRem,
      usedPercent: correspondingUsed,
      label: roundedRem !== null ? `${roundedRem}% · Stale` : 'Stale',
      tooltip: `${limitContext} quota data is stale`,
      willAutoSkip: false,
      tone: 'muted',
    }
  }

  if (rawState === 'no_limit') {
    return {
      state: 'no_limit',
      remainingPercent: null,
      usedPercent: null,
      label: 'No limit',
      tooltip: `${providerEntry.label} has no enforced quota limit`,
      willAutoSkip: false,
      tone: 'ok',
    }
  }

  if (rawState === 'unknown' || (!rawState && !summary)) {
    return {
      state: 'unknown',
      remainingPercent: roundedRem,
      usedPercent: correspondingUsed,
      label: 'Unknown',
      tooltip: `${providerEntry.label} quota status unknown`,
      willAutoSkip: false,
      tone: 'muted',
    }
  }

  if (rawState === 'over' || (roundedRem !== null && roundedRem <= 0)) {
    return {
      state: 'over',
      remainingPercent: roundedRem ?? 0,
      usedPercent: correspondingUsed ?? 100,
      label: quotaEnforced ? 'Exhausted' : '0% · Advisory',
      tooltip: quotaEnforced
        ? `${limitContext} exhausted — auto-routing will skip it`
        : `${limitContext} reached advisory quota (enforcement disabled)`,
      willAutoSkip: quotaEnforced,
      tone: quotaEnforced ? 'danger' : 'warn',
    }
  }

  if (
    quotaEnforced &&
    (rawState === 'below_reserve' ||
      (reserve > 0 && hasUnmeasuredNearLimit) ||
      (roundedRem !== null && reserve > 0 && roundedRem < reserve))
  ) {
    const pill =
      roundedRem !== null
        ? `${roundedRem}% · <${reserve}% reserve`
        : `<${reserve}% reserve`
    return {
      state: 'below_reserve',
      remainingPercent: roundedRem,
      usedPercent: correspondingUsed,
      label: pill,
      tooltip: `${limitContext} is below the ${reserve}% reserve guard — auto-routing will skip it`,
      willAutoSkip: true,
      tone: 'warn',
    }
  }

  const anyNearLimit = candidateLimits.some(l => l.state === 'near')
  if (rawState === 'near' || anyNearLimit) {
    const unmeasuredNear = roundedRem === null && quotaEnforced && reserve > 0
    return {
      state: unmeasuredNear ? 'below_reserve' : 'near',
      remainingPercent: roundedRem,
      usedPercent: correspondingUsed,
      label: roundedRem !== null ? `${roundedRem}% left` : 'Near limit',
      tooltip: unmeasuredNear
        ? `${limitContext} is nearing its quota limit — auto-routing will skip it`
        : `${limitContext} is nearing its quota limit`,
      willAutoSkip: unmeasuredNear,
      tone: 'warn',
    }
  }

  if (rawState === 'within' || roundedRem !== null) {
    return {
      state: 'within',
      remainingPercent: roundedRem,
      usedPercent: correspondingUsed,
      label: roundedRem !== null ? `${roundedRem}% left` : 'Available',
      tooltip: `${limitContext}: ${roundedRem !== null ? `${roundedRem}% remaining` : 'within quota'}`,
      willAutoSkip: false,
      tone: 'ok',
    }
  }

  return {
    state: 'unknown',
    remainingPercent: null,
    usedPercent: null,
    label: 'Unknown',
    tooltip: `${providerEntry.label} quota status unknown`,
    willAutoSkip: false,
    tone: 'muted',
  }
}

function normalizeCandidateList(raw: unknown): SubagentModelPreference[] {
  if (!Array.isArray(raw)) return []
  const result: SubagentModelPreference[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const rec = item as Record<string, unknown>
    const provider = typeof rec.provider === 'string' ? rec.provider.trim().toLowerCase() : ''
    if (!isCatalogProvider(provider)) continue
    const model = typeof rec.model === 'string' && rec.model.trim() ? rec.model.trim() : null
    const effort = typeof rec.effort === 'string' && rec.effort.trim() ? rec.effort.trim() : null
    const fast = isTruthyFastFlag(rec.fast)
    const envPreset = typeof rec.env_preset === 'string' && rec.env_preset.trim() ? rec.env_preset.trim() : null
    result.push({
      provider,
      model,
      effort,
      ...(fast ? { fast: true } : {}),
      ...('env_preset' in rec ? { env_preset: envPreset } : {}),
    })
    if (result.length >= MAX_TIER_CANDIDATES) break
  }
  return result
}

export function normalizeSubagentPrioritySettings(raw: unknown): SubagentPrioritySettings {
  const record = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const preset = record.default_preset === 'readonly_brief' ? 'readonly_brief' : 'cross_review_slim'
  const push = preset === 'readonly_brief' ? false : Boolean(record.push_remote_branch)
  return {
    preferred_candidates: normalizeCandidateList(record.preferred_candidates),
    lightweight_candidates: normalizeCandidateList(record.lightweight_candidates),
    quota_reserve_percent: normalizeQuotaReservePercent(record.quota_reserve_percent),
    push_remote_branch: push,
    default_preset: preset,
  }
}

export function formatCandidateLabel(
  candidate: SubagentModelPreference,
  providerEntry?: ProviderCatalogEntry | null,
): string {
  const label = providerEntry?.label || providerLabel(candidate.provider)
  const resolved = providerEntry
    ? resolveModelSelection(providerEntry, candidate.model, candidate.effort, candidate.fast)
    : null
  const modelDisplay = resolved?.baseModelId || candidate.model || 'default'
  const effortDisplay = resolved?.effort || candidate.effort || ''
  const fastDisplay = (resolved?.fast || candidate.fast) ? ' · Fast' : ''
  return `${label}/${modelDisplay}${effortDisplay ? ` (${effortDisplay})` : ''}${fastDisplay}`
}

export function filterModelOptions(
  options: readonly StreamModelOption[],
  query: string,
): StreamModelOption[] {
  const needle = query.trim().toLowerCase()
  if (!needle) return [...options]
  return options.filter(option => {
    if (option.id.toLowerCase().includes(needle)) return true
    if (option.label.toLowerCase().includes(needle)) return true
    if (option.provider_model_id?.toLowerCase().includes(needle)) return true
    if (option.fast_provider_model_id?.toLowerCase().includes(needle)) return true
    if (option.description?.toLowerCase().includes(needle)) return true
    return option.supported_reasoning_efforts.some(
      eff =>
        eff.provider_model_id?.toLowerCase().includes(needle) ||
        eff.fast_provider_model_id?.toLowerCase().includes(needle),
    )
  })
}
