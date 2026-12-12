import assert from 'node:assert/strict'
import test from 'node:test'
import { readFile } from 'node:fs/promises'
import { setImmediate } from 'node:timers/promises'
import { createSidebarLoader, makeRenderer } from './chatSidebarTestHarness.mjs'
import { loadChatFeature, loadChatUtility } from './chatPresentationTestHarness.mjs'

const { groupEventsIntoTurns } = await loadChatUtility('agentStreamTimeline')
const { messageSourceLabel, isSubagentDeliveryTurn, subagentDeliveryHeading, subagentDeliveryBody, subagentResultsFromMetadata } = await loadChatFeature('timeline/eventValues')
const { pendingMessageReceipts, messageInboxReadError, deliveryPresentation, canDismissReceipt, canRetryReceipt } = await loadChatFeature('presentation/chatMessageInbox')
const { default: Inbox } = await createSidebarLoader()('features/chat/components/ChatMessageInbox.vue')
const event = metadata => ({ stream_sequence: 1, session_id: 's', tab_id: 't', agent_type: 'codex',
  type: 'turn_started', payload: { summary: 'hello', metadata }, created_at: '2026-10-20T00:00:00Z',
  run_epoch: 1, turn_id: 'turn', message_id: null, call_id: null })

test('hub origin replays with server actor and unverified source hint, without Feishu identity', () => {
  const first = event({ origin: 'hub_message', hub_message: { message_id: 'inbox-1', actor: 'local CLI', source_tab_id: 'source' } })
  const [turn] = groupEventsIntoTurns([first, { ...first, stream_sequence: 2 }])
  assert.equal(turn.origin, 'hub_message')
  assert.deepEqual(turn.hubMessage, { messageId: 'inbox-1', actor: 'local CLI', sourceTabId: 'source', subagentResults: [] })
  assert.equal(turn.feishu, null)
  assert.equal(messageSourceLabel(turn), 'Hub message · local CLI')
})

test('malformed source hints never become identity; missing legacy origin remains unknown', () => {
  for (const source of [42, {}, []]) {
    const [turn] = groupEventsIntoTurns([event({ origin: 'hub_message', hub_message: { message_id: 'id', actor: 'local CLI', source_tab_id: source } })])
    assert.equal(turn.hubMessage.sourceTabId, null)
  }
  const [invalid] = groupEventsIntoTurns([event({ origin: 'hub_message', hub_message: { message_id: 2, actor: [] } })])
  assert.equal(invalid.hubMessage, null)
  assert.equal(messageSourceLabel(invalid), 'Hub message')
  const [legacy] = groupEventsIntoTurns([event({})])
  assert.equal(legacy.origin, 'unknown')
  assert.equal(legacy.hubMessage, null)
})

test('pending receipt list excludes submitted and terminal turns and bounds malformed input', () => {
  const messages = ['queued', 'waiting', 'dispatching', 'uncertain', 'accepted', 'completed', 'cancelled', 'failed']
    .map(state => ({ message_id: state, state, waiting_reason: 'busy' }))
  assert.deepEqual(pendingMessageReceipts({ messages }).map(row => row.state), ['queued', 'waiting', 'dispatching', 'uncertain'])
  assert.deepEqual(pendingMessageReceipts({ messages: [null, {}, { state: 'queued', message_id: 42 }] }), [])
  assert.equal(pendingMessageReceipts({ messages: Array(200).fill(messages[0]) }).length, 100)
})

test('invalid inbox envelopes fail instead of replacing receipts with an empty list', () => {
  for (const value of [null, [], {}, { messages: null }, { messages: {} }, { messages: 'unavailable' }]) {
    assert.throws(() => pendingMessageReceipts(value), /Invalid message inbox response/)
  }
  assert.deepEqual(pendingMessageReceipts({ messages: [] }), [])
})

test('message status errors distinguish timeout, network, authentication and HTTP failures', () => {
  assert.match(messageInboxReadError(undefined, true), /timed out after 10 seconds/)
  assert.match(messageInboxReadError(200, true), /timed out/)
  assert.match(messageInboxReadError(undefined, false), /network connection/)
  assert.match(messageInboxReadError(401, false), /Sign-in.*HTTP 401/)
  assert.match(messageInboxReadError(403, false), /Access was denied.*HTTP 403/)
  for (const status of [404, 429, 500, 502, 503]) {
    assert.match(messageInboxReadError(status, false), new RegExp(`HTTP ${status}`))
  }
  assert.match(messageInboxReadError(200, false), /unreadable.*response/)
})

