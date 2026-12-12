import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/utils/chatGoalPolicy.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 },
})
const policy = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)

const goal = status => ({ status })

test('only idle Hub protocol failures expose explicit completion without changing terminality', () => {
  const failed = {
    status: 'failed', execution_owner: 'hub_managed', dispatch_state: 'idle',
    status_message: 'assistant response omitted a valid trailing goal-status signal',
  }
  assert.equal(policy.canCompleteGoal(failed), true)
  assert.equal(policy.isGoalTerminal(failed.status), true)
  for (const patch of [
    { status: 'cancelled' }, { status: 'complete' }, { status_message: 'turn ended with status failed' },
    { execution_owner: 'provider_native' }, { dispatch_state: 'uncertain' },
    { current_turn_id: 'turn' }, { pending_step_id: 'step' }, { strict_review_in_progress: true },
  ]) assert.equal(policy.canCompleteGoal({ ...failed, ...patch }), false)
})

test('only an active Goal prevents switching into Plan mode', () => {
  assert.equal(policy.goalBlocksPlan(goal('active')), true)
  for (const state of ['paused', 'blocked', 'usageLimited', 'budgetLimited', 'complete', 'cancelled', 'failed']) {
    assert.equal(policy.goalBlocksPlan(goal(state)), false, state)
  }
  assert.match(policy.goalPlanLockReason(goal('active')), /Pause or finish/)
  assert.equal(policy.goalPlanLockReason(null), null)
})

test('unconfirmed cancellation prevents starting a competing turn or switching Plan', () => {
  assert.equal(policy.goalBlocksPlan({ status: 'cancelled', dispatch_state: 'uncertain' }), true)
  assert.equal(policy.goalBlocksPlan({ status: 'paused', dispatch_state: 'pending' }), true)
})

test('native pending stop retries interruption without clearing a completed Goal', () => {
  for (const status of ['active', 'paused', 'complete', 'cancelled', 'failed']) {
    assert.equal(policy.goalStopRetryAction({
      status, dispatch_state: 'uncertain', execution_owner: 'provider_native', provider_stop_pending: true,
    }), 'pause', status)
  }
})

test('legacy retry-stop routing is unchanged without native pending interruption', () => {
  for (const execution_owner of [undefined, 'hub_managed', 'provider_native']) {
    for (const status of ['complete', 'cancelled', 'failed']) {
      assert.equal(policy.goalStopRetryAction({ status, execution_owner, provider_stop_pending: false }), 'clear')
    }
    for (const status of ['active', 'paused', 'blocked', 'usageLimited', 'budgetLimited']) {
      assert.equal(policy.goalStopRetryAction({ status, execution_owner }), 'pause')
    }
  }
  assert.equal(policy.goalStopRetryAction({
    status: 'complete', execution_owner: 'hub_managed', provider_stop_pending: true,
  }), 'clear')
})


test('terminal and display states cover the public Goal contract', () => {
  assert.equal(policy.isGoalTerminal('complete'), true)
  assert.equal(policy.isGoalTerminal('cancelled'), true)
  assert.equal(policy.isGoalTerminal('failed'), true)
  assert.equal(policy.isGoalTerminal('paused'), false)
  assert.equal(policy.goalStatusLabel('paused'), 'Paused')
  for (const [status, label] of [['usageLimited', 'Usage limited'], ['budgetLimited', 'Budget limited']]) {
    assert.equal(policy.isGoalTerminal(status), false)
    assert.equal(policy.goalStatusLabel(status), label)
  }
})

test('goalSubagentDeliveryHoldReason mirrors backend gates without blocking non-review strict Goals', () => {
  assert.equal(policy.goalSubagentDeliveryHoldReason(null), null)

  // Non-review blocked reasons with strict_review=true never hold delivery.
  for (const blocked_reason of ['worker', 'needs_input', 'waiting_subagents', 'signal_recovery']) {
    assert.equal(
      policy.goalSubagentDeliveryHoldReason({
        status: 'blocked',
        blocked_reason,
        strict_review: true,
        strict_review_rounds: 0,
        dispatch_state: 'idle',
      }),
      null,
      blocked_reason,
    )
  }

  // Legacy snapshot (blocked_reason absent, strict_review=true, 0 review rounds):
  // matches a worker waiting on background sub-agents before review started.
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'blocked',
      strict_review: true,
      strict_review_rounds: 0,
      strict_review_max_rounds: 3,
      status_message: 'Waiting on 3 background sub-agents',
      dispatch_state: 'idle',
    }),
    null,
  )

  // Genuine strict review, branch push, plan approval and active review holds.
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'blocked',
      blocked_reason: 'strict_review',
      strict_review: true,
      dispatch_state: 'idle',
    }),
    "Waiting for the Goal's review decision",
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'blocked',
      blocked_reason: 'strict_review_push',
      strict_review: true,
      dispatch_state: 'idle',
    }),
    "Waiting for the Goal's branch push decision",
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'blocked',
      strict_review: true,
      status_message: 'Strict cross-review reached max rounds (3/3)',
      dispatch_state: 'idle',
    }),
    "Waiting for the Goal's review decision",
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'blocked',
      strict_review: true,
      status_message: 'Automatic branch push could not verify git push',
      dispatch_state: 'idle',
    }),
    "Waiting for the Goal's branch push decision",
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'blocked',
      blocked_reason: 'plan_approval',
      plan_first: true,
      dispatch_state: 'idle',
    }),
    'Waiting for Goal plan approval',
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'active',
      strict_review_in_progress: true,
      dispatch_state: 'idle',
    }),
    'Waiting for strict Goal review to finish',
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'active',
      resume_after_turn: true,
      dispatch_state: 'idle',
    }),
    "Waiting for the Goal's continuation turn",
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'paused',
      dispatch_state: 'idle',
      plan_first: true,
      plan_pending: true,
    }),
    null,
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'paused',
      dispatch_state: 'uncertain',
    }),
    'Waiting for the Goal stop to confirm',
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'blocked',
      execution_owner: 'provider_native',
      dispatch_state: 'idle',
    }),
    'Waiting for the provider Goal to release ownership',
  )
  assert.equal(
    policy.goalSubagentDeliveryHoldReason({
      status: 'paused',
      execution_owner: 'provider_native',
      dispatch_state: 'idle',
    }),
    null,
  )
})
