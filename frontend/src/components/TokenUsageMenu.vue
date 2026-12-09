<template>
  <div
    ref="rootRef"
    class="token-usage-menu"
  >
    <button
      ref="triggerRef"
      type="button"
      class="token-usage-summary"
      :title="triggerTooltip"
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
      <div class="token-usage-trigger-body">
        <span class="token-usage-trigger-label">Token usage</span>
        <strong
          class="token-usage-trigger-badge"
          data-testid="token-usage-trigger-badge"
        >{{ summaryText }}</strong>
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
        @keydown.tab="trapFocus"
      >
        <div
          ref="modalRef"
          class="token-usage-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="token-usage-modal-title"
          tabindex="-1"
        >
          <!-- Sticky Header with Title, Today Pill, Time-Range Switcher & Actions -->
          <div class="token-usage-header">
            <div class="token-usage-header-top">
              <div class="token-usage-title-group">
                <div class="token-usage-title-line">
                  <h3 id="token-usage-modal-title">
                    {{ activeSurface === 'efficiency' ? 'Execution Efficiency' : 'Token Usage' }}
                  </h3>
                  <span
                    v-if="data"
                    class="today-live-pill"
                    :title="`Today (${todaySummary.date || 'local'}): ${formatExactTokens(resolveGrossTokens(todaySummary.totals))} total tokens (${formatExactTokens(todaySummary.totals.total)} effective)`"
                  >
                    Today {{ formatCompactTokens(resolveGrossTokens(todaySummary.totals)) }}
                  </span>
                </div>
                <span class="token-usage-subtitle">
                  {{ activeSurface === 'efficiency' ? 'Low-bandwidth bottleneck summary, review guardrails & actionable fixes' : 'Analytics across Chats, Tasks, Models & Sub-Agents' }}
                  <template v-if="data?.timezone">
                    · {{ data.timezone }}
                  </template>
                </span>
              </div>

              <div class="token-usage-actions">
                <button
                  type="button"
                  class="token-usage-btn"
                  :disabled="activeSurface === 'efficiency' ? effBusy : isLoading"
                  aria-label="Refresh usage analytics"
                  @click="handleRefresh"
                >
                  {{ (activeSurface === 'efficiency' ? effBusy : isLoading) ? 'Refreshing…' : 'Refresh' }}
                </button>
                <button
                  ref="closeButtonRef"
                  type="button"
                  class="token-usage-btn token-usage-btn--close"
                  aria-label="Close token usage"
                  @click="closeModal"
                >
                  Close
                </button>
              </div>
            </div>

            <div class="token-usage-range-row">
              <div class="token-usage-controls-left">
                <div
                  class="token-range-segmented"
                  role="tablist"
                  aria-label="Usage analytics view"
                >
                  <button
                    type="button"
                    role="tab"
                    data-surface="tokens"
                    :aria-selected="activeSurface === 'tokens'"
                    :class="['token-range-btn', { active: activeSurface === 'tokens' }]"
                    @click="activeSurface = 'tokens'"
                  >
                    Token Usage
                  </button>
                  <button
                    type="button"
                    role="tab"
                    data-surface="efficiency"
                    :aria-selected="activeSurface === 'efficiency'"
                    :class="['token-range-btn', { active: activeSurface === 'efficiency' }]"
                    @click="activeSurface = 'efficiency'"
                  >
                    Efficiency &amp; Bottlenecks
                  </button>
                </div>
                <div
                  class="token-range-segmented"
                  role="group"
                  aria-label="Token usage time range"
                >
                  <button
                    v-for="opt in TIME_RANGE_OPTIONS"
                    :key="opt.key"
                    type="button"
                    :data-range="opt.key"
                    :aria-pressed="selectedRange === opt.key"
                    :class="['token-range-btn', { active: selectedRange === opt.key }]"
                    @click="selectRange(opt.key)"
                  >
                    {{ opt.label }}
                  </button>
                </div>
              </div>
              <span
                v-if="activeWindow"
                class="token-range-meta"
              >
                <template v-if="activeWindow.start_date && activeWindow.end_date">
                  {{ activeWindow.start_date === activeWindow.end_date ? activeWindow.end_date : `${activeWindow.start_date} → ${activeWindow.end_date}` }}
                </template>
                <template v-else>
                  All recorded history
                </template>
              </span>
            </div>
          </div>

          <TimingEfficiencyPanel
            v-if="activeSurface === 'efficiency'"
            :selected-range="selectedRange"
            :refresh-seq="effRefreshSeq"
            @busy="effBusy = $event"
          />

          <template v-else>
            <div
              v-if="error"
              class="token-usage-error"
              role="alert"
            >
              <span>{{ error }}</span>
              <button
                type="button"
                class="token-usage-btn"
                @click="fetchUsage(true)"
              >
                Retry
              </button>
            </div>

            <div
              v-if="data && activeWindow"
              class="token-usage-scroll"
            >
              <!-- Scannable KPI cards adapted to active time range -->
              <div class="token-usage-kpis">
                <div class="kpi-card kpi-card--primary">
                  <div class="kpi-head">
                    <span class="kpi-label">Total Tokens</span>
                    <span class="kpi-range-tag">{{ selectedRangeLabel }}</span>
                  </div>
                  <strong
                    class="kpi-value"
                    data-testid="kpi-effective-total"
                    :title="`${formatExactTokens(resolveGrossTokens(activeWindow.totals))} total tokens (${formatExactTokens(activeWindow.totals.total)} effective)`"
                  >{{ formatCompactTokens(resolveGrossTokens(activeWindow.totals)) }}</strong>
                  <small class="kpi-sub">
                    <span>Effective {{ formatCompactTokens(activeWindow.totals.total) }}</span>
                    <span>·</span>
                    <span>Today {{ formatCompactTokens(resolveGrossTokens(todaySummary.totals)) }}</span>
                  </small>
                </div>

                <div class="kpi-card">
                  <div class="kpi-head">
                    <span class="kpi-label">Input &amp; Cache Hit</span>
                    <span
                      v-if="cacheHitPercent(activeWindow.totals) !== null"
                      class="kpi-hit-pill"
                    >{{ cacheHitPercent(activeWindow.totals) }}% hit</span>
                  </div>
                  <strong
                    class="kpi-value"
                    :title="`Total Input: ${formatExactTokens(activeWindow.totals.input)} | Uncached: ${formatExactTokens(activeWindow.totals.uncached_input)} | Cached: ${formatExactTokens(activeWindow.totals.cached)}`"
                  >{{ formatCompactTokens(activeWindow.totals.input) }}</strong>
                  <div
                    v-if="cacheHitPercent(activeWindow.totals) !== null"
                    class="kpi-mini-bar"
                    aria-hidden="true"
                  >
                    <span :style="{ width: `${cacheHitPercent(activeWindow.totals)}%` }" />
                  </div>
                  <small class="kpi-sub">
                    <span>Cached {{ formatCompactTokens(activeWindow.totals.cached) }}</span>
                    <span>· Uncached {{ formatCompactTokens(activeWindow.totals.uncached_input) }}</span>
                    <template v-if="activeWindow.totals.cache_write > 0">
                      <span>· Write {{ formatCompactTokens(activeWindow.totals.cache_write) }}</span>
                    </template>
                  </small>
                </div>

                <div class="kpi-card">
                  <div class="kpi-head">
                    <span class="kpi-label">Output &amp; Reasoning</span>
                  </div>
                  <strong
                    class="kpi-value"
                    :title="`Output: ${formatExactTokens(activeWindow.totals.output)} | Reasoning: ${formatExactTokens(activeWindow.totals.reasoning)}`"
                  >{{ formatCompactTokens(activeWindow.totals.output) }}</strong>
                  <small class="kpi-sub">
                    <span>Reasoning {{ formatCompactTokens(activeWindow.totals.reasoning) }}</span>
                    <span>· {{ activeWindow.metered_turns }} turns</span>
                  </small>
                </div>

                <div class="kpi-card">
                  <div class="kpi-head">
                    <span class="kpi-label">Child Agents</span>
                    <span
                      class="coverage-pill"
                      :class="`coverage-pill--${activeWindow.coverage}`"
                    >{{ coverageBadgeLabel(activeWindow.coverage) }}</span>
                  </div>
                  <strong
                    class="kpi-value"
                    :title="`Child-Agent Total: ${formatExactTokens(resolveGrossTokens(activeWindow.child_totals))} (${formatExactTokens(activeWindow.child_totals.total)} effective)`"
                  >{{ formatCompactTokens(resolveGrossTokens(activeWindow.child_totals)) }}</strong>
                  <small class="kpi-sub">
                    <span>Eff {{ formatCompactTokens(activeWindow.child_totals.total) }}</span>
                    <span>· {{ activeWindow.metered_turns }}/{{ activeWindow.total_turns }} turns</span>
                  </small>
                </div>
              </div>

              <!-- Interactive SVG Daily Trend Line / Area Chart -->
              <section
                class="token-usage-chart-card"
                aria-label="Daily token usage trend"
              >
                <div class="chart-card-header">
                  <div class="chart-title-block">
                    <div class="chart-title-row">
                      <h4>{{ currentChartTitle }}</h4>
                      <span class="chart-bucket-badge">{{ chartSeries.length }}d daily</span>
                    </div>
                    <p class="chart-subtitle">
                      <span>Avg {{ formatCompactTokens(chartGeometry.avgTotal) }}/day</span>
                      <template v-if="chartGeometry.peakPoint">
                        <span>· Peak {{ formatCompactTokens(chartGeometry.maxTotal) }} ({{ chartGeometry.peakPoint.label || chartGeometry.peakPoint.date }})</span>
                      </template>
                    </p>
                  </div>
                  <div class="chart-legend">
                    <span class="legend-item">
                      <i class="legend-swatch legend-swatch--total" />
                      Total tokens
                    </span>
                    <span class="legend-item">
                      <i class="legend-swatch legend-swatch--main" />
                      Main agent
                    </span>
                  </div>
                </div>

                <div class="chart-svg-wrap">
                  <svg
                    class="token-usage-trend-svg"
                    data-testid="token-usage-trend-svg"
                    :viewBox="`0 0 ${chartGeometry.width} ${chartGeometry.height}`"
                    role="img"
                    aria-label="Daily token usage trend chart"
                  >
                    <defs>
                      <linearGradient
                        id="token-usage-area-grad"
                        x1="0"
                        y1="0"
                        x2="0"
                        y2="1"
                      >
                        <stop
                          offset="0%"
                          stop-color="var(--ch-color-accent, #3b82f6)"
                          stop-opacity="0.28"
                        />
                        <stop
                          offset="100%"
                          stop-color="var(--ch-color-accent, #3b82f6)"
                          stop-opacity="0.02"
                        />
                      </linearGradient>
                    </defs>

                    <!-- Horizontal Y grid lines & labels -->
                    <g
                      v-for="(tick, tIdx) in chartGeometry.yTicks"
                      :key="`y-${tIdx}`"
                    >
                      <line
                        :x1="chartGeometry.padLeft"
                        :x2="chartGeometry.width - chartGeometry.padRight"
                        :y1="tick.y"
                        :y2="tick.y"
                        class="chart-grid-line"
                      />
                      <text
                        :x="chartGeometry.padLeft - 6"
                        :y="tick.y + 3.5"
                        text-anchor="end"
                        class="chart-axis-text"
                      >{{ tick.label }}</text>
                    </g>

                    <!-- Area fill & lines -->
                    <path
                      v-if="chartGeometry.areaPath"
                      :d="chartGeometry.areaPath"
                      class="chart-area-path"
                      fill="url(#token-usage-area-grad)"
                    />
                    <path
                      v-if="chartGeometry.mainLinePath"
                      :d="chartGeometry.mainLinePath"
                      class="chart-main-line-path"
                      fill="none"
                    />
                    <path
                      v-if="chartGeometry.linePath"
                      :d="chartGeometry.linePath"
                      class="chart-line-path"
                      fill="none"
                    />

                    <!-- Active day vertical guide -->
                    <line
                      v-if="inspectedCoordinate"
                      :x1="inspectedCoordinate.x"
                      :x2="inspectedCoordinate.x"
                      :y1="chartGeometry.padTop"
                      :y2="chartGeometry.baselineY"
                      class="chart-guide-line"
                    />

                    <!-- X-axis date labels -->
                    <g
                      v-for="xTick in chartGeometry.xTicks"
                      :key="`x-${xTick.date}`"
                    >
                      <text
                        :x="xTick.x"
                        :y="chartGeometry.height - 6"
                        text-anchor="middle"
                        class="chart-axis-text"
                        :class="{ 'chart-axis-text--active': inspectedCoordinate?.date === xTick.date }"
                      >{{ xTick.label }}</text>
                    </g>

                    <!-- Interactive day points -->
                    <g
                      v-for="pt in chartGeometry.points"
                      :key="pt.date"
                      class="chart-point-group"
                      @mouseenter="selectedDayIndex = pt.index"
                      @click="selectedDayIndex = pt.index"
                    >
                      <circle
                        :cx="pt.x"
                        :cy="pt.y"
                        :r="inspectedCoordinate?.index === pt.index ? 4.8 : (pt.isToday ? 3.8 : 3)"
                        :class="[
                          'chart-point-dot',
                          {
                            'chart-point-dot--active': inspectedCoordinate?.index === pt.index,
                            'chart-point-dot--today': pt.isToday,
                          },
                        ]"
                      >
                        <title>{{ pt.date }}: {{ formatCompactTokens(resolveGrossTokens(pt.point.usage)) }} total ({{ formatCompactTokens(pt.point.usage.total) }} effective, {{ pt.point.turns }} turns)</title>
                      </circle>
                      <circle
                        :cx="pt.x"
                        :cy="pt.y"
                        r="12"
                        fill="transparent"
                        class="chart-point-hit"
                      />
                    </g>
                  </svg>
                </div>

                <!-- Inspected Day Callout Bar -->
                <div
                  v-if="inspectedCoordinate"
                  class="chart-day-inspector"
                  data-testid="chart-day-inspector"
                >
                  <div class="inspector-date">
                    <strong>{{ inspectedCoordinate.date }}</strong>
                    <span
                      v-if="inspectedCoordinate.isToday"
                      class="inspector-today-tag"
                    >Today</span>
                  </div>
                  <div class="inspector-metrics">
                    <span>
                      <small>Total</small>
                      <strong>{{ formatCompactTokens(resolveGrossTokens(inspectedCoordinate.point.usage)) }}</strong>
                    </span>
                    <span>
                      <small>Effective</small>
                      <strong>{{ formatCompactTokens(inspectedCoordinate.point.usage.total) }}</strong>
                    </span>
                    <span>
                      <small>Input</small>
                      <strong>{{ formatCompactTokens(inspectedCoordinate.point.usage.input) }}</strong>
                    </span>
                    <span>
                      <small>Cached</small>
                      <strong>{{ formatCompactTokens(inspectedCoordinate.point.usage.cached) }}</strong>
                    </span>
                    <span>
                      <small>Output</small>
                      <strong>{{ formatCompactTokens(inspectedCoordinate.point.usage.output) }}</strong>
                    </span>
                    <span>
                      <small>Turns</small>
                      <strong>{{ inspectedCoordinate.point.turns }}</strong>
                    </span>
                    <span
                      v-if="inspectedCoordinate.point.top_model"
                      class="inspector-model"
                    >
                      <small>Top</small>
                      <strong>{{ inspectedCoordinate.point.top_model }}</strong>
                    </span>
                  </div>
                </div>
              </section>

              <!-- Provider Summary Badges Strip -->
              <div
                v-if="activeWindow.by_provider.length > 0"
                class="token-usage-provider-strip"
                data-testid="token-usage-provider-strip"
                aria-label="Provider usage summary"
              >
                <button
                  v-for="prov in activeWindow.by_provider"
                  :key="prov.provider"
                  type="button"
                  class="provider-summary-badge"
                  :title="`${prov.provider}: ${formatExactTokens(resolveGrossTokens(prov.usage))} total (${formatExactTokens(prov.usage.total)} effective) · ${prov.metered_turns}/${prov.turns} turns`"
                  @click="activeTab = 'providers'"
                >
                  <span class="provider-summary-name">{{ prov.provider }}</span>
                  <strong class="provider-summary-total">{{ formatCompactTokens(resolveGrossTokens(prov.usage)) }}</strong>
                  <small class="provider-summary-eff">Eff {{ formatCompactTokens(prov.usage.total) }}</small>
                </button>
              </div>

              <!-- Sticky Breakdown Tabs & Filter -->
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
                    By Chat ({{ activeWindow.by_chat.length }})
                  </button>
                  <button
                    type="button"
                    role="tab"
                    :aria-selected="activeTab === 'tasks'"
                    :class="['token-tab-btn', { active: activeTab === 'tasks' }]"
                    @click="activeTab = 'tasks'"
                  >
                    By Task ({{ activeWindow.by_task.length }})
                  </button>
                  <button
                    type="button"
                    role="tab"
                    :aria-selected="activeTab === 'providers'"
                    :class="['token-tab-btn', { active: activeTab === 'providers' }]"
                    @click="activeTab = 'providers'"
                  >
                    By Provider ({{ activeWindow.by_provider.length }})
                  </button>
                  <button
                    type="button"
                    role="tab"
                    :aria-selected="activeTab === 'models'"
                    :class="['token-tab-btn', { active: activeTab === 'models' }]"
                    @click="activeTab = 'models'"
                  >
                    By Model ({{ activeWindow.by_model.length }})
                  </button>
                  <button
                    type="button"
                    role="tab"
                    :aria-selected="activeTab === 'children'"
                    :class="['token-tab-btn', { active: activeTab === 'children' }]"
                    @click="activeTab = 'children'"
                  >
                    Child Agents ({{ activeWindow.child_agents.length }})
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

              <!-- Breakdown Lists -->
              <div class="token-usage-body">
                <!-- BY CHAT -->
                <template v-if="activeTab === 'chats'">
                  <div
                    v-if="filteredChats.length === 0"
                    class="token-usage-empty"
                  >
                    No matching Chats with recorded turns in {{ selectedRangeLabel }}.
                  </div>
                  <div
                    v-else
                    class="usage-list"
                  >
                    <details
                      v-for="chat in filteredChats.slice(0, visibleLimit)"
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
                            <span v-if="cacheHitPercent(chat.usage) !== null">· {{ cacheHitPercent(chat.usage) }}% cache hit</span>
                            <span v-if="chat.child_count > 0">· {{ chat.child_count }} child agent(s) ({{ formatCompactTokens(resolveGrossTokens(chat.child_usage)) }})</span>
                            <span v-if="chat.unmetered_turns > 0">· {{ chat.unmetered_turns }} unmetered</span>
                          </div>
                          <div
                            v-if="usageSharePercent(resolveGrossTokens(chat.usage), resolveGrossTokens(activeWindow.totals)) > 0"
                            class="usage-share-bar"
                            aria-hidden="true"
                          >
                            <span :style="{ width: `${usageSharePercent(resolveGrossTokens(chat.usage), resolveGrossTokens(activeWindow.totals))}%` }" />
                          </div>
                        </div>
                        <div class="usage-item-metrics">
                          <div class="metric-col">
                            <small>Cached</small>
                            <strong :title="formatExactTokens(chat.usage.cached)">
                              {{ formatCompactTokens(chat.usage.cached) }}
                            </strong>
                          </div>
                          <div class="metric-col">
                            <small>Output</small>
                            <strong :title="formatExactTokens(chat.usage.output)">{{ formatCompactTokens(chat.usage.output) }}</strong>
                          </div>
                          <div class="metric-col">
                            <small>Effective</small>
                            <strong :title="`Effective (uncached in + out): ${formatExactTokens(chat.usage.total)}`">{{ formatCompactTokens(chat.usage.total) }}</strong>
                          </div>
                          <div class="metric-col metric-col--total">
                            <small>Total</small>
                            <strong :title="`Total (all in + out): ${formatExactTokens(resolveGrossTokens(chat.usage))} | Effective: ${formatExactTokens(chat.usage.total)}`">
                              {{ formatCompactTokens(resolveGrossTokens(chat.usage)) }}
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
                              In {{ formatCompactTokens(chat.main_usage.input) }} ·
                              Cache {{ formatCompactTokens(chat.main_usage.cached) }}
                              <template v-if="chat.main_usage.cache_write > 0">
                                (Write {{ formatCompactTokens(chat.main_usage.cache_write) }})
                              </template> ·
                              Out {{ formatCompactTokens(chat.main_usage.output) }}
                              <template v-if="chat.main_usage.reasoning > 0">
                                (Reasoning {{ formatCompactTokens(chat.main_usage.reasoning) }})
                              </template> ·
                              Total {{ formatCompactTokens(resolveGrossTokens(chat.main_usage)) }} (Eff {{ formatCompactTokens(chat.main_usage.total) }})
                            </strong>
                          </div>
                          <div v-if="chat.child_count > 0">
                            <span>Child Agents ({{ chat.child_count }})</span>
                            <strong>
                              In {{ formatCompactTokens(chat.child_usage.input) }} ·
                              Cache {{ formatCompactTokens(chat.child_usage.cached) }} ·
                              Out {{ formatCompactTokens(chat.child_usage.output) }} ·
                              Total {{ formatCompactTokens(resolveGrossTokens(chat.child_usage)) }} (Eff {{ formatCompactTokens(chat.child_usage.total) }})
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
                            <span class="usage-subrow-label">
                              <strong>{{ m.model }}</strong>
                              <small>({{ m.provider }}, {{ m.turns }} turns)</small>
                            </span>
                            <span class="usage-subrow-metrics">
                              In {{ formatCompactTokens(m.usage.input) }} ·
                              Cache {{ formatCompactTokens(m.usage.cached) }} ·
                              Out {{ formatCompactTokens(m.usage.output) }} ·
                              Eff {{ formatCompactTokens(m.usage.total) }} ·
                              <strong>{{ formatCompactTokens(resolveGrossTokens(m.usage)) }}</strong>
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
                            <span class="usage-subrow-label">
                              <strong>{{ child.label }}</strong>
                              <small>({{ child.kind === 'hub_subagent' ? 'Hub subagent' : 'Native sub-thread' }}<template v-if="child.model"> · {{ child.model }}</template>)</small>
                            </span>
                            <span class="usage-subrow-metrics">
                              In {{ formatCompactTokens(child.usage.input) }} ·
                              Cache {{ formatCompactTokens(child.usage.cached) }} ·
                              Out {{ formatCompactTokens(child.usage.output) }} ·
                              Eff {{ formatCompactTokens(child.usage.total) }} ·
                              <strong>{{ formatCompactTokens(resolveGrossTokens(child.usage)) }}</strong>
                            </span>
                          </div>
                        </div>
                      </div>
                    </details>
                    <button
                      v-if="filteredChats.length > visibleLimit"
                      type="button"
                      class="token-usage-btn"
                      @click="visibleLimit += 100"
                    >
                      Show more ({{ filteredChats.length - visibleLimit }} remaining)
                    </button>
                  </div>
                </template>

                <!-- BY TASK -->
                <template v-else-if="activeTab === 'tasks'">
                  <div
                    v-if="filteredTasks.length === 0"
                    class="token-usage-empty"
                  >
                    No matching Workspace Tasks in {{ selectedRangeLabel }}.
                  </div>
                  <div
                    v-else
                    class="usage-list"
                  >
                    <details
                      v-for="task in filteredTasks.slice(0, visibleLimit)"
                      :key="`${task.workspace_id}:${task.task_id}`"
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
                            <span v-if="cacheHitPercent(task.usage) !== null">· {{ cacheHitPercent(task.usage) }}% cache hit</span>
                            <span v-if="task.child_count > 0">· {{ task.child_count }} child/reviewer agent(s) ({{ formatCompactTokens(resolveGrossTokens(task.child_usage)) }})</span>
                            <span v-if="task.unmetered_turns > 0">· {{ task.unmetered_turns }} unmetered</span>
                          </div>
                          <div
                            v-if="usageSharePercent(resolveGrossTokens(task.usage), resolveGrossTokens(activeWindow.totals)) > 0"
                            class="usage-share-bar"
                            aria-hidden="true"
                          >
                            <span :style="{ width: `${usageSharePercent(resolveGrossTokens(task.usage), resolveGrossTokens(activeWindow.totals))}%` }" />
                          </div>
                        </div>
                        <div class="usage-item-metrics">
                          <div class="metric-col">
                            <small>Cached</small>
                            <strong :title="formatExactTokens(task.usage.cached)">{{ formatCompactTokens(task.usage.cached) }}</strong>
                          </div>
                          <div class="metric-col">
                            <small>Output</small>
                            <strong :title="formatExactTokens(task.usage.output)">{{ formatCompactTokens(task.usage.output) }}</strong>
                          </div>
                          <div class="metric-col">
                            <small>Effective</small>
                            <strong :title="`Effective (uncached in + out): ${formatExactTokens(task.usage.total)}`">{{ formatCompactTokens(task.usage.total) }}</strong>
                          </div>
                          <div class="metric-col metric-col--total">
                            <small>Total</small>
                            <strong :title="`Total (all in + out): ${formatExactTokens(resolveGrossTokens(task.usage))} | Effective: ${formatExactTokens(task.usage.total)}`">
                              {{ formatCompactTokens(resolveGrossTokens(task.usage)) }}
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
                              In {{ formatCompactTokens(task.worker_usage.input) }} ·
                              Cache {{ formatCompactTokens(task.worker_usage.cached) }} ·
                              Out {{ formatCompactTokens(task.worker_usage.output) }} ·
                              Total {{ formatCompactTokens(resolveGrossTokens(task.worker_usage)) }} (Eff {{ formatCompactTokens(task.worker_usage.total) }})
                            </strong>
                          </div>
                          <div v-if="task.reviewer_usage.total > 0 || task.review_session_id">
                            <span>Independent Reviewer</span>
                            <strong>
                              In {{ formatCompactTokens(task.reviewer_usage.input) }} ·
                              Cache {{ formatCompactTokens(task.reviewer_usage.cached) }} ·
                              Out {{ formatCompactTokens(task.reviewer_usage.output) }} ·
                              Total {{ formatCompactTokens(resolveGrossTokens(task.reviewer_usage)) }} (Eff {{ formatCompactTokens(task.reviewer_usage.total) }})
                            </strong>
                          </div>
                          <div v-if="task.child_count > 0">
                            <span>All Child &amp; Review Work ({{ task.child_count }})</span>
                            <strong>
                              In {{ formatCompactTokens(task.child_usage.input) }} ·
                              Cache {{ formatCompactTokens(task.child_usage.cached) }} ·
                              Out {{ formatCompactTokens(task.child_usage.output) }} ·
                              Total {{ formatCompactTokens(resolveGrossTokens(task.child_usage)) }} (Eff {{ formatCompactTokens(task.child_usage.total) }})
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
                            <span class="usage-subrow-label">
                              <strong>{{ m.model }}</strong>
                              <small>({{ m.provider }}, {{ m.turns }} turns)</small>
                            </span>
                            <span class="usage-subrow-metrics">
                              In {{ formatCompactTokens(m.usage.input) }} ·
                              Cache {{ formatCompactTokens(m.usage.cached) }} ·
                              Out {{ formatCompactTokens(m.usage.output) }} ·
                              Eff {{ formatCompactTokens(m.usage.total) }} ·
                              <strong>{{ formatCompactTokens(resolveGrossTokens(m.usage)) }}</strong>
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
                            <span class="usage-subrow-label">
                              <strong>{{ child.label }}</strong>
                              <small>({{ child.kind }}<template v-if="child.model"> · {{ child.model }}</template>)</small>
                            </span>
                            <span class="usage-subrow-metrics">
                              In {{ formatCompactTokens(child.usage.input) }} ·
                              Cache {{ formatCompactTokens(child.usage.cached) }} ·
                              Out {{ formatCompactTokens(child.usage.output) }} ·
                              Eff {{ formatCompactTokens(child.usage.total) }} ·
                              <strong>{{ formatCompactTokens(resolveGrossTokens(child.usage)) }}</strong>
                            </span>
                          </div>
                        </div>
                      </div>
                    </details>
                    <button
                      v-if="filteredTasks.length > visibleLimit"
                      type="button"
                      class="token-usage-btn"
                      @click="visibleLimit += 100"
                    >
                      Show more ({{ filteredTasks.length - visibleLimit }} remaining)
                    </button>
                  </div>
                </template>

                <!-- BY PROVIDER -->
                <template v-else-if="activeTab === 'providers'">
                  <div
                    v-if="filteredProviders.length === 0"
                    class="token-usage-empty"
                  >
                    No provider usage recorded in {{ selectedRangeLabel }}.
                  </div>
                  <div
                    v-else
                    class="usage-list"
                  >
                    <div
                      v-for="provRow in filteredProviders"
                      :key="provRow.provider"
                      class="usage-item usage-item--static"
                    >
                      <div class="usage-item-summary">
                        <div class="usage-item-main">
                          <div class="usage-item-title-row">
                            <strong class="usage-item-title">{{ provRow.provider }}</strong>
                            <span class="ws-tag">{{ provRow.chats }} chat(s)/session(s)</span>
                            <span
                              class="coverage-pill"
                              :class="`coverage-pill--${provRow.coverage}`"
                            >{{ coverageBadgeLabel(provRow.coverage) }}</span>
                          </div>
                          <div class="usage-item-sub">
                            <span>{{ provRow.metered_turns }}/{{ provRow.turns }} turns metered</span>
                            <span v-if="cacheHitPercent(provRow.usage) !== null">· {{ cacheHitPercent(provRow.usage) }}% cache hit</span>
                            <span v-if="provRow.unmetered_turns > 0">· {{ provRow.unmetered_turns }} unmetered</span>
                          </div>
                          <div
                            v-if="provRow.semantics_note"
                            class="usage-item-sub"
                          >
                            <span>{{ provRow.semantics_note }}</span>
                          </div>
                          <div
                            v-if="usageSharePercent(resolveGrossTokens(provRow.usage), resolveGrossTokens(activeWindow.totals)) > 0"
                            class="usage-share-bar"
                            aria-hidden="true"
                          >
                            <span :style="{ width: `${usageSharePercent(resolveGrossTokens(provRow.usage), resolveGrossTokens(activeWindow.totals))}%` }" />
                          </div>
                        </div>
                        <div class="usage-item-metrics">
                          <div class="metric-col">
                            <small>Cached</small>
                            <strong :title="formatExactTokens(provRow.usage.cached)">
                              {{ formatCompactTokens(provRow.usage.cached) }}
                            </strong>
                          </div>
                          <div class="metric-col">
                            <small>Output</small>
                            <strong :title="formatExactTokens(provRow.usage.output)">{{ formatCompactTokens(provRow.usage.output) }}</strong>
                          </div>
                          <div class="metric-col">
                            <small>Effective</small>
                            <strong :title="`Effective (uncached in + out): ${formatExactTokens(provRow.usage.total)}`">{{ formatCompactTokens(provRow.usage.total) }}</strong>
                          </div>
                          <div class="metric-col metric-col--total">
                            <small>Total</small>
                            <strong :title="`Total (all in + out): ${formatExactTokens(resolveGrossTokens(provRow.usage))} | Effective: ${formatExactTokens(provRow.usage.total)}`">
                              {{ formatCompactTokens(resolveGrossTokens(provRow.usage)) }}
                            </strong>
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                </template>

                <!-- BY MODEL -->
                <template v-else-if="activeTab === 'models'">
                  <div
                    v-if="filteredModels.length === 0"
                    class="token-usage-empty"
                  >
                    No model usage recorded in {{ selectedRangeLabel }}.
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
                            <span v-if="cacheHitPercent(modelRow.usage) !== null">· {{ cacheHitPercent(modelRow.usage) }}% cache hit</span>
                            <span v-if="modelRow.child_calls > 0">· {{ modelRow.child_calls }} child-agent call(s) ({{ formatCompactTokens(resolveGrossTokens(modelRow.child_usage)) }})</span>
                            <span v-if="modelRow.usage.cache_write > 0">· Cache write {{ formatCompactTokens(modelRow.usage.cache_write) }}</span>
                            <span v-if="modelRow.usage.reasoning > 0">· Reasoning {{ formatCompactTokens(modelRow.usage.reasoning) }}</span>
                          </div>
                          <div
                            v-if="usageSharePercent(resolveGrossTokens(modelRow.usage), resolveGrossTokens(activeWindow.totals)) > 0"
                            class="usage-share-bar"
                            aria-hidden="true"
                          >
                            <span :style="{ width: `${usageSharePercent(resolveGrossTokens(modelRow.usage), resolveGrossTokens(activeWindow.totals))}%` }" />
                          </div>
                        </div>
                        <div class="usage-item-metrics">
                          <div class="metric-col">
                            <small>Cached</small>
                            <strong :title="formatExactTokens(modelRow.usage.cached)">
                              {{ formatCompactTokens(modelRow.usage.cached) }}
                            </strong>
                          </div>
                          <div class="metric-col">
                            <small>Output</small>
                            <strong :title="formatExactTokens(modelRow.usage.output)">{{ formatCompactTokens(modelRow.usage.output) }}</strong>
                          </div>
                          <div class="metric-col">
                            <small>Effective</small>
                            <strong :title="`Effective (uncached in + out): ${formatExactTokens(modelRow.usage.total)}`">{{ formatCompactTokens(modelRow.usage.total) }}</strong>
                          </div>
                          <div class="metric-col metric-col--total">
                            <small>Total</small>
                            <strong :title="`Total (all in + out): ${formatExactTokens(resolveGrossTokens(modelRow.usage))} | Effective: ${formatExactTokens(modelRow.usage.total)}`">
                              {{ formatCompactTokens(resolveGrossTokens(modelRow.usage)) }}
                            </strong>
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>

                  <!-- Provider coverage & accounting semantics footer -->
                  <div
                    v-if="activeWindow.by_provider.length > 0"
                    class="provider-semantics-box"
                  >
                    <div class="usage-subtable-title">
                      Provider Coverage &amp; Accounting Semantics
                    </div>
                    <div
                      v-for="p in activeWindow.by_provider"
                      :key="p.provider"
                      class="provider-semantics-row"
                    >
                      <div class="provider-semantics-head">
                        <strong>{{ p.provider }}</strong>
                        <span
                          class="coverage-pill"
                          :class="`coverage-pill--${p.coverage}`"
                        >{{ p.metered_turns }}/{{ p.turns }} turns ({{ coverageBadgeLabel(p.coverage) }})</span>
                        <span class="provider-semantics-total">Total {{ formatCompactTokens(resolveGrossTokens(p.usage)) }} · Eff {{ formatCompactTokens(p.usage.total) }}</span>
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
                    No child-agent work recorded in {{ selectedRangeLabel }}.
                  </div>
                  <div
                    v-else
                    class="usage-list"
                  >
                    <div
                      v-for="child in filteredChildren.slice(0, visibleLimit)"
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
                            <span v-if="cacheHitPercent(child.usage) !== null">· {{ cacheHitPercent(child.usage) }}% cache hit</span>
                            <span v-if="child.parent_chat_id">· Parent Chat {{ child.parent_chat_id.slice(0, 8) }}</span>
                            <span v-if="child.parent_task_id">· Task {{ child.parent_task_id.slice(0, 8) }}</span>
                          </div>
                          <div
                            v-if="usageSharePercent(resolveGrossTokens(child.usage), resolveGrossTokens(activeWindow.totals)) > 0"
                            class="usage-share-bar"
                            aria-hidden="true"
                          >
                            <span :style="{ width: `${usageSharePercent(resolveGrossTokens(child.usage), resolveGrossTokens(activeWindow.totals))}%` }" />
                          </div>
                        </div>
                        <div class="usage-item-metrics">
                          <div class="metric-col">
                            <small>Cached</small>
                            <strong :title="formatExactTokens(child.usage.cached)">{{ formatCompactTokens(child.usage.cached) }}</strong>
                          </div>
                          <div class="metric-col">
                            <small>Output</small>
                            <strong :title="formatExactTokens(child.usage.output)">{{ formatCompactTokens(child.usage.output) }}</strong>
                          </div>
                          <div class="metric-col">
                            <small>Effective</small>
                            <strong :title="`Effective (uncached in + out): ${formatExactTokens(child.usage.total)}`">{{ formatCompactTokens(child.usage.total) }}</strong>
                          </div>
                          <div class="metric-col metric-col--total">
                            <small>Total</small>
                            <strong :title="`Total (all in + out): ${formatExactTokens(resolveGrossTokens(child.usage))} | Effective: ${formatExactTokens(child.usage.total)}`">
                              {{ formatCompactTokens(resolveGrossTokens(child.usage)) }}
                            </strong>
                          </div>
                        </div>
                      </div>
                    </div>
                    <button
                      v-if="filteredChildren.length > visibleLimit"
                      type="button"
                      class="token-usage-btn"
                      @click="visibleLimit += 100"
                    >
                      Show more ({{ filteredChildren.length - visibleLimit }} remaining)
                    </button>
                  </div>
                </template>
              </div>
            </div>

            <p
              v-else-if="isLoading"
              class="token-usage-loading"
              role="status"
            >
              Loading token usage…
            </p>
          </template>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, toRaw, watch } from 'vue'
