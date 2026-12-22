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
  bannerDismissMemberKey,
  computeIdleCacheRefreshDelayMs,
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

test('shouldDisplayEfficiencyBanner supports scoped Set dismiss per (tabId, turnCount) and reason:severity', () => {
  assert.equal(shouldDisplayEfficiencyBanner(null, null, 'tab-1:0'), false)
  assert.equal(
    shouldDisplayEfficiencyBanner(
      { should_show: false, reason: null, reasons: [], severity: 'none', headline: '', detail: '', cta_label: '' },
      null,
      'tab-1:1',
    ),
    false,
  )

  const cliffBanner = {
    should_show: true,
    reason: 'price_cliff_crossed',
    reasons: ['price_cliff_crossed'],
    severity: 'warning',
    headline: '单次上下文 311K 已跨过 200K 阶梯计价线（缓存命中 97% · 首响正常）',
    detail: '当前缓存命中健康，若后续轮次较多建议适时开新窗接力以降低阶梯计费',
    cta_label: '开新窗接力',
  }
  const idleBanner = {
    should_show: true,
    reason: 'idle_cache_cold',
    reasons: ['idle_cache_cold'],
    severity: 'high',
    headline: '会话已空闲 28 分钟，继续发送将全价重算约 311K 上下文',
    detail: '前缀缓存大概率已过期',
    cta_label: '开新窗接力',
  }

  assert.equal(bannerDismissMemberKey(cliffBanner), 'price_cliff_crossed:warning')
  assert.equal(bannerDismissMemberKey(idleBanner), 'idle_cache_cold:high')

  // Dismissing price_cliff_crossed:warning in tab-1:3 hides it, but does NOT swallow
  // a later higher-severity idle_cache_cold:high in the same turn.
  const scope = {
    turnKey: 'tab-1:3',
    dismissedKeys: new Set(['price_cliff_crossed:warning']),
  }
  assert.equal(shouldDisplayEfficiencyBanner(cliffBanner, scope, 'tab-1:3'), false)
  assert.equal(shouldDisplayEfficiencyBanner(idleBanner, scope, 'tab-1:3'), true)

  // Dismissing idle_cache_cold:high too keeps both suppressed within tab-1:3 even if reason flips back.
  scope.dismissedKeys.add('idle_cache_cold:high')
  assert.equal(shouldDisplayEfficiencyBanner(idleBanner, scope, 'tab-1:3'), false)
  assert.equal(shouldDisplayEfficiencyBanner(cliffBanner, scope, 'tab-1:3'), false)

  // Next turn resets scope automatically so banner can appear again if still triggered.
  assert.equal(shouldDisplayEfficiencyBanner(cliffBanner, scope, 'tab-1:4'), true)
  assert.equal(shouldDisplayEfficiencyBanner(idleBanner, scope, 'tab-1:4'), true)
})

test('formatEfficiencyMetricsBadge formats context, cache hit ratio, median TTFT, model TTL idle, and compactions', () => {
  assert.equal(formatEfficiencyMetricsBadge(null), '')
  assert.equal(
    formatEfficiencyMetricsBadge({
      last_call_input_tokens: 310851,
      last_call_cache_hit_ratio: 0.972,
      idle_seconds: 12,
      turn_in_flight: false,
      avg_recent_step_llm_ms: 3841,
      compaction_count: 0,
      cache_ttl_seconds: 1200,
    }),
    '311K · 97% 缓存 · 4s 首响',
  )
  assert.equal(
    formatEfficiencyMetricsBadge({
      last_call_input_tokens: 148000,
      last_call_cache_hit_ratio: null,
      idle_seconds: 12,
      turn_in_flight: false,
      avg_recent_step_llm_ms: 18400,
      compaction_count: 0,
    }),
    '148K · 18s 首响',
  )
  assert.equal(
    formatEfficiencyMetricsBadge({
      last_call_input_tokens: 120000,
      last_call_cache_hit_ratio: 0.95,
      idle_seconds: 28 * 60,
      turn_in_flight: false,
      avg_recent_step_llm_ms: 4000,
      compaction_count: 2,
      cache_ttl_seconds: 1200,
    }),
    '120K · 空闲 28m · 压缩 2 次',
  )
  // Respects backend-provided 10m (600s) Codex TTL instead of hardcoded 20m.
  assert.equal(
    formatEfficiencyMetricsBadge({
      last_call_input_tokens: 150000,
      last_call_cache_hit_ratio: 0.92,
      idle_seconds: 12 * 60,
      turn_in_flight: false,
      avg_recent_step_llm_ms: 3000,
      compaction_count: 0,
      cache_ttl_seconds: 600,
    }),
    '150K · 空闲 12m',
  )
})

test('computeIdleCacheRefreshDelayMs schedules a single timer from last_activity_wall_at and cache_ttl_seconds', () => {
  const nowMs = 1_800_000_000_000
  const baseSnap = {
    last_call_input_tokens: 120_000,
    last_activity_wall_at: nowMs / 1000 - 300, // 5m ago
    cache_ttl_seconds: 3600, // Claude 1h TTL
    idle_seconds: 300,
    turn_in_flight: false,
  }
  // 55m remaining + 1s cushion
  assert.equal(
    computeIdleCacheRefreshDelayMs(baseSnap, { active: true, turnInFlight: false, nowMs }),
    3300 * 1000 + 1000,
  )
  // Suppressed when inactive, in flight, below 80K tokens, or already expired.
  assert.equal(
    computeIdleCacheRefreshDelayMs(baseSnap, { active: false, turnInFlight: false, nowMs }),
    null,
  )
  assert.equal(
    computeIdleCacheRefreshDelayMs(baseSnap, { active: true, turnInFlight: true, nowMs }),
    null,
  )
  assert.equal(
    computeIdleCacheRefreshDelayMs(
      { ...baseSnap, last_call_input_tokens: 60_000 },
      { active: true, turnInFlight: false, nowMs },
    ),
    null,
  )
  assert.equal(
    computeIdleCacheRefreshDelayMs(
      { ...baseSnap, last_activity_wall_at: nowMs / 1000 - 3700 },
      { active: true, turnInFlight: false, nowMs },
    ),
    null,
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

test('ChatEfficiencyBanner uses scoped Set dismiss and one-shot idle refresh timer with no polling loop', () => {
  assert.match(bannerSource, /v-if="isVisible"/)
  assert.match(bannerSource, /min-height:\s*32px/)
  assert.match(bannerSource, /data-testid="chat-efficiency-banner"/)
  assert.match(bannerSource, /data-testid="chat-efficiency-handoff-btn"/)
  assert.match(bannerSource, /data-testid="chat-efficiency-dismiss-btn"/)
  assert.match(bannerSource, /开新窗接力/)
  assert.match(bannerSource, /\/api\/tabs\/\$\{encodeURIComponent\(props\.tabId\)\}\/efficiency/)
  assert.match(bannerSource, /new Set<string>\(/)
  assert.match(bannerSource, /computeIdleCacheRefreshDelayMs/)
  assert.match(bannerSource, /clearIdleRefreshTimer/)
  assert.doesNotMatch(bannerSource, /setInterval/)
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
