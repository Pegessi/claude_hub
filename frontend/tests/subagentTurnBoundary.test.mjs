import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import { loadChatFeature, loadChatUtility } from './chatPresentationTestHarness.mjs'

const { groupEventsIntoTurns, IncrementalTimelineReducer } = await loadChatUtility('agentStreamTimeline')
const { nativeSubagentRows } = await loadChatFeature('presentation/nativeSubagentRows')
const { createSubthreadThinkingPresenter } = await loadChatUtility('thinkingPresentation')
const fixture = JSON.parse(await readFile(new URL('./fixtures/maso-subagent-lifecycle-replay.json', import.meta.url)))

function event(sequence, type, payload = {}, turnId = 'first') {
  return {
    stream_sequence: sequence, type, payload, turn_id: turnId,
    agent_type: 'maso', session_id: 'fixture', tab_id: 'fixture',
    created_at: '2026-11-18T00:00:00Z', redacted: false,
  }
}

function lifecycle(sequence, status = 'active', thread = 'child', turnId = 'first') {
  return event(sequence, 'status', {
    subagent_thread: thread, subagent_status: status,
    provider_status: 'subagent_lifecycle', text: `Sub-agent ${status}`,
  }, turnId)
}

const storedEvents = fixture.events.map(row => {
  const payload = row.thread
    ? { subagent_thread: row.thread, text: 'Child activity' } : {}
  if (row.type === 'status') Object.assign(payload, {
    provider_status: 'subagent_lifecycle', subagent_status: row.status,
  })
  if (row.type === 'turn_completed') payload.status = row.status
  return event(row.sequence, row.type, payload, row.turn)
})
const threads = turns => turns.flatMap(turn =>
  turn.parts.flatMap(part => part.kind === 'subagents' ? part.threads : []))
const running = turns => nativeSubagentRows(turns).filter(row => row.state === 'running').map(row => row.threadId)

test('stored 4492-event history projection has no running children after completed turns', () => {
  assert.equal(fixture.sourceEventCount, 4492)
  const turns = groupEventsIntoTurns(storedEvents)
  assert.ok(turns.every(turn => turn.completed))
  assert.deepEqual(running(turns), [], 'completed stored history must not leave running dock rows')
  assert.deepEqual(threads(turns).filter(child => child.lifecycleStatus === 'active'), [],
    'inline/header child lifecycle must also be terminal')
  for (const name of ['perf_collector-33e1', 'monitoring_collector-637a',
    'model_semantics_verifier-c3ae', 'toolkit_agent_auditor-ad3a']) {
    assert.ok(threads(turns).some(child => child.threadId === name))
  }
})

test('stored history prefix retains genuinely active children until their turn completes', () => {
  const prefix = storedEvents.filter(row => row.stream_sequence <= 232)
  assert.deepEqual(running(groupEventsIntoTurns(prefix)).sort(), [
    'model_semantics_verifier-c3ae', 'monitoring_collector-637a', 'perf_collector-33e1',
  ])
  const reducer = new IncrementalTimelineReducer()
  const memo = new Map()
  nativeSubagentRows(reducer.reduce(prefix), memo)
  const closed = reducer.reduce(storedEvents.filter(row => row.stream_sequence <= 281))
  assert.deepEqual(nativeSubagentRows(closed, memo).filter(row => row.state === 'running'), [])
})

test('new turn closes old children without needing a terminal event; late replay cannot reopen them', () => {
  for (const turnId of ['first', null]) {
    const events = [
      event(1, 'turn_started', {}, turnId),
      lifecycle(2, 'active', 'old', turnId),
    ]
    const reducer = new IncrementalTimelineReducer()
    const first = reducer.reduce(events)[0]
    const old = threads([first])[0]
    const revision = first.renderRevision
    events.push(event(3, 'turn_started', {}, turnId === null ? null : 'second'))
    assert.deepEqual(running(reducer.reduce(events)), [])
    assert.equal(old.lifecycleStatus, 'cancelled')
    assert.ok(first.renderRevision > revision)
    if (turnId !== null) {
      events.push(lifecycle(4, 'active', 'old', turnId))
      events.push(event(5, 'thinking_delta', { subagent_thread: 'old', text: 'late' }, turnId))
      events.push(lifecycle(6, 'active', 'new', 'second'))
      assert.deepEqual(running(reducer.reduce(events)), ['new'])
    }
  }
})