import TimingEfficiencyPanel from '@/components/TimingEfficiencyPanel.vue'
import {
  fetchSharedTokenUsage,
  invalidateSharedTimingCache,
  peekSharedTokenUsage,
} from '@/utils/timingEfficiencyDisplay'
import type { TokenUsageResponse, TokenUsageTimeRange } from '@/types/tokenUsage'
import {
  buildDailyChartGeometry,
  cacheHitPercent,
  coverageBadgeLabel,
  formatCompactTokens,
  formatExactTokens,
  formatTriggerBadgeText,
  formatTriggerTooltip,
  resolveChartSeries,
  resolveGrossTokens,
  resolveRangeWindow,
  resolveTodayUsage,
  TIME_RANGE_OPTIONS,
  usageSharePercent,
} from '@/utils/tokenUsageDisplay'

const emit = defineEmits<{ select: [] }>()
const teleportTarget = typeof document !== 'undefined' ? document.body : null

const rootRef = ref<HTMLElement | null>(null)
const triggerRef = ref<HTMLElement | null>(null)
const modalRef = ref<HTMLElement | null>(null)
const closeButtonRef = ref<HTMLElement | null>(null)

const isOpen = ref(false)
const visibleLimit = ref(80)
const isLoading = ref(false)
const error = ref<string | null>(null)
const data = shallowRef<TokenUsageResponse | null>(peekSharedTokenUsage())
const activeSurface = ref<'tokens' | 'efficiency'>('tokens')
const effBusy = ref(false)
const effRefreshSeq = ref(0)
const selectedRange = ref<TokenUsageTimeRange>('7d')
const selectedDayIndex = ref<number | null>(null)
const activeTab = ref<'chats' | 'tasks' | 'providers' | 'models' | 'children'>('chats')
const filterQuery = ref('')
let returnFocusEl: HTMLElement | null = null

