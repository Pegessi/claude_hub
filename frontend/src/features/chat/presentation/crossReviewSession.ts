import { API_BASE } from '@/stores/terminal/helpers'
import type {
  ChatGoal,
  ChatGoalStrictReviewFinding,
  ChatGoalStrictReviewRound,
} from '@/types'
import { findDockChip, type SubagentDock } from '../controllers/subagentDock'

export interface CrossReviewTerminalNav {
  tabs: ReadonlyArray<{ id: string }>
  fetchTabs?: () => Promise<unknown>
  setActiveTab: (tabId: string) => void
  unarchiveTab?: (tabId: string) => Promise<boolean>
}

export interface CrossReviewAppNav {
  setMode: (mode: 'terminal') => void
}

export function isCrossReviewTimelineVisible(
  goal: ChatGoal | null | undefined,
  isManagedChat: boolean,
): boolean {
  if (isManagedChat || !goal?.strict_review) return false
  return Boolean(goal.strict_review_in_progress || goal.strict_review_history?.length)
}

export function formatCrossReviewPresetTitle(preset: string | null | undefined): string {
  if (preset === 'readonly_brief') return 'Read-Only Audit'
  if (preset === 'cross_review_slim' || preset === 'mr_slim' || preset === 'bug_only') {
    return 'Cross-Review & Slim'
  }
  return 'Strict Cross-Review'
}

export function formatCrossReviewerLabel(provider: string, model?: string | null): string {
  return model ? `${provider}/${model}` : provider
}

export function partitionCrossReviewFindings(
  findings: ReadonlyArray<ChatGoalStrictReviewFinding> | null | undefined,
): {
  blockers: ChatGoalStrictReviewFinding[]
  suggestions: ChatGoalStrictReviewFinding[]
} {
  const blockers: ChatGoalStrictReviewFinding[] = []
  const suggestions: ChatGoalStrictReviewFinding[] = []
  for (const finding of findings ?? []) {
    if (finding.severity === 'P0' || finding.severity === 'P1') {
      blockers.push(finding)
    } else {
      suggestions.push(finding)
    }
  }
  return { blockers, suggestions }
}

export function canOpenCrossReviewSession(
  round: Pick<ChatGoalStrictReviewRound, 'reviewer_tab_id' | 'reviewer_subagent_id'> | null | undefined,
): boolean {
  return Boolean(round?.reviewer_tab_id || round?.reviewer_subagent_id)
}

async function resolveSubagentTabId(subagentId: string): Promise<string | null> {
  try {
    const response = await fetch(`${API_BASE}/subagents/${encodeURIComponent(subagentId)}`, {
      credentials: 'same-origin',
    })
    if (!response.ok) return null
    const body = (await response.json()) as { tab_id?: unknown } | null
    return typeof body?.tab_id === 'string' && body.tab_id.trim() ? body.tab_id.trim() : null
  } catch {
    return null
  }
}

export async function openCrossReviewSession(
  round: Pick<ChatGoalStrictReviewRound, 'reviewer_tab_id' | 'reviewer_subagent_id'>,
  deps: {
    dock?: SubagentDock | null
    terminalStore: CrossReviewTerminalNav
    appStore: CrossReviewAppNav
  },
): Promise<boolean> {
  const chip = findDockChip(deps.dock ?? null, round.reviewer_subagent_id ?? null)
  if (chip && chip.tabId && deps.dock) {
    await deps.dock.jump(chip)
    return true
  }

  let tabId = round.reviewer_tab_id?.trim() || null
  if (!tabId && round.reviewer_subagent_id) {
    tabId = await resolveSubagentTabId(round.reviewer_subagent_id)
  }
  if (!tabId) return false

  if (deps.terminalStore.tabs.some(tab => tab.id === tabId)) {
    deps.appStore.setMode('terminal')
    deps.terminalStore.setActiveTab(tabId)
    return true
  }

  if (typeof deps.terminalStore.fetchTabs === 'function') {
    await deps.terminalStore.fetchTabs()
    if (deps.terminalStore.tabs.some(tab => tab.id === tabId)) {
      deps.appStore.setMode('terminal')
      deps.terminalStore.setActiveTab(tabId)
      return true
    }
  }

  if (typeof deps.terminalStore.unarchiveTab === 'function') {
    const restored = await deps.terminalStore.unarchiveTab(tabId)
    if (restored) {
      deps.appStore.setMode('terminal')
      return true
    }
  }
  return false
}
