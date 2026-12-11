<template>
  <div
    class="efficiency-panel"
    data-testid="timing-efficiency-panel"
  >
    <div
      v-if="error"
      class="efficiency-error"
      role="alert"
    >
      <span>{{ error }}</span>
      <button
        type="button"
        class="efficiency-retry-btn"
        @click="loadEfficiency(true)"
      >
        Retry
      </button>
    </div>

    <p
      v-else-if="isLoading && !overview"
      class="efficiency-loading"
      role="status"
    >
      Analyzing session traces &amp; review guardrails…
    </p>

    <div
      v-else-if="overview"
      class="efficiency-scroll"
    >
      <!-- 1. One-Line Status Strip (4-state noise-filtered verdict) -->
      <section
        class="efficiency-status-strip"
        :class="`efficiency-status-strip--${statusBanner.tone}`"
        data-testid="efficiency-status-strip"
        aria-label="Efficiency status summary"
      >
        <div class="status-strip-main">
          <span
            class="status-pill"
            :class="`status-pill--${statusBanner.tone}`"
            data-testid="efficiency-status-badge"
          >{{ statusBanner.badge }}</span>
          <span class="status-headline">{{ statusBanner.headline }}</span>
        </div>
        <span class="status-dot-note">Dot daily patrol · [quiet] when steady</span>
      </section>

      <!-- 2. Strictly 3 Core Pareto KPIs: Speed · Quality · Cache/Split -->
      <div
        class="efficiency-kpis"
        data-testid="efficiency-kpis"
      >
        <div class="eff-kpi-card">
          <div class="eff-kpi-head">
            <span class="eff-kpi-label">Step Wait (p50)</span>
            <span class="eff-kpi-tag">{{ formatDurationCompact(overview.phases.agent_active_ms) }} active</span>
          </div>
          <strong
            class="eff-kpi-value"
            data-testid="eff-kpi-step-p50"
          >{{ formatDurationCompact(overview.llm_step_wait.p50_ms) }}</strong>
          <small class="eff-kpi-sub">
            <span>Turn p50 {{ formatDurationCompact(overview.turn_duration.p50_ms) }}</span>
            <span>· {{ overview.avg_tools_per_llm_step.toFixed(2) }} tools/step</span>
          </small>
        </div>

        <div class="eff-kpi-card">
          <div class="eff-kpi-head">
            <span class="eff-kpi-label">Quality Guardrail</span>
            <span class="eff-kpi-tag">{{ qualitySummary.tagLabel }}</span>
          </div>
          <strong
            class="eff-kpi-value"
            data-testid="eff-kpi-quality"
          >{{ qualitySummary.primaryValue }}</strong>
          <small class="eff-kpi-sub">{{ qualitySummary.subline }}</small>
        </div>

        <div class="eff-kpi-card">
          <div class="eff-kpi-head">
            <span class="eff-kpi-label">Cache &amp; Time Split</span>
            <span
              v-if="cachePenaltyTag"
              class="eff-kpi-tag"
            >{{ cachePenaltyTag }}</span>
          </div>
          <strong
            class="eff-kpi-value"
            data-testid="eff-kpi-cache"
          >{{ cachePrimaryValue }}</strong>
          <div
            class="phase-split-bar"
            aria-hidden="true"
          >
            <span
              class="phase-seg phase-seg--llm"
              :style="{ width: `${phaseSplit.llmPct}%` }"
            />
            <span
              class="phase-seg phase-seg--tool"
              :style="{ width: `${phaseSplit.toolPct}%` }"
            />
            <span
              class="phase-seg phase-seg--other"
              :style="{ width: `${phaseSplit.otherPct}%` }"
            />
          </div>
          <small class="eff-kpi-sub">
            <span>LLM {{ phaseSplit.llmPct }}%</span>
            <span>· Tools {{ phaseSplit.toolPct }}%</span>
            <span>· Subagent/Other {{ phaseSplit.otherPct }}%</span>
          </small>
        </div>
      </div>

      <!-- 2b. Recency strip: what is still firing in the last 24h of the window -->
      <section
        v-if="recency"
        class="efficiency-recency-strip"
        data-testid="efficiency-recency-strip"
        aria-label="Recent activity in the last 24 hours"
      >
        <span class="recency-title">Last 24h</span>
        <span
          class="recency-pill"
          :class="activePlaybookCount > 0 ? 'recency-pill--active' : 'recency-pill--calm'"
          data-testid="efficiency-recency-active-playbooks"
        >
          {{ activePlaybookCount }} active bottleneck{{ activePlaybookCount === 1 ? '' : 's' }}
        </span>
        <span class="recency-metric">{{ recency.active_24h_turns }} turn(s)</span>
        <span class="recency-metric">{{ recency.active_24h_errors }} error(s)</span>
        <span class="recency-metric">
          {{ formatDurationCompact(forensicKpis?.active_24h_sunk_ms ?? 0) }} sunk
        </span>
        <span class="recency-metric">
          {{ recency.active_24h_single_steps }} single-tool step(s)
        </span>
        <span
          v-if="recency.latest_issue_at"
          class="recency-metric recency-metric--muted"
        >Latest {{ formatLastSeen(recency.latest_issue_at) }}</span>
      </section>

      <!-- 3. Top 3 Avoidable Bottlenecks & Fixes -->
      <section
        class="efficiency-playbooks-section"
        data-testid="efficiency-top-playbooks"
        aria-label="Top bottlenecks and recommendations"
      >
        <div class="section-head">
          <h4>Top Bottlenecks &amp; Suggested Fixes</h4>
          <span
            v-if="insights && allPlaybooks.length > 0"
            class="section-meta"
          >
            Showing top {{ topPlaybooks.length }} of {{ allPlaybooks.length }} · ~{{ formatDurationCompact(insights.total_estimated_save_ms) }} saveable
          </span>
        </div>

        <div
          v-if="topPlaybooks.length === 0"
          class="efficiency-empty-card"
        >
          No recurring bottlenecks detected across {{ overview.sessions_analyzed }} session(s) in this window.
        </div>

        <div
          v-else
          class="playbook-cards"
        >
          <article
            v-for="item in topPlaybooks"
            :key="item.id"
            class="playbook-card"
            data-testid="efficiency-playbook-card"
          >
            <div class="playbook-card-top">
              <div class="playbook-title-wrap">
                <span
                  class="playbook-rank"
                  :class="`playbook-rank--${item.priority}`"
                >#{{ item.rank }}</span>
                <strong class="playbook-title">{{ item.title }}</strong>
              </div>
              <span class="playbook-save-pill">
                Save ~{{ formatDurationCompact(item.estimated_save_ms) }} · {{ item.occurrence_count }}x
              </span>
            </div>
            <div class="playbook-tags">
              <span
                v-if="item.active_24h_occurrences > 0"
                class="playbook-active-badge"
                data-testid="efficiency-playbook-active-badge"
                :title="`${item.active_24h_occurrences} hit(s) in the last 24h, ${formatDurationCompact(item.active_24h_impact_ms)} of measured impact`"
              >
                Active 24h · {{ item.active_24h_occurrences }}x / {{ formatDurationCompact(item.active_24h_impact_ms) }}
              </span>
              <span
                v-else
                class="playbook-stale-badge"
                data-testid="efficiency-playbook-stale-badge"
                title="No hit inside the last 24h of the window"
              >
                No hit in 24h
              </span>
              <span
                v-for="prov in providerSplitLabel(item)"
                :key="prov"
                class="playbook-provider-chip"
              >{{ prov }}</span>
              <span
                v-if="item.last_seen_at"
                class="playbook-last-seen"
              >Last seen {{ formatLastSeen(item.last_seen_at) }}</span>
            </div>
            <p class="playbook-line">
              <span class="playbook-line-label">Why:</span> {{ item.why }}
            </p>
            <p class="playbook-line playbook-line--fix">
              <span class="playbook-line-label">Suggested fix:</span> {{ item.concrete_fix }}
            </p>
            <details
              v-if="item.evidence.length > 0"
              class="playbook-evidence-fold"
            >
              <summary>Sample traces ({{ item.evidence.length }})</summary>
              <ul class="evidence-list">
                <li
                  v-for="(ev, idx) in item.evidence.slice(0, 3)"
                  :key="`${ev.tab_id}-${idx}`"
                >
                  <strong>{{ ev.session_title }}</strong>
                  <span class="ev-meta">({{ ev.provider }} · {{ ev.metric }})</span>
                  <code v-if="ev.snippet">{{ ev.snippet }}</code>
                </li>
              </ul>
            </details>
          </article>
        </div>
      </section>

      <!-- 4. Secondary Details Collapsed by Default -->
      <div class="efficiency-folds">
        <details
          v-if="compare"
          class="efficiency-fold"
          data-testid="efficiency-compare-fold"
        >
          <summary class="efficiency-fold-summary">
            <span>{{ compareSpanDays }}-Day Statistical Check &amp; Quality Guardrails</span>
            <span class="fold-summary-meta">
              {{ compare.before.start_date }}..{{ compare.before.end_date }} ({{ compare.before.sessions }}s) vs
              {{ compare.after.start_date }}..{{ compare.after.end_date }} ({{ compare.after.sessions }}s)
            </span>
          </summary>
          <div class="efficiency-fold-body">
            <p class="fold-note">
              {{ compare.summary }}
            </p>
            <div class="delta-table-wrap">
              <table class="delta-table">
                <thead>
                  <tr>
                    <th>Metric</th>
                    <th>Prior {{ compareSpanDays }}d</th>
                    <th>Recent {{ compareSpanDays }}d</th>
                    <th>Change / 95% CI</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="row in highlightedDeltas"
                    :key="row.key"
                  >
                    <td>{{ row.label }}</td>
                    <td>{{ formatMetricValue(row, row.before) }}</td>
                    <td>{{ formatMetricValue(row, row.after) }}</td>
                    <td>
                      <span>{{ formatMetricChange(row) }}</span>
                      <small
                        v-if="formatMetricCi(row)"
                        class="ci-note"
                      >
                        {{ formatMetricCi(row) }}
                      </small>
                    </td>
                    <td>
                      <span
                        class="verdict-pill"
                        :class="`verdict-pill--${row.verdict}`"
                      >{{ verdictBadgeLabel(row.verdict) }}</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </details>

        <details
          v-if="extraPlaybooks.length > 0 || overview.by_provider.length > 0 || overview.top_sessions.length > 0"
          class="efficiency-fold"
          data-testid="efficiency-details-fold"
        >
          <summary class="efficiency-fold-summary">
            <span>More Bottlenecks, Provider Breakdown &amp; Slowest Chats</span>
            <span class="fold-summary-meta">
              {{ overview.by_provider.length }} provider(s) · {{ overview.sessions_analyzed }} session(s)
            </span>
          </summary>
          <div class="efficiency-fold-body">
            <div
              v-if="extraPlaybooks.length > 0"
              class="fold-subsection"
            >
              <h5>Additional Playbooks (#4+)</h5>
              <div
                v-for="item in extraPlaybooks"
                :key="item.id"
                class="compact-row"
              >
                <span><strong>#{{ item.rank }} {{ item.title }}</strong> — {{ item.concrete_fix }}</span>
                <span class="compact-row-metric">~{{ formatDurationCompact(item.estimated_save_ms) }} ({{ item.occurrence_count }}x)</span>
              </div>
            </div>

            <div
              v-if="overview.by_provider.length > 0"
              class="fold-subsection"
            >
              <h5>By Provider</h5>
              <div
                v-for="prov in overview.by_provider"
                :key="prov.provider"
                class="compact-row"
              >
                <span>
                  <strong class="prov-name">{{ prov.provider }}</strong>
                  · {{ prov.sessions }} chats · {{ prov.turns }} turns · Rework {{ formatPercentRate(prov.rework_rate) }}
                </span>
                <span class="compact-row-metric">
                  Active {{ formatDurationCompact(prov.phases.agent_active_ms) }} · Turn p50 {{ formatDurationCompact(prov.turn_duration.p50_ms) }}
                </span>
              </div>
            </div>

            <div
              v-if="overview.top_sessions.length > 0"
              class="fold-subsection"
            >
              <h5>Top Active Chats</h5>
              <div
                v-for="sess in overview.top_sessions.slice(0, 6)"
                :key="sess.session_id"
                class="compact-row"
              >
                <span>
                  <strong>{{ sess.title }}</strong>
                  <span class="ev-meta">({{ sess.provider }} · {{ sess.turns }} turns)</span>
                </span>
                <span class="compact-row-metric">
                  {{ formatDurationCompact(sess.agent_active_ms) }} · Rework {{ formatPercentRate(sess.rework_share) }}
                </span>
              </div>
            </div>
          </div>
        </details>

        <details
          v-if="hasForensicDetails"
          class="efficiency-fold"
          data-testid="efficiency-forensic-fold"
        >
          <summary class="efficiency-fold-summary">
            <span>Code Mode, Interruption &amp; Queue Forensics</span>
            <span class="fold-summary-meta">
              {{ execPatternRows.length }} exec pattern(s) · {{ interruptedRows.length }} interrupted ·
              {{ retryStallRows.length }} retry stall(s) · {{ queueStallRows.length }} queue stall(s) ·
              {{ livenessRows.length }} attention alert(s)
            </span>
          </summary>
          <div class="efficiency-fold-body">
            <div
              v-if="forensicKpis"
              class="fold-subsection"
            >
              <h5>Forensic KPIs</h5>
              <div class="forensic-kpi-grid">
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">MASO exec calls</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.maso_exec_calls }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Single-call exec</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.maso_exec_single_call_steps }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Unbatched inner calls</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.maso_exec_unbatched_inner_calls }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Exec polling time</span>
                  <strong class="forensic-kpi-value">{{ formatDurationCompact(forensicKpis.maso_exec_polling_ms) }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Serial residual steps</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.serial_residual_steps ?? 0 }} of {{ forensicKpis.serial_single_steps }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Turn-1 uncached / step</span>
                  <strong class="forensic-kpi-value">{{ (forensicKpis.first_turn_uncached_per_step_max ?? 0).toLocaleString() }} tok</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Interrupted turns sunk</span>
                  <strong class="forensic-kpi-value">{{ formatDurationCompact(forensicKpis.interrupted_turn_sunk_ms) }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Retry stall</span>
                  <strong class="forensic-kpi-value">{{ formatDurationCompact(forensicKpis.provider_retry_stall_ms) }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Inbox uncertain stalls</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.queue_stall_count }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Inbox waiting stalls</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.queue_waiting_count }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Task stall alerts</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.liveness_attention_events }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Fixed injection max</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.first_turn_prompt_chars_max.toLocaleString() }} chars</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Context condensing</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.context_condensing_events }}</strong>
                </div>
                <div class="forensic-kpi">
                  <span class="forensic-kpi-label">Turns re-sending &gt;2M tokens</span>
                  <strong class="forensic-kpi-value">{{ forensicKpis.context_bloat_turns }}</strong>
                </div>
              </div>
            </div>

            <div
              v-if="execPatternRows.length > 0"
              class="fold-subsection"
            >
              <h5>MASO Code Mode exec patterns</h5>
              <div
                v-for="row in execPatternRows"
                :key="`${row.tab_id}-${row.turn_id}`"
                class="compact-row"
              >
                <span>
                  <strong>{{ row.session_title }}</strong>
                  <span class="ev-meta">({{ row.provider }} · {{ row.exec_calls }} exec)</span>
                </span>
                <span class="compact-row-metric">
                  {{ row.single_call_exec }} single · {{ row.serial_inner_calls }} serial · {{ row.polling_exec }} polling
                </span>
              </div>
            </div>

            <div
              v-if="execPollingRows.length > 0"
              class="fold-subsection"
            >
              <h5>Blocking polling inside exec / wait</h5>
              <div
                v-for="(row, idx) in execPollingRows"
                :key="`${row.tab_id}-poll-${idx}`"
                class="compact-row"
              >
                <span>
                  <strong>{{ row.session_title }}</strong>
                  <span class="ev-meta">({{ row.pattern }}{{ row.timed_out ? ' · timed out' : '' }})</span>
                </span>
                <span class="compact-row-metric">{{ formatDurationCompact(row.duration_ms) }}</span>
              </div>
            </div>

            <div
              v-if="interruptedRows.length > 0"
              class="fold-subsection"
            >
              <h5>Interrupted / never-closed turns</h5>
              <div
                v-for="row in interruptedRows"
                :key="`${row.tab_id}-${row.turn_id}-int`"
                class="compact-row"
              >
                <span>
                  <strong>{{ row.session_title }}</strong>
                  <span class="ev-meta">({{ row.provider }} · {{ row.status }}{{ row.system_caused ? ' · system' : '' }}{{ recordWindow(row.started_at, row.last_at) ? ` · ${recordWindow(row.started_at, row.last_at)}` : '' }})</span>
                </span>
                <span class="compact-row-metric">{{ formatDurationCompact(row.sunk_ms) }}</span>
              </div>
            </div>

            <div
              v-if="retryStallRows.length > 0"
              class="fold-subsection"
            >
              <h5>Provider retry stalls</h5>
              <div
                v-for="row in retryStallRows"
                :key="`${row.tab_id}-${row.turn_id}-retry`"
                class="compact-row"
              >
                <span>
                  <strong>{{ row.session_title }}</strong>
                  <span class="ev-meta">({{ row.provider }} · {{ row.retries }} retries{{ recordWindow(row.started_at, row.last_at) ? ` · ${recordWindow(row.started_at, row.last_at)}` : '' }})</span>
                </span>
                <span class="compact-row-metric">{{ formatDurationCompact(row.stall_ms) }}</span>
              </div>
            </div>

            <div
              v-if="queueStallRows.length > 0"
              class="fold-subsection"
            >
              <h5>Inbox head-of-line stalls</h5>
              <div
                v-for="(row, idx) in queueStallRows"
                :key="`${row.tab_id}-queue-${idx}`"
                class="compact-row"
              >
                <span>
                  <strong>{{ row.state }}</strong>
                  <span class="ev-meta">({{ row.waiting_reason || row.tab_id.slice(0, 8) }})</span>
                </span>
                <span class="compact-row-metric">
                  {{ formatDurationCompact(row.stall_ms) }}
                  <span class="ev-meta">{{ row.blocks_queue === false ? 'parked' : 'blocking' }}</span>
                </span>
              </div>
            </div>

            <div
              v-if="livenessRows.length > 0"
              class="fold-subsection"
            >
              <h5>Liveness attention (task stall alerts)</h5>
              <div
                v-for="(row, idx) in livenessRows"
                :key="`liveness-${idx}`"
                class="compact-row"
              >
                <span>
                  <strong>{{ row.kind }}</strong>
                  <span class="ev-meta">({{ row.at ? new Date(row.at).toLocaleString() : '—' }}{{ row.task_id ? ` · ${row.task_id.slice(0, 8)}` : '' }})</span>
                </span>
              </div>
            </div>

            <div
              v-if="injectionRows.length > 0"
              class="fold-subsection"
            >
              <h5>Oversized fixed injection</h5>
              <div
                v-for="(row, idx) in injectionRows"
                :key="`${row.tab_id}-inj-${idx}`"
                class="compact-row"
              >
                <span>
                  <strong>{{ row.session_title }}</strong>
                  <span class="ev-meta">({{ row.origin }})</span>
                </span>
                <span class="compact-row-metric">{{ row.prompt_chars.toLocaleString() }} chars</span>
              </div>
            </div>

            <div
              v-if="contextRows.length > 0"
              class="fold-subsection"
            >
              <h5>Context pressure</h5>
              <div
                v-for="(row, idx) in contextRows"
                :key="`${row.tab_id}-ctx-${idx}`"
                class="compact-row"
              >
                <span>
                  <strong>{{ row.session_title }}</strong>
                  <span class="ev-meta">({{ row.condense_events }}x condensed)</span>
                </span>
                <span class="compact-row-metric">{{ row.prompt_tokens.toLocaleString() }} tok</span>
              </div>
            </div>
          </div>
        </details>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import type {
  ActionablePlaybookItem,
  TimingBundleReport,
  TimingComparisonReport,
  TimingInsightsReport,
  TimingMetricDelta,
  TimingOverviewReport,
} from '@/types/sessionTiming'
import type { TokenUsageTimeRange } from '@/types/tokenUsage'
import {
  compareDaysForRange,
  deriveEfficiencyStatusBanner,
  formatDurationCompact,
  formatMetricChange,
  formatMetricCi,
  formatMetricValue,
  formatPercentRate,
  resolvePhaseSplit,
  resolveQualityGuardrailSummary,
  useSharedTimingCache,
  verdictBadgeLabel,
} from '@/utils/timingEfficiencyDisplay'

