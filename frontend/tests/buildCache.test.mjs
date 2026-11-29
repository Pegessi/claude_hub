import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'

import {
  computeInputHash,
  tryReuseExistingBuild,
  verifyDistIntegrity,
  writeBuildStamp,
} from '../scripts/build.mjs'

function createFakeFrontendTree() {
  const rootDir = mkdtempSync(path.join(os.tmpdir(), 'ch-build-cache-test-'))
  mkdirSync(path.join(rootDir, 'src'), { recursive: true })
  mkdirSync(path.join(rootDir, 'public'), { recursive: true })
  mkdirSync(path.join(rootDir, 'test', 'harness'), { recursive: true })
  mkdirSync(path.join(rootDir, 'dist', 'assets'), { recursive: true })

  writeFileSync(path.join(rootDir, 'package.json'), '{"name":"frontend"}\n', 'utf8')
  writeFileSync(path.join(rootDir, 'tsconfig.json'), '{"include":["src/**/*","test/harness/**/*"]}\n', 'utf8')
  writeFileSync(path.join(rootDir, 'src', 'main.ts'), 'export const x: number = 1\n', 'utf8')
  writeFileSync(
    path.join(rootDir, 'test', 'harness', 'AppHarness.vue'),
    '<script setup lang="ts">\nconst ok = true\n</script>\n',
    'utf8',
  )
  writeFileSync(
    path.join(rootDir, 'dist', 'index.html'),
    '<!doctype html><html><head><script type="module" crossorigin src="/assets/index-abc.js"></script><link rel="stylesheet" crossorigin href="/assets/index-def.css"></head><body><div id="app"></div></body></html>\n',
    'utf8',
  )
  writeFileSync(path.join(rootDir, 'dist', 'assets', 'index-abc.js'), 'console.log("ok")\n', 'utf8')
  writeFileSync(path.join(rootDir, 'dist', 'assets', 'index-def.css'), 'body{margin:0}\n', 'utf8')
  return rootDir
}

test('computeInputHash invalidates cache when test/harness files change', () => {
  const rootDir = createFakeFrontendTree()
  try {
    const hashBefore = computeInputHash(rootDir, {})
    writeBuildStamp(path.join(rootDir, 'dist'), hashBefore)
    assert.equal(tryReuseExistingBuild(hashBefore, { rootDir, outDir: path.join(rootDir, 'dist'), env: {} }), true)

    // Modify test/harness file (included by tsconfig.json)
    writeFileSync(
      path.join(rootDir, 'test', 'harness', 'AppHarness.vue'),
      '<script setup lang="ts">\nconst broken: number = "type-error"\n</script>\n',
      'utf8',
    )
    const hashAfter = computeInputHash(rootDir, {})
    assert.notEqual(hashAfter, hashBefore)
    assert.equal(tryReuseExistingBuild(hashAfter, { rootDir, outDir: path.join(rootDir, 'dist'), env: {} }), false)
  } finally {
    rmSync(rootDir, { recursive: true, force: true })
  }
})

test('verifyDistIntegrity rejects cached build when referenced entry JS or asset is missing or mutated', () => {
  const rootDir = createFakeFrontendTree()
  try {
    const distDir = path.join(rootDir, 'dist')
    const inputHash = computeInputHash(rootDir, {})
    writeBuildStamp(distDir, inputHash)
    assert.equal(verifyDistIntegrity(distDir, inputHash), true)

    // Corrupt/tamper with entry JS asset content
    writeFileSync(path.join(distDir, 'assets', 'index-abc.js'), 'corrupted()\n', 'utf8')
    assert.equal(verifyDistIntegrity(distDir, inputHash), false)
    assert.equal(tryReuseExistingBuild(inputHash, { rootDir, outDir: distDir, env: {} }), false)

    // Restore stamp then delete entry JS asset while index.html still exists
    writeBuildStamp(distDir, inputHash)
    assert.equal(verifyDistIntegrity(distDir, inputHash), true)
    rmSync(path.join(distDir, 'assets', 'index-abc.js'))
    assert.equal(verifyDistIntegrity(distDir, inputHash), false)
    assert.equal(tryReuseExistingBuild(inputHash, { rootDir, outDir: distDir, env: {} }), false)
  } finally {
    rmSync(rootDir, { recursive: true, force: true })
  }
})
