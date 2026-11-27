<template>
  <div
    ref="rootRef"
    class="token-usage-menu"
  >
    <button
      ref="triggerRef"
      type="button"
      class="token-usage-summary"
      title="Token usage"
      aria-label="Token usage"
      aria-haspopup="dialog"
      :aria-expanded="isOpen"
      @click="openModal"
    >
      <svg
        class="token-usage-icon"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="1.8"
        stroke-linecap="round"
        stroke-linejoin="round"
        aria-hidden="true"
        focusable="false"
      >
        <path d="M4 19h16" />
        <path d="M7 15v-5" />
        <path d="M12 15V7" />
        <path d="M17 15v-8" />
      </svg>
      <div>
        <span>Token usage</span>
        <strong>{{ summaryText }}</strong>
      </div>
    </button>

    <Teleport
      :to="teleportTarget"
      :disabled="!teleportTarget"
    >
      <div
        v-if="isOpen"
        class="token-usage-backdrop"
        @click.self="closeModal"
        @keydown.esc.stop.prevent="closeModal"
      >
        <div
          ref="modalRef"
          class="token-usage-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="token-usage-modal-title"
          tabindex="-1"
        >
          <div class="token-usage-header">
            <div class="token-usage-title-group">
              <h3 id="token-usage-modal-title">
                Token usage
              </h3>
              <span>By Chat, Workspace Task, Model &amp; Child-Agent Work</span>
            </div>
            <div class="token-usage-actions">
              <button
                type="button"
                class="token-usage-btn"
                :disabled="isLoading"
                aria-label="Refresh token usage"
                @click="fetchUsage"
              >
                {{ isLoading ? 'Refreshing…' : 'Refresh' }}
              </button>
              <button
                ref="closeButtonRef"
                type="button"
                class="token-usage-btn"
                aria-label="Close token usage"
                @click="closeModal"
              >
                Close
              </button>
            </div>
          </div>

          <div
            v-if="error"
            class="token-usage-error"
            role="alert"
          >
            <span>{{ error }}</span>
            <button
              type="button"
              class="token-usage-btn"
              @click="fetchUsage"
            >
              Retry
            </button>
          </div>

          <template v-if="data">
            <!-- Top summary KPI cards -->
            <div class="token-usage-kpis">
              <div class="kpi-card">
                <span class="kpi-label">Effective Total (Uncached In + Out)</span>
                <strong
                  class="kpi-value"
                  :title="`${formatExactTokens(data.totals.total)} tokens`"
                >{{ formatTokenCount(data.totals.total) }}</strong>
                <small class="kpi-sub">Gross: {{ formatTokenCount(data.totals.gross_total) }} tokens</small>
              </div>
              <div class="kpi-card">
                <span class="kpi-label">Input &amp; Cache Hits</span>
                <strong
                  class="kpi-value"
                  :title="`Total Input: ${formatExactTokens(data.totals.input)} | Cached: ${formatExactTokens(data.totals.cached)}`"
                >{{ formatTokenCount(data.totals.input) }}</strong>
                <small class="kpi-sub">
                  Cached: {{ formatTokenCount(data.totals.cached) }}
                  <template v-if="cacheHitPercent(data.totals) !== null">
                    ({{ cacheHitPercent(data.totals) }}%)
                  </template>
                  <template v-if="data.totals.cache_write > 0">
                    · Write {{ formatTokenCount(data.totals.cache_write) }}
                  </template>
                </small>
              </div>
              <div class="kpi-card">
                <span class="kpi-label">Output &amp; Reasoning</span>
                <strong
                  class="kpi-value"
                  :title="`Output: ${formatExactTokens(data.totals.output)} | Reasoning: ${formatExactTokens(data.totals.reasoning)}`"
                >{{ formatTokenCount(data.totals.output) }}</strong>
                <small class="kpi-sub">
                  Reasoning: {{ formatTokenCount(data.totals.reasoning) }}
                </small>
              </div>
              <div class="kpi-card">
                <span class="kpi-label">Child-Agent Work &amp; Coverage</span>
                <strong
                  class="kpi-value"
                  :title="`Child-Agent Effective Total: ${formatExactTokens(data.child_totals.total)}`"
                >{{ formatTokenCount(data.child_totals.total) }}</strong>
                <small class="kpi-sub">
                  {{ data.metered_turns }}/{{ data.total_turns }} turns metered
                  <span
                    class="coverage-pill"
                    :class="`coverage-pill--${data.coverage}`"
                  >{{ coverageBadgeLabel(data.coverage) }}</span>
                </small>
              </div>
            </div>

            <!-- Tabs & Search filter -->
            <div class="token-usage-toolbar">
              <div
                class="token-usage-tabs"
                role="tablist"
                aria-label="Token usage breakdown dimension"
              >
                <button
                  type="button"
                  role="tab"
                  :aria-selected="activeTab === 'chats'"
                  :class="['token-tab-btn', { active: activeTab === 'chats' }]"
                  @click="activeTab = 'chats'"
                >
                  By Chat ({{ data.by_chat.length }})
                </button>
                <button
                  type="button"
                  role="tab"
                  :aria-selected="activeTab === 'tasks'"
                  :class="['token-tab-btn', { active: activeTab === 'tasks' }]"
                  @click="activeTab = 'tasks'"
                >
                  By Task ({{ data.by_task.length }})
                </button>
                <button
                  type="button"
                  role="tab"
                  :aria-selected="activeTab === 'models'"
                  :class="['token-tab-btn', { active: activeTab === 'models' }]"
                  @click="activeTab = 'models'"
                >
                  By Model ({{ data.by_model.length }})
                </button>
                <button
                  type="button"
                  role="tab"
                  :aria-selected="activeTab === 'children'"
                  :class="['token-tab-btn', { active: activeTab === 'children' }]"
                  @click="activeTab = 'children'"
                >
                  Child Agents ({{ data.child_agents.length }})
                </button>
              </div>
              <input
                v-model="filterQuery"
                type="search"
                class="token-usage-filter"
                placeholder="Filter by name, model, or provider…"
                aria-label="Filter token usage rows"
              >
            </div>

            <div class="token-usage-body">
              <!-- BY CHAT -->
              <template v-if="activeTab === 'chats'">
                <div
                  v-if="filteredChats.length === 0"
                  class="token-usage-empty"
                >
                  No matching Chats with recorded turns.
                </div>
                <div
                  v-else
                  class="usage-list"
                >
                  <details
                    v-for="chat in filteredChats"
                    :key="chat.session_id"
                    class="usage-item"
                    :data-chat-id="chat.chat_id"
                  >
                    <summary class="usage-item-summary">
                      <div class="usage-item-main">
                        <div class="usage-item-title-row">
                          <strong class="usage-item-title">{{ chat.title }}</strong>
                          <span class="provider-tag">{{ chat.provider }}</span>
                          <span
                            v-if="chat.model"
                            class="model-tag"
                          >{{ chat.model }}</span>
                          <span
                            v-if="chat.workspace_name"
                            class="ws-tag"
                          >{{ chat.workspace_name }}</span>
                          <span
                            class="coverage-pill"
                            :class="`coverage-pill--${chat.coverage}`"
                            :title="chat.coverage_note"
                          >{{ coverageBadgeLabel(chat.coverage) }}</span>
                        </div>
                        <div class="usage-item-sub">
                          <span>{{ chat.metered_turns }}/{{ chat.turns }} turns metered</span>
                          <span v-if="chat.child_count > 0">· {{ chat.child_count }} child agent(s) ({{ formatTokenCount(chat.child_usage.total) }})</span>
                          <span v-if="chat.unmetered_turns > 0">· {{ chat.unmetered_turns }} unmetered</span>
                        </div>
                      </div>
                      <div class="usage-item-metrics">
                        <div class="metric-col">
                          <small>Input</small>
                          <strong :title="formatExactTokens(chat.usage.input)">{{ formatTokenCount(chat.usage.input) }}</strong>
                        </div>
                        <div class="metric-col">
                          <small>Cached</small>
                          <strong :title="formatExactTokens(chat.usage.cached)">
                            {{ formatTokenCount(chat.usage.cached) }}
                          </strong>
                        </div>
                        <div class="metric-col">
                          <small>Output</small>
                          <strong :title="formatExactTokens(chat.usage.output)">{{ formatTokenCount(chat.usage.output) }}</strong>
                        </div>
                        <div class="metric-col metric-col--total">
                          <small>Effective</small>
                          <strong :title="`Effective: ${formatExactTokens(chat.usage.total)} | Gross: ${formatExactTokens(chat.usage.gross_total)}`">
                            {{ formatTokenCount(chat.usage.total) }}
                          </strong>
                        </div>
                      </div>
                    </summary>
                    <div class="usage-item-details">
                      <p class="usage-detail-note">
                        {{ chat.coverage_note }}
                      </p>
                      <div class="usage-split-grid">
                        <div>
                          <span>Main Agent</span>
                          <strong>
                            In {{ formatTokenCount(chat.main_usage.input) }} ·
                            Cache {{ formatTokenCount(chat.main_usage.cached) }}
                            <template v-if="chat.main_usage.cache_write > 0">
                              (Write {{ formatTokenCount(chat.main_usage.cache_write) }})
                            </template> ·
                            Out {{ formatTokenCount(chat.main_usage.output) }}
                            <template v-if="chat.main_usage.reasoning > 0">
                              (Reasoning {{ formatTokenCount(chat.main_usage.reasoning) }})
                            </template> ·
                            Total {{ formatTokenCount(chat.main_usage.total) }}
                          </strong>
                        </div>
                        <div v-if="chat.child_count > 0">
                          <span>Child Agents ({{ chat.child_count }})</span>
                          <strong>
                            In {{ formatTokenCount(chat.child_usage.input) }} ·
                            Cache {{ formatTokenCount(chat.child_usage.cached) }} ·
                            Out {{ formatTokenCount(chat.child_usage.output) }} ·
                            Total {{ formatTokenCount(chat.child_usage.total) }}
                          </strong>
                        </div>
                      </div>
                      <div
                        v-if="chat.by_model.length > 0"
                        class="usage-subtable"
                      >
                        <div class="usage-subtable-title">
                          Model Breakdown
                        </div>
                        <div
                          v-for="m in chat.by_model"
                          :key="`${m.provider}:${m.model}`"
                          class="usage-subrow"
                        >
                          <span>
                            <strong>{{ m.model }}</strong>
                            <small>({{ m.provider }}, {{ m.turns }} turns)</small>
                          </span>
                          <span>
                            In {{ formatTokenCount(m.usage.input) }} ·
                            Cache {{ formatTokenCount(m.usage.cached) }} ·
                            Out {{ formatTokenCount(m.usage.output) }} ·
                            <strong>{{ formatTokenCount(m.usage.total) }}</strong>
                          </span>
                        </div>
                      </div>
                      <div
                        v-if="chat.children.length > 0"
                        class="usage-subtable"
                      >
                        <div class="usage-subtable-title">
                          Child-Agent Work
                        </div>
                        <div
                          v-for="child in chat.children"
                          :key="child.id"
                          class="usage-subrow"
                        >
                          <span>
                            <strong>{{ child.label }}</strong>
                            <small>({{ child.kind === 'hub_subagent' ? 'Hub subagent' : 'Native sub-thread' }}<template v-if="child.model"> · {{ child.model }}</template>)</small>
                          </span>
                          <span>
                            In {{ formatTokenCount(child.usage.input) }} ·
                            Cache {{ formatTokenCount(child.usage.cached) }} ·
                            Out {{ formatTokenCount(child.usage.output) }} ·
                            <strong>{{ formatTokenCount(child.usage.total) }}</strong>
                          </span>
                        </div>
                      </div>
                    </div>
                  </details>
                </div>
              </template>

              <!-- BY TASK -->
              <template v-else-if="activeTab === 'tasks'">
                <div
                  v-if="filteredTasks.length === 0"
                  class="token-usage-empty"
                >
                  No matching Workspace Tasks.
                </div>
                <div
                  v-else
                  class="usage-list"
                >
                  <details
                    v-for="task in filteredTasks"
                    :key="task.task_id"
                    class="usage-item"
                    :data-task-id="task.task_id"
                  >
                    <summary class="usage-item-summary">
                      <div class="usage-item-main">
                        <div class="usage-item-title-row">
                          <strong class="usage-item-title">{{ task.title }}</strong>
                          <span class="ws-tag">{{ task.workspace_name }}</span>
                          <span class="provider-tag">{{ task.status }}</span>
                          <span
                            class="coverage-pill"
                            :class="`coverage-pill--${task.coverage}`"
                            :title="task.coverage_note"
                          >{{ coverageBadgeLabel(task.coverage) }}</span>
                        </div>
                        <div class="usage-item-sub">
                          <span>{{ task.metered_turns }}/{{ task.turns }} turns metered</span>
                          <span v-if="task.child_count > 0">· {{ task.child_count }} child/reviewer agent(s) ({{ formatTokenCount(task.child_usage.total) }})</span>
                          <span v-if="task.unmetered_turns > 0">· {{ task.unmetered_turns }} unmetered</span>
                        </div>
                      </div>
                      <div class="usage-item-metrics">
                        <div class="metric-col">
                          <small>Input</small>
                          <strong :title="formatExactTokens(task.usage.input)">{{ formatTokenCount(task.usage.input) }}</strong>
                        </div>
                        <div class="metric-col">
                          <small>Cached</small>
                          <strong :title="formatExactTokens(task.usage.cached)">{{ formatTokenCount(task.usage.cached) }}</strong>
                        </div>
                        <div class="metric-col">
                          <small>Output</small>
                          <strong :title="formatExactTokens(task.usage.output)">{{ formatTokenCount(task.usage.output) }}</strong>
                        </div>
                        <div class="metric-col metric-col--total">
                          <small>Effective</small>
                          <strong :title="`Effective: ${formatExactTokens(task.usage.total)} | Gross: ${formatExactTokens(task.usage.gross_total)}`">
                            {{ formatTokenCount(task.usage.total) }}
                          </strong>
                        </div>
                      </div>
                    </summary>
                    <div class="usage-item-details">
                      <p class="usage-detail-note">
                        {{ task.coverage_note }}
                      </p>
                      <div class="usage-split-grid">
                        <div>
                          <span>Worker Session</span>
                          <strong>
                            In {{ formatTokenCount(task.worker_usage.input) }} ·
                            Cache {{ formatTokenCount(task.worker_usage.cached) }} ·
                            Out {{ formatTokenCount(task.worker_usage.output) }} ·
                            Total {{ formatTokenCount(task.worker_usage.total) }}
                          </strong>
                        </div>
                        <div v-if="task.reviewer_usage.total > 0 || task.review_session_id">
                          <span>Independent Reviewer</span>
                          <strong>
                            In {{ formatTokenCount(task.reviewer_usage.input) }} ·
                            Cache {{ formatTokenCount(task.reviewer_usage.cached) }} ·
                            Out {{ formatTokenCount(task.reviewer_usage.output) }} ·
                            Total {{ formatTokenCount(task.reviewer_usage.total) }}
                          </strong>
                        </div>
                        <div v-if="task.child_count > 0">
                          <span>All Child &amp; Review Work ({{ task.child_count }})</span>
                          <strong>
                            In {{ formatTokenCount(task.child_usage.input) }} ·
                            Cache {{ formatTokenCount(task.child_usage.cached) }} ·
                            Out {{ formatTokenCount(task.child_usage.output) }} ·
                            Total {{ formatTokenCount(task.child_usage.total) }}
                          </strong>
                        </div>
                      </div>
                      <div
                        v-if="task.by_model.length > 0"
                        class="usage-subtable"
                      >
                        <div class="usage-subtable-title">
                          Model Breakdown
                        </div>
                        <div
                          v-for="m in task.by_model"
                          :key="`${m.provider}:${m.model}`"
                          class="usage-subrow"
                        >
                          <span>
                            <strong>{{ m.model }}</strong>
                            <small>({{ m.provider }}, {{ m.turns }} turns)</small>
                          </span>
                          <span>
                            In {{ formatTokenCount(m.usage.input) }} ·
                            Cache {{ formatTokenCount(m.usage.cached) }} ·
                            Out {{ formatTokenCount(m.usage.output) }} ·
                            <strong>{{ formatTokenCount(m.usage.total) }}</strong>
                          </span>
                        </div>
                      </div>
                      <div
                        v-if="task.children.length > 0"
                        class="usage-subtable"
                      >
                        <div class="usage-subtable-title">
                          Child &amp; Reviewer Breakdown
                        </div>
                        <div
                          v-for="child in task.children"
                          :key="child.id"
                          class="usage-subrow"
                        >
                          <span>
                            <strong>{{ child.label }}</strong>
                            <small>({{ child.kind }}<template v-if="child.model"> · {{ child.model }}</template>)</small>
                          </span>
                          <span>
                            In {{ formatTokenCount(child.usage.input) }} ·
                            Cache {{ formatTokenCount(child.usage.cached) }} ·
                            Out {{ formatTokenCount(child.usage.output) }} ·
                            <strong>{{ formatTokenCount(child.usage.total) }}</strong>
                          </span>
                        </div>
                      </div>
                    </div>
                  </details>
                </div>
              </template>

              <!-- BY MODEL -->
              <template v-else-if="activeTab === 'models'">
                <div
                  v-if="filteredModels.length === 0"
                  class="token-usage-empty"
                >
                  No model usage recorded.
                </div>
                <div
                  v-else
                  class="usage-list"
                >
                  <div
                    v-for="modelRow in filteredModels"
                    :key="`${modelRow.provider}:${modelRow.model}`"
                    class="usage-item usage-item--static"
                  >
                    <div class="usage-item-summary">
                      <div class="usage-item-main">
                        <div class="usage-item-title-row">
                          <strong class="usage-item-title">{{ modelRow.model }}</strong>
                          <span class="provider-tag">{{ modelRow.provider }}</span>
                        </div>
                        <div class="usage-item-sub">
                          <span>{{ modelRow.turns }} metered turn(s)</span>
                          <span v-if="modelRow.child_calls > 0">· {{ modelRow.child_calls }} child-agent call(s) ({{ formatTokenCount(modelRow.child_usage.total) }})</span>
                          <span v-if="modelRow.usage.cache_write > 0">· Cache write {{ formatTokenCount(modelRow.usage.cache_write) }}</span>
                          <span v-if="modelRow.usage.reasoning > 0">· Reasoning {{ formatTokenCount(modelRow.usage.reasoning) }}</span>
                        </div>
                      </div>
                      <div class="usage-item-metrics">
                        <div class="metric-col">
                          <small>Input</small>
                          <strong :title="formatExactTokens(modelRow.usage.input)">{{ formatTokenCount(modelRow.usage.input) }}</strong>
                        </div>
                        <div class="metric-col">
                          <small>Cached</small>
                          <strong :title="formatExactTokens(modelRow.usage.cached)">
                            {{ formatTokenCount(modelRow.usage.cached) }}
                          </strong>
                        </div>
                        <div class="metric-col">
                          <small>Output</small>
                          <strong :title="formatExactTokens(modelRow.usage.output)">{{ formatTokenCount(modelRow.usage.output) }}</strong>
                        </div>
                        <div class="metric-col metric-col--total">
                          <small>Effective</small>
                          <strong :title="`Effective: ${formatExactTokens(modelRow.usage.total)} | Gross: ${formatExactTokens(modelRow.usage.gross_total)}`">
                            {{ formatTokenCount(modelRow.usage.total) }}
                          </strong>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>

                <!-- Provider coverage & accounting semantics footer -->
                <div
                  v-if="data.by_provider.length > 0"
                  class="provider-semantics-box"
                >
                  <div class="usage-subtable-title">
                    Provider Coverage &amp; Accounting Semantics
                  </div>
                  <div
                    v-for="p in data.by_provider"
                    :key="p.provider"
                    class="provider-semantics-row"
                  >
                    <div class="provider-semantics-head">
                      <strong>{{ p.provider }}</strong>
                      <span
                        class="coverage-pill"
                        :class="`coverage-pill--${p.coverage}`"
                      >{{ p.metered_turns }}/{{ p.turns }} turns ({{ coverageBadgeLabel(p.coverage) }})</span>
                      <span class="provider-semantics-total">Effective {{ formatTokenCount(p.usage.total) }}</span>
                    </div>
                    <small v-if="p.semantics_note">{{ p.semantics_note }}</small>
                  </div>
                </div>
              </template>

              <!-- BY CHILD AGENTS -->
              <template v-else-if="activeTab === 'children'">
                <div
                  v-if="filteredChildren.length === 0"
                  class="token-usage-empty"
                >
                  No child-agent work recorded yet.
                </div>
                <div
                  v-else
                  class="usage-list"
                >
                  <div
                    v-for="child in filteredChildren"
                    :key="child.id"
                    class="usage-item usage-item--static"
                  >
                    <div class="usage-item-summary">
                      <div class="usage-item-main">
                        <div class="usage-item-title-row">
                          <strong class="usage-item-title">{{ child.label }}</strong>
                          <span class="provider-tag">{{ child.provider }}</span>
                          <span
                            v-if="child.model"
                            class="model-tag"
                          >{{ child.model }}</span>
                          <span class="ws-tag">{{ child.kind === 'hub_subagent' ? 'Hub subagent' : child.kind === 'task_reviewer' ? 'Task reviewer' : 'Native sub-thread' }}</span>
                          <span
                            class="coverage-pill"
                            :class="`coverage-pill--${child.coverage}`"
                          >{{ coverageBadgeLabel(child.coverage) }}</span>
                        </div>
                        <div class="usage-item-sub">
                          <span>{{ child.metered_turns }}/{{ child.turns }} turn(s) metered</span>
                          <span v-if="child.parent_chat_id">· Parent Chat {{ child.parent_chat_id.slice(0, 8) }}</span>
                          <span v-if="child.parent_task_id">· Task {{ child.parent_task_id.slice(0, 8) }}</span>
                        </div>
                      </div>
                      <div class="usage-item-metrics">
                        <div class="metric-col">
                          <small>Input</small>
                          <strong :title="formatExactTokens(child.usage.input)">{{ formatTokenCount(child.usage.input) }}</strong>
                        </div>
                        <div class="metric-col">
                          <small>Cached</small>
                          <strong :title="formatExactTokens(child.usage.cached)">{{ formatTokenCount(child.usage.cached) }}</strong>
                        </div>
                        <div class="metric-col">
                          <small>Output</small>
                          <strong :title="formatExactTokens(child.usage.output)">{{ formatTokenCount(child.usage.output) }}</strong>
                        </div>
                        <div class="metric-col metric-col--total">
                          <small>Effective</small>
                          <strong :title="`Effective: ${formatExactTokens(child.usage.total)} | Gross: ${formatExactTokens(child.usage.gross_total)}`">
                            {{ formatTokenCount(child.usage.total) }}
                          </strong>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </template>
            </div>
          </template>
          <p
            v-else-if="isLoading"
            class="token-usage-loading"
            role="status"
          >
            Loading token usage…
          </p>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import type { TokenUsageResponse } from '@/types/tokenUsage'
