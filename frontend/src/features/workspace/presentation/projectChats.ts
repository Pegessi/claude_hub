import type { TerminalTab } from '@/types'

/** Preserve the sidebar order within each group, with unclassified Chats last. */
export function groupProjectChats(tabs: readonly TerminalTab[], workspaceId: string | null) {
  const groups = new Map<string | null, TerminalTab[]>()
  for (const tab of tabs) {
    const link = tab.project_link
    if (!workspaceId || link?.workspace_id !== workspaceId || link.mode === 'off'
      || tab.session_kind !== 'chat' || tab.archived || tab.parent_tab_id || tab.subagent_id) continue
    const members = groups.get(link.project)
    if (members) members.push(tab)
    else groups.set(link.project, [tab])
  }
  return Array.from(groups, ([project, chats]) => ({ project, chats }))
    .sort((a, b) => Number(!a.project) - Number(!b.project))
}
