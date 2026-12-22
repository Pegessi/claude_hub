import { computed, readonly, ref } from 'vue'
import { useLaunchEnvPresets } from '@/composables/useLaunchEnvPresets'
import { hydrateModelCatalog } from '@/composables/useModelCatalog'
import type { ProviderCatalogEntry, SubagentPrioritySettings } from '@/types'
import {
  normalizeProviderCatalogEntry,
  normalizeSubagentPrioritySettings,
} from '@/utils/modelCatalog'

export const SUBAGENT_SETTINGS_UPDATED_EVENT = 'claude-hub:subagent-settings-updated'
export const SUBAGENT_SETTINGS_IDLE_PREWARM_DELAY_MS = 1200

export type SubagentSettingsEndpoint =
  | '/api/goals/cross-review-settings'
  | '/api/subagents/settings'

export interface SubagentSettingsLoadSuccess {
  ok: true
  aborted: false
  settings: SubagentPrioritySettings
  providers: ProviderCatalogEntry[]
  hasReserveConfig: boolean
}

export interface SubagentSettingsLoadFailure {
  ok: false
  aborted: boolean
}

export type SubagentSettingsLoadResult =
  | SubagentSettingsLoadSuccess
  | SubagentSettingsLoadFailure

interface InFlightLoad {
  url: SubagentSettingsEndpoint
  revisionAtStart: number
  controller: AbortController
  promise: Promise<SubagentSettingsLoadResult>
  activeWaiters: number
  hasUnboundedWaiter: boolean
}

const settingsRef = ref<SubagentPrioritySettings>(normalizeSubagentPrioritySettings(null))
const loadedRef = ref(false)
const hasReserveConfigRef = ref(false)
const loadedAtRef = ref(0)

let writeRevision = 0
let inFlight: InFlightLoad | null = null
let isDispatchingUpdate = false
let windowListenerBound = false

function cloneSettings(
  src: Partial<SubagentPrioritySettings> | null | undefined,
): SubagentPrioritySettings {
  return normalizeSubagentPrioritySettings(src)
}

function handleExternalSettingsUpdated(event: Event): void {
  if (isDispatchingUpdate) return
  const detail = (event as CustomEvent<Partial<SubagentPrioritySettings> | undefined>).detail
  if (detail && typeof detail === 'object' && Array.isArray(detail.preferred_candidates)) {
    commitSubagentSettings(detail, {
      broadcast: false,
      hasReserveConfig: typeof detail.quota_reserve_percent === 'number',
    })
  }
}

function ensureGlobalSyncListener(): void {
  if (windowListenerBound || typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
    return
  }
  window.addEventListener(SUBAGENT_SETTINGS_UPDATED_EVENT, handleExternalSettingsUpdated)
  windowListenerBound = true
}

function parseSettingsPayload(body: unknown): {
  settings: SubagentPrioritySettings
  providers: ProviderCatalogEntry[]
  hasReserveConfig: boolean
} | null {
  if (!body || typeof body !== 'object') return null
  const record = body as Record<string, unknown>
  const rawSettings = record.settings
  if (
    !rawSettings ||
    typeof rawSettings !== 'object' ||
    !Array.isArray((rawSettings as Record<string, unknown>).preferred_candidates)
  ) {
    return null
  }
  const normalized = cloneSettings(rawSettings as Partial<SubagentPrioritySettings>)
  const hasReserveConfig = typeof (rawSettings as Record<string, unknown>).quota_reserve_percent === 'number'
  const providers = Array.isArray(record.providers)
    ? record.providers
        .map(normalizeProviderCatalogEntry)
        .filter((item): item is ProviderCatalogEntry => item !== null)
    : []
  return {
    settings: normalized,
    providers,
    hasReserveConfig,
  }
}

export function getCachedSubagentSettings(): SubagentPrioritySettings | null {
  ensureGlobalSyncListener()
  return loadedRef.value ? cloneSettings(settingsRef.value) : null
}

export function hasCachedReserveConfig(): boolean {
  return loadedRef.value && hasReserveConfigRef.value
}

