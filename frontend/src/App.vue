<template>
  <div
    class="app"
    :data-mode="mode"
    :data-active-pane-chat="activePaneIsChat"
  >
    <!-- 登录页面 -->
    <LoginView v-if="authStore.authRequired && !authStore.isAuthenticated && !authStore.isLoading" />

    <!-- 加载状态 -->
    <div
      v-else-if="authStore.isLoading"
      class="loading-state"
    >
      <div class="loading-spinner" />
      <p>Loading...</p>
    </div>

    <!-- 主应用 -->
    <template v-else>
      <div
        v-if="authStore.checkAuthError"
        class="auth-error-banner"
        role="alert"
      >
        <span>认证检查失败，无法连接后端。请检查后端服务是否启动或刷新页面重试。</span>
        <div class="auth-error-banner__actions">
          <button
            type="button"
            class="auth-error-banner__retry"
            @click="retryCheckAuth"
          >
            刷新重试
          </button>
          <button
            type="button"
            class="auth-error-banner__close"
            aria-label="关闭提示"
            @click="authStore.clearCheckAuthError()"
          >
            ×
          </button>
        </div>
      </div>
      <div class="app-mode-bar">
        <div
          class="mode-switch"
          role="tablist"
          aria-label="Application mode"
        >
          <button
            type="button"
            :class="['mode-button', { active: mode === 'terminal' }]"
            role="tab"
            :aria-selected="mode === 'terminal'"
            @click="appStore.setMode('terminal')"
          >
            <ThemeChromeIcon
              kind="terminal"
              :size="14"
            />
            Terminal
          </button>
          <button
            type="button"
            :class="['mode-button', { active: mode === 'workspace' }]"
            role="tab"
            :aria-selected="mode === 'workspace'"
            @click="appStore.setMode('workspace')"
          >
            <ThemeChromeIcon
              kind="workspace"
              :size="14"
            />
            Agent Workspace
          </button>
        </div>
        <TabBar v-if="!isMobile && mode === 'terminal'" />
        <div class="app-mode-tools">
          <DotLauncher v-if="!isMobile" />
          <button
            type="button"
            class="appearance-trigger"
            data-testid="quick-search-trigger"
            aria-label="全局快速搜索 (Cmd+K)"
            title="全局搜索会话、任务、分支与 MR (Cmd+K / Ctrl+K)"
            @click="appStore.openQuickSearch()"
          >
            <span aria-hidden="true">⌕</span>
            <span>⌘K</span>
          </button>
          <AppExtensionsMenu v-if="!isMobile" />
          <button
            type="button"
            class="appearance-trigger"
            aria-label="Appearance"
            title="Appearance"
            aria-haspopup="dialog"
            @click="appStore.openAppearance()"
          >
            <ThemeChromeIcon
              kind="appearance"
              :size="16"
            >
              <svg
                width="16"
                height="16"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.7"
                aria-hidden="true"
              >
                <circle
                  cx="12"
                  cy="12"
                  r="8.5"
                /><path
                  d="M12 3.5v17A8.5 8.5 0 0 1 12 3.5Z"
                  fill="currentColor"
                  stroke="none"
                />
              </svg>
            </ThemeChromeIcon>
            <span>{{ appStore.themePaletteName }}</span>
          </button>
        </div>
      </div>
      <div
        v-show="mode === 'terminal'"
        class="terminal-mode-shell"
      >
        <ChatSidebar
          class="terminal-sidebar"
          :swipe-surface="terminalMainColumn"
          @open-archive="archivePanelOpen = true"
        />
        <div
          ref="terminalMainColumn"
          class="terminal-main-column"
        >
          <TabBar v-if="isMobile" />
          <LayoutSelector />
          <div
            v-if="manualTabs.length === 0"
            class="empty-state"
          >
            <div
              v-if="isGamePalette(appStore.themePalette)"
              class="empty-state__emblem"
              aria-hidden="true"
            >
              <ThemeChromeIcon
                kind="emblem"
                :size="28"
              />
            </div>
            <h2>No Terminal Tabs</h2>
            <p>Click the + button to create a new terminal tab</p>
          </div>
          <TerminalGridView v-else />
          <!-- The floating keyboard ball only injects raw PTY keys, so it has no
               purpose (and just clutters the chat surface) when the active pane
               is a native structured Chat session. -->
          <MobileControls v-if="!activePaneIsChat" />
        </div>
      </div>
      <AgentWorkspaceView v-if="mode === 'workspace'" />
      <ArchivedSessionsPanel
        :open="archivePanelOpen"
        @close="archivePanelOpen = false"
      />
      <ScheduledTasksPanel
        :visible="scheduledTasksVisible"
        :create-target-tab-id="scheduledTaskCreateTargetTabId"
        :create-request="scheduledTaskCreateRequest"
        @close="appStore.closeScheduledTasks()"
      />
      <FeishuBotSettingsDialog
        v-if="feishuBotSettingsVisible"
        @close="appStore.closeFeishuBotSettings()"
      />
      <SubagentSettingsDialog
        v-if="subagentSettingsVisible"
        @close="appStore.closeSubagentSettings()"
      />
      <AppearanceDialog v-if="appStore.appearanceVisible" />
      <ServiceRestartDialog
        v-if="appStore.restartDialogVisible"
        @close="appStore.restartDialogVisible = false"
      />
      <QuickSearchModal
        :visible="appStore.quickSearchVisible"
        @close="appStore.closeQuickSearch()"
      />
      <HubSubagentInspectorDrawer />
      <WorkPeekSteerDrawer />
    </template>
  </div>