test('manual inbox retry issues its own GET without advancing the automatic poll timer', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const calls = []
  const retryEvents = []
  const recoveredEvents = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push({ url, method: options.method ?? 'GET' })
    return calls.length <= 2
      ? new Response('{}', { status: 503 })
      : new Response(JSON.stringify({ messages: [{ message_id: 'fresh', state: 'waiting' }] }))
  })
  const root = { children: [] }
  const app = makeRenderer().createApp(Inbox, {
    tabId: 'tab-1',
    onRetry: () => retryEvents.push('retry'),
    onRecovered: () => recoveredEvents.push('recovered'),
  })
  app.mount(root)
  t.after(() => app.unmount())
  await setImmediate()
  const nodes = node => [node, ...(node.children ?? []).flatMap(nodes)]
  assert.equal(calls.length, 1)
  const retryButton = () => nodes(root).find(node => node.attributes?.['data-testid'] === 'inbox-retry')
  assert.equal(retryButton(), undefined, 'single transient error with empty receipts suppresses noisy banner')

  // Second consecutive failure surfaces the error banner and Retry status button.
  t.mock.timers.tick(3000)
  await setImmediate()
  const button = retryButton()
  assert.ok(button, 'consecutive failed status reads offer the retry control')
  assert.equal(calls.length, 2)
  button.attributes.onClick()
  await setImmediate()
  assert.equal(calls.length, 3, 'retry must fetch even when automatic timers never advance')
  assert.deepEqual(calls, Array(3).fill({ url: '/api/workspaces/tabs/tab-1/messages', method: 'GET' }))
  assert.deepEqual(retryEvents, ['retry'])
  assert.deepEqual(recoveredEvents, ['recovered'])
  assert.ok(nodes(root).some(node => node.text?.includes('fresh')))
  assert.equal(retryButton(), undefined)
})

test('inbox stops 3s polling on 401/403 and pauses while deactivated', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const calls = []
  let status = 401
  t.mock.method(globalThis, 'fetch', async url => {
    calls.push(url)
    return status === 200
      ? new Response(JSON.stringify({ messages: [] }))
      : new Response('{}', { status })
  })
  const root = { children: [] }
  const app = makeRenderer().createApp(Inbox, { tabId: 'tab-auth' })
  app.mount(root)
  t.after(() => app.unmount())
  await setImmediate()
  const nodes = node => [node, ...(node.children ?? []).flatMap(nodes)]
  assert.equal(calls.length, 1)
  assert.ok(nodes(root).some(node => node.text?.includes('HTTP 401')), '401 surfaces immediately even with empty receipts')

  t.mock.timers.tick(15000)
  await setImmediate()
  assert.equal(calls.length, 1, '401/403 must stop automatic 3s polling')

  // Mounting with active=false does not start polling while deactivated.
  const inactiveRoot = { children: [] }
  const inactiveApp = makeRenderer().createApp(Inbox, { tabId: 'tab-inactive', active: false })
  inactiveApp.mount(inactiveRoot)
  t.after(() => inactiveApp.unmount())
  await setImmediate()
  t.mock.timers.tick(6000)
  await setImmediate()
  assert.equal(calls.filter(url => url.includes('tab-inactive')).length, 0)
})

test('repeated malformed successful inbox responses surface an error and recover explicitly', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  let valid = false
  let recovered = 0
  t.mock.method(globalThis, 'fetch', async () => {
    calls += 1
    return Response.json(valid ? { messages: [] } : {})
  })
  const root = { children: [] }
  const nodes = node => [node, ...(node.children ?? []).flatMap(nodes)]
  const app = makeRenderer().createApp(Inbox, { tabId: 'malformed', onRecovered: () => { recovered += 1 } })
  app.mount(root)
  t.after(() => app.unmount())
  await setImmediate()
  const retryButton = () => nodes(root).find(node => node.attributes?.['data-testid'] === 'inbox-retry')
  assert.equal(retryButton(), undefined)
  for (let i = 0; i < 3; i += 1) {
    t.mock.timers.tick(3000)
    await setImmediate()
    assert.ok(nodes(root).some(node => node.text?.includes('unreadable')), 'repeated invalid envelopes must not reset the failure streak')
  }
  assert.equal(calls, 4)
  assert.equal(recovered, 0)
  valid = true
  retryButton().attributes.onClick()
  await setImmediate()
  assert.equal(recovered, 1)
  assert.equal(retryButton(), undefined)
})