export function commitSubagentSettings(
  raw: Partial<SubagentPrioritySettings>,
  options?: { broadcast?: boolean; hasReserveConfig?: boolean },
): SubagentPrioritySettings {
  ensureGlobalSyncListener()
  const committed = cloneSettings(raw)
  writeRevision += 1
  settingsRef.value = committed
  loadedRef.value = true
  loadedAtRef.value = Date.now()
  if (options?.hasReserveConfig !== undefined) {
    hasReserveConfigRef.value = options.hasReserveConfig
  } else if (typeof raw.quota_reserve_percent === 'number') {
    hasReserveConfigRef.value = true
  }
  hydrateModelCatalog([], committed.quota_reserve_percent)

  if (
    options?.broadcast !== false &&
    typeof window !== 'undefined' &&
    typeof window.dispatchEvent === 'function' &&
    typeof CustomEvent === 'function'
  ) {
    isDispatchingUpdate = true
    try {
      window.dispatchEvent(
        new CustomEvent(SUBAGENT_SETTINGS_UPDATED_EVENT, { detail: cloneSettings(committed) }),
      )
    } finally {
      isDispatchingUpdate = false
    }
  }
  return cloneSettings(committed)
}

function awaitWithSignal(
  entry: InFlightLoad,
  signal?: AbortSignal,
): Promise<SubagentSettingsLoadResult> {
  if (!signal) {
    entry.hasUnboundedWaiter = true
    return entry.promise
  }
  if (signal.aborted) {
    return Promise.resolve({ ok: false, aborted: true })
  }
  entry.activeWaiters += 1
  return new Promise<SubagentSettingsLoadResult>(resolve => {
    let settled = false
    const onAbort = () => {
      if (settled) return
      settled = true
      entry.activeWaiters = Math.max(0, entry.activeWaiters - 1)
      if (!entry.hasUnboundedWaiter && entry.activeWaiters === 0) {
        entry.controller.abort()
      }
      resolve({ ok: false, aborted: true })
    }
    signal.addEventListener('abort', onAbort, { once: true })
    void entry.promise.then(result => {
      if (settled) return
      settled = true
      signal.removeEventListener('abort', onAbort)
      entry.activeWaiters = Math.max(0, entry.activeWaiters - 1)
      if (signal.aborted) {
        resolve({ ok: false, aborted: true })
        return
      }
      if (result.ok) {
        resolve({
          ...result,
          settings: cloneSettings(result.settings),
          providers: [...result.providers],
        })
        return
      }
      resolve(result)
    })
  })
}

export function loadSubagentSettings(options?: {
  url?: SubagentSettingsEndpoint
  signal?: AbortSignal
  force?: boolean
}): Promise<SubagentSettingsLoadResult> {
  ensureGlobalSyncListener()
  const signal = options?.signal
  if (signal?.aborted) {
    return Promise.resolve({ ok: false, aborted: true })
  }

  const url: SubagentSettingsEndpoint = options?.url ?? '/api/goals/cross-review-settings'
  if (
    !options?.force &&
    inFlight &&
    inFlight.url === url &&
    inFlight.revisionAtStart === writeRevision
  ) {
    return awaitWithSignal(inFlight, signal)
  }

  const controller = new AbortController()
  const revisionAtStart = writeRevision

  const entry: InFlightLoad = {
    url,
    revisionAtStart,
    controller,
    promise: Promise.resolve({ ok: false, aborted: false }),
    activeWaiters: 0,
    hasUnboundedWaiter: false,
  }
  const promise = (async (): Promise<SubagentSettingsLoadResult> => {
    try {
      const response = await fetch(url, { signal: controller.signal })
      if (controller.signal.aborted) {
        return { ok: false, aborted: true }
      }
      if (!response.ok) {
        return { ok: false, aborted: false }
      }
      const body = await response.json()
      if (controller.signal.aborted) {
        return { ok: false, aborted: true }
      }
      const parsed = parseSettingsPayload(body)
      if (!parsed) {
        return { ok: false, aborted: false }
      }
      // Never let a stale GET started before a local PUT/PATCH/save overwrite newer committed state.
      if (revisionAtStart === writeRevision) {
        settingsRef.value = cloneSettings(parsed.settings)
        hasReserveConfigRef.value = parsed.hasReserveConfig
        loadedRef.value = true
        loadedAtRef.value = Date.now()
      }
      if (parsed.providers.length > 0) {
        hydrateModelCatalog(parsed.providers, settingsRef.value.quota_reserve_percent)
      } else if (revisionAtStart === writeRevision && parsed.hasReserveConfig) {
        hydrateModelCatalog([], parsed.settings.quota_reserve_percent)
      }
      const effectiveSettings =
        revisionAtStart === writeRevision ? parsed.settings : cloneSettings(settingsRef.value)
      const effectiveHasReserve =
        revisionAtStart === writeRevision ? parsed.hasReserveConfig : hasReserveConfigRef.value
      return {
        ok: true,
        aborted: false,
        settings: effectiveSettings,
        providers: parsed.providers,
        hasReserveConfig: effectiveHasReserve,
      }
    } catch (err) {
      if (controller.signal.aborted || (err as { name?: string })?.name === 'AbortError') {
        return { ok: false, aborted: true }
      }
      return { ok: false, aborted: false }
    } finally {
      if (inFlight === entry) {
        inFlight = null
      }
    }
  })()

  entry.promise = promise
  inFlight = entry
  return awaitWithSignal(entry, signal)
}