</template>

<script setup lang="ts">
import '@/features/app-shell/styles/theme.css'
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import TabBar from '@/components/TabBar.vue'
import LayoutSelector from '@/components/LayoutSelector.vue'
import TerminalGridView from '@/components/TerminalGridView.vue'
import MobileControls from '@/components/MobileControls.vue'
import AgentWorkspaceView from '@/components/AgentWorkspaceView.vue'
import ChatSidebar from '@/components/ChatSidebar.vue'
import ArchivedSessionsPanel from '@/components/ArchivedSessionsPanel.vue'
import AppExtensionsMenu from '@/components/AppExtensionsMenu.vue'
import DotLauncher from '@/components/DotLauncher.vue'
import AppearanceDialog from '@/components/AppearanceDialog.vue'
import ThemeChromeIcon from '@/features/app-shell/components/ThemeChromeIcon.vue'
import { isGamePalette } from '@/features/app-shell/themePreference'
import ServiceRestartDialog from '@/components/ServiceRestartDialog.vue'
import QuickSearchModal from '@/components/QuickSearchModal.vue'
import FeishuBotSettingsDialog from '@/components/FeishuBotSettingsDialog.vue'
import SubagentSettingsDialog from '@/components/SubagentSettingsDialog.vue'
import ScheduledTasksPanel from '@/components/ScheduledTasksPanel.vue'
import HubSubagentInspectorDrawer from '@/features/chat/components/HubSubagentInspectorDrawer.vue'
import WorkPeekSteerDrawer from '@/features/chat/components/WorkPeekSteerDrawer.vue'
import LoginView from '@/views/LoginView.vue'
import { useAppStore } from '@/stores/appStore'
import { useTerminalStore } from '@/stores/terminalStore'
import { useWorkspaceStore } from '@/stores/workspaceStore'
import { useAuthStore } from '@/stores/authStore'
import { isSubagentTab } from '@/utils/managedChatSurface'
import { isQuickSearchShortcut } from '@/utils/quickSearch'
import {
  parseTabDeepLink,
  parseWorkspaceDeepLink,
  stripTabDeepLink,
  stripWorkspaceDeepLink,
} from '@/utils/deepLink'
import { hasActiveAttachmentPreview, isAttachmentNavigation } from '@/utils/attachmentHistory'
import { isMobileOrCoarseViewport, MODAL_SURFACE_SELECTOR, syncModalViewportScroll } from '@/utils/mobileInputFocus'
import { scheduleSubagentSettingsPrewarm } from '@/composables/useSubagentSettings'
import { useViewport } from '@/composables/useViewport'