test('completion invalidates dock/thinking memos and settles child tools without overwriting terminal outcomes', () => {
  for (const [parentStatus, expected] of [
    ['completed', 'completed'], ['failed', 'failed'], ['cancelled', 'cancelled'], ['interrupted', 'cancelled'],
  ]) {
    const events = [
      event(1, 'turn_started'),
      lifecycle(2),
      lifecycle(3, 'failed', 'failed-child'),
      lifecycle(4, 'completed', 'done-child'),
      event(5, 'thinking_delta', { subagent_thread: 'child', text: 'still thinking' }),
      event(6, 'tool_call_started', { subagent_thread: 'child', tool_call_id: 'work', name: 'Read' }),
      event(7, 'thinking_delta', { subagent_thread: 'child', text: 'more thinking' }),
    ]
    const reducer = new IncrementalTimelineReducer()
    const memo = new Map()
    const presenter = createSubthreadThinkingPresenter()
    let turns = reducer.reduce(events)
    const child = threads(turns)[0]
    const revision = child.renderRevision
    assert.equal(presenter(child).at(-1).state, 'active')
    assert.deepEqual(nativeSubagentRows(turns, memo).filter(row => row.state === 'running').map(row => row.threadId), ['child'])
    events.push(event(8, 'turn_completed', { status: parentStatus }))
    turns = reducer.reduce(events)
    assert.equal(child.lifecycleStatus, expected)
    assert.ok(child.renderRevision > revision)
    assert.equal(presenter(child).at(-1).state, expected === 'completed' ? 'done' : 'interrupted')
    assert.equal(child.parts.find(part => part.kind === 'tool_group').tools[0].status, expected)
    assert.deepEqual(nativeSubagentRows(turns, memo).filter(row => row.state === 'running'), [])
    assert.equal(threads(turns)[1].lifecycleStatus, 'failed')
    assert.equal(threads(turns)[2].lifecycleStatus, 'completed')
    events.push(lifecycle(9, 'active', 'failed-child'))
    events.push(event(10, 'text_delta', { subagent_thread: 'failed-child', text: 'late report' }))
    events.push(lifecycle(11, 'active', 'late-child'))
    turns = reducer.reduce(events)
    assert.equal(threads(turns)[1].lifecycleStatus, 'failed')
    assert.deepEqual(running(turns), [])
    assert.equal(threads(turns).at(-1).lifecycleStatus, expected)
  }
})

test('explicit child wake-up remains possible in the current unfinished turn', () => {
  const events = [event(1, 'turn_started'), lifecycle(2, 'completed'), lifecycle(3)]
  assert.deepEqual(running(groupEventsIntoTurns(events)), ['child'])
})

