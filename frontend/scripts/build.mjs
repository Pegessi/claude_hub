#!/usr/bin/env node
import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'

const rootDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const outDirEnv = process.env.CLAUDE_HUB_FRONTEND_OUT_DIR || 'dist'
const outDir = path.resolve(rootDir, outDirEnv)
const defaultDistDir = path.resolve(rootDir, 'dist')
const hashFileName = '.claude-hub-build-hash'

function collectFiles(dirPath, acc = []) {
  if (!existsSync(dirPath)) return acc
  const entries = readdirSync(dirPath, { withFileTypes: true }).sort((a, b) =>
    a.name.localeCompare(b.name),
  )
  for (const entry of entries) {
    const fullPath = path.join(dirPath, entry.name)
    if (entry.isDirectory()) {
      collectFiles(fullPath, acc)
    } else if (entry.isFile()) {
      acc.push(fullPath)
    }
  }
  return acc
}

function computeInputHash() {
  const hash = createHash('sha256')
  const topFiles = [
    'package.json',
    'pnpm-lock.yaml',
    'index.html',
    'tsconfig.json',
    'tsconfig.node.json',
    'vite.config.ts',
  ]
  for (const rel of topFiles) {
    const full = path.join(rootDir, rel)
    if (existsSync(full)) {
      hash.update(`file:${rel}\0`)
      hash.update(readFileSync(full))
      hash.update('\0')
    }
  }
  for (const subDir of ['src', 'public']) {
    const files = collectFiles(path.join(rootDir, subDir))
    for (const full of files) {
      const rel = path.relative(rootDir, full)
      hash.update(`file:${rel}\0`)
      hash.update(readFileSync(full))
      hash.update('\0')
    }
  }
  const envKeys = [
    'NODE_ENV',
    'VITE_API_TARGET',
    'VITE_SYSTEM_API_TARGET',
    'VITE_SIDEBAR_PREFERENCES_API_TARGET',
    'VITE_PORT',
    'PORT',
  ]
  for (const key of envKeys) {
    hash.update(`env:${key}=${process.env[key] || ''}\0`)
  }
  return hash.digest('hex')
}

function tryReuseExistingBuild(inputHash) {
  if (process.env.CLAUDE_HUB_FORCE_FRONTEND_BUILD === '1') return false
  const candidateIndex = path.join(defaultDistDir, 'index.html')
  const candidateHashFile = path.join(defaultDistDir, hashFileName)
  if (!existsSync(candidateIndex) || !existsSync(candidateHashFile)) return false
  try {
    const existingHash = readFileSync(candidateHashFile, 'utf8').trim()
    if (existingHash !== inputHash) return false
    if (outDir !== defaultDistDir) {
      rmSync(outDir, { recursive: true, force: true })
      mkdirSync(path.dirname(outDir), { recursive: true })
      cpSync(defaultDistDir, outDir, { recursive: true })
    }
    return existsSync(path.join(outDir, 'index.html'))
  } catch {
    return false
  }
}

function runBin(binName, args) {
  const binPath = path.join(
    rootDir,
    'node_modules',
    '.bin',
    process.platform === 'win32' ? `${binName}.cmd` : binName,
  )
  return new Promise((resolve) => {
    const child = spawn(binPath, args, {
      cwd: rootDir,
      env: process.env,
      stdio: 'inherit',
    })
    child.on('error', (err) => {
      console.error(`Failed to start ${binName}:`, err)
      resolve({ code: 1, child })
    })
    child.on('close', (code, signal) => {
      resolve({ code: code ?? (signal ? 1 : 0), child })
    })
  })
}

async function main() {
  const inputHash = computeInputHash()
  if (tryReuseExistingBuild(inputHash)) {
    console.log(`Reused unchanged frontend build (${inputHash.slice(0, 12)})`)
    return 0
  }

  const cacheDir = path.join(rootDir, 'node_modules', '.cache')
  mkdirSync(cacheDir, { recursive: true })
  const tsBuildInfo = path.join(cacheDir, 'vue-tsc.tsbuildinfo')

  const [tscResult, viteResult] = await Promise.all([
    runBin('vue-tsc', ['--noEmit', '--incremental', '--tsBuildInfoFile', tsBuildInfo]),
    runBin('vite', ['build']),
  ])

  if (tscResult.code !== 0) return tscResult.code
  if (viteResult.code !== 0) return viteResult.code

  if (existsSync(path.join(outDir, 'index.html'))) {
    writeFileSync(path.join(outDir, hashFileName), `${inputHash}\n`, 'utf8')
  }
  return 0
}

main().then(
  (code) => process.exit(code),
  (err) => {
    console.error(err)
    process.exit(1)
  },
)