const appStore = useAppStore()
const store = useTerminalStore()
const workspaceStore = useWorkspaceStore()
const authStore = useAuthStore()
const { manualTabs, activePane, activePaneIsChat } = storeToRefs(store)
const {
  mode,
  feishuBotSettingsVisible,
  subagentSettingsVisible,
  scheduledTasksVisible,
  scheduledTaskCreateTargetTabId,
  scheduledTaskCreateRequest,
} = storeToRefs(appStore)
const archivePanelOpen = ref(false)
const terminalMainColumn = ref<HTMLElement | null>(null)
const { isMobile } = useViewport()
let initialDeepLinkResolved = false
let resolvingDeepLink = false
let cancelSubagentSettingsPrewarm: (() => void) | null = null

function clearTabQueryParam() {
  if (typeof window === 'undefined') return
  if (!parseTabDeepLink(window.location.search)) return
  const nextUrl = stripTabDeepLink(window.location)
  window.history.replaceState(window.history.state, '', nextUrl)
}

function clearWorkspaceQueryParam() {
  if (typeof window === 'undefined') return
  if (!parseWorkspaceDeepLink(window.location.search)) return
  const nextUrl = stripWorkspaceDeepLink(window.location)
  window.history.replaceState(window.history.state, '', nextUrl)
}

watch(
  [() => workspaceStore.activeWorkspaceId, mode],
  ([wsId, currentMode]) => {
    if (!initialDeepLinkResolved || resolvingDeepLink || typeof window === 'undefined') return
    if (hasActiveAttachmentPreview()) return
    const wsLink = parseWorkspaceDeepLink(window.location.search)
    if (wsLink && (currentMode !== 'workspace' || wsLink.workspaceId !== wsId)) {
      clearWorkspaceQueryParam()
    }
  },
)

async function retryCheckAuth() {
  await authStore.checkAuth()
  if (!authStore.authEnabled || !authStore.authRequired || authStore.isAuthenticated) {
    await store.fetchTabs()
    cancelSubagentSettingsPrewarm?.()
    cancelSubagentSettingsPrewarm = scheduleSubagentSettingsPrewarm()
  }
}

function clearStaleTabQueryParam(tabId: string | null = activePane.value?.tabId || null) {
  if (!initialDeepLinkResolved || resolvingDeepLink || typeof window === 'undefined') return
  if (hasActiveAttachmentPreview()) return
  const linkedTabId = parseTabDeepLink(window.location.search)
  if (linkedTabId && linkedTabId !== tabId) {
    clearTabQueryParam()
  }
}

// Expose active pane tab ID for mobile controls, and clear stale ?tab= deep
// link parameters once the user (or background retirement) moves away from the
// deep-linked tab so a later refresh never re-triggers an old tab/unarchive.
watch(() => activePane.value?.tabId || null, (tabId) => {
  if (typeof window !== 'undefined') {
    window.__claudeHub.activePaneTabId = tabId
  }
  clearStaleTabQueryParam(tabId)
}, { immediate: true })

// ---- Mobile viewport sync with visualViewport API ----
// When the virtual keyboard appears/disappears on mobile, the visual
// viewport shrinks/expands. We track this and set a CSS variable so
// the terminal area and mobile controls adjust properly.
let vvResizeHandler: (() => void) | null = null
let vvScrollHandler: (() => void) | null = null
let largestVisualViewportHeight = 0
let lastVisualViewportWidth = 0
let keyboardOpenState = false
let keyboardCloseTimer: number | null = null
let viewportUpdateFrame: number | null = null
let pendingVisualViewport: VisualViewport | undefined
let lastAppliedViewportHeight = ''
let lastAppliedStableViewportHeight = ''
let lastAppliedKeyboardHeight = ''
let lastAppliedViewportOffsetTop = ''
let lastAppliedControlsViewportShift = ''
let fixedViewportProbe: HTMLDivElement | null = null

const KEYBOARD_OPEN_THRESHOLD_PX = 36
const KEYBOARD_CLOSE_THRESHOLD_PX = 12
const KEYBOARD_CLOSE_DELAY_MS = 160