import {
  cacheHitPercent,
  coverageBadgeLabel,
  formatExactTokens,
  formatTokenCount,
} from '@/utils/tokenUsageDisplay'

const emit = defineEmits<{ select: [] }>()
const teleportTarget = typeof document !== 'undefined' ? document.body : null

const rootRef = ref<HTMLElement | null>(null)
const triggerRef = ref<HTMLElement | null>(null)
const modalRef = ref<HTMLElement | null>(null)
const closeButtonRef = ref<HTMLElement | null>(null)

const isOpen = ref(false)
const isLoading = ref(false)
const error = ref<string | null>(null)
const data = ref<TokenUsageResponse | null>(null)
const activeTab = ref<'chats' | 'tasks' | 'models' | 'children'>('chats')
const filterQuery = ref('')

const summaryText = computed(() => {
  if (isLoading.value && !data.value) return 'Loading…'
  if (error.value && !data.value) return 'Unavailable'
  if (!data.value) return 'Inspect'
  const total = formatTokenCount(data.value.totals.total)
  const modelsCount = data.value.by_model.length
  return `${total} tok · ${modelsCount} model${modelsCount === 1 ? '' : 's'}`
})

const normalizedFilter = computed(() => filterQuery.value.trim().toLowerCase())

const filteredChats = computed(() => {
  const list = data.value?.by_chat ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(item =>
    item.title.toLowerCase().includes(q) ||
    item.provider.toLowerCase().includes(q) ||
    (item.model && item.model.toLowerCase().includes(q)) ||
    (item.workspace_name && item.workspace_name.toLowerCase().includes(q)) ||
    item.chat_id.toLowerCase().includes(q),
  )
})

