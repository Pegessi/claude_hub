import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import { extname } from 'node:path'
import test from 'node:test'
import ts from 'typescript'

const sourceRoot = new URL('../src/', import.meta.url)
const moduleUrls = new Map()

async function compileModuleUrl(url) {
  if (moduleUrls.has(url.href)) return moduleUrls.get(url.href)
  const source = await readFile(url, 'utf8')
  let { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
  })
  const specifiers = [
    ...new Set([...outputText.matchAll(/from\s+['"]([^'"]+)['"]/g)].map(match => match[1])),
  ]
  for (const specifier of specifiers) {
    let target
    if (specifier.startsWith('@/') || specifier.startsWith('.')) {
      let path = specifier.startsWith('@/')
        ? new URL(specifier.slice(2), sourceRoot)
        : new URL(specifier, url)
      if (!extname(path.pathname)) path = new URL(`${path.href}.ts`)
      target = await compileModuleUrl(path)
    } else {
      target = import.meta.resolve(specifier)
    }
    outputText = outputText
      .replaceAll(`'${specifier}'`, JSON.stringify(target))
      .replaceAll(`"${specifier}"`, JSON.stringify(target))
  }
  const compiled = `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
  moduleUrls.set(url.href, compiled)
  return compiled
}

const {
  CATALOG_PROVIDERS,
  defaultProviderCatalogEntry,
  normalizeSubagentPrioritySettings,
  providerSupportsEnvPreset,
  serializeCandidatePreference,
} = await import(await compileModuleUrl(new URL('utils/modelCatalog.ts', sourceRoot)))

const customPresetId = 'custom-1a29d09a658'

test('candidate serialization trims env presets for every provider and preserves legacy calls', () => {
  for (const provider of CATALOG_PROVIDERS) {
    const entry = defaultProviderCatalogEntry(provider)
    const legacy = serializeCandidatePreference(entry, 'model-alpha', '')
    assert.equal(Object.hasOwn(legacy, 'env_preset'), false)
    for (const empty of [undefined, null, '', '  ']) {
      assert.deepEqual(serializeCandidatePreference(entry, 'model-alpha', '', false, empty), legacy)
    }
    const candidate = serializeCandidatePreference(entry, 'model-alpha', '', false, ` ${customPresetId} `)
    assert.deepEqual(candidate, { ...legacy, env_preset: customPresetId })
    assert.deepEqual(normalizeSubagentPrioritySettings({ preferred_candidates: [candidate] }).preferred_candidates, [candidate])
  }
})

test('normalization keeps distinct preset routes in both tiers and preserves null/absent presets', () => {
  const first = { provider: 'claude', model: 'model-alpha', effort: null, env_preset: customPresetId }
  const second = { ...first, env_preset: 'local-proxy-7890' }
  const legacy = { provider: 'codex', model: null, effort: null }
  const settings = normalizeSubagentPrioritySettings({
    preferred_candidates: [{ ...first, env_preset: ` ${customPresetId} ` }, second, legacy],
    lightweight_candidates: [first, second, { ...legacy, env_preset: null }],
  })
  assert.deepEqual(settings.preferred_candidates, [first, second, legacy])
  assert.deepEqual(settings.lightweight_candidates, [first, second, { ...legacy, env_preset: null }])
  assert.deepEqual(normalizeSubagentPrioritySettings(JSON.parse(JSON.stringify(settings))), settings)
  for (const invalid of ['', '  ', null, 42, false, {}]) {
    assert.deepEqual(
      normalizeSubagentPrioritySettings({ preferred_candidates: [{ ...first, env_preset: invalid }] }).preferred_candidates,
      [{ ...first, env_preset: null }],
    )
  }
})

test('env preset picker support is limited to MASO, Claude, Cursor and TraeX', () => {
  assert.deepEqual(CATALOG_PROVIDERS.filter(providerSupportsEnvPreset), ['maso', 'claude', 'cursor', 'traex'])
  assert.equal(providerSupportsEnvPreset('codex'), false)
  assert.equal(providerSupportsEnvPreset('antigravity'), false)
})

test('subagent preset options share the launch preset loader and retain deleted preset labels', async t => {
  const previousWindow = globalThis.window
  const previousFetch = globalThis.fetch
  const requests = []
  const store = new Map()
  globalThis.window = {
    localStorage: {
      getItem: key => store.get(key) ?? null,
      setItem: (key, value) => store.set(key, value),
    },
  }
  globalThis.fetch = async url => {
    requests.push(String(url))
    return {
      ok: true,
      json: async () => ({
        custom_presets: [{ id: customPresetId, name: 'deepseek-v4.1-flash-1214', text: 'MODEL=flash' }],
        builtin_presets: [{ id: 'local-proxy-7890', name: 'Configured proxy', text: 'HTTP_PROXY=http://localhost:7890' }],
        hidden_builtin_ids: [],
      }),
    }
  }
  t.after(() => {
    globalThis.window = previousWindow
    globalThis.fetch = previousFetch
  })
  const { useSubagentEnvPresetOptions } = await import(
    await compileModuleUrl(new URL('composables/useSubagentSettings.ts', sourceRoot))
  )
  const { useLaunchEnvPresets } = await import(
    await compileModuleUrl(new URL('composables/useLaunchEnvPresets.ts', sourceRoot))
  )
  const { options, labelFor } = useSubagentEnvPresetOptions()
  await useLaunchEnvPresets().ensureLoaded()
  const second = useSubagentEnvPresetOptions()
  assert.deepEqual(requests, ['/api/env-presets'])
  assert.ok(options.value.some(preset => preset.id === customPresetId))
  assert.ok(options.value.some(preset => preset.id === 'volcengine-coding-plan'))
  assert.equal(options.value.some(preset => preset.id === 'none'), false)
  assert.equal(labelFor(customPresetId), 'deepseek-v4.1-flash-1214')
  assert.equal(second.labelFor('local-proxy-7890'), 'Configured proxy')
  assert.equal(labelFor('deleted-preset-with-a-long-id'), 'deleted-preset-with-a-long-id')
})

test('dialog wires conditional preset selection, labels, unique keys and normalized saves with mobile wrapping', async () => {
  const source = await readFile(new URL('components/SubagentSettingsDialog.vue', sourceRoot), 'utf8')
  // The builder's preset picker is the shared EnvPresetSelect, so provider
  // filtering, the empty option and the stale-value option have one owner.
  assert.match(source, /<EnvPresetSelect[\s\S]*?v-if="providerSupportsEnvPreset\(provider\)"[\s\S]*?test-id="sa-env-preset"/)
  assert.match(source, /<EnvPresetSelect[\s\S]*?:provider="provider"[\s\S]*?empty-label="No env preset \(provider default\)"/)
  assert.match(source, /@update:model-value="envPreset = \$event"/)
  assert.doesNotMatch(source, /v-for="preset in envPresetOptions"/)
  assert.match(source, /useSubagentEnvPresetOptions\(\)/)
  assert.match(source, /watch\(provider, \(\) => \{\s*envPreset.value = ''/)
  assert.match(source, /serializeCandidatePreference\([\s\S]*?providerSupportsEnvPreset\(provider.value\) \? envPreset.value : ''/)
  assert.match(source, /v-if="candidate.env_preset"[\s\S]*?sa-candidate-env-preset-\$\{index\}[\s\S]*?envPresetLabelFor\(candidate.env_preset\)/)
  assert.match(source, /:key="[^\n]*candidate.env_preset/)
  assert.match(source, /const payload = cloneSettings\(settings.value\)[\s\S]*?body: JSON.stringify\(payload\)/)
  assert.match(source, /return normalizeSubagentPrioritySettings\(src\)/)
  assert.match(source, /\.sa-env-preset-chip \{[^}]*max-width: 100%;[^}]*overflow-wrap: anywhere;/)
  assert.match(source, /\.sa-builder-row--with-env-preset \{ grid-template-columns: (?:minmax\([^)]*\) ){4}auto;/)
  assert.match(source, /@media \(max-width: 640px\)[\s\S]*?\.sa-builder-row, \.sa-builder-row--with-env-preset \{ grid-template-columns: minmax\(0, 1fr\)/)
  assert.match(source, /\.goal-dialog-button, \.sa-btn, \.sa-control, \.sa-icon-btn, \.sa-tier-tab \{ min-height: 44px;/)
})