function setupMobileViewportSync() {
  window.addEventListener('resize', handleFallbackResize)
  window.addEventListener('scroll', handleWindowScroll, { passive: true })
  document.addEventListener('focusin', handleModalFocusIn)

  const vv = window.visualViewport
  if (!vv) {
    // Fallback for browsers without visualViewport: listen to window resize
    handleFallbackResize()
    return
  }

  vvResizeHandler = () => {
    scheduleViewportMetricsUpdate(vv)
  }
  vvScrollHandler = () => {
    // On iOS, visualViewport scrolls when keyboard is open.
    // The offsetTop tells us how far the page scrolled.
    scheduleViewportMetricsUpdate(vv)
  }

  vv.addEventListener('resize', vvResizeHandler)
  vv.addEventListener('scroll', vvScrollHandler)
  updateViewportMetrics(vv)
}

function handleFallbackResize() {
  updateViewportMetrics(window.visualViewport ?? undefined)
}

function handleWindowScroll() {
  const vv = window.visualViewport
  if (vv && Math.abs(vv.scale - 1) > 0.01) return
  if (isMobileOrCoarseViewport(window) && (window.scrollY !== 0 || window.scrollX !== 0)) {
    window.scrollTo(0, 0)
  }
  scheduleViewportMetricsUpdate(vv ?? undefined)
}

function handleModalFocusIn(event: FocusEvent) {
  const target = event.target
  if (!(target instanceof HTMLElement) || !target.closest(MODAL_SURFACE_SELECTOR)) return
  syncModalViewportScroll(document, window)
  scheduleViewportMetricsUpdate(window.visualViewport ?? undefined)
}

function scheduleViewportMetricsUpdate(vv?: VisualViewport) {
  pendingVisualViewport = vv

  if (viewportUpdateFrame !== null) return

  viewportUpdateFrame = window.requestAnimationFrame(() => {
    viewportUpdateFrame = null
    updateViewportMetrics(pendingVisualViewport)
    pendingVisualViewport = undefined
  })
}

function clearKeyboardCloseTimer() {
  if (keyboardCloseTimer !== null) {
    window.clearTimeout(keyboardCloseTimer)
    keyboardCloseTimer = null
  }
}

function getFixedViewportProbe() {
  if (fixedViewportProbe?.isConnected) {
    return fixedViewportProbe
  }

  if (!document.body) return null

  fixedViewportProbe = document.createElement('div')
  fixedViewportProbe.setAttribute('aria-hidden', 'true')
  fixedViewportProbe.style.cssText = [
    'position: fixed',
    'left: 0',
    'bottom: 0',
    'width: 0',
    'height: 0',
    'padding: 0',
    'border: 0',
    'pointer-events: none',
    'visibility: hidden',
    'z-index: -1',
  ].join(';')
  document.body.appendChild(fixedViewportProbe)
  return fixedViewportProbe
}

function measureControlsViewportShift(viewportHeight: number, isMobileViewport: boolean) {
  if (!isMobileViewport) return 0

  const probe = getFixedViewportProbe()
  if (!probe) return 0

  return Math.round(viewportHeight - probe.getBoundingClientRect().bottom)
}

function applyKeyboardOpenState(open: boolean) {
  const root = document.documentElement
  keyboardOpenState = open

  if (open) {
    root.dataset.keyboardOpen = 'true'
  } else {
    delete root.dataset.keyboardOpen
  }
}