export function scheduleSubagentSettingsPrewarm(options?: {
  delayMs?: number
  url?: SubagentSettingsEndpoint
}): () => void {
  ensureGlobalSyncListener()
  if (loadedRef.value || inFlight) return () => {}
  if (typeof window === 'undefined') return () => {}

  const delayMs = options?.delayMs ?? SUBAGENT_SETTINGS_IDLE_PREWARM_DELAY_MS
  const url: SubagentSettingsEndpoint = options?.url ?? '/api/goals/cross-review-settings'
  let cancelled = false
  let timerId: number | null = null
  let idleId: number | null = null

  const run = () => {
    if (cancelled || loadedRef.value || inFlight) return
    void loadSubagentSettings({ url })
  }

  const scheduleIdle = () => {
    if (cancelled || loadedRef.value || inFlight) return
    const ric = (
      window as Window & {
        requestIdleCallback?: (cb: () => void, opts?: { timeout?: number }) => number
      }
    ).requestIdleCallback
    if (typeof ric === 'function') {
      idleId = ric(
        () => {
          idleId = null
          run()
        },
        { timeout: 2000 },
      )
    } else {
      run()
    }
  }

  timerId = window.setTimeout(() => {
    timerId = null
    scheduleIdle()
  }, delayMs)

  return () => {
    cancelled = true
    if (timerId !== null) {
      window.clearTimeout(timerId)
      timerId = null
    }
    if (idleId !== null) {
      const cic = (
        window as Window & {
          cancelIdleCallback?: (id: number) => void
        }
      ).cancelIdleCallback
      if (typeof cic === 'function') cic(idleId)
      idleId = null
    }
  }
}

export function resetSubagentSettingsCache(): void {
  if (inFlight) {
    inFlight.controller.abort()
    inFlight = null
  }
  settingsRef.value = normalizeSubagentPrioritySettings(null)
  loadedRef.value = false
  hasReserveConfigRef.value = false
  loadedAtRef.value = 0
  writeRevision = 0
  if (
    windowListenerBound &&
    typeof window !== 'undefined' &&
    typeof window.removeEventListener === 'function'
  ) {
    window.removeEventListener(SUBAGENT_SETTINGS_UPDATED_EVENT, handleExternalSettingsUpdated)
    windowListenerBound = false
  }
}

export function useSubagentEnvPresetOptions() {
  const { envPresets } = useLaunchEnvPresets()
  const options = computed(() => envPresets.value.filter(preset => preset.id !== 'none'))

  function labelFor(id: string): string {
    return options.value.find(preset => preset.id === id)?.name || id
  }

  return { options, labelFor }
}

export function useSubagentSettings() {
  ensureGlobalSyncListener()
  return {
    settings: readonly(settingsRef),
    loaded: readonly(loadedRef),
    hasReserveConfig: readonly(hasReserveConfigRef),
    loadedAt: readonly(loadedAtRef),
    getCached: getCachedSubagentSettings,
    load: loadSubagentSettings,
    commit: commitSubagentSettings,
    schedulePrewarm: scheduleSubagentSettingsPrewarm,
  }
}
