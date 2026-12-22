import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const transpile = async (path) => ts.transpileModule(
  await readFile(new URL(path, import.meta.url), 'utf8'),
  { compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2020 } },
).outputText
const dataUrl = (js) => `data:text/javascript;base64,${Buffer.from(js).toString('base64')}`
const loadTs = async (path) => import(dataUrl(await transpile(path)))

const {
  shouldDisplayEfficiencyBanner,
  formatEfficiencyMetricsBadge,
} = await loadTs('../src/features/chat/presentation/chatEfficiency.ts')

const {
  pendingMessageReceipts,
  canDismissReceipt,
  canRetryReceipt,
  deliveryPresentation,
} = await loadTs('../src/features/chat/presentation/chatMessageInbox.ts')

const bannerSource = await readFile(
  new URL('../src/features/chat/components/ChatEfficiencyBanner.vue', import.meta.url),
  'utf8',
)
const paneSource = await readFile(
  new URL('../src/features/chat/StructuredPane.vue', import.meta.url),
  'utf8',
)
const storeSource = await readFile(
  new URL('../src/stores/terminal/index.ts', import.meta.url),
  'utf8',
)

test('shouldDisplayEfficiencyBanner hides healthy sessions and enforces per-round dismiss', () => {
  assert.equal(shouldDisplayEfficiencyBanner(null, null, 'tab-1:0'), false)
  assert.equal(
    shouldDisplayEfficiencyBanner(
      { should_show: false, reason: null, reasons: [], severity: 'none', headline: '', detail: '', cta_label: '' },
      null,
      'tab-1:1',
    ),
    false,
  )

  const activeBanner = {
    should_show: true,
    reason: 'idle_cache_cold',
    reasons: ['idle_cache_cold'],
    severity: 'high',
    headline: '会话已空闲 28 分钟，继续发送将全价重算约 120K 上下文',
    detail: '建议带摘要开新窗',
    cta_label: '一键带摘要开新窗',
  }
  assert.equal(shouldDisplayEfficiencyBanner(activeBanner, null, 'tab-1:3'), true)
  // Dismissing current round suppresses banner only for that round.
  assert.equal(shouldDisplayEfficiencyBanner(activeBanner, 'tab-1:3', 'tab-1:3'), false)
  // Next round can show again if still triggered.
  assert.equal(shouldDisplayEfficiencyBanner(activeBanner, 'tab-1:3', 'tab-1:4'), true)
})

test('formatEfficiencyMetricsBadge formats context, idle/latency, and compaction counts', () => {
  assert.equal(formatEfficiencyMetricsBadge(null), '')
  assert.equal(
    formatEfficiencyMetricsBadge({
      last_call_input_tokens: 148000,
      idle_seconds: 12,
      turn_in_flight: false,
      avg_recent_step_llm_ms: 18400,
      compaction_count: 0,
    }),
    '148K · 18s/步',
  )
  assert.equal(
    formatEfficiencyMetricsBadge({
      last_call_input_tokens: 120000,
      idle_seconds: 28 * 60,
      turn_in_flight: false,
      avg_recent_step_llm_ms: 4000,
      compaction_count: 2,
    }),
    '120K · 空闲 28m · 压缩 2 次',
  )
})

test('chatMessageInbox preserves subagent_advisory identity and disables invalid Cancel/Retry', () => {
  const receipts = pendingMessageReceipts({
    messages: [
      {
        message_id: 'adv-1',
        state: 'waiting',
        label: 'Advisory: Worker-1 (error_loop)',
        waiting_reason: 'Waiting for the current Chat turn',
        kind: 'subagent_advisory',
        subagent_id: 'sa-123',
        subagent_name: 'Worker-1',
        queue_released: false,
      },
    ],
  })
  assert.equal(receipts.length, 1)
  assert.equal(receipts[0].kind, 'subagent_advisory')
  assert.equal(receipts[0].subagent_id, 'sa-123')
  assert.equal(receipts[0].subagent_name, 'Worker-1')
  assert.equal(canDismissReceipt(receipts[0]), false)
  assert.equal(canRetryReceipt(receipts[0]), false)
  assert.equal(deliveryPresentation(receipts[0]).title, 'Worker-1')
})

test('ChatEfficiencyBanner stays hidden by default and uses compact 32px layout', () => {
  assert.match(bannerSource, /v-if="isVisible"/)
  assert.match(bannerSource, /min-height:\s*32px/)
  assert.match(bannerSource, /data-testid="chat-efficiency-banner"/)
  assert.match(bannerSource, /data-testid="chat-efficiency-handoff-btn"/)
  assert.match(bannerSource, /data-testid="chat-efficiency-dismiss-btn"/)
  assert.match(bannerSource, /开新窗接力/)
  assert.match(bannerSource, /\/api\/tabs\/\$\{encodeURIComponent\(props\.tabId\)\}\/efficiency/)
})

test('StructuredPane mounts ChatEfficiencyBanner directly above ChatComposer and pre-fills draft with cursor at end without auto-sending', () => {
  const bannerIdx = paneSource.indexOf('<ChatEfficiencyBanner')
  const composerIdx = paneSource.indexOf('<ChatComposer')
  assert.ok(bannerIdx > 0, 'StructuredPane should mount ChatEfficiencyBanner')
  assert.ok(composerIdx > bannerIdx, 'ChatEfficiencyBanner must appear directly above ChatComposer')
  assert.match(paneSource, /consumePendingTabDraft\(props\.tabId\)/)
  assert.match(paneSource, /delivery\.draftMessage\.value = draft/)
  assert.match(paneSource, /el\.setSelectionRange\?\.\(end,\s*end\)/)
  const fnMatch = paneSource.match(/function applyPendingHandoffDraft\(\)[\s\S]*?\n\}/)
  assert.ok(fnMatch, 'applyPendingHandoffDraft should exist')
  assert.doesNotMatch(fnMatch[0], /delivery\.submit/)
})

test('terminalStore creates handoff tab with Copy Link share_text and stages draft text into pendingTabDrafts', () => {
  assert.match(storeSource, /async function handoffTabToNewTab\(/)
  assert.match(storeSource, /buildTabShareText\(tabId\)/)
  assert.match(storeSource, /\/tabs\/\$\{encodeURIComponent\(tabId\)\}\/handoff-new-tab/)
  assert.match(storeSource, /setPendingTabDraft\(newTab\.id,\s*result\.draft_text\)/)
  assert.match(storeSource, /function consumePendingTabDraft\(tabId: string\)/)
  assert.doesNotMatch(storeSource, /use_lightweight_summary/)
})
