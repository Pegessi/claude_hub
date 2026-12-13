<template>
  <section
    ref="panelRootEl"
    class="voice-composer"
    aria-label="Voice mode"
  >
    <!-- Settings Popover: progressive disclosure for voice, speed, engine & Companion LLM -->
    <div
      v-if="settingsOpen"
      ref="popoverEl"
      class="voice-popover"
      :class="{ 'is-downward': popoverDownward }"
      role="dialog"
      aria-label="Voice settings"
    >
      <div class="voice-popover-header">
        <span class="voice-popover-title">Voice settings</span>
        <span
          v-if="activeBackendBadge"
          class="voice-badge"
          :class="`is-${activeBackendBadge.toLowerCase()}`"
        >{{ activeBackendBadge }}</span>
      </div>

      <div
        v-if="voices.length > 0 || isRunningCpuSpeech"
        class="voice-pop-group"
      >
        <label class="voice-pop-label">
          <span>Voice</span>
          <select
            :value="effectiveVoiceSelectValue"
            aria-label="Speaking voice"
            :disabled="effectiveVoiceOptions.length <= 1"
            :title="effectiveVoiceOptions.length <= 1 && useCpuVoiceCatalog ? 'Switch Engine to Auto for GPU & cloned voices' : undefined"
            @change="setVoice(($event.target as HTMLSelectElement).value)"
          >
            <option
              v-for="option in effectiveVoiceOptions"
              :key="option.id"
              :value="option.id"
            >{{ option.label }}</option>
          </select>
        </label>
      </div>

      <div class="voice-pop-row-pair">
        <div class="voice-pop-group">
          <span class="voice-pop-caption">Speed</span>
          <div
            class="voice-speed-seg"
            role="group"
            aria-label="Speech speed"
          >
            <button
              v-for="spd in SPEED_OPTIONS"
              :key="spd"
              type="button"
              class="voice-seg-item"
              :class="{ 'is-active': speechSpeed === spd }"
              :aria-pressed="speechSpeed === spd"
              @click="setSpeechSpeed(spd)"
            >
              {{ spd }}×
            </button>
          </div>
        </div>

        <div class="voice-pop-group voice-pop-engine">
          <label class="voice-pop-label">
            <span>Engine</span>
            <select
              :value="backendMode"
              aria-label="Speech engine"
              @change="onBackendModeChange(($event.target as HTMLSelectElement).value as VoiceBackendMode)"
            >
              <option value="auto">Auto</option>
              <option value="cpu">CPU</option>
            </select>
          </label>
        </div>
      </div>

      <p class="voice-pop-hint">
        {{ engineGuidanceText }}
      </p>

      <template v-if="showCompanionBar">
        <div class="voice-pop-divider" />
        <div class="voice-pop-group">
          <div class="voice-pop-caption-row">
            <span class="voice-pop-caption">Companion provider</span>
            <span
              v-if="isCompanionDefault"
              class="voice-companion-default-badge"
              title="Active global default for new Companion voice sessions"
            >Default</span>
            <button
              v-else-if="canSetCompanionDefault"
              type="button"
              class="voice-link-btn"
              aria-label="Set as default companion model"
              :disabled="companionUpdating"
              @mousedown.prevent
              @click="saveAsDefaultCompanion"
            >
              Set default
            </button>
          </div>
          <select
            class="voice-pop-select"
            :value="selectedProviderValue"
            aria-label="Companion provider"
            :disabled="companionUpdating"
            @change="onProviderChange(($event.target as HTMLSelectElement).value)"
          >
            <option
              v-if="defaultProviderOptionLabel"
              value="__default__"
            >
              {{ defaultProviderOptionLabel }}
            </option>
            <option
              v-for="provider in companionProviders"
              :key="provider.id"
              :value="provider.id"
            >
              {{ formatProviderLabel(provider) }}
            </option>
          </select>
        </div>

        <div class="voice-pop-group">
          <label class="voice-pop-label">
            <span>Companion model</span>
            <select
              :value="selectedModelValue"
              aria-label="Companion model"
              :disabled="companionUpdating || (!activeProvider && !activeResolvedModel)"
              @change="onModelChange(($event.target as HTMLSelectElement).value)"
            >
              <option
                v-for="option in modelOptions"
                :key="option.id"
                :value="option.id"
              >{{ option.label }}</option>
              <option value="__custom__">Custom model…</option>
            </select>
          </label>

          <div
            v-if="customModelMode"
            class="voice-custom-model"
          >
            <input
              ref="customModelInputEl"
              v-model="customModelInput"
              type="text"
              aria-label="Custom companion model"
              placeholder="owner/model-id…"
              maxlength="160"
              @keydown.enter.prevent="applyCustomModel"
              @keydown.esc.stop.prevent="cancelCustomModel"
              @blur="onCustomModelBlur"
            >
            <button
              type="button"
              class="voice-mini-btn is-primary"
              :disabled="!customModelInput.trim() || companionUpdating"
              @mousedown.prevent
              @click="applyCustomModel"
            >
              Apply
            </button>
          </div>
        </div>
      </template>

      <div class="voice-pop-divider" />
      <label
        class="voice-pop-check"
        title="Clear interruption requests stop playback; other overlapping speech asks for confirmation. When off, microphone capture pauses during playback."
      >
        <span>Interrupt by voice</span>
        <input
          v-model="options.bargeIn"
          type="checkbox"
        >
      </label>

      <label
        class="voice-pop-check"
        title="Keep the microphone in Standby and ignore room noise until you say a wake word (e.g. Ted, Hey Ted, or Fairy). After TTS finishes, Follow-up stays open briefly for continuous multi-turn conversation."
      >
        <span>Wake word (Standby / Follow-up)</span>
        <input
          :checked="wakePolicy.enabled"
          type="checkbox"
          aria-label="Wake word mode"
          @change="onWakeEnabledChange(($event.target as HTMLInputElement).checked)"
        >
      </label>

      <template v-if="wakePolicy.enabled">
        <div class="voice-pop-group">
          <label class="voice-pop-label">
            <span>Wake words</span>
            <div class="voice-custom-model">
              <input
                v-model="wakeWordsInput"
                type="text"
                aria-label="Wake words"
                placeholder="Ted, Hey Ted, Fairy"
                maxlength="160"
                @keydown.enter.prevent="applyWakeWords"
                @blur="applyWakeWords"
              >
              <button
                type="button"
                class="voice-mini-btn is-primary"
                @mousedown.prevent
                @click="applyWakeWords"
              >
                Save
              </button>
            </div>
          </label>
        </div>

        <div class="voice-pop-row-pair">
          <div class="voice-pop-group voice-pop-engine">
            <label class="voice-pop-label">
              <span>Awake window</span>
              <select
                :value="wakePolicy.wake_window_seconds"
                aria-label="Awake window"
                @change="onWakeWindowChange(Number(($event.target as HTMLSelectElement).value))"
              >
                <option
                  v-for="sec in wakeWindowOptions"
                  :key="sec"
                  :value="sec"
                >{{ sec }}s</option>
              </select>
            </label>
          </div>

          <div class="voice-pop-group voice-pop-engine">
            <label class="voice-pop-label">
              <span>Follow-up window</span>
              <select
                :value="wakePolicy.follow_up_window_seconds"
                aria-label="Follow-up window"
                @change="onFollowUpWindowChange(Number(($event.target as HTMLSelectElement).value))"
              >
                <option
                  v-for="sec in followUpWindowOptions"
                  :key="sec"
                  :value="sec"
                >{{ sec }}s</option>
              </select>
            </label>
          </div>
        </div>
      </template>
    </div>

    <!-- Unified Morphing Composer Box -->
    <div class="voice-composer-box">
      <!-- 1. Slender 34px Voice Header Strip -->
      <header class="voice-strip">
        <div class="voice-strip-left">
          <div
            class="voice-route-switch"
            role="group"
            aria-label="Conversation mode"
          >
            <button
              type="button"
              class="voice-route-btn"
              :class="{ 'is-active': voiceMode === 'direct' }"
              :aria-pressed="voiceMode === 'direct'"
              :disabled="!capabilities || Boolean(pendingText)"
              @click="selectMode('direct')"
            >
              {{ capabilities?.is_dot ? 'Dot' : 'This Chat' }}
            </button>
            <button
              v-if="!capabilities || capabilities.modes.includes('companion')"
              type="button"
              class="voice-route-btn is-companion"
              :class="{ 'is-active': voiceMode === 'companion' }"
              :aria-pressed="voiceMode === 'companion'"
              :disabled="!capabilities || Boolean(pendingText)"
              @click="selectMode('companion')"
            >
              <svg
                viewBox="0 0 16 16"
                width="11"
                height="11"
                fill="currentColor"
                aria-hidden="true"
              >
                <path d="M8 1.6l1.55 4.25L13.8 7.4l-4.25 1.55L8 13.2 6.45 8.95 2.2 7.4l4.25-1.55L8 1.6z" />
              </svg>
              <span>Companion</span>
            </button>
          </div>

          <div class="voice-acoustic">
            <span
              class="voice-wave"
              :class="[
                `is-${view.status}`,
                {
                  'is-live': !muted,
                  'is-playing': playing,
                  'is-user-speaking': view.userSpeaking && !muted,
                },
              ]"
              aria-hidden="true"
            >
              <i
                v-for="(barHeight, idx) in waveBarStyles"
                :key="idx"
                :style="barHeight"
              />
            </span>
            <span
              class="voice-status"
              role="status"
              aria-live="polite"
            >{{ statusText }}</span>
            <span
              v-if="view.workerRunning !== null"
              class="voice-worker"
            >· Agent {{ view.workerRunning ? 'working' : 'idle' }}</span>
            <span
              v-if="bargeInNotice"
              class="voice-barge-notice"
              role="status"
            >· {{ bargeInNotice }}</span>
            <span
              v-if="wakeHeard && !wakeHeard.matched"
              class="voice-barge-notice voice-wake-heard"
              role="status"
              :title="`Standby transcribed this as “${wakeHeard.text}” but no wake word matched`"
            >· Heard “{{ wakeHeard.text }}”</span>
            <span
              v-if="view.wakePolicy.enabled && view.wakeState !== 'off'"
              class="voice-badge voice-wake-badge"
              :class="`is-wake-${view.wakeState}`"
              role="status"
              aria-label="Wake state"
            >{{ voiceWakeStateLabel(view.wakeState) }}</span>
            <span
              v-if="activeBackendBadge"
              class="voice-badge"
              :class="`is-${activeBackendBadge.toLowerCase()}`"
            >{{ activeBackendBadge }}</span>
          </div>
        </div>

        <div class="voice-strip-actions">
          <button
            v-if="showHistoryToggle"
            type="button"
            class="voice-history-btn"
            :class="{ 'is-open': transcriptExpanded }"
            aria-label="Toggle transcript"
            :aria-expanded="transcriptExpanded"
            @click="transcriptExpanded = !transcriptExpanded"
          >
            <span>{{ transcriptExpanded ? 'Latest only' : historyToggleLabel }}</span>
            <span
              class="voice-chevron"
              aria-hidden="true"
            >{{ transcriptExpanded ? '▾' : '▴' }}</span>
          </button>

          <button
            v-if="view.status === 'error'"
            type="button"
            class="voice-mini-btn"
            @click="restart"
          >
            Retry
          </button>

          <button
            type="button"
            class="voice-icon-btn"
            :class="{ 'is-muted': !soundEnabled }"
            :disabled="!connected || !capabilities?.available"
            :aria-pressed="soundEnabled"
            :aria-label="soundEnabled ? 'Sound off' : 'Sound on'"
            :title="soundEnabled ? 'Sound on (click to mute playback)' : 'Sound muted (click to enable playback)'"
            @click="soundEnabled ? disableSound() : enableSound()"
          >
            <svg
              v-if="soundEnabled"
              viewBox="0 0 16 16"
              width="14"
              height="14"
              fill="none"
              stroke="currentColor"
              stroke-width="1.4"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M2.5 6.2h2.5L8.4 3.5v9L5 9.8H2.5z" />
              <path d="M10.8 5.5a3.4 3.4 0 0 1 0 5M12.7 3.8a5.8 5.8 0 0 1 0 8.4" />
            </svg>
            <svg
              v-else
              viewBox="0 0 16 16"
              width="14"
              height="14"
              fill="none"
              stroke="currentColor"
              stroke-width="1.4"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M2.5 6.2h2.5L8.4 3.5v9L5 9.8H2.5z" />
              <path d="M11 6l3 4M14 6l-3 4" />
            </svg>
          </button>

          <button
            ref="settingsBtnEl"
            type="button"
            class="voice-icon-btn"
            :class="{ 'is-active': settingsOpen }"
            aria-label="Voice settings"
            aria-haspopup="dialog"
            :aria-expanded="settingsOpen"
            title="Voice & Companion settings"
            @click="toggleSettings"
          >
            <svg
              viewBox="0 0 16 16"
              width="14"
              height="14"
              fill="none"
              stroke="currentColor"
              stroke-width="1.4"
              stroke-linecap="round"
              aria-hidden="true"
            >
              <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11" />
              <circle
                cx="5.5"
                cy="4.5"
                r="1.45"
                fill="var(--ch-color-app-bg, #1b1b1c)"
              />
              <circle
                cx="10.5"
                cy="8"
                r="1.45"
                fill="var(--ch-color-app-bg, #1b1b1c)"
              />
              <circle
                cx="6.5"
                cy="11.5"
                r="1.45"
                fill="var(--ch-color-app-bg, #1b1b1c)"
              />
            </svg>
          </button>

          <button
            type="button"
            class="voice-icon-btn"
            aria-label="Close voice mode"
            title="Close voice mode"
            @click="close"
          >
            <svg
              viewBox="0 0 16 16"
              width="14"
              height="14"
              fill="none"
              stroke="currentColor"
              stroke-width="1.4"
              stroke-linecap="round"
              aria-hidden="true"
            >
              <path d="M4.2 4.2l7.6 7.6M11.8 4.2l-7.6 7.6" />
            </svg>
          </button>
        </div>
      </header>

      <!-- 2. Conversation Q&A Stage: Companion defaults to ONLY latest 1 round -->
      <div
        v-if="showConversationStage"
        ref="linesEl"
        class="voice-stage"
        :class="{ 'is-expanded': transcriptExpanded, 'is-expandable': earlierRoundsCount > 0 && !transcriptExpanded }"
        aria-label="Conversation"
        @click="onStageClick"
      >
        <div
          v-for="round in visibleRounds"
          :key="round.id"
          class="voice-round"
        >
          <template
            v-for="(line, lineIdx) in round.lines"
            :key="lineIdx"
          >
            <div
              v-if="line.role === 'relay'"
              class="voice-relay-line"
              :class="{ 'is-failed': line.ok === false }"
            >
              <svg
                viewBox="0 0 16 16"
                width="12"
                height="12"
                fill="none"
                stroke="currentColor"
                stroke-width="1.4"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true"
              >
                <path d="M3.5 4.5v4a2 2 0 0 0 2 2h6.5M9.5 7.8l2.8 2.7-2.8 2.7" />
              </svg>
              <span class="voice-relay-prefix">{{ relayPrefix(line) }}</span>
              <span class="voice-relay-text">{{ line.text }}</span>
            </div>

            <div
              v-else
              class="voice-qa-row"
              :class="`is-${line.role}`"
            >
              <span
                class="voice-role"
                :class="{ 'is-companion': line.role === 'assistant' && voiceMode === 'companion' }"
              >{{ roleLabel(line) }}</span>
              <span class="voice-line-text">{{ line.text }}</span>
            </div>
          </template>
        </div>
      </div>

      <!-- 3. Conditional Inline Notices (zero height when idle/healthy) -->
      <p
        v-if="view.error"
        class="voice-notice is-error"
        role="alert"
      >
        {{ view.error }}
      </p>
      <p
        v-if="microphoneError"
        class="voice-notice is-error"
        role="alert"
      >
        {{ microphoneError }}
      </p>
      <p
        v-if="capabilities && !capabilities.available"
        class="voice-notice"
      >
        Audio unavailable{{ capabilities.reason ? `: ${capabilities.reason}` : '' }}. You can still type — run <code>uv sync --extra voice &amp;&amp; ../scripts/voice-models.sh</code> on the Hub host to enable built-in CPU speech.
      </p>
      <div
        v-if="pendingText"
        class="voice-notice voice-pending"
        :class="{ 'is-error': pendingText.unconfirmed }"
        :role="pendingText.unconfirmed ? 'alert' : 'status'"
      >
        <span>{{ pendingText.unconfirmed ? 'Delivery unconfirmed; it may already have arrived. Check this Chat before resending:' : 'Waiting for receipt:' }} {{ pendingText.text }}</span>
        <button
          v-if="pendingText.unconfirmed"
          type="button"
          class="voice-mini-btn"
          @click="pendingText = null"
        >
          Keep draft and clear receipt warning
        </button>
      </div>
      <div
        v-if="view.candidate"
        class="voice-notice is-candidate"
        role="status"
      >
        <span class="voice-candidate-text">Heard during playback · Not sent: {{ view.candidate }}</span>
        <div class="voice-candidate-actions">
          <button
            type="button"
            class="voice-mini-btn is-primary"
            :disabled="!connected || Boolean(pendingText)"
            @click="confirmCandidate"
          >
            Send this
          </button>
          <button
            type="button"
            class="voice-mini-btn"
            aria-label="Edit candidate"
            @click="editCandidate"
          >
            Edit
          </button>
          <button
            type="button"
            class="voice-mini-btn"
            @click="dismissCandidate"
          >
            Dismiss
          </button>
        </div>
      </div>

      <!-- 4. Full-Width Composer Input + Native Bottom Toolbar -->
      <form
        class="voice-composer-body"
        @submit.prevent="submitTyped"
      >
        <input
          ref="typedInputEl"
          v-model="typed"
          class="voice-input"
          type="text"
          :disabled="!connected"
          :placeholder="inputPlaceholder"
          :aria-label="`Message ${targetLabel}`"
        >

        <div class="voice-toolbar">
          <div class="voice-toolbar-left">
            <button
              v-if="voices.length > 1 || isRunningCpuSpeech"
              ref="voiceTriggerEl"
              type="button"
              class="voice-picker-trigger"
              :title="`Speaking voice: ${activeVoiceLabel}`"
              @click="toggleSettings"
            >
              <span class="voice-picker-label">{{ activeVoiceShortLabel }}</span>
              <span
                class="voice-chevron"
                aria-hidden="true"
              >▴</span>
            </button>

            <button
              v-if="voiceMode === 'companion' && activeResolvedModel"
              ref="modelTriggerEl"
              type="button"
              class="voice-picker-trigger voice-companion-active"
              :title="activeResolvedModel"
              @click="toggleSettings"
            >
              <span class="voice-picker-label">Companion · {{ shortCompanionModel(activeResolvedModel) }}</span>
              <span
                class="voice-chevron"
                aria-hidden="true"
              >▴</span>
            </button>

            <span
              v-if="voiceMode === 'companion' && isCompanionDefault"
              class="voice-companion-default-badge"
              title="Active global default for new Companion voice sessions"
            >Default</span>
          </div>

          <div class="voice-toolbar-right">
            <button
              v-if="playing"
              type="button"
              class="voice-stop-btn"
              @click="interrupt"
            >
              Stop speaking
            </button>

            <button
              type="button"
              class="voice-ptt-btn"
              :class="{ 'is-active': pushToTalkActive }"
              :disabled="!connected || !capabilities?.available"
              :aria-pressed="pushToTalkActive"
              aria-label="Hold to talk"
              title="Hold to capture speech and flush immediately on release"
              @pointerdown.prevent="onPttPointerDown"
              @pointerup="endPushToTalk"
              @pointercancel="endPushToTalk"
              @lostpointercapture="endPushToTalk"
              @keydown.space.prevent="onPttKeyDown"
              @keyup.space.prevent="endPushToTalk"
              @keydown.enter.prevent="onPttKeyDown"
              @keyup.enter.prevent="endPushToTalk"
              @blur="onPttBlur"
            >
              Hold to talk
            </button>

            <button
              type="button"
              class="voice-mic-btn"
              :class="{ 'is-live': !muted, 'is-starting': microphoneStarting }"
              :disabled="!connected || !capabilities?.available"
              :aria-pressed="!muted"
              :aria-label="micAriaLabel"
              :title="micAriaLabel"
              @click="toggleMicrophone"
            >
              <svg
                viewBox="0 0 16 16"
                width="14"
                height="14"
                aria-hidden="true"
              >
                <rect
                  x="5.5"
                  y="1.5"
                  width="5"
                  height="8.5"
                  rx="2.5"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.4"
                />
                <path
                  d="M3 7.5a5 5 0 0 0 10 0M8 12.5v2.5"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.4"
                  stroke-linecap="round"
                />
              </svg>
              <span>{{ micButtonText }}</span>
            </button>

            <button
              type="submit"
              class="voice-send-btn"
              :disabled="!connected || !typed.trim() || Boolean(pendingText)"
            >
              Send
            </button>
          </div>
        </div>
      </form>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requireChatOwner, chatVoiceKey } from '../owners'