const todaySummary = computed(() => resolveTodayUsage(data.value))

const summaryText = computed(() =>
  formatTriggerBadgeText(data.value, { isLoading: isLoading.value, error: error.value }),
)

const triggerTooltip = computed(() => formatTriggerTooltip(data.value))

const selectedRangeLabel = computed(
  () => TIME_RANGE_OPTIONS.find(opt => opt.key === selectedRange.value)?.label ?? '7d',
)

const currentChartTitle = computed(
  () =>
    TIME_RANGE_OPTIONS.find(opt => opt.key === selectedRange.value)?.chartTitle ??
    '7-Day Daily Trend',
)

const activeWindow = computed(() => resolveRangeWindow(data.value, selectedRange.value))

const chartSeries = computed(() => resolveChartSeries(data.value, selectedRange.value))

const chartGeometry = computed(() =>
  buildDailyChartGeometry(chartSeries.value, {
    width: 640,
    height: 164,
    todayDate: data.value?.today_date,
  }),
)

const inspectedCoordinate = computed(() => {
  const pts = chartGeometry.value.points
  if (pts.length === 0) return null
  if (selectedDayIndex.value !== null && pts[selectedDayIndex.value]) {
    return pts[selectedDayIndex.value]!
  }
  return pts[pts.length - 1]!
})

