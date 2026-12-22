/**
 * Build a deep link URL that points at a specific tab.
 *
 * The link is the current origin + pathname with a `tab` query parameter, so
 * opening it (or navigating to it) loads the app and routes to that session.
 * The tab id is URL-encoded.
 */
export function buildTabLink(tabId: string): string {
  return `${window.location.origin}${window.location.pathname}?tab=${encodeURIComponent(tabId)}`
}

/**
 * Extract a tab id from a URL query string (the part after "?").
 *
 * Returns null when there is no `tab` parameter. Pure function — pass
 * `location.search` (or any query string) and it does the parsing.
 */
export function parseTabDeepLink(search: string): string | null {
  return new URLSearchParams(search).get('tab')
}

/**
 * Return a relative URL with only the `tab` query parameter removed, preserving
 * other query parameters (e.g. workspace layout/scope) and any hash fragment.
 */
export function stripTabDeepLink(locationLike: {
  pathname: string
  search: string
  hash?: string
}): string {
  const params = new URLSearchParams(locationLike.search)
  params.delete('tab')
  const query = params.toString()
  return `${locationLike.pathname}${query ? `?${query}` : ''}${locationLike.hash ?? ''}`
}

/**
 * Build the share text for a tab: the clean deep link on the first line (so it
 * stays clickable and paste-able into a browser), followed by a short hint that
 * teaches an AI agent how to read the conversation via the compact multi-turn
 * digest (`claude-hub tab history` / `/stream/digest`) first, with the raw
 * paged `/stream/events` endpoint retained as a low-level fallback.
 */
export function buildTabShareText(tabId: string): string {
  const link = buildTabLink(tabId)
  const encodedId = encodeURIComponent(tabId)
  const digestUrl = `${window.location.origin}/api/workspaces/tabs/${encodedId}/stream/digest`
  const eventsUrl = `${window.location.origin}/api/workspaces/tabs/${encodedId}/stream/events?since_sequence=-1&limit=5000`
  return [
    link,
    '',
    'Claude Hub deep link. To read this conversation (compact multi-turn digest first):',
    `  CLI: claude-hub tab history ${tabId}  (deep dive: --turn <N> or --search "<keyword>")`,
    `  API: ${digestUrl}  (or /api/tabs/${encodedId}/history; supports ?turn=<N>&search=<keyword>)`,
    'Low-level raw stream fallback (authenticated GET; returns paged JSON — follow next_sequence until has_more=false):',
    `  ${eventsUrl}`,
  ].join('\n')
}

/**
 * Build a deep link URL that points at a specific Workspace (and optional Task).
 */
export function buildWorkspaceLink(workspaceId: string, taskId?: string | null): string {
  const base = `${window.location.origin}${window.location.pathname}?workspace=${encodeURIComponent(workspaceId)}`
  return taskId ? `${base}&task=${encodeURIComponent(taskId)}` : base
}

/**
 * Extract a workspace (and optional task) deep link from a URL query string.
 */
export function parseWorkspaceDeepLink(
  search: string,
): { workspaceId: string; taskId: string | null } | null {
  const params = new URLSearchParams(search)
  const workspaceId = params.get('workspace')
  if (!workspaceId) return null
  return { workspaceId, taskId: params.get('task') }
}

/**
 * Return a relative URL with `workspace` and `task` query parameters removed,
 * preserving other query parameters and any hash fragment.
 */
export function stripWorkspaceDeepLink(locationLike: {
  pathname: string
  search: string
  hash?: string
}): string {
  const params = new URLSearchParams(locationLike.search)
  params.delete('workspace')
  params.delete('task')
  const query = params.toString()
  return `${locationLike.pathname}${query ? `?${query}` : ''}${locationLike.hash ?? ''}`
}

/**
 * Build the share text for a Workspace or Workspace Task: clean clickable deep
 * link on the first line, followed by CLI/REST instructions for AI agents to
 * inspect or dispatch work in that Workspace.
 */
export function buildWorkspaceShareText(
  workspace: { id: string; name?: string | null; path?: string | null },
  task?: { id: string; title?: string | null; status?: string | null } | null,
): string {
  const wsId = workspace.id
  if (task?.id) {
    const link = buildWorkspaceLink(wsId, task.id)
    const taskUrl = `${window.location.origin}/api/workspaces/tasks/${encodeURIComponent(task.id)}`
    return [
      link,
      '',
      `Claude Hub Workspace Task deep link (${task.title || task.id}).`,
      'To inspect or update this task from an AI agent:',
      `  claude-hub task status ${task.id} --workspace-id ${wsId}`,
      `  GET ${taskUrl}`,
    ].join('\n')
  }
  const link = buildWorkspaceLink(wsId)
  const boardUrl = `${window.location.origin}/api/workspaces/${encodeURIComponent(wsId)}/board`
  const header = workspace.name
    ? `Claude Hub Workspace deep link (${workspace.name}${workspace.path ? ` · ${workspace.path}` : ''}).`
    : 'Claude Hub Workspace deep link.'
  return [
    link,
    '',
    header,
    'To inspect or dispatch tasks in this workspace from an AI agent:',
    `  claude-hub task context --workspace-id ${wsId}`,
    `  GET ${boardUrl}`,
  ].join('\n')
}