const props = defineProps<{
  selectedRange: TokenUsageTimeRange
  refreshSeq: number
}>()

const emit = defineEmits<{
  busy: [value: boolean]
}>()

const isLoading = ref(false)
const error = ref<string | null>(null)
const overview = shallowRef<TimingOverviewReport | null>(null)
const insights = shallowRef<TimingInsightsReport | null>(null)
const compare = shallowRef<TimingComparisonReport | null>(null)
const { getRangeHit, setRangeHit, getCompareHit, setCompareHit, clearAll, syncFetchIdentity } =
  useSharedTimingCache()
let activeRequestSeq = 0

const compareSpanDays = computed(() => compareDaysForRange(props.selectedRange) ?? 7)

const statusBanner = computed(() =>
  deriveEfficiencyStatusBanner(
    overview.value,
    insights.value,
    compare.value,
    compareDaysForRange(props.selectedRange),
  ),
)

const phaseSplit = computed(() => resolvePhaseSplit(overview.value))

const qualitySummary = computed(() =>
  resolveQualityGuardrailSummary(
    overview.value,
    compare.value,
    compareDaysForRange(props.selectedRange),
  ),
)

const cachePrimaryValue = computed(() => {
  const rate = overview.value?.cache_correlation?.overall_cache_hit_rate
  if (typeof rate === 'number' && Number.isFinite(rate)) {
    return `${formatPercentRate(rate)} hit`
  }
  return `LLM ${phaseSplit.value.llmPct}%`
})