import { useVoiceSession } from './useVoiceSession'
import {
  companionProviderId,
  companionSelectionsMatch,
  groupVoiceRounds,
  normalizeWakeWordsInput,
  shortCompanionModel,
  voiceStatusLabel,
  voiceWakeStateLabel,
  type CompanionLLMSelection,
  type CompanionModelOption,
  type CompanionProviderOption,
  type VoiceBackendMode,
  type VoiceLine,
  type VoiceMode,
} from './voiceProtocol'

const SPEED_OPTIONS = [1, 1.15, 1.3] as const
const BASE_WAKE_WINDOW_OPTIONS = [5, 8, 12, 15] as const
const BASE_FOLLOW_UP_WINDOW_OPTIONS = [6, 10, 15, 20] as const

const props = defineProps<{ tabId: string }>()
const { closeVoice, voiceMode, voiceDraft: typed, voicePendingText } = requireChatOwner(chatVoiceKey)
const {
  voices, cpuVoices, voice, setVoice,
  backendMode, setBackendMode, speechSpeed, setSpeechSpeed,
  wakePolicy, setWakePolicy,
  inputLevel, pushToTalkActive, beginPushToTalk, endPushToTalk,
  bargeInNotice, wakeHeard, companionUpdating, setCompanionLLM,
  view, muted, microphoneStarting, microphoneError, soundEnabled, connected, capabilities,
  playing, options, pendingText, acknowledgedCallId, start, stop, startMicrophone, stopMicrophone,
  enableSound, disableSound, sendText, interrupt, confirmCandidate, dismissCandidate, takeCandidate,
} = useVoiceSession(() => props.tabId, voicePendingText)