const normalizedFilter = computed(() => filterQuery.value.trim().toLowerCase())

const filteredChats = computed(() => {
  const list = activeWindow.value?.by_chat ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(
    item =>
      item.title.toLowerCase().includes(q) ||
      item.provider.toLowerCase().includes(q) ||
      (item.model && item.model.toLowerCase().includes(q)) ||
      (item.workspace_name && item.workspace_name.toLowerCase().includes(q)) ||
      item.chat_id.toLowerCase().includes(q),
  )
})

const filteredTasks = computed(() => {
  const list = activeWindow.value?.by_task ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(
    item =>
      item.title.toLowerCase().includes(q) ||
      item.workspace_name.toLowerCase().includes(q) ||
      item.status.toLowerCase().includes(q) ||
      item.task_id.toLowerCase().includes(q) ||
      item.by_model.some(m => m.model.toLowerCase().includes(q)),
  )
})

const filteredModels = computed(() => {
  const list = activeWindow.value?.by_model ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(
    item =>
      item.model.toLowerCase().includes(q) ||
      item.provider.toLowerCase().includes(q),
  )
})

const filteredProviders = computed(() => {
  const list = activeWindow.value?.by_provider ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(
    item =>
      item.provider.toLowerCase().includes(q) ||
      item.semantics_note.toLowerCase().includes(q),
  )
})

