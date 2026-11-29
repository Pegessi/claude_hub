#!/usr/bin/env node
import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  cpSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'

const defaultRootDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
export const HASH_FILE_NAME = '.claude-hub-build-hash'

function collectFiles(dirPath, acc = [], ignoreNames = new Set()) {
  if (!existsSync(dirPath)) return acc
  const entries = readdirSync(dirPath, { withFileTypes: true }).sort((a, b) =>
    a.name.localeCompare(b.name),
  )
  for (const entry of entries) {
    if (ignoreNames.has(entry.name)) continue
    const fullPath = path.join(dirPath, entry.name)
    if (entry.isDirectory()) {
      collectFiles(fullPath, acc, ignoreNames)
    } else if (entry.isFile()) {
      acc.push(fullPath)
    }
  }
  return acc
}

export function computeInputHash(rootDir = defaultRootDir, env = process.env) {
  const hash = createHash('sha256')
  const topFiles = [
    'package.json',
    'pnpm-lock.yaml',
    'index.html',
    'tsconfig.json',
    'tsconfig.node.json',
    'vite.config.ts',
    '.env',
    '.env.local',
    '.env.production',
    '.env.production.local',
  ]
  for (const rel of topFiles) {
    const full = path.join(rootDir, rel)
    if (existsSync(full)) {
      hash.update(`file:${rel}\0`)
      hash.update(readFileSync(full))
      hash.update('\0')
    }
  }
  for (const subDir of ['src', 'public', 'test']) {
    const files = collectFiles(path.join(rootDir, subDir))
    for (const full of files) {
      const rel = path.relative(rootDir, full)
      hash.update(`file:${rel}\0`)
      hash.update(readFileSync(full))
      hash.update('\0')
    }
  }
  const envKeys = Object.keys(env)
    .filter((key) => key === 'NODE_ENV' || key === 'PORT' || key.startsWith('VITE_'))
    .sort()
  for (const key of envKeys) {
    hash.update(`env:${key}=${env[key] || ''}\0`)
  }
  return hash.digest('hex')
}

export function computeOutputDigest(distDir) {
  const hash = createHash('sha256')
  const files = collectFiles(distDir, [], new Set([HASH_FILE_NAME]))
  for (const full of files) {
    const rel = path.relative(distDir, full)
    hash.update(`out:${rel}\0`)
    hash.update(readFileSync(full))
    hash.update('\0')
  }
  return { digest: hash.digest('hex'), fileCount: files.length }
}

