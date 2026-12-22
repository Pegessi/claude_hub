import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const SRC = resolve(dirname(fileURLToPath(import.meta.url)), '..', 'src')

function readSrc(rel) {
  return readFileSync(resolve(SRC, rel), 'utf8')
}

test('Unified Subagents dock merges Task-linked items into one Subagents list and retires bottom bar', () => {
  const terminalPane = readSrc('components/TerminalPane.vue')
  const structuredPane = readSrc('features/chat/StructuredPane.vue')
  const unifiedDock = readSrc('features/chat/components/ChatUnifiedWorkDock.vue')
  const subagentRow = readSrc('features/chat/components/ChatSubagentRow.vue')
  const subagentJump = readSrc('features/chat/presentation/subagentJump.ts')

  assert.match(terminalPane, /<ChatUnifiedWorkDock/)
  assert.doesNotMatch(terminalPane, /<ChatBackgroundDispatchButton/)
  assert.doesNotMatch(structuredPane, /<ChatBackgroundTasksBar/)
  assert.match(unifiedDock, /mergeTaskCardsIntoSubagentChips/)
  assert.match(subagentJump, /export function mergeTaskCardsIntoSubagentChips/)
  assert.match(subagentRow, /subagent-task-chip/)
  assert.match(subagentRow, /openWorkspaceTask/)
})

test('useTabDelegatedWork excludes initiator bookkeeping tasks and filters stale abort reports', () => {
  const delegated = readSrc('features/chat/controllers/useTabDelegatedWork.ts')
  assert.match(delegated, /executionControl === 'initiator'/)
  assert.match(delegated, /filterActiveAttemptReports/)
})

test('WorkPeekSteerDrawer is mounted globally and wires live stream, steer, cancel turn, and inline abort', () => {
  const app = readSrc('App.vue')
  const drawer = readSrc('features/chat/components/WorkPeekSteerDrawer.vue')
  const subDrawer = readSrc('features/chat/components/HubSubagentInspectorDrawer.vue')

  assert.match(app, /<WorkPeekSteerDrawer\s*\/>/)
  assert.match(drawer, /\/stream\/events\?/)
  assert.match(drawer, /\/stream\/cancel/)
  assert.match(drawer, /\/abort/)
  assert.match(drawer, /\/send/)
  assert.doesNotMatch(drawer, /window\.prompt\s*\(/)
  assert.match(subDrawer, /returnToParentTask/)
})

test('Triage Pro filters stale manual_control abort reports after restart and exposes primary abort + chevron', () => {
  const evidence = readSrc('features/workspace/presentation/evidence.ts')
  const model = readSrc('features/workspace/presentation/triageProModel.ts')
  const view = readSrc('features/workspace/components/WorkspaceTriagePro.vue')
  const css = readSrc('features/workspace/styles/workspace-triage-pro.css')

  assert.match(evidence, /export function filterActiveAttemptReports/)
  assert.match(evidence, /risk_level !== 'manual_control'/)
  assert.match(model, /filterActiveAttemptReports\(task,\s*reports\)/)
  assert.match(view, /data-testid="triage-primary-abort-btn"/)
  assert.match(css, /\.tp-meta-disclosure\s+summary::before/)
})