const cachePenaltyTag = computed(() => {
  const ratio = overview.value?.cache_correlation?.low_to_high_ratio
  if (typeof ratio === 'number' && Number.isFinite(ratio) && ratio >= 1.25) {
    return `${ratio.toFixed(1)}x slower <50%`
  }
  return ''
})

const allPlaybooks = computed(() => insights.value?.playbooks ?? [])
const topPlaybooks = computed(() => allPlaybooks.value.slice(0, 3))
const extraPlaybooks = computed(() => allPlaybooks.value.slice(3))

const recency = computed(() => insights.value?.recency ?? null)
const forensicKpis = computed(() => insights.value?.kpis ?? null)
const execPatternRows = computed(() => (insights.value?.maso_exec_patterns ?? []).slice(0, 8))
const execPollingRows = computed(() => (insights.value?.exec_polling ?? []).slice(0, 8))
const interruptedRows = computed(() => (insights.value?.interrupted_turns ?? []).slice(0, 8))
const retryStallRows = computed(() => (insights.value?.turn_retry_stalls ?? []).slice(0, 8))
const queueStallRows = computed(() => (insights.value?.queue_stalls ?? []).slice(0, 8))
const livenessRows = computed(() => (insights.value?.liveness_attention ?? []).slice(0, 8))
const injectionRows = computed(() => (insights.value?.first_turn_injection ?? []).slice(0, 8))
const contextRows = computed(() => (insights.value?.context_pressure ?? []).slice(0, 8))

