<template>
  <section
    v-if="visible && activeGoal"
    class="goal-cross-review-card"
    :data-verdict="latestRound?.verdict ?? 'REVIEWING'"
    data-testid="goal-cross-review-card"
    aria-label="Cross-review report"
  >
    <!-- Cold-start R1 blind review in progress before any round has finished -->
    <template v-if="!latestRound && activeGoal.strict_review_in_progress">
      <header class="gcr-header">
        <div class="gcr-title-group">
          <span class="gcr-eyebrow">{{ presetTitle }} · Round 1/{{ maxRounds }}</span>
          <span class="gcr-badge gcr-badge--reviewing">Blind reviewing</span>
        </div>
        <button
          v-if="liveReviewerChip"
          type="button"
          class="gcr-open-btn"
          data-testid="open-live-cross-review-session"
          @click="jumpToLiveReviewer"
        >
          Open review session
        </button>
      </header>
      <p
        class="gcr-summary"
        data-testid="cross-review-live-status"
      >
        {{ activeGoal.status_message || 'Auditing the current branch diff (merge-base..HEAD) in an isolated read-only reviewer session.' }}
      </p>
    </template>

    <!-- Completed round(s) report -->
    <template v-else-if="latestRound">
      <header class="gcr-header">
        <div class="gcr-title-group">
          <span class="gcr-eyebrow">{{ presetTitle }} · Round {{ latestRound.round_number }}/{{ maxRounds }}</span>
          <span
            :class="['gcr-badge', latestRound.verdict === 'PASS' ? 'gcr-badge--pass' : 'gcr-badge--block']"
            data-testid="cross-review-verdict"
          >
            {{ latestRound.verdict }}
          </span>
          <span
            class="gcr-reviewer"
            data-testid="cross-review-reviewer"
          >
            {{ formatCrossReviewerLabel(latestRound.reviewer_provider, latestRound.reviewer_model) }}
          </span>
        </div>
        <button
          v-if="canOpenCrossReviewSession(latestRound)"
          type="button"
          class="gcr-open-btn"
          data-testid="open-cross-review-session"
          :disabled="openingRoundKey === roundKey(latestRound)"
          @click="openRoundSession(latestRound)"
        >
          Open review session
        </button>
      </header>

      <p
        v-if="latestRound.reviewed_scope"
        class="gcr-scope"
        data-testid="cross-review-scope"
      >
        <span class="gcr-scope-label">Coverage:</span>
        <code>{{ latestRound.reviewed_scope }}</code>
      </p>

      <p
        class="gcr-summary"
        data-testid="cross-review-summary"
      >
        {{ latestRound.summary }}
      </p>

      <div
        v-if="latestPartitions.blockers.length"
        class="gcr-findings-group gcr-findings-group--blockers"
        data-testid="cross-review-blockers"
      >
        <strong class="gcr-findings-heading">
          Blocking findings ({{ latestPartitions.blockers.length }})
        </strong>
        <ul class="gcr-findings-list">
          <li
            v-for="(finding, idx) in latestPartitions.blockers"
            :key="`b-${idx}`"
            class="gcr-finding-item"
          >
            <div class="gcr-finding-main">
              <span class="gcr-severity gcr-severity--blocker">{{ finding.severity }}</span>
              <code
                v-if="finding.file"
                class="gcr-file"
              >{{ finding.file }}</code>
              <span class="gcr-finding-text">{{ finding.summary }}</span>
            </div>
            <p
              v-if="finding.fix"
              class="gcr-finding-fix"
            >
              <b>Fix:</b> {{ finding.fix }}
            </p>
          </li>
        </ul>
      </div>

      <div
        v-if="latestPartitions.suggestions.length"
        class="gcr-findings-group gcr-findings-group--suggestions"
        data-testid="cross-review-suggestions"
      >
        <strong class="gcr-findings-heading">
          Slimming &amp; advisory suggestions ({{ latestPartitions.suggestions.length }})
        </strong>
        <ul class="gcr-findings-list">
          <li
            v-for="(finding, idx) in latestPartitions.suggestions"
            :key="`s-${idx}`"
            class="gcr-finding-item"
          >
            <div class="gcr-finding-main">
              <span class="gcr-severity gcr-severity--suggestion">{{ finding.severity }}</span>
              <code
                v-if="finding.file"
                class="gcr-file"
              >{{ finding.file }}</code>
              <span class="gcr-finding-text">{{ finding.summary }}</span>
            </div>
            <p
              v-if="finding.fix"
              class="gcr-finding-fix"
            >
              <b>Suggestion:</b> {{ finding.fix }}
            </p>
          </li>
        </ul>
      </div>

      <p
        v-else-if="latestRound.verdict === 'PASS' && !latestPartitions.blockers.length"
        class="gcr-clean-note"
      >
        No blocking defects or structural slimming items remained.
      </p>

      <div
        v-if="activeGoal.strict_review_in_progress"
        class="gcr-followup-banner"
        role="status"
      >
        <span>Re-reviewing round {{ rounds.length + 1 }}/{{ maxRounds }}…</span>
        <button
          v-if="liveReviewerChip"
          type="button"
          class="gcr-link-btn"
          @click="jumpToLiveReviewer"
        >
          Open live reviewer
        </button>
      </div>

      <div
        v-if="earlierRounds.length"
        class="gcr-earlier"
      >
        <button
          type="button"
          class="gcr-earlier-toggle"
          :aria-expanded="showEarlier ? 'true' : 'false'"
          data-testid="toggle-earlier-review-rounds"
          @click="showEarlier = !showEarlier"
        >
          {{ showEarlier ? 'Hide' : 'Show' }} {{ earlierRounds.length }} earlier {{ earlierRounds.length === 1 ? 'round' : 'rounds' }}
        </button>
        <div
          v-if="showEarlier"
          class="gcr-earlier-list"
        >
          <div
            v-for="round in earlierRounds"
            :key="roundKey(round)"
            class="gcr-earlier-item"
          >
            <div class="gcr-earlier-head">
              <span>
                <b>Round {{ round.round_number }} · {{ round.verdict }}</b>
                ({{ formatCrossReviewerLabel(round.reviewer_provider, round.reviewer_model) }})
              </span>
              <button
                v-if="canOpenCrossReviewSession(round)"
                type="button"
                class="gcr-link-btn"
                :disabled="openingRoundKey === roundKey(round)"
                @click="openRoundSession(round)"
              >
                Open review session
              </button>
            </div>
            <p
              v-if="round.reviewed_scope"
              class="gcr-scope"
            >
              <span class="gcr-scope-label">Coverage:</span>
              <code>{{ round.reviewed_scope }}</code>
            </p>
            <p class="gcr-earlier-summary">
              {{ round.summary }}
            </p>
            <ul
              v-if="round.findings?.length"
              class="gcr-earlier-findings"
            >
              <li
                v-for="(finding, fIdx) in round.findings"
                :key="fIdx"
              >
                <b>[{{ finding.severity }}]</b>
                <code v-if="finding.file"> {{ finding.file }}</code>
                — {{ finding.summary }}
                <span v-if="finding.fix"> ({{ finding.severity === 'P0' || finding.severity === 'P1' ? 'Fix' : 'Suggestion' }}: {{ finding.fix }})</span>
              </li>
            </ul>
          </div>
        </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, inject, ref } from 'vue'