test('user bubble separates Hub badge from Feishu avatar and inbox lifecycle clears polling', async () => {
  const bubble = await readFile(new URL('../src/features/chat/components/ChatUserMessage.vue', import.meta.url), 'utf8')
  assert.match(bubble, /turn.origin === 'feishu' \|\| turn.origin === 'hub_message'/)
  assert.match(bubble, /<FeishuIdentityMark\s+v-if="turn.origin === 'feishu'"/)
  const inbox = await readFile(new URL('../src/features/chat/components/ChatMessageInbox.vue', import.meta.url), 'utf8')
  assert.match(inbox, /onDeactivated\(stop\)/)
  assert.match(inbox, /onUnmounted\(stop\)/)
  assert.match(inbox, /identity !== generation/)
})

test('receipt labels are trimmed and legacy receipts retain a null label', () => {
  const rows = pendingMessageReceipts({ messages: [
    { message_id: 'a', state: 'queued', label: '  Sub-agent result: analyze parser  ' },
    { message_id: 'b', state: 'waiting' },
    { message_id: 'c', state: 'waiting', label: '  ' },
  ] })
  assert.deepEqual(rows.map(row => row.label), ['Sub-agent result: analyze parser', null, null])
})

test('background child results parse into a fused card, not a fake user bubble', () => {
  const metadata = {
    origin: 'hub_message',
    hub_message: {
      message_id: 'hub-42',
      actor: 'Sub-agent: reviewer',
      subagent_id: 'sa-1',
      subagent_results: [{
        subagent_id: 'sa-1',
        subagent_name: 'reviewer',
        subagent_turn_id: 'turn-1',
        status: 'completed',
        provider: 'codex',
        model: 'gpt-5',
        summary: 'Found two edge cases',
      }],
    },
  }
  const [turn] = groupEventsIntoTurns([event(metadata)])
  assert.equal(turn.origin, 'hub_message')
  assert.deepEqual(turn.hubMessage.subagentResults, [{
    subagentId: 'sa-1', subagentName: 'reviewer', turnId: 'turn-1',
    status: 'completed', provider: 'codex', model: 'gpt-5', summary: 'Found two edge cases',
  }])
  assert.equal(isSubagentDeliveryTurn(turn), true)
  assert.equal(subagentDeliveryHeading(turn), 'reviewer')

  const [plain] = groupEventsIntoTurns([event({ origin: 'hub_message', hub_message: { message_id: 'm', actor: 'local CLI' } })])
  assert.equal(isSubagentDeliveryTurn(plain), false, 'an ordinary Hub message keeps the bubble')
  assert.deepEqual(plain.hubMessage.subagentResults, [])

  const multi = subagentResultsFromMetadata([
    { subagent_id: 'sa-1', subagent_name: 'reviewer' },
    { subagent_id: 'sa-2', subagent_name: 'builder' },
    { subagent_name: 42 },
  ])
  assert.deepEqual(multi.map(item => item.subagentName), ['reviewer', 'builder'])
})

test('a legacy child-only wakeup still fuses into a card', () => {
  const [turn] = groupEventsIntoTurns([event({ origin: 'hub_message', hub_message: {
    message_id: 'm-legacy', actor: 'Sub-agent: reviewer', subagent_id: 'sa-9', subagent_turn_id: 't-9',
  } })])
  assert.equal(isSubagentDeliveryTurn(turn), true)
  assert.equal(turn.hubMessage.subagentResults[0].subagentName, 'reviewer')
  assert.equal(turn.hubMessage.subagentResults[0].status, null)
})

