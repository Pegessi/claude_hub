import { ref, watch, type ComputedRef, type Ref } from 'vue'
import type { ChatVoice } from '../owners'
import type { VoiceMode, VoicePendingText } from './voiceProtocol'

/** The panel may close while its Chat's selected conversation mode survives. */
export function useChatVoiceOwner(
  tabId: () => string,
  isVoiceAvailable: ComputedRef<boolean>,
  isPaneActivated: Ref<boolean>,
): ChatVoice {
  const isVoiceOpen = ref(false)
  const voiceMode = ref<VoiceMode>('direct')
  const voiceDraft = ref('')
  const voicePendingText = ref<VoicePendingText | null>(null)
  watch(isPaneActivated, active => { if (!active) isVoiceOpen.value = false }, { flush: 'sync' })
  watch(tabId, () => { isVoiceOpen.value = false; voiceMode.value = 'direct'; voiceDraft.value = ''; voicePendingText.value = null }, { flush: 'sync' })
  return {
    isVoiceOpen, voiceMode, voiceDraft, voicePendingText, isVoiceAvailable,
    toggleVoice: () => { isVoiceOpen.value = !isVoiceOpen.value },
    closeVoice: () => { isVoiceOpen.value = false },
  }
}
