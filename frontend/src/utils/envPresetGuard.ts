import { envPresetSupportsProvider } from '@/composables/useLaunchEnvPresets'

/** Minimal shape of a form draft that pairs a provider with a preset. */
export interface ProviderPresetDraft {
  agent_type: string
  env_preset: string
}

/**
 * Clear a preset that cannot apply to the draft's current provider.
 *
 * Selecting `provider` and `env_preset` independently lets a user keep, for
 * example, an ANTHROPIC-endpoint preset after switching to codex. Persisting that
 * pair would launch an unusable configuration, so the incompatible preset is
 * dropped; provider-agnostic presets (proxies, custom flags) survive.
 *
 * `supports` is injectable so the rule can be tested without the preset catalogue.
 * Returns true when the preset was cleared.
 */
export function resetIncompatibleEnvPreset(
  draft: ProviderPresetDraft,
  supports: (presetId: string, provider: string) => boolean = envPresetSupportsProvider,
): boolean {
  if (!draft.env_preset) return false
  if (supports(draft.env_preset, draft.agent_type)) return false
  draft.env_preset = ''
  return true
}