function updateViewportMetrics(vv?: VisualViewport) {
  // Pinch zoom also resizes/pans the visual viewport. Preserve the layout and
  // keyboard baseline while zoomed so the page remains freely pannable rather
  // than following the user's fingers or treating zoom as a keyboard opening.
  if (vv && Math.abs(vv.scale - 1) > 0.01) return
  const root = document.documentElement
  const viewportHeight = vv?.height ?? window.innerHeight
  const viewportWidth = vv?.width ?? window.innerWidth
  const offsetTop = vv?.offsetTop ?? 0
  const isMobileViewport = window.innerWidth <= 768

  if (Math.abs(viewportWidth - lastVisualViewportWidth) > 24) {
    largestVisualViewportHeight = viewportHeight
    lastVisualViewportWidth = viewportWidth
  } else if (!largestVisualViewportHeight || viewportHeight > largestVisualViewportHeight) {
    largestVisualViewportHeight = viewportHeight
  }

  const keyboardHeight = isMobileViewport
    ? Math.max(0, largestVisualViewportHeight - viewportHeight - offsetTop)
    : 0

  const viewportHeightValue = `${Math.round(viewportHeight)}px`
  const stableViewportHeightValue = `${Math.round(isMobileViewport ? largestVisualViewportHeight || viewportHeight : viewportHeight)}px`
  const keyboardHeightValue = `${Math.round(keyboardHeight)}px`
  const viewportOffsetTopValue = `${Math.round(offsetTop)}px`
  const controlsViewportShiftValue = `${measureControlsViewportShift(viewportHeight, isMobileViewport)}px`

  if (viewportHeightValue !== lastAppliedViewportHeight) {
    root.style.setProperty('--visual-viewport-height', viewportHeightValue)
    lastAppliedViewportHeight = viewportHeightValue
  }

  if (stableViewportHeightValue !== lastAppliedStableViewportHeight) {
    root.style.setProperty('--stable-viewport-height', stableViewportHeightValue)
    lastAppliedStableViewportHeight = stableViewportHeightValue
  }

  if (keyboardHeightValue !== lastAppliedKeyboardHeight) {
    root.style.setProperty('--keyboard-height', keyboardHeightValue)
    lastAppliedKeyboardHeight = keyboardHeightValue
  }

  if (viewportOffsetTopValue !== lastAppliedViewportOffsetTop) {
    root.style.setProperty('--visual-viewport-offset-top', viewportOffsetTopValue)
    lastAppliedViewportOffsetTop = viewportOffsetTopValue
  }

  if (controlsViewportShiftValue !== lastAppliedControlsViewportShift) {
    root.style.setProperty('--mobile-controls-viewport-shift', controlsViewportShiftValue)
    lastAppliedControlsViewportShift = controlsViewportShiftValue
  }

  syncModalViewportScroll(document, window)

  if (!isMobileViewport) {
    clearKeyboardCloseTimer()
    if (keyboardOpenState) {
      applyKeyboardOpenState(false)
    }
    return
  }

  if (keyboardHeight >= KEYBOARD_OPEN_THRESHOLD_PX) {
    clearKeyboardCloseTimer()
    if (!keyboardOpenState) {
      applyKeyboardOpenState(true)
    }
    return
  }

  if (keyboardOpenState && keyboardHeight > KEYBOARD_CLOSE_THRESHOLD_PX) {
    clearKeyboardCloseTimer()
    return
  }

  if (keyboardOpenState && keyboardHeight <= KEYBOARD_CLOSE_THRESHOLD_PX && keyboardCloseTimer === null) {
    keyboardCloseTimer = window.setTimeout(() => {
      keyboardCloseTimer = null
      applyKeyboardOpenState(false)
    }, KEYBOARD_CLOSE_DELAY_MS)
  }
}

function cleanupMobileViewportSync() {
  const vv = window.visualViewport
  if (vv) {
    if (vvResizeHandler) vv.removeEventListener('resize', vvResizeHandler)
    if (vvScrollHandler) vv.removeEventListener('scroll', vvScrollHandler)
  }
  window.removeEventListener('resize', handleFallbackResize)
  window.removeEventListener('scroll', handleWindowScroll)
  document.removeEventListener('focusin', handleModalFocusIn)
  clearKeyboardCloseTimer()
  if (viewportUpdateFrame !== null) {
    window.cancelAnimationFrame(viewportUpdateFrame)
    viewportUpdateFrame = null
  }
  applyKeyboardOpenState(false)
  fixedViewportProbe?.remove()
  fixedViewportProbe = null
}