export function verifyDistIntegrity(distDir, expectedInputHash) {
  const indexHtmlPath = path.join(distDir, 'index.html')
  const hashFilePath = path.join(distDir, HASH_FILE_NAME)
  if (!existsSync(indexHtmlPath) || !existsSync(hashFilePath)) return false
  try {
    const meta = JSON.parse(readFileSync(hashFilePath, 'utf8'))
    if (!meta || meta.version !== 2) return false
    if (meta.inputHash !== expectedInputHash) return false
    if (typeof meta.outputDigest !== 'string' || !meta.outputDigest) return false

    const html = readFileSync(indexHtmlPath, 'utf8')
    const assetRefs = []
    const tagPattern = /<(script|link)\b[^>]*?\b(?:src|href)=["']([^"']+)["'][^>]*>/gi
    let match
    while ((match = tagPattern.exec(html)) !== null) {
      const fullTag = match[0]
      const tagName = match[1].toLowerCase()
      const ref = match[2]
      if (
        !ref ||
        ref.startsWith('http://') ||
        ref.startsWith('https://') ||
        ref.startsWith('//') ||
        ref.startsWith('data:')
      ) {
        continue
      }
      if (tagName === 'link') {
        const relMatch = /\brel=["']([^"']+)["']/i.exec(fullTag)
        const relValue = (relMatch?.[1] || '').toLowerCase()
        if (!relValue.includes('stylesheet') && !relValue.includes('modulepreload')) {
          continue
        }
      }
      const cleanRef = ref.split(/[?#]/, 1)[0].replace(/^\/+/, '')
      if (cleanRef) assetRefs.push(cleanRef)
    }
    if (assetRefs.length === 0) return false
    for (const relRef of assetRefs) {
      const target = path.resolve(distDir, relRef)
      if (!target.startsWith(distDir + path.sep) || !existsSync(target)) {
        return false
      }
    }

    const { digest, fileCount } = computeOutputDigest(distDir)
    if (fileCount < 2 || digest !== meta.outputDigest) return false
    return true
  } catch {
    return false
  }
}

export function writeBuildStamp(distDir, inputHash) {
  if (!existsSync(path.join(distDir, 'index.html'))) return
  const { digest, fileCount } = computeOutputDigest(distDir)
  const payload = {
    version: 2,
    inputHash,
    outputDigest: digest,
    fileCount,
  }
  writeFileSync(path.join(distDir, HASH_FILE_NAME), `${JSON.stringify(payload)}\n`, 'utf8')
}

export function tryReuseExistingBuild(
  inputHash,
  {
    rootDir = defaultRootDir,
    outDir = path.resolve(rootDir, process.env.CLAUDE_HUB_FRONTEND_OUT_DIR || 'dist'),
    env = process.env,
  } = {},
) {
  if (env.CLAUDE_HUB_FORCE_FRONTEND_BUILD === '1') return false
  const defaultDistDir = path.resolve(rootDir, 'dist')
  if (!verifyDistIntegrity(defaultDistDir, inputHash)) return false
  try {
    if (outDir !== defaultDistDir) {
      rmSync(outDir, { recursive: true, force: true })
      mkdirSync(path.dirname(outDir), { recursive: true })
      cpSync(defaultDistDir, outDir, { recursive: true })
      return verifyDistIntegrity(outDir, inputHash)
    }
    return true
  } catch {
    return false
  }
}

function runBin(binName, args, rootDir = defaultRootDir, env = process.env) {
  const binPath = path.join(
    rootDir,
    'node_modules',
    '.bin',
    process.platform === 'win32' ? `${binName}.cmd` : binName,
  )
  return new Promise((resolve) => {
    const child = spawn(binPath, args, {
      cwd: rootDir,
      env,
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

export async function runBuild({ rootDir = defaultRootDir, env = process.env } = {}) {
  const outDirEnv = env.CLAUDE_HUB_FRONTEND_OUT_DIR || 'dist'
  const outDir = path.resolve(rootDir, outDirEnv)
  const inputHash = computeInputHash(rootDir, env)
  if (tryReuseExistingBuild(inputHash, { rootDir, outDir, env })) {
    console.log(`Reused unchanged frontend build (${inputHash.slice(0, 12)})`)
    return 0
  }

  const cacheDir = path.join(rootDir, 'node_modules', '.cache')
  mkdirSync(cacheDir, { recursive: true })
  const tsBuildInfo = path.join(cacheDir, 'vue-tsc.tsbuildinfo')

  const [tscResult, viteResult] = await Promise.all([
    runBin('vue-tsc', ['--noEmit', '--incremental', '--tsBuildInfoFile', tsBuildInfo], rootDir, env),
    runBin('vite', ['build'], rootDir, env),
  ])

  if (tscResult.code !== 0) {
    rmSync(path.join(outDir, HASH_FILE_NAME), { force: true })
    return tscResult.code
  }
  if (viteResult.code !== 0) {
    rmSync(path.join(outDir, HASH_FILE_NAME), { force: true })
    return viteResult.code
  }

  writeBuildStamp(outDir, inputHash)
  return 0
}

const isMain =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url))

if (isMain) {
  runBuild().then(
    (code) => process.exit(code),
    (err) => {
      console.error(err)
      process.exit(1)
    },
  )
}
