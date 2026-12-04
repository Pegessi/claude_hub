<template>
  <button
    type="button"
    class="composer-voice-toggle"
    :class="{ 'is-on': isVoiceOpen }"
    :aria-pressed="isVoiceOpen"
    :aria-label="isVoiceOpen ? 'Close voice mode' : 'Open voice mode'"
    :title="isVoiceOpen ? 'Close voice mode' : 'Open voice mode: talk directly to this Chat or choose a companion'"
    @click="toggleVoice"
  >
    <svg
      viewBox="0 0 16 16"
      width="15"
      height="15"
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
  </button>
</template>

<script setup lang="ts">
import { requireChatOwner, chatVoiceKey } from '../owners'

const { isVoiceOpen, toggleVoice } = requireChatOwner(chatVoiceKey)
</script>

<style scoped>
.composer-voice-toggle {
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: var(--ch-radius-sm, 4px);
  background: transparent;
  color: var(--ch-color-text-muted, #bbb);
  cursor: pointer;
  transition: background-color 120ms ease, border-color 120ms ease, color 120ms ease;
}

.composer-voice-toggle:hover {
  color: var(--ch-color-text, #eee);
  background: var(--ch-color-surface-control-hover, rgba(128, 128, 128, 0.16));
}

.composer-voice-toggle.is-on {
  color: var(--ch-color-accent, #7cb7ff);
  border-color: var(--ch-color-accent-ring, #7cb7ff);
  background: var(--ch-color-accent-soft, rgba(90, 156, 240, 0.14));
}

@media (prefers-reduced-motion: reduce) {
  .composer-voice-toggle {
    transition: none;
  }
}
</style>
