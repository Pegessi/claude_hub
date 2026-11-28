import { computed, ref } from 'vue'
import type {
  ModelCatalogProviderId,
  ProviderCatalogEntry,
} from '@/types'
import {
  CATALOG_PROVIDERS,
  DEFAULT_QUOTA_RESERVE_PERCENT,
  computeProviderQuotaBadge,
  defaultProviderCatalogEntry,
  isCatalogProvider,
  mergeQuotaIntoProviders,
  normalizeModelCatalogResponse,
  normalizeProviderCatalogEntry,
  normalizeQuotaReservePercent,
  type QuotaBadgeInfo,
} from '@/utils/modelCatalog'

export const MODEL_CATALOG_TTL_MS = 30_000

const providersRef = ref<ProviderCatalogEntry[]>([])
const quotaReservePercentRef = ref<number>(DEFAULT_QUOTA_RESERVE_PERCENT)
const loadingRef = ref(false)
const loadedRef = ref(false)
const loadedAtRef = ref(0)
const errorRef = ref('')

let activeRequest: Promise<ProviderCatalogEntry[]> | null = null

async function fetchJson(url: string, signal?: AbortSignal): Promise<unknown | null> {
  const response = await fetch(url, { credentials: 'same-origin', signal })
  if (!response.ok) return null
  return response.json()
}

export function hydrateModelCatalog(
  rawProviders: readonly unknown[],
  reservePercent?: unknown,
): ProviderCatalogEntry[] {
  const normalized: ProviderCatalogEntry[] = []
  const seen = new Set<ModelCatalogProviderId>()
  for (const item of rawProviders) {
    const entry = normalizeProviderCatalogEntry(item)
    if (entry && !seen.has(entry.provider)) {
      seen.add(entry.provider)
      normalized.push(entry)
    }
  }
  if (normalized.length > 0) {
    providersRef.value = normalized
    loadedRef.value = true
    loadedAtRef.value = Date.now()
    errorRef.value = ''
  }
  if (reservePercent !== undefined) {
    quotaReservePercentRef.value = normalizeQuotaReservePercent(reservePercent)
  }
  return providersRef.value
}

export async function loadModelCatalog(options?: {
  force?: boolean
  maxAgeMs?: number
  signal?: AbortSignal
}): Promise<ProviderCatalogEntry[]> {
  const force = Boolean(options?.force)
  const maxAgeMs = options?.maxAgeMs ?? MODEL_CATALOG_TTL_MS
  const freshEnough =
    loadedRef.value &&
    providersRef.value.length > 0 &&
    loadedAtRef.value > 0 &&
    Date.now() - loadedAtRef.value < maxAgeMs
  if (!force && freshEnough) {
    return providersRef.value
  }
  if (!force && activeRequest) {
    return activeRequest
  }

  loadingRef.value = true
  errorRef.value = ''

  let run: Promise<ProviderCatalogEntry[]> | null = null
  run = (async (): Promise<ProviderCatalogEntry[]> => {
    try {
      const catalogData = await fetchJson('/api/models/catalog', options?.signal)
      if (catalogData && typeof catalogData === 'object' && Array.isArray((catalogData as Record<string, unknown>).providers)) {
        const normalized = normalizeModelCatalogResponse(catalogData)
        providersRef.value = normalized.providers
        if (normalized.quota_reserve_percent !== undefined) {
          quotaReservePercentRef.value = normalized.quota_reserve_percent
        }
        loadedRef.value = true
        loadedAtRef.value = Date.now()
        return providersRef.value
      }

      // Graceful fallback for older backends or mocks without /api/models/catalog
      const [settingsData, quotaData] = await Promise.all([
        fetchJson('/api/subagents/settings', options?.signal).catch(() => null),
        fetchJson('/api/quota', options?.signal).catch(() => null),
      ])

      if (settingsData && typeof settingsData === 'object') {
        const normalized = normalizeModelCatalogResponse(settingsData)
        providersRef.value = mergeQuotaIntoProviders(normalized.providers, quotaData)
        if (normalized.quota_reserve_percent !== undefined) {
          quotaReservePercentRef.value = normalized.quota_reserve_percent
        }
        loadedRef.value = true
        loadedAtRef.value = Date.now()
        return providersRef.value
      }

      errorRef.value = 'Could not load live model catalog.'
      return providersRef.value
    } catch (err) {
      if ((err as { name?: string })?.name !== 'AbortError') {
        errorRef.value = 'Could not load live model catalog.'
      }
      return providersRef.value
    } finally {
      loadingRef.value = false
      if (activeRequest === run) {
        activeRequest = null
      }
    }
  })()

  activeRequest = run
  return run
}

export function resetModelCatalogCache(): void {
  providersRef.value = []
  quotaReservePercentRef.value = DEFAULT_QUOTA_RESERVE_PERCENT
  loadingRef.value = false
  loadedRef.value = false
  loadedAtRef.value = 0
  errorRef.value = ''
  activeRequest = null
}

export function useModelCatalog() {
  const providersById = computed(() => {
    const map = new Map<ModelCatalogProviderId, ProviderCatalogEntry>()
    for (const id of CATALOG_PROVIDERS) {
      map.set(id, defaultProviderCatalogEntry(id))
    }
    for (const entry of providersRef.value) {
      map.set(entry.provider, entry)
    }
    return map
  })

  function providerFor(providerId: string | null | undefined): ProviderCatalogEntry | null {
    if (!isCatalogProvider(providerId)) return null
    return providersById.value.get(providerId) ?? defaultProviderCatalogEntry(providerId)
  }

  function quotaBadgeFor(
    providerId: string | null | undefined,
    reserveOverride?: number,
    modelId?: string | null,
  ): QuotaBadgeInfo {
    return computeProviderQuotaBadge(
      providerFor(providerId),
      reserveOverride ?? quotaReservePercentRef.value,
      modelId,
    )
  }

  return {
    providers: providersRef,
    providersById,
    quotaReservePercent: quotaReservePercentRef,
    loading: loadingRef,
    loaded: loadedRef,
    error: errorRef,
    ensureLoaded: (maxAgeMs?: number) => loadModelCatalog({ force: false, maxAgeMs }),
    refresh: () => loadModelCatalog({ force: true }),
    hydrate: hydrateModelCatalog,
    providerFor,
    quotaBadgeFor,
  }
}