const filteredChildren = computed(() => {
  const list = activeWindow.value?.child_agents ?? []
  const q = normalizedFilter.value
  if (!q) return list
  return list.filter(
    item =>
      item.label.toLowerCase().includes(q) ||
      item.provider.toLowerCase().includes(q) ||
      (item.model && item.model.toLowerCase().includes(q)) ||
      item.kind.toLowerCase().includes(q),
  )
})

let localUsageSeq = 0
watch([activeTab, filterQuery], () => (visibleLimit.value = 80))
watch(activeSurface, s => {
  if (s !== 'efficiency') effBusy.value = false
})

function selectRange(range: TokenUsageTimeRange) {
  selectedRange.value = range
  selectedDayIndex.value = null
  visibleLimit.value = 80
}

function handleRefresh() {
  invalidateSharedTimingCache()
  closeButtonRef.value?.focus?.()
  if (activeSurface.value === 'efficiency') effRefreshSeq.value += 1
  else void fetchUsage(true)
}

async function fetchUsage(force = false) {
  const reqId = ++localUsageSeq
  const warm = !force ? peekSharedTokenUsage() : null
  if (warm) {
    data.value = warm
    error.value = null
    isLoading.value = false
    return
  }
  isLoading.value = true
  error.value = null
  try {
    const res = await fetchSharedTokenUsage(force)
    if (reqId === localUsageSeq) data.value = res
  } catch (err) {
    if (reqId === localUsageSeq) {
      error.value = err instanceof Error ? err.message : 'Failed to load token usage'
    }
  } finally {
    if (reqId === localUsageSeq) isLoading.value = false
  }
}