const panelRootEl = ref<HTMLElement | null>(null)
const popoverEl = ref<HTMLElement | null>(null)
const settingsBtnEl = ref<HTMLButtonElement | null>(null)
const voiceTriggerEl = ref<HTMLButtonElement | null>(null)
const modelTriggerEl = ref<HTMLButtonElement | null>(null)
const linesEl = ref<HTMLElement | null>(null)
const typedInputEl = ref<HTMLInputElement | null>(null)
const customModelInputEl = ref<HTMLInputElement | null>(null)

const transcriptExpanded = ref(false)
const settingsOpen = ref(false)
const popoverDownward = ref(false)
const customModelMode = ref(false)
const customModelInput = ref('')
const wakeWordsInput = ref(wakePolicy.value.wake_words.join(', '))

watch(() => wakePolicy.value.wake_words, words => {
  wakeWordsInput.value = words.join(', ')
}, { deep: true })

const wakeWindowOptions = computed(() => {
  const cur = wakePolicy.value.wake_window_seconds
  return BASE_WAKE_WINDOW_OPTIONS.includes(cur as (typeof BASE_WAKE_WINDOW_OPTIONS)[number])
    ? [...BASE_WAKE_WINDOW_OPTIONS]
    : [...BASE_WAKE_WINDOW_OPTIONS, cur].sort((a, b) => a - b)
})