test('expanded child result strips provider protocol scaffolding and keeps the answer', () => {
  const single = [
    '[Hub Sub-agent Result]',
    'Subagent: sa-1',
    'Name: reviewer',
    'Provider/model: codex/gpt-5',
    'Turn: turn-1',
    'Status: completed',
    '',
    'ANSWER: looks good',
    '',
    '[Parent Sub-agents Status]',
    'Still running (1): sa-2 (builder)',
    '',
    'Integrate this result and continue the task or reply to the user.',
  ].join('\n')
  assert.equal(subagentDeliveryBody(single), 'ANSWER: looks good')

  const batch = [
    '[Hub Sub-agent Results (2)]',
    '2 sub-agents finished while this Chat was busy or waiting:',
    '',
    '--- [1/2] sa-1 (reviewer) ---',
    'first answer',
    '',
    '--- [2/2] sa-2 (builder) ---',
    'second answer',
    '',
    'Integrate these sub-agent results and continue the task or reply to the user.',
  ].join('\n')
  assert.match(subagentDeliveryBody(batch), /--- \[1\/2\] sa-1 \(reviewer\) ---/)
  assert.doesNotMatch(subagentDeliveryBody(batch), /Hub Sub-agent Results|Integrate these/)

  const structuredSingle = [
    '[Hub Sub-agent Result]',
    'Subagent: sa-9',
    'Name: auditor',
    'Provider/model: codex/gpt-5.4',
    'Turn: turn-9',
    'Status: completed',
    '',
    'Conclusion: Found deadlock in messages.py.',
    'Artifacts / evidence:',
    '- backend/claude_hub/api/routes/agent_stream/messages.py',
    'Full output: claude-hub agent result sa-9 turn-9',
    '',
    'Treat this handoff as async evidence, integrate it on your own judgment, and continue the task or reply to the user. Fetch full output via `claude-hub agent result <id> <turn_id>` only when needed.',
  ].join('\n')
  assert.equal(
    subagentDeliveryBody(structuredSingle),
    [
      'Conclusion: Found deadlock in messages.py.',
      'Artifacts / evidence:',
      '- backend/claude_hub/api/routes/agent_stream/messages.py',
      'Full output: claude-hub agent result sa-9 turn-9',
    ].join('\n'),
  )

  const structuredBatch = [
    '[Hub Sub-agent Results (2)]',
    '2 sub-agents finished — consolidated handoff:',
    '',
    '--- [1/2] sa-1 (worker-1) | completed | codex/gpt-5.4 | turn t-1 ---',
    'Conclusion: First done.',
    'Full output: claude-hub agent result sa-1 t-1',
    '',
    '--- [2/2] sa-2 (worker-2) | timeout | codex/gpt-5.4 | turn t-2 ---',
    'Error: Timed out after 120s',
    'Full output: claude-hub agent result sa-2 t-2',
    '',
    'Treat these handoffs as async evidence, integrate them on your own judgment, and continue the task or reply to the user. Fetch full output via `claude-hub agent result <id> <turn_id>` only when needed.',
  ].join('\n')
  const renderedBatch = subagentDeliveryBody(structuredBatch)
  assert.match(renderedBatch, /--- \[1\/2\] sa-1 \(worker-1\)/)
  assert.match(renderedBatch, /Error: Timed out after 120s/)
  assert.doesNotMatch(renderedBatch, /consolidated handoff|Treat these handoffs/)
})

test('pending delivery wording distinguishes live injection from a turn-end handoff', () => {
  const base = { message_id: 'm1', label: null, waiting_reason: null, kind: 'subagent_result',
    subagent_id: 'sa-1', subagent_name: 'reviewer' }
  assert.deepEqual(deliveryPresentation({ ...base, state: 'dispatching' }),
    { title: 'reviewer', status: 'Delivering to active turn…', tone: 'active' })
  assert.deepEqual(deliveryPresentation({ ...base, state: 'waiting', waiting_reason: 'Waiting for the current Chat turn' }),
    { title: 'reviewer', status: 'Ready · delivers after current step', tone: 'ready' })
  assert.equal(deliveryPresentation({ ...base, state: 'waiting', waiting_reason: 'Waiting for the question answer' }).status,
    'Ready · delivers after the open question')
  assert.equal(deliveryPresentation({ ...base, state: 'uncertain' }).tone, 'warning')
  assert.equal(deliveryPresentation({ ...base, state: 'queued', subagent_name: null }).title, 'Hub message m1')
})