async function openModal() {
  const parentMenu = rootRef.value?.closest?.('details') as HTMLDetailsElement | null
  const parentSummary = parentMenu?.querySelector?.('summary') as HTMLElement | null
  isOpen.value = true
  visibleLimit.value = 80
  if (parentMenu) parentMenu.open = false
  emit('select')
  returnFocusEl = parentSummary ?? triggerRef.value
  void fetchUsage(false)
  await nextTick()
  closeButtonRef.value?.focus()
}

function closeModal() {
  if (!isOpen.value) return
  isOpen.value = false
  effBusy.value = false
  const target = returnFocusEl ?? triggerRef.value
  returnFocusEl = null
  target?.focus?.()
}

function isFocusableVisible(el: HTMLElement, dialog: HTMLElement): boolean {
  if (el.hasAttribute?.('hidden') || el.getAttribute?.('aria-hidden') === 'true') {
    return false
  }
  const closedDetails = el.closest?.('details:not([open])') as HTMLElement | null
  if (closedDetails && dialog.contains?.(closedDetails)) {
    const isDirectSummary =
      el.tagName?.toUpperCase() === 'SUMMARY' && closedDetails.querySelector?.('summary') === el
    if (!isDirectSummary) return false
  }
  if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
    const style = window.getComputedStyle(el)
    if (style.display === 'none' || style.visibility === 'hidden') return false
  }
  return true
}