const followUpWindowOptions = computed(() => {
  const cur = wakePolicy.value.follow_up_window_seconds
  return BASE_FOLLOW_UP_WINDOW_OPTIONS.includes(cur as (typeof BASE_FOLLOW_UP_WINDOW_OPTIONS)[number])
    ? [...BASE_FOLLOW_UP_WINDOW_OPTIONS]
    : [...BASE_FOLLOW_UP_WINDOW_OPTIONS, cur].sort((a, b) => a - b)
})

const companionState = computed(() => view.value.companionLlm ?? capabilities.value?.companion_llm ?? null)
const companionProviders = computed(() => companionState.value?.providers ?? [])
const showCompanionBar = computed(() =>
  voiceMode.value === 'companion'
  && Boolean(companionState.value && (companionProviders.value.length > 0 || companionState.value.resolved || companionState.value.default_selection)),
)

const activeProvider = computed<CompanionProviderOption | null>(() => {
  const state = companionState.value
  const providers = companionProviders.value
  if (!state || !providers.length) return null
  const matchedId = companionProviderId(state.selection, providers)
  if (matchedId) {
    const matched = providers.find(item => item.id === matchedId)
    if (matched) return matched
  }
  if (state.selection.source === 'default') {
    const resolvedSource = state.resolved?.source ?? ''
    if (resolvedSource === 'Chat launch env') return providers.find(item => item.source === 'tab') ?? null
    if (resolvedSource === 'voice settings') return providers.find(item => item.source === 'settings') ?? null
    if (resolvedSource.startsWith('preset:')) return providers.find(item => item.id === resolvedSource) ?? null
    if (resolvedSource === 'env preset') return providers.find(item => item.source === 'preset') ?? null
  }
  return null
})

const activeResolvedModel = computed(() =>
  view.value.model
  ?? companionState.value?.resolved?.model
  ?? companionState.value?.selection.model
  ?? null,
)

const activeModel = computed(() =>
  companionState.value?.selection.model
  || companionState.value?.resolved?.model
  || activeProvider.value?.default_model
  || '',
)

const defaultProviderOptionLabel = computed<string | null>(() => {
  const state = companionState.value
  if (!state) return null
  if (state.scope === 'tab' && state.default_selection) {
    const defId = companionProviderId(state.default_selection, companionProviders.value)
    const defProvider = defId ? companionProviders.value.find(item => item.id === defId) : undefined
    const defName = defProvider?.label ?? state.default_selection.preset ?? state.default_selection.source
    const defModel = shortCompanionModel(state.default_selection.model ?? defProvider?.default_model)
    return `Default (${defName}${defModel ? ` · ${defModel}` : ''})`
  }
  if (!activeProvider.value) {
    return activeResolvedModel.value
      ? `Default (${shortCompanionModel(activeResolvedModel.value)})`
      : 'Default'
  }
  return null
})

const selectedProviderValue = computed(() => activeProvider.value?.id ?? '__default__')

const modelOptions = computed<CompanionModelOption[]>(() => {
  const base = activeProvider.value?.suggested_models ?? []
  const current = activeModel.value
  if (current && !base.some(option => option.id === current)) {
    return [...base, { id: current, label: current }]
  }
  return base
})

const selectedModelValue = computed(() => {
  if (customModelMode.value) return '__custom__'
  return activeModel.value || modelOptions.value[0]?.id || '__custom__'
})

const effectiveCurrentSelection = computed<CompanionLLMSelection | null>(() => {
  if (activeProvider.value) {
    return {
      source: activeProvider.value.source,
      preset: activeProvider.value.preset,
      model: activeModel.value || null,
    }
  }
  const sel = companionState.value?.selection
  if (sel && sel.source !== 'default') return sel
  return null
})

const isCompanionDefault = computed(() =>
  !customModelMode.value
  && companionSelectionsMatch(
    effectiveCurrentSelection.value,
    companionState.value?.default_selection,
    companionProviders.value,
  ),
)

const canSetCompanionDefault = computed(() => Boolean(effectiveCurrentSelection.value))

const targetLabel = computed(() =>
  voiceMode.value === 'companion'
    ? 'Companion'
    : capabilities.value?.is_dot
      ? 'Dot'
      : 'This Chat',
)

const inputPlaceholder = computed(() => {
  if (voiceMode.value === 'companion') {
    return muted.value ? 'Type a message to Companion, or click Speak…' : 'Speak freely, or type a message to Companion…'
  }
  return muted.value ? `Message ${targetLabel.value}…` : `Speak to dictate, or message ${targetLabel.value}…`
})

const activeBackendBadge = computed(() => {
  if (backendMode.value === 'cpu') return 'CPU'
  const asr = view.value.backends?.asr ?? ''
  const tts = view.value.backends?.tts ?? ''
  if (asr.startsWith('service:') || tts.startsWith('service:')) return 'GPU'
  if (asr.includes('cpu') || tts.includes('cpu')) return 'CPU'
  return null
})

const isRunningCpuSpeech = computed(() => backendMode.value === 'cpu' || activeBackendBadge.value === 'CPU')
const useCpuVoiceCatalog = computed(() => backendMode.value === 'cpu' || (activeBackendBadge.value === 'CPU' && voices.value.length <= 1))

const resolvedCpuVoices = computed(() =>
  cpuVoices.value.length > 0
    ? cpuVoices.value
    : [{ id: 'kokoro_zh', label: 'Built-in · Kokoro (CPU)' }],
)

const hasDistilledFairyCpu = computed(() =>
  resolvedCpuVoices.value.some(item => item.id.toLowerCase().includes('fairy')),
)

const effectiveVoiceOptions = computed(() => {
  if (useCpuVoiceCatalog.value) return resolvedCpuVoices.value
  return voices.value
})

const effectiveVoiceSelectValue = computed(() => {
  if (useCpuVoiceCatalog.value) {
    if (resolvedCpuVoices.value.some(item => item.id === voice.value)) return voice.value
    if (hasDistilledFairyCpu.value && (voice.value === 'default' || voice.value.toLowerCase().includes('fairy'))) {
      const fairyCpu = resolvedCpuVoices.value.find(item => item.id.toLowerCase().includes('fairy'))
      if (fairyCpu) return fairyCpu.id
    }
    return resolvedCpuVoices.value[0]?.id ?? 'kokoro_zh'
  }
  if (voices.value.some(item => item.id === voice.value)) return voice.value
  if (voice.value.toLowerCase().includes('fairy')) {
    const fairyGpu = voices.value.find(item => item.id.toLowerCase().includes('fairy'))
    if (fairyGpu) return fairyGpu.id
  }
  return voices.value[0]?.id ?? 'default'
})