import { useAppStore } from '@/stores/appStore'
import { useTerminalStore } from '@/stores/terminalStore'
import type { ChatGoal, ChatGoalStrictReviewRound } from '@/types'
import { chatGoalKey, chatIdentityKey } from '../owners'
import { findDockChip, useSubagentDock } from '../controllers/subagentDock'
import {
  canOpenCrossReviewSession,
  formatCrossReviewPresetTitle,
  formatCrossReviewerLabel,
  isCrossReviewTimelineVisible,
  openCrossReviewSession,
  partitionCrossReviewFindings,
} from '../presentation/crossReviewSession'

const props = defineProps<{
  goal?: ChatGoal | null
  managedChat?: boolean
}>()

const goalOwner = inject(chatGoalKey, null)
const identityOwner = inject(chatIdentityKey, null)
const dock = useSubagentDock()
const terminalStore = useTerminalStore()
const appStore = useAppStore()

const showEarlier = ref(false)
const openingRoundKey = ref<string | null>(null)

const activeGoal = computed<ChatGoal | null>(() =>
  props.goal !== undefined ? props.goal : (goalOwner?.goal.value ?? null),
)

const isManaged = computed<boolean>(() =>
  props.managedChat !== undefined ? props.managedChat : Boolean(identityOwner?.isManagedChat.value),
)