function trapFocus(event: KeyboardEvent) {
  if (event.defaultPrevented) return
  const dialog = modalRef.value
  if (!dialog || typeof dialog.querySelectorAll !== 'function') return
  const focusable = [
    ...dialog.querySelectorAll<HTMLElement>(
      'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), details > summary:first-of-type, summary, [tabindex]:not([tabindex="-1"])',
    ),
  ].filter((el, idx, arr) => arr.indexOf(el) === idx && isFocusableVisible(el, dialog))
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  if (!first || !last) {
    event.preventDefault()
    dialog.focus?.()
    return
  }
  const rawActive =
    (typeof document !== 'undefined' ? (document.activeElement as HTMLElement | null) : null) ??
    ((dialog.getRootNode?.() as { activeElement?: HTMLElement | null } | null)?.activeElement ??
      null)
  const active = rawActive ? (toRaw(rawActive) as HTMLElement) : null
  if (!active || !focusable.some(el => toRaw(el) === active)) {
    event.preventDefault()
    ;(event.shiftKey ? last : first).focus?.()
  } else if (event.shiftKey && active === toRaw(first)) {
    event.preventDefault()
    last.focus?.()
  } else if (!event.shiftKey && active === toRaw(last)) {
    event.preventDefault()
    first.focus?.()
  }
}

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
  padding: 8px 10px;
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

.token-usage-trigger-body {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex: 1;
  min-width: 0;
}

.token-usage-trigger-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.token-usage-trigger-badge {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--ch-color-accent, #3b82f6) 35%, var(--ch-color-border-muted));
  background: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 12%, var(--ch-color-surface-control));
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  flex-shrink: 0;
}

.token-usage-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 18px;
  background: rgba(9, 13, 22, 0.64);
  backdrop-filter: blur(5px);
  box-sizing: border-box;
}

.token-usage-modal {
  display: flex;
  flex-direction: column;
  width: min(940px, 96vw);
  max-width: 100%;
  max-height: min(86dvh, 800px);
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-lg, 12px);
  background: var(--ch-color-surface-elevated, var(--ch-color-canvas));
  color: var(--ch-color-text);
  box-shadow: 0 24px 56px rgba(0, 0, 0, 0.42);
  overflow: hidden;
  box-sizing: border-box;
}

.token-usage-header {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 18px 12px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: color-mix(in srgb, var(--ch-color-surface-control) 35%, var(--ch-color-canvas));
  flex-shrink: 0;
}

.token-usage-header-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.token-usage-title-group {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.token-usage-title-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.token-usage-title-group h3 {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
  letter-spacing: -0.01em;
}

.today-live-pill {
  display: inline-flex;
  align-items: center;
  height: 21px;
  padding: 0 8px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--ch-color-accent, #3b82f6) 40%, transparent);
  background: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 14%, transparent);
  color: var(--ch-color-text);
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.token-usage-subtitle {
  font-size: 12px;
  color: var(--ch-color-text-muted);
  line-height: 1.35;
}

.token-usage-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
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
  white-space: nowrap;
}

.token-usage-btn:hover:not(:disabled) {
  background: var(--ch-color-surface-control-hover);
}

.token-usage-btn:disabled {
  opacity: 0.6;
  cursor: default;
}

.token-usage-range-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.token-usage-controls-left {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.token-range-segmented {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 3px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 8px;
  background: var(--ch-color-canvas);
}

.token-range-btn {
  height: 26px;
  padding: 0 12px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--ch-color-text-muted);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}

.token-range-btn:hover {
  color: var(--ch-color-text);
}

.token-range-btn.active {
  background: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 18%, var(--ch-color-surface-control));
  color: var(--ch-color-text);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--ch-color-accent, #3b82f6) 45%, transparent);
}

.token-range-meta {
  font-size: 11px;
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
}

.token-usage-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  display: flex;
  flex-direction: column;
}

.token-usage-kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  padding: 14px 18px 10px;
}

.kpi-card {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  padding: 10px 12px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 8px);
  background: var(--ch-color-canvas);
}

.kpi-card--primary {
  border-color: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 40%, var(--ch-color-border-muted));
  background: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 5%, var(--ch-color-canvas));
}

.kpi-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  min-width: 0;
}

.kpi-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.kpi-range-tag,
.kpi-hit-pill {
  display: inline-flex;
  align-items: center;
  height: 17px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
  flex-shrink: 0;
}

.kpi-value {
  font-size: 19px;
  font-weight: 700;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
}

.kpi-mini-bar {
  height: 4px;
  border-radius: 999px;
  background: var(--ch-color-surface-control);
  overflow: hidden;
}

.kpi-mini-bar span {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--ch-color-accent, #3b82f6);
}

.kpi-sub {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
}

/* Daily Trend Chart Card */
.token-usage-chart-card {
  margin: 2px 18px 10px;
  padding: 12px 14px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-md, 10px);
  background: var(--ch-color-canvas);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.token-usage-provider-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0 18px 10px;
}

.provider-summary-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 999px;
  background: var(--ch-color-canvas);
  color: var(--ch-color-text);
  font: inherit;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
}

.provider-summary-badge:hover {
  border-color: var(--ch-color-accent, #3b82f6);
  background: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 8%, var(--ch-color-canvas));
}