test('in-turn steer keeps active sub-agents and tools running across turns and syncs terminal outcomes', () => {
  const events = [
    event(1, 'turn_started', {}, 'turn-1'),
    event(2, 'tool_call_started', {
      tool_call_id: 'task-1',
      name: 'Task',
      args: {
        description: 'Run trial suite',
        tasks: [
          { subagent_name: 'trial_runner', subagent_type: 'GeneralPurpose', prompt: 'Execute A100 trial' },
          { subagent_name: 'log_watcher', subagent_type: 'Explorer', prompt: 'Watch trial logs' },
        ],
      },
    }, 'turn-1'),
    event(3, 'tool_call_completed', {
      tool_call_id: 'task-1',
      name: 'Task',
      status: 'completed',
      result: 'Spawned agents: trial_runner-9ba873d6, log_watcher-11223344',
    }, 'turn-1'),
    lifecycle(4, 'active', 'trial_runner-9ba873d6', 'turn-1'),
    lifecycle(5, 'active', 'log_watcher-11223344', 'turn-1'),
    event(6, 'tool_call_started', {
      tool_call_id: 'parent-bash-1',
      name: 'Bash',
      args: { command: 'nvidia-smi' },
    }, 'turn-1'),
    // User steers turn-1 in-place: turn-1 completes with status='cancelled', steered=true, and turn-2 starts.
    event(7, 'turn_completed', { status: 'cancelled', steered: true }, 'turn-1'),
    event(8, 'turn_started', { summary: 'Check progress without killing sub-agents' }, 'turn-2'),
  ]

  const reducer = new IncrementalTimelineReducer()
  const memo = new Map()
  let turns = reducer.reduce(events)
  assert.equal(turns.length, 2)
  assert.equal(turns[0].steered, true)

  // Both sub-agents and the in-flight tool in turn-1 must remain active/running while turn-2 is in flight.
  assert.deepEqual(running(turns), ['log_watcher-11223344', 'trial_runner-9ba873d6'])
  const parentTool = turns[0].tools.find(t => t.callId === 'parent-bash-1')
  assert.equal(parentTool?.status, 'running')

  let dockRows = nativeSubagentRows(turns, memo)
  assert.equal(dockRows.length, 2)
  assert.deepEqual(
    dockRows.filter(row => row.state === 'running').map(row => row.threadId),
    ['log_watcher-11223344', 'trial_runner-9ba873d6'],
  )

  // trial_runner-9ba873d6 emits activity and completes during turn-2.
  const turn1RevBefore = turns[0].renderRevision
  events.push(
    event(9, 'text_delta', {
      subagent_thread: 'trial_runner-9ba873d6',
      text: 'Trial completed with 99.4% accuracy.',
    }, 'turn-2'),
    lifecycle(10, 'completed', 'trial_runner-9ba873d6', 'turn-2'),
  )
  turns = reducer.reduce(events)
  assert.ok(turns[0].renderRevision > turn1RevBefore, 'turn-1 renderRevision bumps when child finishes in turn-2')
  const turn1Runner = threads([turns[0]]).find(t => t.threadId === 'trial_runner-9ba873d6')
  const turn2Runner = threads([turns[1]]).find(t => t.threadId === 'trial_runner-9ba873d6')
  assert.equal(turn1Runner?.lifecycleStatus, 'completed')
  assert.equal(turn2Runner?.lifecycleStatus, 'completed')
  // log_watcher-11223344 is still running in turn-1 even though it emitted no events in turn-2 yet.
  assert.deepEqual(running(turns), ['log_watcher-11223344'])

  dockRows = nativeSubagentRows(turns, memo)
  const runnerRow = dockRows.find(row => row.threadId === 'trial_runner-9ba873d6')
  assert.equal(runnerRow?.state, 'completed')
  assert.equal(runnerRow?.summary, 'Trial completed with 99.4% accuracy.')

  // Explicit user Stop on turn-2 (cancelled without steered=true) converges log_watcher-11223344 to cancelled
  // without overwriting trial_runner-9ba873d6's completed status.
  events.push(event(11, 'turn_completed', { status: 'cancelled' }, 'turn-2'))
  turns = reducer.reduce(events)
  assert.deepEqual(running(turns), [])
  const turn1Watcher = threads([turns[0]]).find(t => t.threadId === 'log_watcher-11223344')
  assert.equal(turn1Watcher?.lifecycleStatus, 'cancelled')
  assert.equal(turn1Runner?.lifecycleStatus, 'completed')
  assert.equal(parentTool?.status, 'cancelled')

  dockRows = nativeSubagentRows(turns, memo)
  assert.equal(dockRows.find(row => row.threadId === 'log_watcher-11223344')?.state, 'cancelled')
  assert.equal(dockRows.find(row => row.threadId === 'trial_runner-9ba873d6')?.state, 'completed')
})

test('sub-agent approval cards render on the turn and resolve across steered turns', () => {
  const events = [
    event(1, 'turn_started', {}, 'turn-1'),
    lifecycle(2, 'active', 'worker-1', 'turn-1'),
    event(3, 'approval_required', {
      subagent_thread: 'worker-1',
      tool_call_id: 'call-confirm-1',
      kind: 'ask_question',
      title: 'MASO tool confirmation',
      questions: [
        {
          id: 'maso-confirm:call-confirm-1',
          prompt: 'Allow Bash?',
          options: [
            { id: 'Approve', label: 'Approve' },
            { id: 'Reject', label: 'Reject' },
          ],
          allow_multiple: false,
        },
      ],
    }, 'turn-1'),
    event(4, 'turn_completed', { status: 'cancelled', steered: true }, 'turn-1'),
    event(5, 'turn_started', { summary: 'Steered follow-up' }, 'turn-2'),
  ]
  const reducer = new IncrementalTimelineReducer()
  let turns = reducer.reduce(events)
  assert.equal(turns[0].approvals.length, 1)
  assert.equal(turns[0].approvals[0].callId, 'call-confirm-1')
  assert.equal(turns[0].approvals[0].resolved, false)

  // Resolution arriving stamped with turn-2 still resolves the card on steered turn-1.
  events.push(
    event(6, 'approval_resolved', {
      subagent_thread: 'worker-1',
      tool_call_id: 'call-confirm-1',
    }, 'turn-2'),
  )
  turns = reducer.reduce(events)
  assert.equal(turns[0].approvals[0].resolved, true)
})

