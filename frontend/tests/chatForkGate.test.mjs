import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { Buffer } from 'node:buffer'
import ts from 'typescript'

// Transpile the real gate module: these rules decide whether a click may reach
// the fork API, so the test must exercise the production code, not a copy.
const transpile = path => ts.transpileModule(
  readFileSync(new URL(path, import.meta.url), 'utf8'),
  { compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 } },
).outputText
const moduleUrl = text => `data:text/javascript;base64,${Buffer.from(text).toString('base64')}`
const { canStartFork, forkButtonLabel, forkButtonTitle, forkInFlight } = await import(
  moduleUrl(transpile('../src/features/chat/controllers/forkGate.ts'))
)

const read = path => readFileSync(new URL(path, import.meta.url), 'utf8')
const timelineSource = read('../src/features/chat/components/ChatTimeline.vue')
const turnSource = read('../src/features/chat/components/ChatTurn.vue')
const actionsSource = read('../src/features/chat/controllers/useChatActions.ts')

const idle = { paneOrdinal: null, storeInFlight: false, managedChat: false }

test('a fork is in flight while either lock is held', () => {
  assert.equal(forkInFlight(idle), false)
  assert.equal(forkInFlight({ ...idle, paneOrdinal: 4 }), true)
  // The pane lock dies with a KeepAlive remount; the store lock is what keeps
  // the second click out then.
  assert.equal(forkInFlight({ ...idle, storeInFlight: true }), true)
})

test('a second click cannot start a fork while one is running', () => {
  assert.equal(canStartFork(idle), true)
  assert.equal(canStartFork({ ...idle, paneOrdinal: 4 }), false)
  assert.equal(canStartFork({ ...idle, storeInFlight: true }), false)
  assert.equal(canStartFork({ ...idle, managedChat: true }), false)
})

test('only the clicked turn says Forking and every turn stays disabled together', () => {
  const busy = { ...idle, paneOrdinal: 4 }
  assert.equal(forkButtonLabel(4, busy), 'Forking…')
  assert.equal(forkButtonLabel(5, busy), 'Fork from here')
  // The shared busy flag is what the timeline memo watches, so turn 5 renders
  // with a disabled button instead of the pre-fork enabled DOM.
  assert.equal(forkInFlight(busy), true)
  assert.equal(forkButtonTitle(busy), 'A fork from this Chat is already being created')
  assert.equal(forkButtonTitle(idle), 'Fork a new chat from this turn')
  assert.equal(
    forkButtonTitle({ ...idle, managedChat: true }),
    'Managed Chat sessions cannot be forked from here',
  )
})

test('the turn memo watches the shared fork-busy flag, not only its own ordinal', () => {
  const memo = timelineSource.match(/v-memo="\[([^\]]*)\]"/)
  assert.ok(memo, 'the turn loop keeps its v-memo directive')
  const deps = memo[1].split(',').map(dep => dep.trim())
  assert.ok(deps.includes('forkBusy'), 'a shared busy flag invalidates every turn')
  assert.ok(deps.includes('forkingOrdinal === ordinal'), 'the clicked turn still re-renders')
  assert.match(
    timelineSource,
    /const \{[^}]*forkBusy[^}]*\} = requireChatOwner\(chatActionsKey\)/,
    'the memo reads forkBusy from the actions owner',
  )
})

test('the fork button disables on the shared flag and explains why', () => {
  const button = turnSource.match(/<button\s+v-if="!isManagedChat && canForkFromTurn"[\s\S]*?<\/button>/)
  assert.ok(button, 'the fork button stays behind the managed-Chat and turn-id guards')
  assert.match(button[0], /:disabled="forkBusy"/)
  assert.match(button[0], /:title="forkButtonTitle"/)
  assert.match(button[0], /\{\{ forkButtonLabel\(ordinal\) \}\}/)
  assert.doesNotMatch(button[0], /forkingOrdinal !== null/)
})

test('the gate reads the store lock so a remounted pane still sees the running fork', () => {
  assert.match(actionsSource, /terminalStore\.isForkInFlight\(deps\.props\.tabId\)/)
  assert.match(actionsSource, /canStartFork\(forkGate\.value\)/)
  assert.match(actionsSource, /^\s+forkBusy,$/m, 'forkBusy is exposed to the components')
})