const visible = computed(() => isCrossReviewTimelineVisible(activeGoal.value, isManaged.value))

const rounds = computed<ChatGoalStrictReviewRound[]>(() =>
  activeGoal.value?.strict_review_history ?? [],
)

const latestRound = computed<ChatGoalStrictReviewRound | null>(() =>
  rounds.value.length > 0 ? rounds.value[rounds.value.length - 1] : null,
)

const earlierRounds = computed<ChatGoalStrictReviewRound[]>(() =>
  rounds.value.length > 1 ? rounds.value.slice(0, -1).reverse() : [],
)

const latestPartitions = computed(() =>
  partitionCrossReviewFindings(latestRound.value?.findings),
)

const presetTitle = computed(() =>
  formatCrossReviewPresetTitle(activeGoal.value?.strict_review_preset),
)

const maxRounds = computed(() =>
  Math.max(
    activeGoal.value?.strict_review_max_rounds ?? 3,
    activeGoal.value?.strict_review_rounds ?? 0,
    activeGoal.value?.strict_review_in_progress ? (activeGoal.value?.strict_review_rounds ?? 0) + 1 : 0,
  ),
)

const liveReviewerChip = computed(() =>
  findDockChip(dock, activeGoal.value?.strict_review_subagent_id ?? null),
)

function roundKey(round: ChatGoalStrictReviewRound): string {
  return `${round.cycle ?? 1}-${round.round_number}`
}

async function jumpToLiveReviewer(): Promise<void> {
  if (liveReviewerChip.value && dock) {
    await dock.jump(liveReviewerChip.value)
  }
}

async function openRoundSession(round: ChatGoalStrictReviewRound): Promise<void> {
  const key = roundKey(round)
  if (openingRoundKey.value === key) return
  openingRoundKey.value = key
  try {
    await openCrossReviewSession(round, {
      dock,
      terminalStore,
      appStore,
    })
  } finally {
    if (openingRoundKey.value === key) openingRoundKey.value = null
  }
}
</script>