const hasForensicDetails = computed(
  () =>
    execPatternRows.value.length > 0 ||
    execPollingRows.value.length > 0 ||
    interruptedRows.value.length > 0 ||
    retryStallRows.value.length > 0 ||
    queueStallRows.value.length > 0 ||
    livenessRows.value.length > 0 ||
    injectionRows.value.length > 0 ||
    contextRows.value.length > 0,
)

const activePlaybookCount = computed(
  () => allPlaybooks.value.filter((p) => p.active_24h_occurrences > 0).length,
)

function recordWindow(startedAt?: string | null, lastAt?: string | null): string {
  if (!startedAt && !lastAt) return ''
  const clock = (value?: string | null): string => {
    if (!value) return '—'
    const at = new Date(value)
    if (Number.isNaN(at.getTime())) return '—'
    return at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })
  }
  return `${clock(startedAt)} → ${clock(lastAt)}`
}

function providerSplitLabel(item: ActionablePlaybookItem): string[] {
  const entries = Object.entries(item.provider_occurrences ?? {})
  if (entries.length === 0) return []
  return entries
    .sort((a, b) => b[1] - a[1])
    .slice(0, 3)
    .map(([prov, hits]) => {
      const active = item.active_24h_by_provider?.[prov] ?? 0
      return active > 0 ? `${prov} ${hits} (${active} 24h)` : `${prov} ${hits}`
    })
}