.provider-summary-name {
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.03em;
  color: var(--ch-color-accent, #3b82f6);
}

.provider-summary-total {
  font-weight: 700;
}

.provider-summary-eff {
  color: var(--ch-color-text-muted);
  font-size: 10px;
}

.chart-card-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.chart-title-block {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.chart-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.chart-title-row h4 {
  margin: 0;
  font-size: 13px;
  font-weight: 700;
}

.chart-bucket-badge {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  background: var(--ch-color-surface-control);
  color: var(--ch-color-text-muted);
}

.chart-subtitle {
  margin: 0;
  font-size: 11px;
  color: var(--ch-color-text-muted);
  font-variant-numeric: tabular-nums;
}

.chart-legend {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.legend-swatch {
  display: inline-block;
  width: 12px;
  height: 3px;
  border-radius: 2px;
}

.legend-swatch--total {
  background: var(--ch-color-accent, #3b82f6);
}

.legend-swatch--main {
  background: var(--ch-color-text-muted);
  opacity: 0.65;
}

.chart-svg-wrap {
  width: 100%;
  min-width: 0;
}

.token-usage-trend-svg {
  display: block;
  width: 100%;
  height: auto;
  max-height: 170px;
  overflow: visible;
}

.chart-grid-line {
  stroke: var(--ch-color-border-muted);
  stroke-width: 1;
  stroke-dasharray: 3 3;
  opacity: 0.65;
}

.chart-axis-text {
  fill: var(--ch-color-text-muted);
  font-size: 10px;
  font-variant-numeric: tabular-nums;
  user-select: none;
}

.chart-axis-text--active {
  fill: var(--ch-color-text);
  font-weight: 700;
}

.chart-line-path {
  stroke: var(--ch-color-accent, #3b82f6);
  stroke-width: 2.25;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.chart-main-line-path {
  stroke: var(--ch-color-text-muted);
  stroke-width: 1.4;
  stroke-dasharray: 4 3;
  opacity: 0.55;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.chart-guide-line {
  stroke: var(--ch-color-accent, #3b82f6);
  stroke-width: 1;
  stroke-dasharray: 2 2;
  opacity: 0.5;
}

.chart-point-group {
  cursor: pointer;
}

.chart-point-dot {
  fill: var(--ch-color-canvas);
  stroke: var(--ch-color-accent, #3b82f6);
  stroke-width: 2;
  transition: r 0.12s ease;
}

.chart-point-dot--today,
.chart-point-dot--active {
  fill: var(--ch-color-accent, #3b82f6);
}

.chart-day-inspector {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 7px 10px;
  border-radius: 7px;
  background: color-mix(in srgb, var(--ch-color-surface-control) 50%, transparent);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  flex-wrap: wrap;
}

.inspector-date {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.inspector-today-tag {
  padding: 1px 6px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 16%, transparent);
  color: var(--ch-color-text);
  font-size: 10px;
  font-weight: 600;
}

.inspector-metrics {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.inspector-metrics span {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
}

.inspector-metrics small {
  color: var(--ch-color-text-muted);
  font-size: 10px;
}

/* Breakdown Tabs & Filter */
.token-usage-toolbar {
  position: sticky;
  top: 0;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 18px;
  border-top: 1px solid var(--ch-color-border-muted);
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-elevated, var(--ch-color-canvas));
  flex-wrap: wrap;
}

.token-usage-tabs {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  min-width: 0;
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
  white-space: nowrap;
}

.token-tab-btn.active {
  border-color: var(--ch-color-accent);
  background: color-mix(in srgb, var(--ch-color-accent) 14%, transparent);
  color: var(--ch-color-text);
}

.token-usage-filter {
  height: 28px;
  min-width: 200px;
  max-width: 100%;
  padding: 0 10px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: var(--ch-radius-sm, 6px);
  background: var(--ch-color-canvas);
  color: var(--ch-color-text);
  font-size: 12px;
  box-sizing: border-box;
}

.token-usage-body {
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
  min-width: 0;
}

.usage-item-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  cursor: pointer;
  list-style: none;
  min-width: 0;
}

.usage-item-summary::-webkit-details-marker {
  display: none;
}

.usage-item-summary:focus-visible {
  outline: 2px solid var(--ch-color-accent);
  outline-offset: -2px;
  border-radius: var(--ch-radius-md, 8px);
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
  min-width: 0;
}

.usage-item-title {
  font-size: 13px;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.usage-item-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--ch-color-text-muted);
}

.usage-share-bar {
  height: 3px;
  width: 100%;
  max-width: 220px;
  margin-top: 2px;
  border-radius: 999px;
  background: var(--ch-color-surface-control);
  overflow: hidden;
}

.usage-share-bar span {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: color-mix(in srgb, var(--ch-color-accent, #3b82f6) 75%, transparent);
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
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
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
  display: grid;
  grid-template-columns: repeat(4, minmax(52px, auto));
  gap: 12px;
  flex-shrink: 0;
}

.metric-col {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  min-width: 0;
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
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 8px;
  margin-bottom: 8px;
}

.usage-split-grid > div {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  padding: 7px 9px;
  border: 1px solid var(--ch-color-border-muted);
  border-radius: 6px;
  background: var(--ch-color-canvas);
  overflow-wrap: anywhere;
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
  flex-wrap: wrap;
  gap: 4px 10px;
  padding: 6px 8px;
  border-radius: 5px;
  background: var(--ch-color-canvas);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  min-width: 0;
}

.usage-subrow-label {
  min-width: 0;
  overflow-wrap: anywhere;
}

.usage-subrow-label small {
  margin-left: 5px;
  color: var(--ch-color-text-muted);
}

.usage-subrow-metrics {
  color: var(--ch-color-text-muted);
  overflow-wrap: anywhere;
}

.usage-subrow-metrics strong {
  color: var(--ch-color-text);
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
  flex-wrap: wrap;
  gap: 6px 8px;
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
  gap: 10px;
  color: #f85149;
}

@media (max-width: 720px) {
  .token-usage-backdrop {
    align-items: flex-end;
    padding: 0;
  }

  .token-usage-modal {
    width: 100vw;
    max-width: 100vw;
    max-height: 90dvh;
    border-radius: 16px 16px 0 0;
    border-left: 0;
    border-right: 0;
    border-bottom: 0;
  }

  .token-usage-header {
    padding: 12px 14px 10px;
    gap: 8px;
  }

  .token-usage-subtitle {
    font-size: 11px;
  }

  .token-usage-range-row {
    flex-direction: column;
    align-items: stretch;
    gap: 6px;
  }

  .token-range-segmented {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    width: 100%;
    box-sizing: border-box;
  }

  .token-range-btn {
    padding: 0 6px;
    text-align: center;
  }

  .token-usage-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px;
    padding: 10px 14px 8px;
  }

  .kpi-card {
    padding: 8px 10px;
  }

  .kpi-value {
    font-size: 16px;
  }

  .token-usage-chart-card {
    margin: 2px 14px 10px;
    padding: 10px 11px;
  }

  .chart-day-inspector {
    flex-direction: column;
    align-items: flex-start;
    gap: 6px;
  }

  .inspector-metrics {
    width: 100%;
    justify-content: space-between;
    gap: 6px 10px;
  }

  .token-usage-toolbar {
    padding: 8px 14px;
    gap: 8px;
  }

  .token-usage-tabs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); width: 100%; gap: 6px; }
  .token-tab-btn { width: 100%; padding: 0 8px; text-align: center; }
  .token-usage-filter { width: 100%; min-width: 0; }
  .token-usage-body { padding: 10px 14px 18px; }
  .usage-item-summary { flex-direction: column; align-items: stretch; gap: 8px; padding: 9px 10px; }
  .usage-share-bar { max-width: 100%; }
  .usage-item-metrics {
    width: 100%; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; padding: 6px 8px;
    border-radius: 6px; background: color-mix(in srgb, var(--ch-color-surface-control) 45%, transparent); box-sizing: border-box;
  }
  .metric-col { align-items: flex-start; }
  .metric-col--total { align-items: flex-end; }
  .usage-split-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