const engineGuidanceText = computed(() => {
  if (capabilities.value && !capabilities.value.available) {
    return 'Local speech models not installed. Run uv sync --extra voice && ../scripts/voice-models.sh, or point CLAUDE_HUB_VOICE_*_URL at a remote voice service.'
  }
  if (backendMode.value === 'cpu') {
    return hasDistilledFairyCpu.value
      ? 'CPU runs SenseVoice + distilled Fairy · Lite locally (no GPU needed). Switch Engine to Auto for 1.7B GPU voices.'
      : 'CPU runs built-in SenseVoice + Kokoro locally (no GPU needed). Switch Engine to Auto for GPU & cloned voices.'
  }
  if (activeBackendBadge.value === 'CPU') {
    return hasDistilledFairyCpu.value
      ? 'Using built-in CPU speech (SenseVoice + Fairy · Lite). Set CLAUDE_HUB_VOICE_*_URL for 1.7B GPU & cloned voices.'
      : 'Using built-in CPU speech (SenseVoice + Kokoro). Set CLAUDE_HUB_VOICE_*_URL to a local or remote GPU host for Qwen3 & cloned voices.'
  }
  return hasDistilledFairyCpu.value
    ? 'Auto uses GPU speech & cloned voices, falling back to local CPU (Fairy · Lite) if unreachable.'
    : 'Auto uses GPU speech & cloned voices, falling back to local CPU (Kokoro) if unreachable.'
})

const activeVoiceLabel = computed(() => {
  const matched = effectiveVoiceOptions.value.find(item => item.id === effectiveVoiceSelectValue.value)
  if (matched) return matched.label
  return useCpuVoiceCatalog.value ? 'Built-in · Kokoro (CPU)' : 'Default'
})
const activeVoiceShortLabel = computed(() => {
  if (useCpuVoiceCatalog.value) {
    return effectiveVoiceSelectValue.value.toLowerCase().includes('fairy') ? 'Fairy (CPU)' : 'Kokoro (CPU)'
  }
  const label = activeVoiceLabel.value
  const dotIdx = label.indexOf('·')
  return dotIdx > 0 ? label.slice(0, dotIdx).trim() : label
})

/**
 * Suggest the most reliable configured wake word in the standby hint. Streaming
 * keyword spotting (and ASR fallback) both do better on multi-syllable phrases
 * than on a lone syllable, so prefer the longest word instead of the first one.
 */
const primaryWakeWord = computed(() => {
  const words = view.value.wakePolicy.wake_words.filter(word => word.trim())
  if (!words.length) return 'Hey Ted'
  return words.reduce((best, word) => (word.length > best.length ? word : best), words[0])
})

const statusText = computed(() => {
  if (view.value.userSpeaking && !muted.value) return 'Hearing you…'
  if (view.value.status === 'listening') {
    if (muted.value) return 'Mic off'
    if (view.value.wakePolicy.enabled) {
      if (view.value.wakeState === 'standby') return `Standby · Say "${primaryWakeWord.value}"`
      if (view.value.wakeState === 'awake') return 'Awake · Listening'
      if (view.value.wakeState === 'follow_up') return 'Follow-up · Listening'
    }
    return 'Listening'
  }
  return voiceStatusLabel(view.value.status)
})

const micAriaLabel = computed(() =>
  microphoneStarting.value ? 'Cancel microphone' : muted.value ? 'Start microphone' : 'Stop microphone',
)

const micButtonText = computed(() => {
  if (microphoneStarting.value) return 'Cancel'
  return muted.value ? 'Speak' : 'Listening'
})

const waveBarStyles = computed(() => {
  const weights = [0.55, 1, 0.78, 0.48]
  if (muted.value || playing.value || view.value.status !== 'listening') {
    return weights.map(() => undefined)
  }
  const level = Math.max(0.12, Math.min(1, inputLevel.value * 2.2))
  return weights.map(weight => ({ height: `${Math.round(3 + level * weight * 10)}px` }))
})

const rounds = computed(() => groupVoiceRounds(view.value.lines))
const earlierRoundsCount = computed(() => Math.max(0, rounds.value.length - 1))
const hasFailedLine = computed(() => view.value.lines.some(line => line.ok === false))

const showHistoryToggle = computed(() => {
  if (voiceMode.value === 'companion') return earlierRoundsCount.value > 0 || transcriptExpanded.value
  return rounds.value.length > 0
})

const historyToggleLabel = computed(() =>
  voiceMode.value === 'companion'
    ? `History (${earlierRoundsCount.value})`
    : `Transcript (${rounds.value.length})`,
)

const showConversationStage = computed(() => {
  if (!rounds.value.length) return false
  if (voiceMode.value === 'companion') return true
  return transcriptExpanded.value || hasFailedLine.value
})

const visibleRounds = computed(() => {
  if (transcriptExpanded.value) return rounds.value
  return rounds.value.slice(-1)
})

function selectMode(next: VoiceMode) {
  if (voiceMode.value === next) return
  transcriptExpanded.value = false
  voiceMode.value = next
}

function toggleSettings() {
  if (!settingsOpen.value) {
    const rect = panelRootEl.value?.getBoundingClientRect()
    const spaceAbove = rect ? rect.top : window.innerHeight
    const spaceBelow = rect ? window.innerHeight - rect.bottom : 0
    popoverDownward.value = spaceAbove < 300 && spaceBelow > spaceAbove
  }
  settingsOpen.value = !settingsOpen.value
  if (!settingsOpen.value) customModelMode.value = false
}

function onWindowKeyDown(event: KeyboardEvent) {
  if (event.key !== 'Escape' || !settingsOpen.value) return
  if (customModelMode.value) {
    event.preventDefault()
    event.stopPropagation()
    customModelMode.value = false
    return
  }
  event.preventDefault()
  event.stopPropagation()
  settingsOpen.value = false
  settingsBtnEl.value?.focus()
}

function onDocumentPointerDown(event: PointerEvent) {
  if (!settingsOpen.value) return
  const target = event.target as Node | null
  if (!target) return
  if (
    popoverEl.value?.contains(target)
    || settingsBtnEl.value?.contains(target)
    || voiceTriggerEl.value?.contains(target)
    || modelTriggerEl.value?.contains(target)
  ) {
    return
  }
  settingsOpen.value = false
  customModelMode.value = false
}

function onStageClick(event: MouseEvent) {
  if (transcriptExpanded.value || earlierRoundsCount.value === 0) return
  const selection = window.getSelection?.()
  if (selection && selection.toString().length > 0) return
  if ((event.target as HTMLElement | null)?.closest('button, a')) return
  transcriptExpanded.value = true
}

function formatProviderLabel(provider: CompanionProviderOption): string {
  return provider.base_host ? `${provider.label} · ${provider.base_host}` : provider.label
}

function onProviderChange(value: string) {
  customModelMode.value = false
  if (value === '__default__') {
    void setCompanionLLM({ source: 'default', clearTabOverride: true })
    return
  }
  const provider = companionProviders.value.find(item => item.id === value)
  if (!provider) return
  const nextModel = provider.suggested_models[0]?.id || provider.default_model || null
  void setCompanionLLM({
    source: provider.source,
    preset: provider.preset,
    model: nextModel,
  })
}

function onModelChange(value: string) {
  if (value === '__custom__') {
    customModelMode.value = true
    customModelInput.value = activeModel.value
    void nextTick(() => customModelInputEl.value?.focus())
    return
  }
  customModelMode.value = false
  const sel = effectiveCurrentSelection.value
  if (!sel) return
  void setCompanionLLM({
    source: sel.source,
    preset: sel.preset,
    model: value,
  })
}

function applyCustomModel() {
  const trimmed = customModelInput.value.trim()
  if (!trimmed) return
  const fallbackProvider = activeProvider.value ?? companionProviders.value[0]
  const sel = effectiveCurrentSelection.value
  const source = sel?.source ?? fallbackProvider?.source
  if (!source) return
  const preset = sel?.preset ?? fallbackProvider?.preset ?? null
  customModelMode.value = false
  if (trimmed !== activeModel.value || companionState.value?.selection.source === 'default') {
    void setCompanionLLM({ source, preset, model: trimmed })
  }
}