<style scoped>
.goal-cross-review-card {
  display: grid;
  gap: 10px;
  margin: 10px 0 6px;
  padding: 12px 14px;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-md);
  background: var(--ch-color-surface);
  color: var(--ch-color-text);
  font-size: 12.5px;
  line-height: 1.45;
}
.goal-cross-review-card[data-verdict='PASS'] {
  border-color: color-mix(in srgb, var(--ch-color-success, #30a46c) 45%, var(--ch-color-border-strong));
}
.goal-cross-review-card[data-verdict='BLOCK'] {
  border-color: color-mix(in srgb, var(--ch-color-warning, #e0a800) 50%, var(--ch-color-border-strong));
}
.gcr-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.gcr-title-group {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}
.gcr-eyebrow {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  color: var(--ch-color-text-strong);
}
.gcr-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.03em;
  border: 1px solid var(--ch-color-border);
  background: var(--ch-color-surface-sunken);
  color: var(--ch-color-text-strong);
}
.gcr-badge--pass {
  border-color: color-mix(in srgb, var(--ch-color-success, #30a46c) 55%, var(--ch-color-border));
  background: color-mix(in srgb, var(--ch-color-success, #30a46c) 14%, var(--ch-color-surface));
  color: var(--ch-color-text-strong);
}
.gcr-badge--block {
  border-color: color-mix(in srgb, var(--ch-color-warning, #e0a800) 55%, var(--ch-color-border));
  background: color-mix(in srgb, var(--ch-color-warning, #e0a800) 15%, var(--ch-color-surface));
  color: var(--ch-color-text-strong);
}
.gcr-badge--reviewing {
  border-color: var(--ch-color-accent-ring-strong);
  background: var(--ch-color-accent-soft);
  color: var(--ch-color-text-selected);
}
.gcr-reviewer {
  font-family: var(--ch-font-mono);
  font-size: 11.5px;
  color: var(--ch-color-text-muted);
  overflow-wrap: anywhere;
}
.gcr-open-btn {
  padding: 4px 10px;
  border: 1px solid var(--ch-color-border-strong);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-accent);
  font: inherit;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}
.gcr-open-btn:hover:not(:disabled) {
  background: var(--ch-color-surface-control-hover);
}
.gcr-open-btn:disabled {
  opacity: 0.6;
  cursor: default;
}
.gcr-scope {
  margin: 0;
  display: flex;
  align-items: baseline;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11.5px;
  color: var(--ch-color-text-muted);
}
.gcr-scope-label {
  font-weight: 600;
  color: var(--ch-color-text-strong);
}
.gcr-scope code,
.gcr-file {
  font-family: var(--ch-font-mono);
  font-size: 11px;
  padding: 1px 5px;
  border-radius: var(--ch-radius-sm, 4px);
  background: var(--ch-color-surface-sunken);
  color: var(--ch-color-text-strong);
  overflow-wrap: anywhere;
}
.gcr-summary {
  margin: 0;
  color: var(--ch-color-text);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.gcr-findings-group {
  display: grid;
  gap: 6px;
  padding: 8px 10px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-sunken);
}
.gcr-findings-heading {
  font-size: 11.5px;
  font-weight: 650;
  color: var(--ch-color-text-strong);
}
.gcr-findings-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 7px;
}
.gcr-finding-item {
  display: grid;
  gap: 3px;
}
.gcr-finding-main {
  display: flex;
  align-items: baseline;
  gap: 6px;
  flex-wrap: wrap;
}
.gcr-severity {
  display: inline-flex;
  align-items: center;
  padding: 0 5px;
  border-radius: 4px;
  font-family: var(--ch-font-mono);
  font-size: 10.5px;
  font-weight: 700;
  border: 1px solid var(--ch-color-border);
  color: var(--ch-color-text-strong);
  background: var(--ch-color-surface);
}
.gcr-severity--blocker {
  border-color: color-mix(in srgb, var(--ch-color-danger, #e5484d) 55%, var(--ch-color-border));
}
.gcr-severity--suggestion {
  border-color: var(--ch-color-accent-ring-strong);
}
.gcr-finding-text {
  color: var(--ch-color-text);
  overflow-wrap: anywhere;
}
.gcr-finding-fix {
  margin: 0;
  padding-left: 4px;
  font-size: 11.5px;
  color: var(--ch-color-text-muted);
  overflow-wrap: anywhere;
}
.gcr-clean-note {
  margin: 0;
  font-size: 11.5px;
  color: var(--ch-color-text-muted);
}
.gcr-followup-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  padding: 6px 10px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-sunken);
  font-size: 11.5px;
  color: var(--ch-color-text-muted);
}
.gcr-earlier {
  display: grid;
  gap: 8px;
  padding-top: 6px;
  border-top: 1px solid var(--ch-color-border-muted);
}
.gcr-earlier-toggle,
.gcr-link-btn {
  justify-self: start;
  padding: 2px 8px;
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-accent);
  font: inherit;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
}
.gcr-earlier-toggle:hover,
.gcr-link-btn:hover:not(:disabled) {
  background: var(--ch-color-surface-control-hover);
}
.gcr-earlier-list {
  display: grid;
  gap: 8px;
}
.gcr-earlier-item {
  display: grid;
  gap: 4px;
  padding: 8px 10px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm);
  background: var(--ch-color-surface-sunken);
  font-size: 11.5px;
}
.gcr-earlier-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.gcr-earlier-summary {
  margin: 0;
  color: var(--ch-color-text-muted);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.gcr-earlier-findings {
  margin: 2px 0 0 16px;
  padding: 0;
  color: var(--ch-color-text-muted);
}
@media (max-width: 640px), (pointer: coarse) {
  .gcr-open-btn,
  .gcr-earlier-toggle,
  .gcr-link-btn {
    min-height: 44px;
    min-width: 44px;
    padding: 8px 12px;
  }
}
</style>
