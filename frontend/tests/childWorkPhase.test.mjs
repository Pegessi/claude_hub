/**
 * Live child-work phase → dock display state.
 *
 * A Chat can dispatch work with `claude-hub task run`; those Tasks now land in
 * the same dock the Hub subagents use. The dock must show the Task's real
 * phase, not just the coarse board column: `reviewing` (an AI reviewer is
 * judging) and `awaiting_acceptance` (the delivery is yours to accept) are both
 * `review` on the board, and mixing them up hides finished work behind a
 * "still reviewing" badge.
 */
import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(
  new URL('../src/features/chat/presentation/childWorkPhase.ts', import.meta.url),
  'utf8',
)
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
})
const { phaseToLegacyStatus, resolvePhaseApproval, resolvePhaseAttention } = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
)

test('every lifecycle phase maps to the board status its labels read', () => {
  const expected = {
    draft: 'todo',
    queued: 'queued',
    running: 'working',
    reviewing: 'review',
    awaiting_acceptance: 'review',
    needs_user: 'failed',
    orphaned: 'failed',
    done: 'done',
    failed: 'failed',
  }
  for (const [phase, status] of Object.entries(expected)) {
    assert.equal(phaseToLegacyStatus(phase), status, phase)
  }
  // Unknown/absent phase must not invent a status: the caller falls back to the
  // row's own status instead of guessing.
  assert.equal(phaseToLegacyStatus(null), null)
  assert.equal(phaseToLegacyStatus('something-new'), null)
})

test('only awaiting_acceptance counts as waiting for the person', () => {
  assert.equal(resolvePhaseApproval('awaiting_acceptance'), true)
  // A running AI review is not the person's turn, even though both are `review` on the board.
  assert.equal(resolvePhaseApproval('reviewing'), false)
  assert.equal(resolvePhaseApproval('running'), false)
  assert.equal(resolvePhaseApproval('done'), false)
  assert.equal(resolvePhaseApproval(null), false)
})

test('failure, question and vanished owner all need the person', () => {
  assert.deepEqual(
    ['failed', 'needs_user', 'orphaned'].map(resolvePhaseAttention),
    [true, true, true],
  )
  assert.deepEqual(
    ['running', 'queued', 'reviewing', 'awaiting_acceptance', 'done', null].map(
      resolvePhaseAttention,
    ),
    [false, false, false, false, false, false],
  )
})

test('awaiting_acceptance is never double-counted as attention', () => {
  const phase = 'awaiting_acceptance'
  assert.equal(resolvePhaseApproval(phase) && resolvePhaseAttention(phase), false)
})