test('multi-steer Goal chain preserves 3 running MASO sub-agents without Stopped marker until final settlement', async () => {
  const { goalTurnCompletionReflected, goalObservationVersion } = await loadChatUtility('chatGoalObservation')
  const events = [
    event(1, 'turn_started', { summary: 'Continue active Goal' }, 'goal-turn-1'),
    event(2, 'tool_call_started', {
      tool_call_id: 'task-3-teams',
      name: 'Task',
      args: {
        description: 'Launch 3 benchmark teams',
        tasks: [
          { subagent_name: 'bench_alpha_team', subagent_type: 'GeneralPurpose', prompt: 'Run alpha benchmark' },
          { subagent_name: 'bench_beta_team', subagent_type: 'GeneralPurpose', prompt: 'Run beta profiling' },
          { subagent_name: 'bench_gamma_team', subagent_type: 'GeneralPurpose', prompt: 'Run gamma metrics' },
        ],
      },
    }, 'goal-turn-1'),
    event(3, 'tool_call_completed', {
      tool_call_id: 'task-3-teams',
      name: 'Task',
      status: 'completed',
      result: 'Spawned agents: bench_alpha_team-1001, bench_beta_team-2002, bench_gamma_team-3003',
    }, 'goal-turn-1'),
    lifecycle(4, 'active', 'bench_alpha_team-1001', 'goal-turn-1'),
    lifecycle(5, 'active', 'bench_beta_team-2002', 'goal-turn-1'),
    lifecycle(6, 'active', 'bench_gamma_team-3003', 'goal-turn-1'),
    event(7, 'text_delta', { text: 'Dispatched all 3 teams and waiting for their reports.' }, 'goal-turn-1'),
    // Steer 1 while root is IDLE waiting on the 3 sub-agents:
    event(8, 'turn_completed', { status: 'cancelled', steered: true }, 'goal-turn-1'),
    event(9, 'turn_started', { summary: 'Has beta team finished yet?' }, 'goal-turn-2'),
    event(10, 'text_delta', { subagent_thread: 'bench_beta_team-2002', text: 'Collecting profiling counters' }, 'goal-turn-2'),
    // Steer 2 while the 3 sub-agents are still running:
    event(11, 'turn_completed', { status: 'cancelled', steered: true }, 'goal-turn-2'),
    event(12, 'turn_started', { summary: 'Also check gamma utilization' }, 'goal-turn-3'),
  ]

  const reducer = new IncrementalTimelineReducer()
  const memo = new Map()
  let turns = reducer.reduce(events)
  assert.equal(turns.length, 3)
  assert.equal(turns[0].steered, true)
  assert.equal(turns[1].steered, true)
  assert.equal(turns[2].completed, false)

  // All 3 sub-agents must remain running across both steered turns.
  assert.deepEqual(running(turns).sort(), [
    'bench_alpha_team-1001',
    'bench_beta_team-2002',
    'bench_gamma_team-3003',
  ])

  const baselineGoal = {
    id: 'goal-1',
    updated_at: '2026-12-08T00:00:00Z',
    status: 'active',
    turns_completed: 0,
    current_turn_id: 'goal-turn-1',
    completed_turn_ids: [],
    execution_owner: 'hub_managed',
  }
  const baselineVersion = goalObservationVersion(baselineGoal)
  const steeredGoal = {
    ...baselineGoal,
    updated_at: '2026-12-08T00:01:00Z',
    current_turn_id: 'goal-turn-2',
  }
  assert.equal(goalTurnCompletionReflected(steeredGoal, 'goal-turn-1', baselineVersion), true)

  // All 3 sub-agents finish and goal-turn-3 completes.
  events.push(
    lifecycle(13, 'completed', 'bench_alpha_team-1001', 'goal-turn-3'),
    lifecycle(14, 'completed', 'bench_beta_team-2002', 'goal-turn-3'),
    lifecycle(15, 'completed', 'bench_gamma_team-3003', 'goal-turn-3'),
    event(16, 'turn_completed', { status: 'completed' }, 'goal-turn-3'),
  )
  turns = reducer.reduce(events)
  assert.deepEqual(running(turns), [])
  const finalRows = nativeSubagentRows(turns, memo)
  assert.equal(finalRows.length, 3)
  assert.ok(finalRows.every(row => row.state === 'completed'))
})