function cancelCustomModel() {
  customModelMode.value = false
}

function onCustomModelBlur() {
  if (!customModelMode.value) return
  const trimmed = customModelInput.value.trim()
  if (!trimmed || trimmed === activeModel.value) {
    customModelMode.value = false
    return
  }
  applyCustomModel()
}

function saveAsDefaultCompanion() {
  const sel = effectiveCurrentSelection.value
  if (!sel) return
  let chosenModel = sel.model
  if (customModelMode.value && customModelInput.value.trim()) {
    chosenModel = customModelInput.value.trim()
    customModelMode.value = false
  }
  void setCompanionLLM({
    source: sel.source,
    preset: sel.preset,
    model: chosenModel,
    setDefault: true,
    clearTabOverride: true,
  })
}

function onWakeEnabledChange(enabled: boolean) {
  void setWakePolicy({ enabled })
  // Turning standby on is an explicit microphone gesture: arm capture right
  // away, otherwise the backend never receives audio and nothing can wake.
  if (enabled && muted.value && !microphoneStarting.value) {
    void startMicrophone()
  }
}

function applyWakeWords() {
  const normalized = normalizeWakeWordsInput(wakeWordsInput.value)
  wakeWordsInput.value = normalized.join(', ')
  if (normalized.join('|') !== wakePolicy.value.wake_words.join('|')) {
    void setWakePolicy({ wake_words: normalized })
  }
}

function onWakeWindowChange(seconds: number) {
  if (Number.isFinite(seconds) && seconds >= 2) {
    void setWakePolicy({ wake_window_seconds: seconds })
  }
}

function onFollowUpWindowChange(seconds: number) {
  if (Number.isFinite(seconds) && seconds >= 2) {
    void setWakePolicy({ follow_up_window_seconds: seconds })
  }
}

function onBackendModeChange(next: VoiceBackendMode) {
  setBackendMode(next)
  if (next === 'auto' && voices.value.length > 0 && !voices.value.some(item => item.id === voice.value)) {
    if (voice.value.toLowerCase().includes('fairy')) {
      const gpuFairy = voices.value.find(item => item.id.toLowerCase().includes('fairy'))
      if (gpuFairy) {
        setVoice(gpuFairy.id)
        return
      }
    }
    setVoice(voices.value[0]?.id ?? 'default')
  }
}

function roleLabel(line: VoiceLine) {
  if (line.role === 'user') return 'You'
  if (line.role === 'assistant') {
    if (voiceMode.value === 'companion' && effectiveVoiceSelectValue.value.toLowerCase().includes('fairy')) {
      return 'Fairy'
    }
    return targetLabel.value
  }
  return relayPrefix(line)
}

function relayPrefix(line: VoiceLine): string {
  if (voiceMode.value === 'direct') {
    return line.ok === false ? 'Delivery failed:' : 'Delivered:'
  }
  if (line.ok === false) return 'Failed to send to this Chat:'
  if (line.state === 'queued' || line.state === 'waiting') return 'Queued in this Chat:'
  return 'Sent to this Chat:'
}

function submitTyped() {
  sendText(typed.value)
}

async function editCandidate() {
  const candidate = takeCandidate()
  if (!candidate) return
  typed.value = typed.value.trim() ? `${typed.value.trim()} ${candidate}` : candidate
  await nextTick()
  typedInputEl.value?.focus()
}

function onPttPointerDown(event: PointerEvent) {
  try {
    (event.currentTarget as HTMLElement | null)?.setPointerCapture?.(event.pointerId)
  } catch {
    // Synthetic or non-capturable pointer event; window listeners release on pointerup.
  }
  void beginPushToTalk()
}

function onPttKeyDown(event: KeyboardEvent) {
  if (!event.repeat) void beginPushToTalk()
}

function onPttBlur() {
  if (pushToTalkActive.value) endPushToTalk()
}

function detachWindowPttListeners() {
  window.removeEventListener('pointerup', endPushToTalk)
  window.removeEventListener('pointercancel', endPushToTalk)
}

watch(pushToTalkActive, active => {
  detachWindowPttListeners()
  if (active) {
    window.addEventListener('pointerup', endPushToTalk)
    window.addEventListener('pointercancel', endPushToTalk)
  }
})

onBeforeUnmount(() => {
  detachWindowPttListeners()
  document.removeEventListener('pointerdown', onDocumentPointerDown)
  window.removeEventListener('keydown', onWindowKeyDown)
})

watch(pendingText, (value, previous) => {
  if (!value && previous && previous.callId === acknowledgedCallId.value && typed.value.trim() === previous.text) typed.value = ''
})

function toggleMicrophone() {
  if (microphoneStarting.value || !muted.value) stopMicrophone()
  else void startMicrophone()
}

function restart() {
  customModelMode.value = false
  void start(voiceMode.value)
}

function close() {
  settingsOpen.value = false
  customModelMode.value = false
  stop()
  closeVoice()
}

watch([() => view.value.lines, transcriptExpanded], async () => {
  if (!transcriptExpanded.value) return
  await nextTick()
  linesEl.value?.scrollTo({ top: linesEl.value.scrollHeight })
})
watch(voiceMode, restart)
watch(() => props.tabId, () => { stop(); closeVoice() })
onMounted(() => {
  document.addEventListener('pointerdown', onDocumentPointerDown)
  window.addEventListener('keydown', onWindowKeyDown)
  restart()
})
</script>