test('inbox renders a titled sub-agent pill instead of a raw queued list row', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  t.mock.method(globalThis, 'fetch', async () => Response.json({ messages: [{
    message_id: 'm1', state: 'waiting', kind: 'subagent_result',
    subagent_id: 'sa-1', subagent_name: 'reviewer',
    waiting_reason: 'Waiting for the current Chat turn',
  }] }))
  const root = { children: [] }
  const app = makeRenderer().createApp(Inbox, { tabId: 'tab-pill' })
  app.mount(root)
  t.after(() => app.unmount())
  await setImmediate()
  const nodes = node => [node, ...(node.children ?? []).flatMap(nodes)]
  const pill = nodes(root).find(node => node.attributes?.['data-testid'] === 'inbox-subagent-pill')
  assert.ok(pill, 'a background result renders as a pill')
  assert.equal(pill.attributes['data-receipt-kind'], 'subagent_result')
  assert.ok(nodes(pill).some(node => node.text === 'reviewer'), 'the pill is titled by the child name')
  assert.ok(nodes(pill).some(node => node.text === 'Ready · delivers after current step'))
  assert.equal(nodes(root).some(node => node.text === 'queued'), false, 'no raw queue-state word')
  const main = nodes(pill).find(node => node.tag === 'button')
  main.attributes.onClick()
  await setImmediate()
  assert.ok(nodes(pill).some(node => node.attributes?.['data-testid'] === 'inbox-receipt-detail'))
})

test('ChatTurn renders the fused card and keeps hub bubbles for ordinary messages', async () => {
  const turn = await readFile(new URL('../src/features/chat/components/ChatTurn.vue', import.meta.url), 'utf8')
  assert.match(turn, /<ChatSubagentDeliveryCard\s+v-if="isSubagentDeliveryTurn\(turn\)"/)
  assert.match(turn, /<ChatUserMessage\s+v-else-if=/)
  const card = await readFile(new URL('../src/features/chat/components/ChatSubagentDeliveryCard.vue', import.meta.url), 'utf8')
  assert.match(card, /data-testid="subagent-delivery-card"/)
  assert.match(card, /subagentDeliveryBody\(props.turn.userText\)/)
})

test('receipt actions follow the pending delivery state', () => {
  const receipt = state => ({ message_id: `m-${state}`, state, waiting_reason: null, kind: 'message' })
  for (const state of ['queued', 'waiting', 'uncertain']) {
    assert.equal(canDismissReceipt(receipt(state)), true, `${state} cards can be dismissed`)
  }
  for (const state of ['dispatching']) {
    assert.equal(canDismissReceipt(receipt(state)), false, 'an in-flight submission cannot be cancelled')
  }
  assert.deepEqual(
    ['queued', 'waiting', 'dispatching', 'uncertain'].filter(state => canRetryReceipt(receipt(state))),
    ['uncertain'],
    'only an ambiguous card is retried; queued and waiting cards are already pending',
  )
  assert.equal(deliveryPresentation(receipt('uncertain')).status, 'Delivery uncertain · open to dismiss or retry')
  assert.equal(
    deliveryPresentation({ ...receipt('uncertain'), queue_released: true }).status,
    'Delivery uncertain · later messages continue',
    'a released card still warns but explains the queue moved on',
  )
  // Question answers and background child results are owned by their own cards:
  // the receipt API cannot settle them without corrupting that ownership.
  assert.equal(canDismissReceipt({ ...receipt('queued'), kind: 'question_answer' }), false)
  assert.equal(canRetryReceipt({ ...receipt('uncertain'), kind: 'question_answer' }), false)
  assert.equal(canDismissReceipt({ ...receipt('uncertain'), kind: 'subagent_result' }), false)
  assert.equal(canRetryReceipt({ ...receipt('uncertain'), kind: 'subagent_result' }), false)
})