function formatLastSeen(iso: string | null): string {
  if (!iso) return '—'
  const at = new Date(iso)
  if (Number.isNaN(at.getTime())) return '—'
  const diffMs = Date.now() - at.getTime()
  if (diffMs < 60_000) return 'just now'
  return `${formatDurationCompact(diffMs)} ago`
}

const highlightedDeltas = computed<TimingMetricDelta[]>(() => {
  if (!compare.value) return []
  return [
    ...(compare.value.quality_deltas ?? []),
    ...(compare.value.macro_deltas ?? []).slice(0, 4),
    ...(compare.value.forensic_deltas ?? []).slice(0, 4),
  ]
})

async function fetchJson<T>(url: string): Promise<T> {
  const resp = await fetch(url, { credentials: 'same-origin' })
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status}`)
  }
  return (await resp.json()) as T
}

async function loadEfficiency(forceRefresh = false) {
  syncFetchIdentity()
  const reqSeq = ++activeRequestSeq
  const range = props.selectedRange
  const cmpDays = compareDaysForRange(range)
  const rangeHit = !forceRefresh ? getRangeHit(range) : null
  const cmpHit = cmpDays === null ? null : !forceRefresh ? getCompareHit(cmpDays) : null

  if (!forceRefresh && rangeHit && (cmpDays === null || cmpHit !== null)) {
    overview.value = rangeHit.overview
    insights.value = rangeHit.insights
    compare.value = cmpDays === null ? null : cmpHit
    error.value = null
    isLoading.value = false
    emit('busy', false)
    return
  }

  isLoading.value = true
  emit('busy', true)
  error.value = null

  try {
    const qRange = encodeURIComponent(range)
    const refreshSuffix = forceRefresh ? '&refresh=true' : ''
    let ov: TimingOverviewReport
    let ins: TimingInsightsReport
    let cmp: TimingComparisonReport | null

    const bundleResp = await fetchJson<Partial<TimingBundleReport>>(
      `/api/timing/bundle?range=${qRange}${refreshSuffix}`,
    )
    if (bundleResp && typeof bundleResp === 'object' && bundleResp.overview && bundleResp.insights) {
      ov = bundleResp.overview
      ins = bundleResp.insights
      cmp = cmpDays === null ? null : (bundleResp.compare ?? null)
    } else {
      const ovPromise = rangeHit
        ? Promise.resolve(rangeHit.overview)
        : fetchJson<TimingOverviewReport>(`/api/timing/overview?range=${qRange}${refreshSuffix}`)
      const insPromise = rangeHit
        ? Promise.resolve(rangeHit.insights)
        : fetchJson<TimingInsightsReport>(`/api/timing/insights?range=${qRange}${refreshSuffix}`)
      const comparePromise: Promise<TimingComparisonReport | null> =
        cmpDays === null
          ? Promise.resolve(null)
          : cmpHit
            ? Promise.resolve(cmpHit)
            : fetchJson<TimingComparisonReport>(
                `/api/timing/compare?days=${cmpDays}${refreshSuffix}`,
              )

      ;[ov, ins, cmp] = await Promise.all([ovPromise, insPromise, comparePromise])
    }

    if (reqSeq !== activeRequestSeq) return
    setRangeHit(range, ov, ins)
    if (cmpDays !== null && cmp !== null) {
      setCompareHit(cmpDays, cmp)
    }
    overview.value = ov
    insights.value = ins
    compare.value = cmp
  } catch (err) {
    if (reqSeq !== activeRequestSeq) return
    error.value = err instanceof Error ? err.message : 'Failed to load timing diagnostics'
  } finally {
    if (reqSeq === activeRequestSeq) {
      isLoading.value = false
      emit('busy', false)
    }
  }
}

watch(
  () => props.selectedRange,
  () => {
    void loadEfficiency(false)
  },
)

watch(
  () => props.refreshSeq,
  () => {
    clearAll()
    void loadEfficiency(true)
  },
)

onMounted(() => {
  void loadEfficiency(false)
})

onBeforeUnmount(() => {
  activeRequestSeq += 1
  emit('busy', false)
})
</script>


<style scoped>
.efficiency-panel {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.efficiency-loading,
.efficiency-error {
  margin: 16px 18px;
  padding: 12px 14px;
  border-radius: var(--ch-radius-md, 8px);
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-canvas);
  font-size: 13px;
  color: var(--ch-color-text-muted);
}

.efficiency-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  color: var(--ch-color-danger, #ef4444);
}

.efficiency-retry-btn {
  height: 28px;
  padding: 0 10px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 6px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}

.efficiency-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding: 14px 18px 18px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.efficiency-status-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 9px 12px;
  border-radius: var(--ch-radius-md, 8px);
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-canvas);
}

.efficiency-status-strip--attention {
  border-color: color-mix(in srgb, #f59e0b 42%, var(--ch-color-border-muted));
  background: color-mix(in srgb, #f59e0b 7%, var(--ch-color-canvas));
}

.efficiency-status-strip--regressed {
  border-color: color-mix(in srgb, #ef4444 48%, var(--ch-color-border-muted));
  background: color-mix(in srgb, #ef4444 8%, var(--ch-color-canvas));
}

.efficiency-status-strip--steady {
  border-color: color-mix(in srgb, #10b981 36%, var(--ch-color-border-muted));
  background: color-mix(in srgb, #10b981 6%, var(--ch-color-canvas));
}

.efficiency-status-strip--confounded {
  border-color: color-mix(in srgb, #6366f1 36%, var(--ch-color-border-muted));
  background: color-mix(in srgb, #6366f1 6%, var(--ch-color-canvas));
}

.status-strip-main {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1;
  flex-wrap: wrap;
}

.status-pill {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  flex-shrink: 0;
}

.status-pill--steady {
  background: color-mix(in srgb, #10b981 18%, var(--ch-color-surface-control));
}

.status-pill--attention {
  background: color-mix(in srgb, #f59e0b 22%, var(--ch-color-surface-control));
}

.status-pill--regressed {
  background: color-mix(in srgb, #ef4444 22%, var(--ch-color-surface-control));
}

.status-pill--confounded {
  background: color-mix(in srgb, #6366f1 22%, var(--ch-color-surface-control));
}

.status-headline {
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.35;
}

.status-dot-note {
  font-size: 11px;
  color: var(--ch-color-text-muted);
  white-space: nowrap;
}

.efficiency-kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}

.eff-kpi-card {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 8px);
  background: var(--ch-color-canvas);
  min-width: 0;
}

.eff-kpi-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.eff-kpi-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-muted);
}

.eff-kpi-tag {
  font-size: 10px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
}

.eff-kpi-value {
  font-size: 19px;
  font-weight: 700;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
}

.eff-kpi-sub {
  font-size: 11px;
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
  line-height: 1.35;
}

.phase-split-bar {
  display: flex;
  height: 4px;
  border-radius: 999px;
  overflow: hidden;
  background: var(--ch-color-surface-control);
}

.phase-seg {
  display: block;
  height: 100%;
}

.phase-seg--llm {
  background: var(--ch-color-accent, #3b82f6);
}

.phase-seg--tool {
  background: #10b981;
}

.phase-seg--other {
  background: #f59e0b;
}

.efficiency-playbooks-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.section-head h4 {
  margin: 0;
  font-size: 13px;
  font-weight: 700;
}

.section-meta {
  font-size: 11px;
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
}

.efficiency-empty-card {
  padding: 14px;
  border: 1px dashed var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 8px);
  font-size: 12px;
  color: var(--ch-color-text-muted);
  text-align: center;
}

.playbook-cards {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.playbook-card {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 10px 12px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 8px);
  background: var(--ch-color-canvas);
}

.playbook-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.playbook-title-wrap {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.playbook-rank {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 19px;
  padding: 0 6px;
  border-radius: 5px;
  font-size: 11px;
  font-weight: 700;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  flex-shrink: 0;
}

.playbook-rank--high {
  background: color-mix(in srgb, #f59e0b 22%, var(--ch-color-surface-control));
}

.playbook-title {
  font-size: 13px;
  font-weight: 700;
}

.playbook-save-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 14%, var(--ch-color-surface-control));
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.playbook-line {
  margin: 0;
  font-size: 12px;
  line-height: 1.4;
  color: var(--ch-color-text-muted);
}

.playbook-line--fix {
  color: var(--ch-color-text);
}

.playbook-line-label {
  font-weight: 700;
}

.playbook-evidence-fold {
  margin-top: 2px;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.playbook-evidence-fold summary {
  cursor: pointer;
  font-weight: 600;
  user-select: none;
}

.evidence-list {
  margin: 5px 0 0;
  padding-left: 16px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.evidence-list code {
  margin-left: 6px;
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--ch-color-surface-control);
  font-size: 10.5px;
}

.ev-meta {
  margin-left: 4px;
  color: var(--ch-color-text-muted);
}

.efficiency-folds {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.efficiency-fold {
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 8px);
  background: var(--ch-color-canvas);
}

.efficiency-fold-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  padding: 9px 12px;
  font-size: 12px;
  font-weight: 700;
  cursor: pointer;
  user-select: none;
}

.fold-summary-meta {
  font-size: 11px;
  font-weight: 500;
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
}

.efficiency-fold-body {
  padding: 0 12px 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.fold-note {
  margin: 0;
  font-size: 11.5px;
  color: var(--ch-color-text-muted);
}

.delta-table-wrap {
  overflow-x: auto;
}

.delta-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}

.delta-table th,
.delta-table td {
  padding: 5px 6px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  text-align: left;
}

.delta-table th {
  color: var(--ch-color-text-muted);
  font-weight: 600;
}

.ci-note {
  margin-left: 4px;
  color: var(--ch-color-text-muted);
}

.verdict-pill {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  background: var(--ch-color-surface-control);
}

.verdict-pill--improved {
  background: color-mix(in srgb, #10b981 20%, var(--ch-color-surface-control));
}

.verdict-pill--regressed {
  background: color-mix(in srgb, #ef4444 20%, var(--ch-color-surface-control));
}

.fold-subsection {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.efficiency-recency-strip {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 7px 10px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 8px);
  background: color-mix(in srgb, var(--ch-color-surface-control) 65%, transparent);
  font-size: 11.5px;
}

.recency-title {
  font-weight: 700;
  color: var(--ch-color-text-muted);
}

.recency-pill {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
}

.recency-pill--active {
  background: color-mix(in srgb, #f59e0b 26%, transparent);
  color: var(--ch-color-text);
}

.recency-pill--calm {
  background: color-mix(in srgb, #10b981 22%, transparent);
  color: var(--ch-color-text);
}

.recency-metric {
  color: var(--ch-color-text);
}

.recency-metric--muted {
  color: var(--ch-color-text-muted);
}

.playbook-tags {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.playbook-active-badge {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  background: color-mix(in srgb, #f59e0b 26%, transparent);
  color: var(--ch-color-text);
}

.playbook-stale-badge {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  background: color-mix(in srgb, var(--ch-color-border-muted) 45%, transparent);
  color: var(--ch-color-text-muted);
}

.playbook-provider-chip {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 11px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.playbook-last-seen {
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.forensic-kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 6px;
}

.forensic-kpi {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 8px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm, 6px);
  background: var(--ch-color-canvas);
}

.forensic-kpi-label {
  font-size: 10.5px;
  color: var(--ch-color-text-muted);
}

.forensic-kpi-value {
  font-size: 13px;
  color: var(--ch-color-text);
}

.fold-subsection h5 {
  margin: 2px 0;
  font-size: 11.5px;
  font-weight: 700;
  color: var(--ch-color-text-muted);
}

.compact-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 11.5px;
  padding: 3px 0;
  border-bottom: 1px dashed color-mix(in srgb, var(--ch-color-border-muted) 65%, transparent);
}

.compact-row-metric {
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
}

.prov-name {
  text-transform: uppercase;
}

@media (max-width: 720px) {
  .efficiency-kpis {
    grid-template-columns: 1fr;
  }

  .status-dot-note {
    white-space: normal;
  }
}
</style>