// Route to a session from a ?tab=<id> deep link. Three cases: the tab is
// active (just load it), the tab is archived (restore then load), or the id is
// unknown (toast + clean the URL). Runs on mount and on browser back/forward.
async function handleDeepLink() {
  const wsLink = parseWorkspaceDeepLink(window.location.search)
  if (wsLink) {
    try {
      localStorage.setItem('claude-hub.triage-scope-mode.v1', 'current')
    } catch {
      // Ignore storage access errors.
    }
    workspaceStore.setPendingDeepLinkTask(wsLink.taskId)
    workspaceStore.setActiveWorkspace(wsLink.workspaceId)
    appStore.setMode('workspace')
    if (workspaceStore.workspaces.length > 0) {
      await workspaceStore.fetchBoard(wsLink.workspaceId, { reset: true })
    }
    return
  }
  const tabId = parseTabDeepLink(window.location.search)
  if (!tabId) return

  const activeTarget = store.tabs.find(tab => tab.id === tabId)
  if (activeTarget) {
    if (isSubagentTab(activeTarget)) {
      store.inspectSubagentTab(tabId)
      clearTabQueryParam()
      return
    }
    appStore.setMode('terminal')
    store.setActiveTab(tabId)
    return
  }

  // Not active — check the archive before giving up.
  await store.fetchArchivedTabs()
  const archivedTarget = store.archivedTabs.find(tab => tab.id === tabId)
  if (archivedTarget) {
    if (isSubagentTab(archivedTarget)) {
      store.inspectSubagentTab(tabId)
      clearTabQueryParam()
      return
    }
    const restored = await store.unarchiveTab(tabId)
    // unarchiveTab surfaces its own error toast on failure; only confirm
    // success here so a failed restore doesn't show a contradictory
    // "Restored archived session" notification.
    if (restored) {
      appStore.setMode('terminal')
      store.pushNotification({
        type: 'success',
        message: 'Restored archived session',
        autoDismissMs: 4000,
      })
    } else {
      // Clear a failed ?tab= deep link so reloading on another session does not
      // repeatedly retry and surface the same restore error.
      clearTabQueryParam()
    }
    return
  }

  store.pushNotification({
    type: 'warning',
    message: 'Session not found',
    autoDismissMs: 4000,
  })
  // Clean the stale ?tab param so a refresh doesn't re-trigger the warning.
  clearTabQueryParam()
}

async function runDeepLink() {
  resolvingDeepLink = true
  try {
    await handleDeepLink()
  } finally {
    resolvingDeepLink = false
  }
}

function handleHistoryNavigation(event: PopStateEvent) {
  if (isAttachmentNavigation(event)) {
    // If the active tab changed while an attachment preview held the URL,
    // clean the stale ?tab= once the preview entry exits.
    clearStaleTabQueryParam()
    return
  }
  void runDeepLink()
}

function handleGlobalKeydown(event: KeyboardEvent) {
  if (isQuickSearchShortcut(event)) {
    event.preventDefault()
    appStore.toggleQuickSearch()
  }
}

onMounted(async () => {
  // Always check auth first - it will handle the case when auth is not enabled
  await authStore.checkAuth()
  if (!authStore.authEnabled || !authStore.authRequired || authStore.isAuthenticated) {
    await store.fetchTabs()
    const linkedTabId = parseTabDeepLink(window.location.search)
    const archivedFetchedByDeepLink = Boolean(
      linkedTabId && !store.tabs.some(tab => tab.id === linkedTabId),
    )
    await runDeepLink()
    initialDeepLinkResolved = true
    if (!archivedFetchedByDeepLink) {
      void store.fetchArchivedTabs()
    }
    cancelSubagentSettingsPrewarm?.()
    cancelSubagentSettingsPrewarm = scheduleSubagentSettingsPrewarm()
  } else {
    initialDeepLinkResolved = true
  }
  // Set up mobile viewport sync
  setupMobileViewportSync()
  // Only preview-owned history transitions bypass normal deep-link routing.
  window.addEventListener('popstate', handleHistoryNavigation)
  window.addEventListener('keydown', handleGlobalKeydown)
})

onUnmounted(() => {
  cancelSubagentSettingsPrewarm?.()
  cancelSubagentSettingsPrewarm = null
  cleanupMobileViewportSync()
  window.removeEventListener('popstate', handleHistoryNavigation)
  window.removeEventListener('keydown', handleGlobalKeydown)
})
</script>

<style src="@/features/app-shell/styles/controls.css"></style>
<style src="@/features/app-shell/styles/shell.css"></style>