test('Claude Agent native sub-agent across in-place steered turns converges lifecycle and launchTool on completion', () => {
  const claudeEvent = (sequence, type, payload = {}, turnId = 'claude-turn-1') => ({
    stream_sequence: sequence,
    type,
    payload,
    turn_id: turnId,
    agent_type: 'claude',
    session_id: 'claude-sess',
    tab_id: 'claude-tab',
    created_at: '2026-12-08T00:00:00Z',
    redacted: false,
  })

  const events = [
    claudeEvent(1, 'turn_started', { summary: 'Audit providers' }, 'claude-turn-1'),
    claudeEvent(2, 'tool_call_started', {
      tool_call_id: 'toolu_agent_1',
      name: 'Agent',
      args: {
        description: 'Inspect backend routes',
        prompt: 'Check goal_runs.py and dispatch.py',
        subagent_type: 'Explore',
      },
    }, 'claude-turn-1'),
    claudeEvent(3, 'text_delta', {
      subagent_thread: 'toolu_agent_1',
      text: 'Scanning backend/claude_hub/api...',
    }, 'claude-turn-1'),
    // User steers Claude in-place while Agent sub-agent is still running.
    claudeEvent(4, 'turn_completed', { status: 'cancelled', steered: true }, 'claude-turn-1'),
    claudeEvent(5, 'turn_started', { summary: 'Also check native.py' }, 'claude-turn-2'),
    // Child continues streaming in claude-turn-2.
    claudeEvent(6, 'text_delta', {
      subagent_thread: 'toolu_agent_1',
      text: 'Found NativeGoalCoordinator.mutate.',
    }, 'claude-turn-2'),
  ]

  const reducer = new IncrementalTimelineReducer()
  const memo = new Map()
  let turns = reducer.reduce(events)
  assert.deepEqual(running(turns), ['toolu_agent_1'])

  // Backend watchdog attributes tool_call_completed for toolu_agent_1 back to claude-turn-1
  // while claude-turn-2 is still running. Both turns' subthread entries must converge to completed!
  events.push(
    claudeEvent(7, 'tool_call_completed', {
      tool_call_id: 'toolu_agent_1',
      name: 'Agent',
      status: 'completed',
      result: 'Audit complete.',
    }, 'claude-turn-1'),
  )
  turns = reducer.reduce(events)
  assert.deepEqual(running(turns), [], 'completed Claude Agent must not stay running in steered turn-2')
  const rows = nativeSubagentRows(turns, memo)
  assert.equal(rows.length, 1)
  assert.equal(rows[0].state, 'completed')
  assert.equal(rows[0].agentType, 'Claude sub-agent')
  assert.equal(rows[0].name, 'Explore')
})

test('Cursor ACP and standalone sub-agent cards settle to cancelled when non-steered turn is cancelled', () => {
  const cursorEvent = (sequence, type, payload = {}, turnId = 'cursor-turn-1') => ({
    stream_sequence: sequence,
    type,
    payload,
    turn_id: turnId,
    agent_type: 'cursor',
    session_id: 'cursor-sess',
    tab_id: 'cursor-tab',
    created_at: '2026-12-08T00:00:00Z',
    redacted: false,
  })

  const events = [
    cursorEvent(1, 'turn_started', { summary: 'Run two Cursor sub-agents' }, 'cursor-turn-1'),
    // First sub-agent has both Task tool and ACP subagent_spawned.
    cursorEvent(2, 'status', {
      provider_status: 'subagent_lifecycle',
      subagent_status: 'active',
      subagent_thread: 'acp-child-1',
      tool_call_id: 'call-task-1',
      subagent_name: 'explore',
      text: 'Sub-agent explore started',
    }, 'cursor-turn-1'),
    cursorEvent(3, 'tool_call_started', {
      tool_call_id: 'call-task-1',
      name: 'Task',
      args: {
        prompt: 'Explore frontend',
        subagentType: 'explore',
        receiverThreadIds: ['acp-child-1'],
      },
    }, 'cursor-turn-1'),
    // Second sub-agent only emitted tool_call_started before session/cancel hit.
    cursorEvent(4, 'tool_call_started', {
      tool_call_id: 'call-task-2',
      name: 'Task',
      args: {
        prompt: 'Explore backend',
        subagentType: 'generalPurpose',
      },
    }, 'cursor-turn-1'),
    // Steer on Cursor cancels cursor-turn-1 (steered is false) and starts cursor-turn-2.
    cursorEvent(5, 'turn_completed', { status: 'cancelled' }, 'cursor-turn-1'),
    cursorEvent(6, 'turn_started', { summary: 'Steered Cursor turn' }, 'cursor-turn-2'),
  ]

  const reducer = new IncrementalTimelineReducer()
  const memo = new Map()
  const turns = reducer.reduce(events)
  assert.deepEqual(running(turns), [], 'cancelled Cursor turn must leave zero running sub-agents')
  const rows = nativeSubagentRows(turns, memo)
  assert.equal(rows.length, 2)
  assert.ok(rows.every(row => row.state === 'cancelled'), 'both ACP and standalone Task cards must settle to cancelled')
})