const filteredTasks = computed(() => {
  const list = data.value?.by_task ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(item =>
    item.title.toLowerCase().includes(q) ||
    item.workspace_name.toLowerCase().includes(q) ||
    item.status.toLowerCase().includes(q) ||
    item.task_id.toLowerCase().includes(q) ||
    item.by_model.some(m => m.model.toLowerCase().includes(q)),
  )
})

const filteredModels = computed(() => {
  const list = data.value?.by_model ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(item =>
    item.model.toLowerCase().includes(q) ||
    item.provider.toLowerCase().includes(q),
  )
})

const filteredChildren = computed(() => {
  const list = data.value?.child_agents ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(item =>
    item.label.toLowerCase().includes(q) ||
    item.provider.toLowerCase().includes(q) ||
    (item.model && item.model.toLowerCase().includes(q)) ||
    item.kind.toLowerCase().includes(q),
  )
})

async function fetchUsage() {
  isLoading.value = true
  error.value = null
  try {
    const resp = await fetch('/api/token-usage', { credentials: 'same-origin' })
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`)
    }
    data.value = (await resp.json()) as TokenUsageResponse
  } catch (err) {
    error.value = err instanceof Error ? err.message : 'Failed to load token usage'
  } finally {
    isLoading.value = false
  }
}

async function openModal() {
  isOpen.value = true
  emit('select')
  void fetchUsage()
  await nextTick()
  closeButtonRef.value?.focus()
}

function closeModal() {
  isOpen.value = false
  triggerRef.value?.focus()
}

onMounted(() => {
  void fetchUsage()
})
</script>

<style scoped>
.token-usage-menu {
  width: 100%;
}

.token-usage-summary {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 40px;
  padding: 9px 10px;
  border: 0;
  border-radius: var(--ch-radius-md);
  background: transparent;
  color: var(--ch-color-text);
  font: inherit;
  font-size: var(--ch-font-size-sm);
  text-align: left;
  cursor: pointer;
}

.token-usage-summary:hover {
  background: var(--ch-color-surface-control-hover);
}

.token-usage-summary:focus-visible {
  outline: 2px solid var(--ch-color-accent);
  outline-offset: -2px;
}

.token-usage-icon {
  width: 18px;
  height: 18px;
  flex: 0 0 18px;
  color: var(--ch-color-text-muted);
}

.token-usage-summary > div {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex: 1;
  min-width: 0;
}

.token-usage-summary strong {
  font-size: var(--ch-font-size-xs);
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.token-usage-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: rgba(9, 13, 22, 0.62);
  backdrop-filter: blur(4px);
}

.token-usage-modal {
  display: flex;
  flex-direction: column;
  width: min(920px, 96vw);
  max-height: min(82vh, 760px);
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-lg, 12px);
  background: var(--ch-color-surface-elevated, var(--ch-color-canvas));
  color: var(--ch-color-text);
  box-shadow: 0 20px 48px rgba(0, 0, 0, 0.38);
  overflow: hidden;
}

.token-usage-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 18px;
  border-bottom: 1px solid var(--ch-color-border-muted);
}

.token-usage-title-group h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
}

.token-usage-title-group span {
  font-size: 12px;
  color: var(--ch-color-text-muted);
}

.token-usage-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.token-usage-btn {
  height: 30px;
  padding: 0 11px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm, 6px);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}

.token-usage-btn:hover:not(:disabled) {
  background: var(--ch-color-surface-control-hover);
}

.token-usage-kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  padding: 12px 18px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: color-mix(in srgb, var(--ch-color-surface-control) 45%, transparent);
}

.kpi-card {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 9px 11px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 8px);
  background: var(--ch-color-canvas);
}

.kpi-label {
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.kpi-value {
  font-size: 17px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.kpi-sub {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.token-usage-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 18px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  flex-wrap: wrap;
}

.token-usage-tabs {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.token-tab-btn {
  height: 28px;
  padding: 0 11px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 999px;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}

.token-tab-btn.active {
  border-color: var(--ch-color-accent);
  background: color-mix(in srgb, var(--ch-color-accent) 14%, transparent);
  color: var(--ch-color-text);
}

.token-usage-filter {
  height: 28px;
  min-width: 210px;
  padding: 0 10px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm, 6px);
  background: var(--ch-color-canvas);
  color: var(--ch-color-text);
  font-size: 12px;
}

.token-usage-body {
  flex: 1;
  overflow-y: auto;
  padding: 12px 18px 18px;
}

.usage-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.usage-item {
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 8px);
  background: var(--ch-color-canvas);
}

.usage-item-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  cursor: pointer;
  list-style: none;
}

.usage-item--static .usage-item-summary {
  cursor: default;
}

.usage-item-main {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  flex: 1;
}

.usage-item-title-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.usage-item-title {
  font-size: 13px;
  font-weight: 600;
  word-break: break-word;
}

.usage-item-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.provider-tag,
.model-tag,
.ws-tag,
.coverage-pill {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  border: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.model-tag {
  font-family: var(--ch-font-mono, monospace);
  color: var(--ch-color-text);
}

.coverage-pill--complete {
  border-color: color-mix(in srgb, #2da44e 45%, transparent);
  color: #2da44e;
}

.coverage-pill--partial {
  border-color: color-mix(in srgb, #d29922 50%, transparent);
  color: #d29922;
}

.coverage-pill--unavailable {
  border-color: color-mix(in srgb, #f85149 45%, transparent);
  color: #f85149;
}

.usage-item-metrics {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-shrink: 0;
}

.metric-col {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  min-width: 54px;
  font-variant-numeric: tabular-nums;
}

.metric-col small {
  font-size: 10px;
  color: var(--ch-color-text-muted);
}

.metric-col strong {
  font-size: 12px;
}

.metric-col--total strong {
  color: var(--ch-color-accent);
  font-size: 13px;
}

.usage-item-details {
  padding: 10px 12px 12px;
  border-top: 1px solid var(--ch-color-border-muted);
  background: color-mix(in srgb, var(--ch-color-surface-control) 35%, transparent);
  font-size: 12px;
}

.usage-detail-note {
  margin: 0 0 8px;
  color: var(--ch-color-text-muted);
  font-size: 11px;
}

.usage-split-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 8px;
  margin-bottom: 8px;
}

.usage-split-grid > div {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 7px 9px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 6px;
  background: var(--ch-color-canvas);
}

.usage-split-grid span {
  font-size: 10px;
  color: var(--ch-color-text-muted);
}

.usage-subtable {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 8px;
}

.usage-subtable-title {
  font-size: 11px;
  font-weight: 700;
  color: var(--ch-color-text-muted);
}

.usage-subrow {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 5px 8px;
  border-radius: 5px;
  background: var(--ch-color-canvas);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}

.usage-subrow small {
  margin-left: 6px;
  color: var(--ch-color-text-muted);
}

.provider-semantics-box {
  margin-top: 14px;
  padding: 10px 12px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 8px;
  background: color-mix(in srgb, var(--ch-color-surface-control) 35%, transparent);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.provider-semantics-row {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 11px;
}

.provider-semantics-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.provider-semantics-total {
  margin-left: auto;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.provider-semantics-row small {
  color: var(--ch-color-text-muted);
}

.token-usage-empty,
.token-usage-loading,
.token-usage-error {
  padding: 18px;
  text-align: center;
  color: var(--ch-color-text-muted);
  font-size: 13px;
}

.token-usage-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  color: #f85149;
}

@media (max-width: 720px) {
  .token-usage-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .usage-item-summary {
    flex-direction: column;
    align-items: flex-start;
  }
  .usage-item-metrics {
    width: 100%;
    justify-content: space-between;
  }
}
</style>