test('uncertain receipt card dismisses or retries through the receipt API', async t => {
  const calls = []
  let listed = [{ message_id: 'm-1', state: 'uncertain', waiting_reason: null }]
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    calls.push({ url, method: options.method ?? 'GET' })
    if (options.method === 'DELETE' || options.method === 'POST') {
      return Response.json({ message_id: 'm-1', state: 'cancelled' })
    }
    return Response.json({ messages: listed })
  })
  const root = { children: [] }
  const nodes = node => [node, ...(node.children ?? []).flatMap(nodes)]
  const action = testId => nodes(root).find(node => node.attributes?.['data-testid'] === testId)
  const app = makeRenderer().createApp(Inbox, { tabId: 'tab-actions' })
  app.mount(root)
  t.after(() => app.unmount())
  await setImmediate()
  assert.ok(action('inbox-message-pill'), 'the uncertain receipt renders as a pending card')

  // Cards expand in place; the controls live in that detail block.
  assert.equal(action('inbox-dismiss'), undefined)
  const main = nodes(action('inbox-message-pill')).find(node => node.attributes?.['aria-expanded'] !== undefined)
  main.attributes.onClick()
  await setImmediate()
  assert.ok(action('inbox-dismiss'), 'an uncertain card can be dismissed')
  assert.ok(action('inbox-retry-message'), 'an uncertain card can be retried')

  action('inbox-dismiss').attributes.onClick()
  await setImmediate()
  assert.deepEqual(
    calls.filter(call => call.method === 'DELETE'),
    [],
    'an ambiguous card never uses the unsent-only DELETE contract',
  )
  assert.deepEqual(
    calls.filter(call => call.method === 'POST'),
    [{ url: '/api/workspaces/tabs/tab-actions/messages/m-1/dismiss', method: 'POST' }],
  )
  assert.ok(calls.filter(call => call.method === 'GET').length >= 2, 'the card refreshes after the action')

  action('inbox-retry-message').attributes.onClick()
  await setImmediate()
  assert.deepEqual(
    calls.filter(call => call.method === 'POST'),
    [
      { url: '/api/workspaces/tabs/tab-actions/messages/m-1/dismiss', method: 'POST' },
      { url: '/api/workspaces/tabs/tab-actions/messages/m-1/retry', method: 'POST' },
    ],
  )
  listed = [{ message_id: 'm-1', state: 'queued', waiting_reason: null }]
  await setImmediate()
})

test('queued receipt card offers cancellation but no retry', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    calls.push({ url, method: options.method ?? 'GET' })
    return options.method === 'DELETE'
      ? Response.json({ message_id: 'm-2', state: 'cancelled' })
      : Response.json({ messages: [{ message_id: 'm-2', state: 'queued', waiting_reason: null }] })
  })
  const root = { children: [] }
  const nodes = node => [node, ...(node.children ?? []).flatMap(nodes)]
  const action = testId => nodes(root).find(node => node.attributes?.['data-testid'] === testId)
  const app = makeRenderer().createApp(Inbox, { tabId: 'tab-cancel' })
  app.mount(root)
  t.after(() => app.unmount())
  await setImmediate()
  nodes(action('inbox-message-pill')).find(node => node.attributes?.['aria-expanded'] !== undefined)
    .attributes.onClick()
  await setImmediate()
  const dismiss = action('inbox-dismiss')
  assert.ok(dismiss, 'a queued card can be cancelled')
  assert.ok(nodes(root).some(node => node.text === 'Cancel message'), 'the queued card names the action')
  assert.equal(action('inbox-retry-message'), undefined)
  dismiss.attributes.onClick()
  await setImmediate()
  assert.deepEqual(
    calls.filter(call => call.method === 'DELETE'),
    [{ url: '/api/workspaces/tabs/tab-cancel/messages/m-2', method: 'DELETE' }],
  )
})

test('a refused receipt action shows the server reason on the card', async t => {
  t.mock.method(globalThis, 'fetch', async (url, options = {}) =>
    options.method === 'POST'
      ? Response.json({ detail: 'The provider is still running this message' }, { status: 409 })
      : Response.json({ messages: [{ message_id: 'm-9', state: 'uncertain', waiting_reason: null }] }),
  )
  const root = { children: [] }
  const nodes = node => [node, ...(node.children ?? []).flatMap(nodes)]
  const action = testId => nodes(root).find(node => node.attributes?.['data-testid'] === testId)
  const app = makeRenderer().createApp(Inbox, { tabId: 'tab-refused' })
  app.mount(root)
  t.after(() => app.unmount())
  await setImmediate()
  nodes(action('inbox-message-pill')).find(node => node.attributes?.['aria-expanded'] !== undefined)
    .attributes.onClick()
  await setImmediate()
  action('inbox-dismiss').attributes.onClick()
  await setImmediate()
  assert.ok(
    nodes(root).some(node => node.text?.includes('The provider is still running this message')),
    'the refusal reason is shown instead of a bare status code',
  )
})
