import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'
import { createPinia, setActivePinia } from 'pinia'
import { loadWorkspaceFeature, vue } from './workspaceFeatureTestHarness.mjs'

const read = relativePath => readFileSync(new URL(`../src/${relativePath}`, import.meta.url), 'utf8')

function compileModule(source, replacements = {}) {
  let code = source
  for (const [from, to] of Object.entries(replacements)) {
    code = code.replaceAll(from, to)
  }
  const { outputText } = ts.transpileModule(code, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
  })
  return `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
}

const quotaDisplayUrl = compileModule(read('utils/quotaDisplay.ts'))
const modelCatalogUrl = compileModule(read('utils/modelCatalog.ts'), {
  "from '@/utils/quotaDisplay'": `from '${quotaDisplayUrl}'`,
})
const catalog = await import(modelCatalogUrl)

const useModelCatalogUrl = compileModule(read('composables/useModelCatalog.ts'), {
  "from 'vue'": `from '${import.meta.resolve('vue')}'`,
  "from '@/utils/modelCatalog'": `from '${modelCatalogUrl}'`,
})
const {
  useModelCatalog,
  loadModelCatalog,
  hydrateModelCatalog,
  resetModelCatalogCache,
} = await import(useModelCatalogUrl)

const { useTaskCreateFlow } = await loadWorkspaceFeature('../../composables/useTaskCreateFlow.ts')
const { useWorkspaceStore } = await loadWorkspaceFeature('../../stores/workspaceStore.ts')
const { buildTriageTaskViewModel } = await loadWorkspaceFeature('presentation/triageProModel.ts')

const sampleCatalogPayload = {
  quota_reserve_percent: 15,
  providers: [
    {
      provider: 'maso',
      label: 'MASO',
      models: ['model-alpha', 'model-flash'],
      model_options: [
        {
          id: 'model-alpha',
          label: 'Model Alpha',
          provider_model_id: 'model-alpha',
          default_reasoning_effort: 'medium',
          supported_reasoning_efforts: [
            { id: 'low', label: 'Low', provider_model_id: 'model-alpha_reasoning_low' },
            { id: 'medium', label: 'Medium', provider_model_id: 'model-alpha_reasoning_medium' },
            { id: 'high', label: 'High', provider_model_id: 'model-alpha_reasoning_high' },
          ],
        },
        {
          id: 'model-flash',
          label: 'Model Flash',
          provider_model_id: 'model-flash',
          default_reasoning_effort: null,
          supported_reasoning_efforts: [],
        },
      ],
      supports_effort: true,
      effort_mode: 'model_variants',
      effort_options: ['low', 'medium', 'high'],
      model_env_key: 'MASO_MODEL',
      effort_env_key: null,
      quota_state: 'no_limit',
      quota_summary: { state: 'no_limit', available: true, stale: false, enforcing: false, limits: [] },
    },
    {
      provider: 'codex',
      label: 'Codex',
      models: ['gpt-5.4'],
      model_options: [
        {
          id: 'gpt-5.4',
          label: 'GPT-5.4',
          provider_model_id: 'gpt-5.4',
          default_reasoning_effort: 'medium',
          supported_reasoning_efforts: [
            { id: 'low', label: 'Low' },
            { id: 'medium', label: 'Medium' },
            { id: 'high', label: 'High' },
            { id: 'xhigh', label: 'Extra High' },
          ],
        },
      ],
      supports_effort: true,
      effort_mode: 'env_key',
      effort_options: ['low', 'medium', 'high', 'xhigh'],
      model_env_key: 'CODEX_MODEL',
      effort_env_key: 'CODEX_REASONING_EFFORT',
      quota_state: 'within',
      quota_summary: {
        state: 'within',
        available: true,
        stale: false,
        enforcing: true,
        limits: [
          { scope: 'session', label: '5-hour window', state: 'within', used: 26, remaining: 74, resets_at: '2026-11-28T23:00:00Z' },
        ],
      },
    },
    {
      provider: 'cursor',
      label: 'Cursor',
      models: ['model-beta'],
      model_options: [
        {
          id: 'model-beta',
          label: 'Model Beta',
          provider_model_id: 'model-beta',
          default_reasoning_effort: 'high',
          supported_reasoning_efforts: [
            { id: 'high', label: 'High', provider_model_id: 'model-beta-high' },
            { id: 'xhigh', label: 'Extra High', provider_model_id: 'model-beta-xhigh' },
          ],
        },
      ],
      supports_effort: true,
      effort_mode: 'model_id_suffix',
      effort_options: ['high', 'xhigh'],
      model_env_key: 'CURSOR_MODEL',
      effort_env_key: null,
      quota_state: 'near',
      quota_summary: {
        state: 'near',
        available: true,
        stale: false,
        enforcing: true,
        limits: [
          { scope: 'weekly', label: 'Weekly quota', state: 'near', used: 92, remaining: 8 },
        ],
      },
    },
    {
      provider: 'claude',
      label: 'Claude',
      models: ['claude-sonnet-4-6'],
      model_options: [
        {
          id: 'claude-sonnet-4-6',
          label: 'Claude Sonnet 4.6',
          provider_model_id: 'claude-sonnet-4-6',
          default_reasoning_effort: null,
          supported_reasoning_efforts: [],
        },
      ],
      supports_effort: false,
      effort_mode: 'none',
      effort_options: [],
      model_env_key: 'ANTHROPIC_MODEL',
      effort_env_key: null,
      quota_state: 'over',
      quota_summary: {
        state: 'over',
        available: false,
        stale: false,
        enforcing: true,
        limits: [{ scope: 'session', label: '5-hour window', state: 'over', used: 100, remaining: 0 }],
      },
    },
    {
      provider: 'traex',
      label: 'TraeX',
      models: ['gpt-5.4'],
      model_options: [
        {
          id: 'gpt-5.4',
          label: 'GPT-5.4',
          provider_model_id: 'gpt-5.4',
          default_reasoning_effort: 'medium',
          supported_reasoning_efforts: [
            { id: 'low', label: 'Low' },
            { id: 'high', label: 'High' },
          ],
        },
      ],
      supports_effort: true,
      effort_mode: 'env_key',
      effort_options: ['low', 'high'],
      model_env_key: 'TRAEX_MODEL',
      effort_env_key: 'TRAEX_REASONING_EFFORT',
      quota_state: 'stale',
      quota_summary: {
        state: 'stale',
        available: true,
        stale: true,
        enforcing: false,
        limits: [{ scope: 'session', label: 'Session', state: 'within', remaining_percent: 62 }],
      },
    },
    {
      provider: 'antigravity',
      label: 'Antigravity',
      models: ['model-flash'],
      model_options: [
        {
          id: 'model-flash',
          label: 'Model Flash',
          provider_model_id: 'model-flash',
          default_reasoning_effort: null,
          supported_reasoning_efforts: [],
        },
      ],
      supports_effort: false,
      effort_mode: 'none',
      effort_options: [],
      model_env_key: 'ANTIGRAVITY_MODEL',
      effort_env_key: null,
      quota_state: null,
      quota_summary: null,
    },
  ],
}

test('resolves variant, suffix, env-key, none efforts and preserves custom model IDs across all providers', () => {
  const normalized = catalog.normalizeModelCatalogResponse(sampleCatalogPayload)
  const byId = new Map(normalized.providers.map(p => [p.provider, p]))

  // MASO variant resolution forward & reverse
  const maso = byId.get('maso')
  const masoForward = catalog.resolveModelSelection(maso, 'model-alpha', 'high')
  assert.equal(masoForward.baseModelId, 'model-alpha')
  assert.equal(masoForward.effort, 'high')
  assert.equal(masoForward.resolvedModelId, 'model-alpha_reasoning_high')
  assert.equal(masoForward.isCustomModel, false)

  const masoReverse = catalog.resolveModelSelection(maso, 'model-alpha_reasoning_high', '')
  assert.equal(masoReverse.baseModelId, 'model-alpha')
  assert.equal(masoReverse.effort, 'high')
  assert.equal(masoReverse.resolvedModelId, 'model-alpha_reasoning_high')

  assert.deepEqual(catalog.getSupportedEffortsForModel(maso, ''), [])
  assert.deepEqual(
    catalog.getSupportedEffortsForModel(maso, 'model-alpha').map(e => e.id),
    ['low', 'medium', 'high'],
  )
  assert.deepEqual(catalog.getSupportedEffortsForModel(maso, 'model-flash'), [])

  // Custom model ID on MASO is preserved verbatim without inventing bogus suffixes AND clears stale effort
  const masoCustom = catalog.resolveModelSelection(maso, 'custom-maso-id', 'high')
  assert.equal(masoCustom.baseModelId, 'custom-maso-id')
  assert.equal(masoCustom.effort, '')
  assert.equal(masoCustom.resolvedModelId, 'custom-maso-id')
  assert.equal(masoCustom.isCustomModel, true)

  // Explicit variant ID (`model-alpha_reasoning_low`) overrides stale previously-selected `high` effort
  const masoExplicitLow = catalog.resolveModelSelection(maso, 'model-alpha_reasoning_low', 'high')
  assert.equal(masoExplicitLow.baseModelId, 'model-alpha')
  assert.equal(masoExplicitLow.effort, 'low')
  assert.equal(masoExplicitLow.resolvedModelId, 'model-alpha_reasoning_low')

  // Cursor suffix resolution forward & reverse
  const cursor = byId.get('cursor')
  const cursorForward = catalog.resolveModelSelection(cursor, 'model-beta', 'xhigh')
  assert.equal(cursorForward.baseModelId, 'model-beta')
  assert.equal(cursorForward.effort, 'xhigh')
  assert.equal(cursorForward.resolvedModelId, 'model-beta-xhigh')

  const cursorReverse = catalog.resolveModelSelection(cursor, 'model-beta-xhigh', '')
  assert.equal(cursorReverse.baseModelId, 'model-beta')
  assert.equal(cursorReverse.effort, 'xhigh')
  assert.deepEqual(catalog.getSupportedEffortsForModel(cursor, ''), [])

  // Cursor representative suffixed `provider_model_id` (`known-medium`) wins over stale `high` effort
  const cursorGrouped = catalog.normalizeProviderCatalogEntry({
    provider: 'cursor',
    label: 'Cursor',
    model_options: [
      {
        id: 'known',
        label: 'Known',
        provider_model_id: 'known-medium',
        default_reasoning_effort: 'medium',
        supported_reasoning_efforts: [
          { id: 'low', label: 'Low', provider_model_id: 'known-low' },
          { id: 'medium', label: 'Medium', provider_model_id: 'known-medium' },
          { id: 'high', label: 'High', provider_model_id: 'known-high' },
        ],
      },
    ],
  })
  const cursorRep = catalog.resolveModelSelection(cursorGrouped, 'known-medium', 'high')
  assert.equal(cursorRep.baseModelId, 'known')
  assert.equal(cursorRep.effort, 'medium')
  assert.equal(cursorRep.resolvedModelId, 'known-medium')

  // Codex & TraeX env-key resolution
  const codex = byId.get('codex')
  assert.deepEqual(
    catalog.getSupportedEffortsForModel(codex, '').map(e => e.id),
    ['low', 'medium', 'high', 'xhigh'],
  )
  const codexResolved = catalog.resolveModelSelection(codex, 'gpt-5.4', 'xhigh')
  assert.equal(codexResolved.resolvedModelId, 'gpt-5.4')
  assert.equal(codexResolved.effort, 'xhigh')

  const traex = byId.get('traex')
  const traexLegacy = catalog.readModelSelectionFromEnv(traex, {
    CODEX_MODEL: 'gpt-5.4',
    CODEX_REASONING_EFFORT: 'high',
  })
  assert.equal(traexLegacy.baseModelId, 'gpt-5.4')
  assert.equal(traexLegacy.effort, 'high')

  // Claude & Antigravity have no separate effort channel
  for (const id of ['claude', 'antigravity']) {
    const entry = byId.get(id)
    assert.deepEqual(catalog.getSupportedEffortsForModel(entry, entry.models[0]), [])
    const res = catalog.resolveModelSelection(entry, entry.models[0], 'high')
    assert.equal(res.effort, '')
    assert.equal(res.resolvedModelId, entry.models[0])
  }
})

test('legacy flat models: string[] payloads synthesize MASO variants and Cursor suffixes cleanly', () => {
  const legacyMaso = catalog.normalizeProviderCatalogEntry({
    provider: 'maso',
    label: 'MASO',
    models: ['model-alpha', 'model-alpha_reasoning_low', 'model-alpha_reasoning_high', 'model-flash'],
    supports_effort: false,
    effort_options: [],
    quota_state: null,
  })
  assert.equal(legacyMaso.effort_mode, 'model_variants')
  assert.equal(legacyMaso.supports_effort, true)
  assert.deepEqual(legacyMaso.model_options.map(o => o.id), ['model-alpha', 'model-flash'])
  assert.deepEqual(
    catalog.getSupportedEffortsForModel(legacyMaso, 'model-alpha').map(e => e.id),
    ['low', 'high'],
  )
  assert.equal(
    catalog.resolveModelSelection(legacyMaso, 'model-alpha', 'high').resolvedModelId,
    'model-alpha_reasoning_high',
  )

  const legacyCursor = catalog.normalizeProviderCatalogEntry({
    provider: 'cursor',
    label: 'Cursor',
    models: ['model-beta', 'model-beta-high', 'model-beta-xhigh'],
    supports_effort: false,
    effort_options: [],
    quota_state: null,
  })
  assert.deepEqual(legacyCursor.model_options.map(o => o.id), ['model-beta'])
  assert.equal(
    catalog.resolveModelSelection(legacyCursor, 'model-beta', 'xhigh').resolvedModelId,
    'model-beta-xhigh',
  )
})

test('computes live quota badges and <15% reserve auto-skip flags accurately', () => {
  const normalized = catalog.normalizeModelCatalogResponse(sampleCatalogPayload)
  const byId = new Map(normalized.providers.map(p => [p.provider, p]))

  const masoBadge = catalog.computeProviderQuotaBadge(byId.get('maso'), 15)
  assert.equal(masoBadge.state, 'no_limit')
  assert.equal(masoBadge.label, 'No limit')
  assert.equal(masoBadge.willAutoSkip, false)

  const codexBadge = catalog.computeProviderQuotaBadge(byId.get('codex'), 15)
  assert.equal(codexBadge.state, 'within')
  assert.equal(codexBadge.remainingPercent, 74)
  assert.equal(codexBadge.label, '74% left')
  assert.equal(codexBadge.willAutoSkip, false)

  const cursorBelowReserve = catalog.computeProviderQuotaBadge(byId.get('cursor'), 15)
  assert.equal(cursorBelowReserve.state, 'below_reserve')
  assert.equal(cursorBelowReserve.remainingPercent, 8)
  assert.equal(cursorBelowReserve.label, '8% · <15% reserve')
  assert.equal(cursorBelowReserve.willAutoSkip, true)
  assert.equal(cursorBelowReserve.tone, 'warn')

  // Lowering reserve below 8% keeps Cursor in 'near' without auto-skip
  const cursorReserve5 = catalog.computeProviderQuotaBadge(byId.get('cursor'), 5)
  assert.equal(cursorReserve5.state, 'near')
  assert.equal(cursorReserve5.label, '8% left')
  assert.equal(cursorReserve5.willAutoSkip, false)

  // Cursor Enterprise spend_limit + team_pool prefers personal spend_limit unless team_pool is over
  const cursorEnterprise = catalog.normalizeProviderCatalogEntry({
    provider: 'cursor',
    label: 'Cursor',
    models: ['gpt-5.4-high'],
    quota_state: 'within',
    quota_summary: {
      state: 'within',
      available: true,
      stale: false,
      enforcing: true,
      plan: 'Enterprise',
      credit_balance: '$2,055.20 / $5,000',
      limits: [
        {
          scope: 'spend_limit',
          label: 'Spend limit · $2,055.20 / $5,000',
          state: 'within',
          used_percent: 59,
          remaining_percent: 41,
          resets_at: '2027-01-01T00:00:00Z',
        },
        {
          scope: 'team_pool',
          label: 'Team pool · $1,200,000 / $10,000,000',
          state: 'near',
          used_percent: 88,
          remaining_percent: 12,
          resets_at: '2027-01-01T00:00:00Z',
        },
      ],
    },
  })
  const cursorEnterpriseBadge = catalog.computeProviderQuotaBadge(cursorEnterprise, 15)
  assert.equal(cursorEnterpriseBadge.state, 'within')
  assert.equal(cursorEnterpriseBadge.remainingPercent, 41)
  assert.equal(cursorEnterpriseBadge.label, '41% left')
  assert.ok(cursorEnterpriseBadge.tooltip.includes('Spend limit · $2,055.20 / $5,000'))
  assert.equal(cursorEnterpriseBadge.willAutoSkip, false)

  // Cursor included (<10% left) + active on_demand (100% left) uses on_demand without sawtooth auto-skip
  const cursorIncludedPlusOnDemand = catalog.normalizeProviderCatalogEntry({
    provider: 'cursor',
    label: 'Cursor',
    models: ['gpt-5.4-high'],
    quota_state: 'near',
    quota_summary: {
      state: 'near',
      available: true,
      stale: false,
      enforcing: true,
      plan: 'Pro',
      credit_balance: '$100 / $100',
      limits: [
        {
          scope: 'included',
          label: 'Included usage · $1 / $20',
          state: 'near',
          used_percent: 95,
          remaining_percent: 5,
          resets_at: '2027-01-01T00:00:00Z',
        },
        {
          scope: 'on_demand',
          label: 'On-demand limit · $100 / $100',
          state: 'within',
          used_percent: 0,
          remaining_percent: 100,
          resets_at: '2027-01-01T00:00:00Z',
        },
      ],
    },
  })
  const cursorCoexistingBadge = catalog.computeProviderQuotaBadge(cursorIncludedPlusOnDemand, 15)
  assert.equal(cursorCoexistingBadge.state, 'within')
  assert.equal(cursorCoexistingBadge.remainingPercent, 100)
  assert.equal(cursorCoexistingBadge.label, '100% left')
  assert.equal(cursorCoexistingBadge.willAutoSkip, false)

  const claudeOver = catalog.computeProviderQuotaBadge(byId.get('claude'), 15)
  assert.equal(claudeOver.state, 'over')
  assert.equal(claudeOver.label, 'Exhausted')
  assert.equal(claudeOver.willAutoSkip, true)
  assert.equal(claudeOver.tone, 'danger')

  const traexStale = catalog.computeProviderQuotaBadge(byId.get('traex'), 15)
  assert.equal(traexStale.state, 'stale')
  assert.equal(traexStale.label, '62% · Stale')
  assert.equal(traexStale.willAutoSkip, false)

  const agUnknown = catalog.computeProviderQuotaBadge(byId.get('antigravity'), 15)
  assert.equal(agUnknown.state, 'unknown')
  assert.equal(agUnknown.willAutoSkip, false)

  // Missing quota reading (`state: 'unknown', available: false, limits: []`) must stay Unknown, never Exhausted
  const missingReading = catalog.normalizeProviderCatalogEntry({
    provider: 'claude',
    label: 'Claude',
    models: ['claude-sonnet-4-6'],
    quota_state: 'unknown',
    quota_summary: { state: 'unknown', available: false, stale: false, limits: [] },
  })
  const missingBadge = catalog.computeProviderQuotaBadge(missingReading, 15)
  assert.equal(missingBadge.state, 'unknown')
  assert.equal(missingBadge.willAutoSkip, false)

  // Windowless Codex Enterprise (`ent26`, `limits: []`, `available: true`) renders Available / Exhausted accurately
  const codexEnterpriseWithin = catalog.normalizeProviderCatalogEntry({
    provider: 'codex',
    label: 'Codex',
    models: ['gpt-5.4'],
    quota_state: 'within',
    quota_summary: {
      state: 'within',
      available: true,
      stale: false,
      plan: 'ent26',
      limits: [],
    },
  })
  const codexEntBadge = catalog.computeProviderQuotaBadge(codexEnterpriseWithin, 15)
  assert.equal(codexEntBadge.state, 'within')
  assert.equal(codexEntBadge.label, 'Available')
  assert.equal(codexEntBadge.remainingPercent, null)
  assert.equal(codexEntBadge.willAutoSkip, false)
  assert.equal(codexEntBadge.tone, 'ok')
  assert.match(codexEntBadge.tooltip, /Codex · Enterprise \(ent26\)/)
  assert.doesNotMatch(codexEntBadge.tooltip, /\(Enterprise \(ent26\)\)/)

  const codexEnterpriseOver = catalog.normalizeProviderCatalogEntry({
    provider: 'codex',
    label: 'Codex',
    models: ['gpt-5.4'],
    quota_state: 'over',
    quota_summary: {
      state: 'over',
      available: true,
      stale: false,
      plan: 'enterprise_cbp_usage_based',
      limits: [],
    },
  })
  const codexEntOverBadge = catalog.computeProviderQuotaBadge(codexEnterpriseOver, 15)
  assert.equal(codexEntOverBadge.state, 'over')
  assert.equal(codexEntOverBadge.label, 'Exhausted')
  assert.equal(codexEntOverBadge.willAutoSkip, true)
  assert.equal(codexEntOverBadge.tone, 'danger')
  assert.match(codexEntOverBadge.tooltip, /Codex · Enterprise \(enterprise_cbp_usage_based\)/)

  // Stale reading with state: 'over' / available: false must render Stale (willAutoSkip: false), matching backend
  const staleOver = catalog.normalizeProviderCatalogEntry({
    provider: 'codex',
    label: 'Codex',
    models: ['gpt-5.4'],
    quota_state: 'over',
    quota_summary: {
      state: 'over',
      available: false,
      stale: true,
      limits: [{ scope: 'weekly', label: 'Weekly', state: 'over', used: 100, remaining: 0 }],
    },
  })
  const staleOverBadge = catalog.computeProviderQuotaBadge(staleOver, 15)
  assert.equal(staleOverBadge.state, 'stale')
  assert.equal(staleOverBadge.willAutoSkip, false)

  // Switching from an effort-capable MASO/Cursor model to a 0-effort catalog model clears stale effort
  const masoFlash = catalog.resolveModelSelection(byId.get('maso'), 'model-flash', 'high')
  assert.equal(masoFlash.effort, '')
  assert.equal(masoFlash.resolvedModelId, 'model-flash')

  // MASO model-beta (unmeasured) must NOT inherit model-alpha's Exhausted state
  const masoPartialOver = catalog.normalizeProviderCatalogEntry({
    provider: 'maso',
    label: 'MASO',
    models: ['model-alpha', 'model-beta'],
    quota_state: 'over',
    quota_summary: {
      state: 'over',
      available: true,
      stale: false,
      enforcing: true,
      limits: [{ scope: 'ep-alpha', label: 'model-alpha', state: 'over', used: 100, remaining: 0 }],
    },
  })
  assert.equal(catalog.computeProviderQuotaBadge(masoPartialOver, 15, 'model-alpha').willAutoSkip, true)
  const betaBadge = catalog.computeProviderQuotaBadge(masoPartialOver, 15, 'model-beta')
  assert.equal(betaBadge.state, 'unknown')
  assert.equal(betaBadge.willAutoSkip, false)

  // Matched MASO limit with state='no_data'/'unknown' also resets rawState to 'unknown' (not 'over')
  const masoMatchedUnknown = catalog.normalizeProviderCatalogEntry({
    provider: 'maso',
    label: 'MASO',
    models: ['model-alpha', 'model-beta'],
    quota_state: 'over',
    quota_summary: {
      state: 'over',
      available: true,
      stale: false,
      enforcing: true,
      limits: [
        { scope: 'ep-alpha', label: 'model-alpha', state: 'over', used: 100, remaining: 0 },
        { scope: 'ep-beta', label: 'model-beta', state: 'no_data', used: null, remaining: null },
      ],
    },
  })
  const matchedBetaBadge = catalog.computeProviderQuotaBadge(masoMatchedUnknown, 15, 'model-beta')
  assert.equal(matchedBetaBadge.state, 'unknown')
  assert.equal(matchedBetaBadge.willAutoSkip, false)
  assert.equal(matchedBetaBadge.remainingPercent, null)

  // Antigravity group matching: gemini-pro uses gemini-weekly (80% within), not exhausted 3p-weekly
  const antigravityGroupMixed = catalog.normalizeProviderCatalogEntry({
    provider: 'antigravity',
    label: 'Antigravity',
    models: ['gemini-pro', 'claude-sonnet-4-6'],
    quota_state: 'over',
    quota_summary: {
      state: 'over',
      available: true,
      stale: false,
      enforcing: true,
      limits: [
        { scope: 'gemini-weekly', label: 'Gemini Models · Weekly limit', state: 'within', used: 20, remaining: 80 },
        { scope: '3p-weekly', label: 'Claude and GPT models · Weekly limit', state: 'over', used: 100, remaining: 0 },
      ],
    },
  })
  const geminiBadge = catalog.computeProviderQuotaBadge(antigravityGroupMixed, 15, 'gemini-pro')
  assert.equal(geminiBadge.state, 'within')
  assert.equal(geminiBadge.willAutoSkip, false)
  assert.equal(geminiBadge.remainingPercent, 80)
  const thirdPartyBadge = catalog.computeProviderQuotaBadge(antigravityGroupMixed, 15, 'claude-sonnet-4-6')
  assert.equal(thirdPartyBadge.state, 'over')
  assert.equal(thirdPartyBadge.willAutoSkip, true)
  // Default model (null/empty) on Antigravity resolves to the Gemini group rather than provider-wide 'over'
  const defaultAntigravityBadge = catalog.computeProviderQuotaBadge(antigravityGroupMixed, 15, null)
  assert.equal(defaultAntigravityBadge.state, 'within')
  assert.equal(defaultAntigravityBadge.willAutoSkip, false)
  assert.equal(defaultAntigravityBadge.remainingPercent, 80)

  // Mixed measured `within` (80%) + unmeasured `near` limit triggers `below_reserve` (`willAutoSkip: true`)
  const masoMixedUnmeasuredNear = catalog.normalizeProviderCatalogEntry({
    provider: 'maso',
    label: 'MASO',
    models: ['model-alpha'],
    quota_state: 'near',
    quota_summary: {
      state: 'near',
      available: true,
      stale: false,
      enforcing: true,
      limits: [
        { scope: 'ep-alpha-daily', label: 'model-alpha', state: 'within', used: 20, remaining: 80 },
        { scope: 'ep-alpha-rpm', label: 'model-alpha', state: 'near', used: null, remaining: null },
      ],
    },
  })
  const mixedNearBadge = catalog.computeProviderQuotaBadge(masoMixedUnmeasuredNear, 15, 'model-alpha')
  assert.equal(mixedNearBadge.state, 'below_reserve')
  assert.equal(mixedNearBadge.willAutoSkip, true)

  // MASO "Provider default" (null/empty modelId) resolves default_model / first option rather than unrelated 'over' endpoint
  const masoDefaultHealthy = catalog.normalizeProviderCatalogEntry({
    provider: 'maso',
    label: 'MASO',
    default_model: 'model-alpha',
    models: ['model-alpha', 'model-beta'],
    quota_state: 'over',
    quota_summary: {
      state: 'over',
      available: true,
      stale: false,
      enforcing: true,
      limits: [
        { scope: 'ep-alpha', label: 'model-alpha', state: 'within', used: 20, remaining: 80 },
        { scope: 'ep-beta', label: 'model-beta', state: 'over', used: 100, remaining: 0 },
      ],
    },
  })
  const masoDefaultBadge = catalog.computeProviderQuotaBadge(masoDefaultHealthy, 15, null)
  assert.equal(masoDefaultBadge.state, 'within')
  assert.equal(masoDefaultBadge.willAutoSkip, false)
  assert.equal(masoDefaultBadge.remainingPercent, 80)

  // Non-enforcing MASO reading (`enforcing: false`) renders advisory badge with `willAutoSkip: false`
  const masoAdvisory = catalog.normalizeProviderCatalogEntry({
    provider: 'maso',
    label: 'MASO',
    models: ['model-alpha'],
    quota_state: 'over',
    quota_summary: {
      state: 'over',
      available: true,
      stale: false,
      enforcing: false,
      limits: [{ scope: 'ep-alpha', label: 'model-alpha', state: 'over', used: 100, remaining: 0 }],
    },
  })
  const advisoryBadge = catalog.computeProviderQuotaBadge(masoAdvisory, 15, 'model-alpha')
  assert.equal(advisoryBadge.willAutoSkip, false)
})

test('normalizes two-tier priority settings, clamps quota_reserve_percent, and serializes candidates', () => {
  const settings = catalog.normalizeSubagentPrioritySettings({
    preferred_candidates: [
      { provider: 'maso', model: 'model-alpha', effort: 'high' },
      { provider: 'antigravity', model: 'model-flash', effort: null },
    ],
    lightweight_candidates: [
      { provider: 'maso', model: 'model-flash', effort: null },
      { provider: 'codex', model: 'gpt-5.4', effort: 'low' },
    ],
    quota_reserve_percent: 80,
    push_remote_branch: true,
    default_preset: 'readonly_brief',
  })

  assert.equal(settings.preferred_candidates.length, 2)
  assert.equal(settings.preferred_candidates[1].provider, 'antigravity')
  assert.equal(settings.lightweight_candidates.length, 2)
  assert.equal(settings.quota_reserve_percent, 50)
  assert.equal(settings.push_remote_branch, false)

  const defaults = catalog.normalizeSubagentPrioritySettings(null)
  assert.equal(defaults.quota_reserve_percent, 15)
  assert.deepEqual(defaults.preferred_candidates, [])
  assert.deepEqual(defaults.lightweight_candidates, [])

  const byId = new Map(
    catalog.normalizeModelCatalogResponse(sampleCatalogPayload).providers.map(p => [p.provider, p]),
  )
  assert.deepEqual(
    catalog.serializeCandidatePreference(byId.get('maso'), 'model-alpha', 'high'),
    { provider: 'maso', model: 'model-alpha', effort: 'high' },
  )
  assert.deepEqual(
    catalog.serializeCandidatePreference(byId.get('maso'), '', 'high'),
    { provider: 'maso', model: null, effort: null },
  )
  assert.deepEqual(
    catalog.serializeCandidatePreference(byId.get('codex'), '', 'high'),
    { provider: 'codex', model: null, effort: 'high' },
  )
  assert.deepEqual(
    catalog.serializeCandidatePreference(byId.get('claude'), 'claude-sonnet-4-6', 'high'),
    { provider: 'claude', model: 'claude-sonnet-4-6', effort: null },
  )
})

test('non-destructive envText updates preserve comments, quotes and unrelated keys across all providers', () => {
  const byId = new Map(
    catalog.normalizeModelCatalogResponse(sampleCatalogPayload).providers.map(p => [p.provider, p]),
  )
  const baseText = [
    '# Preset header comment',
    'export QUOTED=\'"literal quotes"\'',
    "SPACED='  padded  '",
    'HTTP_PROXY=http://proxy.example:8080',
  ].join('\n')

  // MASO variant write + duplicate removal
  const masoUpdated = catalog.applyModelSelectionToEnvText(
    byId.get('maso'),
    `${baseText}\nMASO_MODEL=old-model\nexport MASO_MODEL=older-model`,
    'model-alpha',
    'high',
  )
  assert.equal(masoUpdated, `${baseText}\nMASO_MODEL=model-alpha_reasoning_high`)

  // Codex model + effort write and effort clear
  const codexUpdated = catalog.applyModelSelectionToEnvText(
    byId.get('codex'),
    baseText,
    'gpt-5.4',
    'xhigh',
  )
  assert.equal(codexUpdated, `${baseText}\nCODEX_MODEL=gpt-5.4\nCODEX_REASONING_EFFORT=xhigh`)
  const codexCleared = catalog.applyModelSelectionToEnvText(byId.get('codex'), codexUpdated, '', '')
  assert.equal(codexCleared, baseText)

  // TraeX, Cursor, Claude, Antigravity env keys
  assert.equal(
    catalog.applyModelSelectionToEnvText(byId.get('traex'), baseText, 'gpt-5.4', 'high'),
    `${baseText}\nTRAEX_MODEL=gpt-5.4\nTRAEX_REASONING_EFFORT=high`,
  )
  // Clearing effort on TraeX clears both CODEX_REASONING_EFFORT and legacy TRAEX_REASONING_EFFORT
  const traexLegacyEntry = catalog.normalizeProviderCatalogEntry({
    provider: 'traex',
    label: 'TraeX',
    model_env_key: 'CODEX_MODEL',
    effort_env_key: 'CODEX_REASONING_EFFORT',
    models: ['gpt-5.4'],
    reasoning_efforts: ['low', 'high'],
  })
  const clearedTraexLegacy = catalog.applyModelSelectionToEnvText(
    traexLegacyEntry,
    `${baseText}\nTRAEX_REASONING_EFFORT=high`,
    'gpt-5.4',
    '',
  )
  assert.equal(clearedTraexLegacy, `${baseText}\nCODEX_MODEL=gpt-5.4`)
  const rereadTraex = catalog.readModelSelectionFromEnv(traexLegacyEntry, {
    CODEX_MODEL: 'gpt-5.4',
  })
  assert.equal(rereadTraex.effort, '')
  assert.equal(
    catalog.applyModelSelectionToEnvText(byId.get('cursor'), baseText, 'model-beta', 'xhigh'),
    `${baseText}\nCURSOR_MODEL=model-beta-xhigh`,
  )
  assert.equal(
    catalog.applyModelSelectionToEnvText(byId.get('claude'), baseText, 'claude-sonnet-4-6', 'high'),
    `${baseText}\nANTHROPIC_MODEL=claude-sonnet-4-6`,
  )
  assert.equal(
    catalog.applyModelSelectionToEnvText(byId.get('antigravity'), baseText, 'model-flash', ''),
    `${baseText}\nANTIGRAVITY_MODEL=model-flash`,
  )
})

test('useModelCatalog falls back from /api/models/catalog to /api/subagents/settings + /api/quota', async t => {
  resetModelCatalogCache()
  t.after(() => resetModelCatalogCache())

  const calls = []
  t.mock.method(globalThis, 'fetch', async (url) => {
    calls.push(url)
    if (url === '/api/models/catalog') {
      return new Response(JSON.stringify({ detail: 'not found' }), { status: 404 })
    }
    if (url === '/api/subagents/settings') {
      return new Response(JSON.stringify({
        settings: { preferred_candidates: [], lightweight_candidates: [], quota_reserve_percent: 20 },
        providers: [
          { provider: 'codex', label: 'Codex', models: ['gpt-5.4'], supports_effort: true, effort_options: ['low', 'high'], quota_state: null },
        ],
      }), { status: 200 })
    }
    if (url === '/api/quota') {
      return new Response(JSON.stringify({
        providers: [
          {
            provider: 'codex',
            state: 'near',
            available: true,
            stale: false,
            limits: [{ scope: 'session', label: 'Session', state: 'near', used_percent: 88, remaining_percent: 12 }],
          },
        ],
      }), { status: 200 })
    }
    throw new Error(`unexpected URL: ${url}`)
  })

  await loadModelCatalog({ force: true })
  assert.deepEqual(calls, ['/api/models/catalog', '/api/subagents/settings', '/api/quota'])

  const api = useModelCatalog()
  assert.equal(api.quotaReservePercent.value, 20)
  const badge = api.quotaBadgeFor('codex')
  assert.equal(badge.state, 'below_reserve')
  assert.equal(badge.label, '12% · <20% reserve')
  assert.equal(badge.willAutoSkip, true)

  // Hydrating directly updates cache without extra network fetches while fresh
  hydrateModelCatalog(sampleCatalogPayload.providers, 15)
  assert.equal(api.quotaBadgeFor('codex').label, '74% left')
  await api.ensureLoaded()
  assert.equal(calls.length, 3)

  // Expired TTL (`maxAgeMs: 0`) triggers a fresh reload on `ensureLoaded`
  await api.ensureLoaded(0)
  assert.equal(calls.length, 6)
})

test('useTaskCreateFlow supports explicit model/env_preset and Global Priority Auto mode', async t => {
  const previousStorage = globalThis.localStorage
  const previousSessionStorage = globalThis.sessionStorage
  const items = new Map()
  globalThis.localStorage = {
    getItem: key => items.get(key) ?? null,
    setItem: (key, value) => items.set(key, value),
    removeItem: key => items.delete(key),
  }
  globalThis.sessionStorage = globalThis.localStorage
  t.after(() => {
    globalThis.localStorage = previousStorage
    globalThis.sessionStorage = previousSessionStorage
  })

  setActivePinia(createPinia())
  const workspace = useWorkspaceStore()
  workspace.workspaces = [{ id: 'ws-1', target: 'local' }]
  workspace.activeWorkspaceId = 'ws-1'
  workspace.taskCapabilitiesWorkspaceId = 'ws-1'
  workspace.taskCapabilitiesStatus = 'supported'
  const payloads = []
  workspace.createTask = async payload => {
    payloads.push(JSON.parse(JSON.stringify(payload)))
    return { id: `task-${payloads.length}`, ...payload }
  }
  workspace.fetchBoard = async () => {}

  const scope = vue.effectScope()
  const flow = scope.run(() => useTaskCreateFlow())
  t.after(() => { flow.dispose(); scope.stop() })

  // 1. Explicit provider + resolved variant model + env_preset
  flow.open('ws-1')
  assert.equal(flow.form.routing_mode, 'auto')
  flow.form.routing_mode = 'explicit'
  flow.form.title = 'Explicit variant task'
  flow.form.prompt = 'Implement slice'
  flow.form.agent_type = 'maso'
  flow.form.model = 'model-alpha'
  flow.form.effort = 'high'
  flow.form.resolved_model = 'model-alpha_reasoning_high'
  flow.form.env_preset = 'preset-maso'
  await flow.submit()
  assert.equal(payloads[0].session_kind, 'chat')
  assert.equal(payloads[0].agent_type, 'maso')
  assert.equal(payloads[0].model, 'model-alpha_reasoning_high')
  assert.equal(payloads[0].env_preset, 'preset-maso')

  // 2. Default local Global Priority (Auto) omits agent_type and model
  flow.open('ws-1')
  assert.equal(flow.form.routing_mode, 'auto')
  flow.form.title = 'Auto routed task'
  flow.form.prompt = 'Run with global priority'
  flow.form.env_preset = 'preset-default'
  await flow.submit()
  assert.equal(payloads[1].session_kind, 'chat')
  assert.equal('agent_type' in payloads[1], false)
  assert.equal('model' in payloads[1], false)
  assert.equal(payloads[1].env_preset, 'preset-default')

  // 3. Remote workspace forces explicit routing (disables local-only Global Priority Auto)
  workspace.workspaces = [{ id: 'ws-remote', target: 'remote' }]
  workspace.activeWorkspaceId = 'ws-remote'
  workspace.taskCapabilitiesWorkspaceId = 'ws-remote'
  flow.open('ws-remote')
  assert.equal(flow.form.routing_mode, 'explicit')
  flow.form.title = 'Remote terminal task'
  flow.form.prompt = 'Run on remote host'
  flow.form.agent_type = 'claude'
  await flow.submit()
  assert.equal(payloads[2].session_kind, 'terminal')
  assert.equal(payloads[2].agent_type, 'claude')
})

test('triageProModel and triageDigest prefer summary_zh when presenting task outcomes', () => {
  const task = {
    id: 'task-zh',
    workspace_id: 'ws-1',
    title: 'Implement model catalog',
    prompt: 'Build unified model catalog',
    attachments: [],
    agent_type: 'codex',
    session_kind: 'chat',
    task_mode: 'reviewed',
    execution_complexity: 'auto',
    status: 'review',
    dispatch_pending: false,
    review_attempts: 0,
    created_at: '2026-11-28T08:00:00Z',
    updated_at: '2026-11-28T09:00:00Z',
  }
  const reports = [
    {
      id: 'rep-1',
      workspace_id: 'ws-1',
      task_id: 'task-zh',
      session_id: 'sess-1',
      state: 'ready_for_review',
      message: 'Long raw English implementation log with many internal details.',
      message_en: 'Long raw English implementation log with many internal details.',
      message_zh: '冗长的原始中文执行日志细节。',
      summary_zh: '已完成统一模型目录与双档优先级界面，前端单测全通过。',
      changed_files: ['frontend/src/utils/modelCatalog.ts'],
      validation: 'frontend-tests PASS',
      review_decision: 'pending',
      created_at: '2026-11-28T08:45:00Z',
    },
  ]

  const vm = buildTriageTaskViewModel({
    task,
    workspaceName: 'claude-hub',
    defaultBranch: 'main',
    reports,
    sessionsById: new Map(),
    nowMs: Date.parse('2026-11-28T09:05:00Z'),
  })

  assert.equal(vm.outcomeSummary, '已完成统一模型目录与双档优先级界面，前端单测全通过。')
  assert.equal(vm.digest.headline, '已完成统一模型目录与双档优先级界面，前端单测全通过。')
  assert.equal(vm.spine.find(node => node.reportId === 'rep-1')?.summary, '已完成统一模型目录与双档优先级界面，前端单测全通过。')
})

test('launch surfaces and two-tier settings wire UnifiedModelSelector and quota reserve cleanly', () => {
  const subagentDialog = read('components/SubagentSettingsDialog.vue')
  assert.match(subagentDialog, /sa-tier-primary/)
  assert.match(subagentDialog, /sa-tier-lightweight/)
  assert.match(subagentDialog, /quota_reserve_percent/)
  assert.match(subagentDialog, /getSupportedEffortsForModel/)

  for (const file of [
    'components/AgentConfigFields.vue',
    'features/terminal/components/SessionCreator.vue',
    'components/TaskCreateDialog.vue',
    'features/dot/DotExecutionEditor.vue',
  ]) {
    assert.match(read(file), /<UnifiedModelSelector/, `${file} should wire UnifiedModelSelector`)
  }
  assert.match(read('features/chat/components/ChatModelPicker.vue'), /composer-quota-pill/)
})

test('computeProviderQuotaBadge resolves per-model MASO endpoint limits without false cross-model exhaustion', () => {
  const masoEntry = {
    provider: 'maso',
    label: 'MASO',
    models: ['model-alpha', 'model-beta', 'model-flash'],
    model_options: [],
    supports_effort: true,
    effort_mode: 'model_variants',
    effort_options: ['high'],
    model_env_key: 'MASO_MODEL',
    effort_env_key: null,
    quota_state: 'within',
    quota_summary: {
      state: 'within',
      available: true,
      stale: false,
      enforcing: true,
      limits: [
        { scope: 'ep-1', label: 'model-alpha', state: 'within', used: 4, remaining: 96, resets_at: null },
        { scope: 'ep-2', label: 'model-beta', state: 'near', used: 92, remaining: 8, resets_at: null },
        { scope: 'ep-3', label: 'model-flash', state: 'no_limit', used: null, remaining: null, resets_at: null },
      ],
    },
  }

  const alphaBadge = catalog.computeProviderQuotaBadge(masoEntry, 15, 'model-alpha_reasoning_high')
  assert.equal(alphaBadge.state, 'within')
  assert.equal(alphaBadge.remainingPercent, 96)
  assert.equal(alphaBadge.willAutoSkip, false)

  const betaBadge = catalog.computeProviderQuotaBadge(masoEntry, 15, 'model-beta_reasoning_high')
  assert.equal(betaBadge.state, 'below_reserve')
  assert.equal(betaBadge.remainingPercent, 8)
  assert.equal(betaBadge.willAutoSkip, true)

  const flashBadge = catalog.computeProviderQuotaBadge(masoEntry, 15, 'model-flash')
  assert.equal(flashBadge.state, 'no_limit')
  assert.equal(flashBadge.willAutoSkip, false)
})

test('unified Fast mode collapses Cursor -fast pairs and gates env/candidate materialization per model', () => {
  const cursorRaw = catalog.normalizeProviderCatalogEntry({
    provider: 'cursor',
    label: 'Cursor',
    models: [
      'composer-2.5',
      'composer-2.5-fast',
      'grok-4.7-low',
      'grok-4.7-low-fast',
      'grok-4.7-high',
      'grok-4.7-high-fast',
      'grok-4.7-xhigh',
      'plain-model',
    ],
    model_options: [],
  })
  assert.deepEqual(
    cursorRaw.model_options.map(opt => opt.id).sort(),
    ['composer-2.5', 'grok-4.7', 'plain-model'],
    'paired -fast slugs must collapse onto their base model rather than listing twice',
  )
  const composerOpt = cursorRaw.model_options.find(opt => opt.id === 'composer-2.5')
  assert.equal(composerOpt.supports_fast, true)
  assert.equal(composerOpt.fast_provider_model_id, 'composer-2.5-fast')

  const grokFast = catalog.resolveModelSelection(cursorRaw, 'grok-4.7', 'high', true)
  assert.equal(grokFast.supportsFast, true)
  assert.equal(grokFast.fast, true)
  assert.equal(grokFast.resolvedModelId, 'grok-4.7-high-fast')

  // Unadvertised xhigh-fast must NOT be fabricated.
  const grokXhighFast = catalog.resolveModelSelection(cursorRaw, 'grok-4.7', 'xhigh', true)
  assert.equal(grokXhighFast.supportsFast, false)
  assert.equal(grokXhighFast.fast, false)
  assert.equal(grokXhighFast.resolvedModelId, 'grok-4.7-xhigh')

  // Reading back a -fast CURSOR_MODEL restores baseModelId + effort + fast=true.
  const readCursor = catalog.readModelSelectionFromEnv(cursorRaw, { CURSOR_MODEL: 'grok-4.7-high-fast' })
  assert.equal(readCursor.baseModelId, 'grok-4.7')
  assert.equal(readCursor.effort, 'high')
  assert.equal(readCursor.fast, true)
  const readCursorNormal = catalog.readModelSelectionFromEnv(cursorRaw, { CURSOR_MODEL: 'grok-4.7-high' })
  assert.equal(readCursorNormal.baseModelId, readCursor.baseModelId)
  assert.equal(readCursorNormal.fast, false)

  // Codex uses CODEX_FAST=1 only when the selected model supports Fast.
  const codexEntry = catalog.normalizeProviderCatalogEntry({
    provider: 'codex',
    label: 'Codex',
    models: ['gpt-5.4', 'gpt-5.4-mini'],
    model_options: [
      { id: 'gpt-5.4', label: 'gpt-5.4', supports_fast: true, supported_reasoning_efforts: [{ id: 'high', label: 'High' }] },
      { id: 'gpt-5.4-mini', label: 'gpt-5.4-mini', supports_fast: false, supported_reasoning_efforts: [{ id: 'medium', label: 'Medium' }] },
    ],
    supports_effort: true,
    effort_mode: 'env_key',
    effort_options: ['medium', 'high'],
    supports_fast: true,
    model_env_key: 'CODEX_MODEL',
    effort_env_key: 'CODEX_REASONING_EFFORT',
    fast_env_key: 'CODEX_FAST',
  })
  assert.deepEqual(
    catalog.materializeProviderEnvUpdates(codexEntry, 'gpt-5.4', 'high', true),
    { CODEX_MODEL: 'gpt-5.4', CODEX_REASONING_EFFORT: 'high', CODEX_FAST: '1' },
  )
  assert.deepEqual(
    catalog.materializeProviderEnvUpdates(codexEntry, 'gpt-5.4-mini', 'medium', true),
    { CODEX_MODEL: 'gpt-5.4-mini', CODEX_REASONING_EFFORT: 'medium', CODEX_FAST: '' },
  )
  const serializedFast = catalog.serializeCandidatePreference(codexEntry, 'gpt-5.4', 'high', true)
  assert.deepEqual(serializedFast, { provider: 'codex', model: 'gpt-5.4', effort: 'high', fast: true })
  const serializedNormal = catalog.serializeCandidatePreference(codexEntry, 'gpt-5.4', 'high', false)
  assert.deepEqual(serializedNormal, { provider: 'codex', model: 'gpt-5.4', effort: 'high' })
  assert.match(catalog.formatCandidateLabel(serializedFast, codexEntry), /Fast/)

  // Claude supports Fast only on Opus 4.8+ / default on Anthropic endpoint.
  const claudeEntry = catalog.defaultProviderCatalogEntry('claude')
  assert.equal(catalog.claudeModelSupportsFast('claude-opus-4-8', {}), true)
  assert.equal(catalog.claudeModelSupportsFast('claude-sonnet-4-6', {}), false)
  assert.equal(
    catalog.claudeModelSupportsFast('claude-opus-4-8', { ANTHROPIC_BASE_URL: 'https://proxy.example.invalid/v1' }),
    false,
  )
  assert.deepEqual(
    catalog.materializeProviderEnvUpdates(claudeEntry, 'claude-opus-4-8', '', true),
    { ANTHROPIC_MODEL: 'claude-opus-4-8', CLAUDE_FAST_MODE: '1' },
  )
  assert.deepEqual(
    catalog.materializeProviderEnvUpdates(claudeEntry, 'claude-sonnet-4-6', '', true),
    { ANTHROPIC_MODEL: 'claude-sonnet-4-6', CLAUDE_FAST_MODE: '' },
  )
})