<style scoped>
.voice-composer {
  position: relative;
  width: 100%;
  max-width: 100%;
  box-sizing: border-box;
  color: var(--ch-color-text, #ececef);
  font-size: 12px;
}

.voice-composer-box {
  border: 1px solid var(--ch-color-border-strong, var(--ch-color-border, #3a3a40));
  border-radius: calc(var(--ch-radius-md, 8px) + 2px);
  background: var(--ch-color-app-bg, var(--ch-color-surface, #1b1b1c));
  box-shadow: 0 8px 24px var(--ch-shadow-color-soft, rgba(0, 0, 0, 0.28));
  transition: border-color 120ms ease;
  max-width: 100%;
  box-sizing: border-box;
}

.voice-composer-box:focus-within {
  border-color: var(--ch-color-accent, #7cb7ff);
}

/* 1. Slender Voice Header Strip */
.voice-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 6px;
  border-bottom: 1px solid var(--ch-color-border-muted, #28282c);
  min-width: 0;
}

.voice-strip-left {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1 1 0;
  min-width: 0;
}

.voice-route-switch {
  display: inline-flex;
  align-items: center;
  gap: 1px;
  padding: 2px;
  border: 1px solid var(--ch-color-border-muted, #28282c);
  border-radius: var(--ch-radius-sm, 4px);
  background: var(--ch-color-surface-sunken, rgba(0, 0, 0, 0.22));
  flex-shrink: 0;
}

.voice-route-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 24px;
  padding: 0 8px;
  border: 0;
  border-radius: calc(var(--ch-radius-sm, 4px) - 1px);
  background: transparent;
  color: var(--ch-color-text-muted, #adadb5);
  font: inherit;
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 120ms ease, color 120ms ease;
}

.voice-route-btn:hover:not(:disabled) {
  color: var(--ch-color-text, #ececef);
}

.voice-route-btn.is-active {
  background: var(--ch-color-surface-control, #29292c);
  color: var(--ch-color-text-strong, #f9f9fa);
  font-weight: 600;
}

.voice-route-btn.is-companion.is-active {
  color: var(--ch-color-accent, #7cb7ff);
}

.voice-acoustic {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: 1 1 0;
  min-width: 0;
  overflow: hidden;
}

.voice-wave {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  height: 14px;
  flex-shrink: 0;
}

.voice-wave i {
  display: block;
  width: 2px;
  height: 3px;
  border-radius: 2px;
  background: var(--ch-color-text-subtle, #88888f);
  transition: height 90ms linear, background-color 120ms ease;
}

.voice-wave.is-live.is-listening i,
.voice-wave.is-user-speaking i {
  background: var(--ch-color-success, #4ade80);
}

.voice-wave.is-playing i,
.voice-wave.is-speaking i {
  background: var(--ch-color-accent, #7cb7ff);
  animation: voiceWaveSpeak 680ms ease-in-out infinite;
}

.voice-wave.is-thinking i,
.voice-wave.is-transcribing i,
.voice-wave.is-connecting i,
.voice-wave.is-loading i {
  background: var(--ch-color-accent, #7cb7ff);
  height: 4px;
  animation: voiceWavePulse 1s ease-in-out infinite;
}

.voice-wave.is-error i {
  background: var(--ch-color-danger, #f87171);
}

.voice-wave i:nth-child(2) { animation-delay: 120ms; }
.voice-wave i:nth-child(3) { animation-delay: 240ms; }
.voice-wave i:nth-child(4) { animation-delay: 90ms; }

@keyframes voiceWaveSpeak {
  0%, 100% { height: 3px; }
  50% { height: 12px; }
}

@keyframes voiceWavePulse {
  0%, 100% { opacity: 0.35; }
  50% { opacity: 1; }
}

.voice-status {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ch-color-text-muted, #adadb5);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.voice-worker,
.voice-barge-notice {
  font-size: 11px;
  color: var(--ch-color-text-subtle, #88888f);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.voice-badge,
.voice-companion-default-badge {
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
  padding: 1px 5px;
  border-radius: var(--ch-radius-sm, 4px);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.02em;
  border: 1px solid var(--ch-color-border, #2f2f33);
  background: var(--ch-color-surface-control, #29292c);
  color: var(--ch-color-text, #ececef);
}

.voice-badge.is-gpu,
.voice-companion-default-badge {
  border-color: var(--ch-color-accent-ring, #7cb7ff);
  background: var(--ch-color-accent-soft, rgba(90, 156, 240, 0.14));
}

.voice-wake-badge.is-wake-standby {
  color: var(--ch-color-text-muted, #adadb5);
}

.voice-wake-badge.is-wake-awake {
  border-color: var(--ch-color-success, #4ade80);
  background: var(--ch-color-success-bg, rgba(74, 222, 128, 0.14));
  color: var(--ch-color-success, #4ade80);
}

.voice-wake-badge.is-wake-follow_up {
  border-color: var(--ch-color-accent-ring, #7cb7ff);
  background: var(--ch-color-accent-soft, rgba(90, 156, 240, 0.14));
  color: var(--ch-color-accent, #7cb7ff);
}

.voice-strip-actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}

.voice-history-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 7px;
  border: 1px solid transparent;
  border-radius: var(--ch-radius-sm, 4px);
  background: transparent;
  color: var(--ch-color-text-muted, #adadb5);
  font: inherit;
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 120ms ease, color 120ms ease;
}

.voice-history-btn:hover,
.voice-history-btn.is-open {
  color: var(--ch-color-text, #ececef);
  background: var(--ch-color-surface-control-hover, #313135);
}

.voice-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: var(--ch-radius-sm, 4px);
  background: transparent;
  color: var(--ch-color-text-muted, #adadb5);
  cursor: pointer;
  transition: background-color 120ms ease, border-color 120ms ease, color 120ms ease;
}

.voice-icon-btn:hover:not(:disabled) {
  color: var(--ch-color-text, #ececef);
  background: var(--ch-color-surface-control-hover, #313135);
}

.voice-icon-btn.is-active {
  color: var(--ch-color-accent, #7cb7ff);
  border-color: var(--ch-color-accent-ring, #7cb7ff);
  background: var(--ch-color-accent-soft, rgba(90, 156, 240, 0.14));
}

.voice-icon-btn.is-muted {
  color: var(--ch-color-text-subtle, #88888f);
}

/* 2. Companion Q&A Stage */
.voice-stage {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--ch-color-border-muted, #28282c);
  background: color-mix(in srgb, var(--ch-color-surface-soft, #202022) 60%, transparent);
  overflow-wrap: anywhere;
}

.voice-stage.is-expandable {
  cursor: pointer;
}

.voice-stage.is-expanded {
  max-height: 196px;
  overflow-y: auto;
}

.voice-round {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.voice-stage.is-expanded .voice-round + .voice-round {
  padding-top: 8px;
  border-top: 1px dashed var(--ch-color-border-muted, #28282c);
}

.voice-qa-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12.5px;
  line-height: 1.48;
  min-width: 0;
}

.voice-role {
  flex: 0 0 auto;
  min-width: 38px;
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-subtle, #88888f);
}

.voice-role.is-companion {
  color: var(--ch-color-accent, #7cb7ff);
}

.voice-qa-row.is-user .voice-line-text {
  color: var(--ch-color-text-muted, #adadb5);
}

.voice-qa-row.is-assistant .voice-line-text {
  color: var(--ch-color-text, #ececef);
}

.voice-stage:not(.is-expanded) .voice-qa-row.is-user .voice-line-text {
  display: -webkit-box;
  -webkit-line-clamp: 1;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.voice-stage:not(.is-expanded) .voice-qa-row.is-assistant .voice-line-text {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

/* Understated single-line Relay Receipt ("Sent to this Chat:") */
.voice-relay-line {
  display: flex;
  align-items: baseline;
  gap: 5px;
  padding-left: 46px;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--ch-color-text-subtle, #88888f);
  min-width: 0;
}

.voice-relay-line svg {
  flex-shrink: 0;
  transform: translateY(2px);
}

.voice-relay-prefix {
  flex-shrink: 0;
  font-weight: 600;
  color: var(--ch-color-text-muted, #adadb5);
}

.voice-relay-text {
  min-width: 0;
  color: var(--ch-color-text-subtle, #88888f);
}

.voice-stage:not(.is-expanded) .voice-relay-text {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.voice-relay-line.is-failed,
.voice-relay-line.is-failed .voice-relay-prefix,
.voice-relay-line.is-failed .voice-relay-text {
  color: var(--ch-color-danger-strong, #f87171);
}

/* 3. Conditional Inline Notices */
.voice-notice {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin: 0;
  padding: 6px 10px;
  border-bottom: 1px solid var(--ch-color-border-muted, #28282c);
  font-size: 12px;
  line-height: 1.4;
  color: var(--ch-color-text-muted, #adadb5);
  overflow-wrap: anywhere;
}

.voice-notice.is-error {
  background: var(--ch-color-danger-bg, rgba(239, 68, 68, 0.14));
  color: var(--ch-color-danger-text, var(--ch-color-danger-strong, #fca5a5));
}

.voice-notice.is-candidate {
  background: var(--ch-color-warning-bg, rgba(251, 191, 36, 0.12));
  color: var(--ch-color-text, #ececef);
}

.voice-candidate-text {
  flex: 1 1 180px;
  min-width: 0;
}

.voice-candidate-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
}

/* 4. Unified Composer Input + Native Bottom Toolbar */
.voice-composer-body {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 5px;
}

.voice-input {
  width: 100%;
  min-width: 0;
  min-height: 34px;
  padding: 6px 7px;
  border: 0;
  border-radius: var(--ch-radius-sm, 4px);
  background: transparent;
  color: var(--ch-color-text, #ececef);
  font: inherit;
  font-size: max(13px, var(--ch-editable-font-min, 13px));
  line-height: 1.4;
  outline: none;
  box-sizing: border-box;
}

.voice-input::placeholder {
  color: var(--ch-color-text-subtle, #88888f);
}

.voice-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  min-width: 0;
}

.voice-toolbar-left {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex: 1 1 120px;
  min-width: 0;
  overflow: hidden;
}

.voice-picker-trigger {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 30px;
  max-width: 210px;
  padding: 0 7px;
  border: 1px solid transparent;
  border-radius: var(--ch-radius-sm, 4px);
  background: transparent;
  color: var(--ch-color-text-muted, #adadb5);
  font: inherit;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  min-width: 0;
  transition: background-color 120ms ease, color 120ms ease;
}

.voice-picker-trigger:hover {
  color: var(--ch-color-text, #ececef);
  background: var(--ch-color-surface-control-hover, #313135);
}

.voice-picker-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.voice-chevron {
  font-size: 10px;
  opacity: 0.75;
  flex-shrink: 0;
}

.voice-toolbar-right {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
  margin-left: auto;
}

.voice-ptt-btn,
.voice-mic-btn,
.voice-stop-btn,
.voice-mini-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--ch-color-border, #2f2f33);
  border-radius: var(--ch-radius-sm, 4px);
  background: var(--ch-color-surface-control, #29292c);
  color: var(--ch-color-text, #ececef);
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  box-sizing: border-box;
  transition: background-color 120ms ease, border-color 120ms ease, color 120ms ease;
}

.voice-mini-btn {
  height: 26px;
  padding: 0 8px;
  font-size: 11.5px;
}

.voice-ptt-btn {
  background: transparent;
  color: var(--ch-color-text-muted, #adadb5);
}

.voice-ptt-btn:hover:not(:disabled),
.voice-mic-btn:hover:not(:disabled),
.voice-stop-btn:hover:not(:disabled),
.voice-mini-btn:hover:not(:disabled) {
  color: var(--ch-color-text, #ececef);
  background: var(--ch-color-surface-control-hover, #313135);
}

.voice-ptt-btn.is-active {
  color: var(--ch-color-accent, #7cb7ff);
  border-color: var(--ch-color-accent-ring, #7cb7ff);
  background: var(--ch-color-accent-soft, rgba(90, 156, 240, 0.16));
}

.voice-mic-btn.is-live {
  color: var(--ch-color-success, #4ade80);
  border-color: var(--ch-color-success, #4ade80);
  background: var(--ch-color-success-bg, rgba(74, 222, 128, 0.14));
  font-weight: 600;
}

.voice-stop-btn {
  border-color: var(--ch-color-danger-border, rgba(239, 68, 68, 0.4));
}

.voice-send-btn,
.voice-mini-btn.is-primary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 32px;
  padding: 0 13px;
  border: 0;
  border-radius: var(--ch-radius-sm, 4px);
  background: var(--ch-color-accent-strong, #3276ba);
  color: var(--ch-color-on-accent, #ffffff);
  font: inherit;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 120ms ease;
}

.voice-mini-btn.is-primary {
  height: 26px;
  padding: 0 9px;
  font-size: 11.5px;
}

.voice-send-btn:hover:not(:disabled),
.voice-mini-btn.is-primary:hover:not(:disabled) {
  background: var(--ch-color-accent-fill-hover, #3478bb);
}

/* Settings Popover */
.voice-popover {
  position: absolute;
  right: 0;
  bottom: calc(100% + 8px);
  z-index: 35;
  width: min(320px, 100%);
  max-height: min(380px, calc(100dvh - 24px));
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--ch-color-border-strong, var(--ch-color-border, #3a3a40));
  border-radius: calc(var(--ch-radius-md, 8px) + 2px);
  background: var(--ch-color-surface-raised, var(--ch-color-surface, #242426));
  box-shadow: var(--ch-shadow-popover, 0 14px 36px rgba(0, 0, 0, 0.46));
  box-sizing: border-box;
}

.voice-popover.is-downward {
  bottom: auto;
  top: calc(100% + 8px);
}

.voice-popover-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.voice-popover-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--ch-color-text-strong, #f9f9fa);
}

.voice-pop-divider {
  height: 1px;
  background: var(--ch-color-border-muted, #28282c);
}

.voice-pop-row-pair {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.voice-pop-row-pair > .voice-pop-group {
  flex: 1 1 120px;
  min-width: 0;
}

.voice-pop-group {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.voice-pop-label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-muted, #adadb5);
}

.voice-pop-caption-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.voice-pop-caption {
  font-size: 11px;
  font-weight: 600;
  color: var(--ch-color-text-muted, #adadb5);
}

.voice-pop-hint {
  margin: 0;
  font-size: 11px;
  line-height: 1.45;
  color: var(--ch-color-text-muted, #adadb5);
}

.voice-link-btn {
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--ch-color-accent, #7cb7ff);
  font: inherit;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}

.voice-pop-label select,
.voice-pop-select {
  width: 100%;
  min-width: 0;
  height: 30px;
  padding: 0 7px;
  border: 1px solid var(--ch-color-border, #2f2f33);
  border-radius: var(--ch-radius-sm, 4px);
  background: var(--ch-color-app-bg, var(--ch-color-surface, #1b1b1c));
  color: var(--ch-color-text, #ececef);
  font: inherit;
  font-size: 12px;
  box-sizing: border-box;
}

.voice-speed-seg {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 2px;
  padding: 2px;
  border: 1px solid var(--ch-color-border, #2f2f33);
  border-radius: var(--ch-radius-sm, 4px);
  background: var(--ch-color-surface-sunken, rgba(0, 0, 0, 0.22));
}

.voice-seg-item {
  height: 24px;
  border: 0;
  border-radius: calc(var(--ch-radius-sm, 4px) - 1px);
  background: transparent;
  color: var(--ch-color-text-muted, #adadb5);
  font: inherit;
  font-size: 11.5px;
  cursor: pointer;
}

.voice-seg-item.is-active {
  background: var(--ch-color-surface-control, #29292c);
  color: var(--ch-color-text-strong, #f9f9fa);
  font-weight: 600;
}

.voice-custom-model {
  display: flex;
  gap: 5px;
  margin-top: 4px;
  min-width: 0;
}

.voice-custom-model input {
  flex: 1 1 0;
  min-width: 0;
  height: 28px;
  padding: 0 7px;
  border: 1px solid var(--ch-color-border, #2f2f33);
  border-radius: var(--ch-radius-sm, 4px);
  background: var(--ch-color-app-bg, var(--ch-color-surface, #1b1b1c));
  color: var(--ch-color-text, #ececef);
  font: inherit;
  font-size: max(12px, var(--ch-editable-font-min, 12px));
  box-sizing: border-box;
}

.voice-pop-check {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  color: var(--ch-color-text, #ececef);
  cursor: pointer;
}

.voice-route-btn:disabled,
.voice-icon-btn:disabled,
.voice-ptt-btn:disabled,
.voice-mic-btn:disabled,
.voice-send-btn:disabled,
.voice-mini-btn:disabled,
.voice-link-btn:disabled,
.voice-pop-label select:disabled,
.voice-pop-select:disabled,
.voice-input:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

@media (prefers-reduced-motion: reduce) {
  .voice-composer-box,
  .voice-route-btn,
  .voice-wave i,
  .voice-icon-btn,
  .voice-ptt-btn,
  .voice-mic-btn,
  .voice-send-btn {
    transition: none;
    animation: none;
  }
}

@media (max-width: 640px) {
  .voice-popover {
    left: 0;
    right: 0;
    width: 100%;
  }

  .voice-strip {
    flex-wrap: wrap;
    gap: 4px;
  }

  .voice-worker,
  .voice-barge-notice {
    display: none;
  }

  .voice-route-btn {
    min-height: 36px;
    padding: 0 7px;
  }

  .voice-icon-btn {
    width: 38px;
    height: 38px;
  }

  .voice-history-btn,
  .voice-ptt-btn,
  .voice-mic-btn,
  .voice-stop-btn,
  .voice-send-btn,
  .voice-mini-btn,
  .voice-pop-label select,
  .voice-pop-select,
  .voice-custom-model input {
    min-height: 40px;
  }

  .voice-relay-line {
    padding-left: 0;
  }
}
</style>
