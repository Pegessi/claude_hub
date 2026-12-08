import type { AgentStreamEvent } from '@/types'
import { agentImagePathFromTool } from '@/utils/agentImage'
import { masoTaskMatchesThreadId, subagentViewForThread } from '@/utils/subagentTool'
import type { TimelineTurn, TimelineSubthread, TimelineSubagentLifecycle, TimelineTool } from './types'
import type { ReducerState, SubthreadState } from './state'
import { payloadString, payloadRecord, statusText, toolResultText } from './eventValues'

/** Whether ``turn`` was superseded in-place by an active steer whose
 *  continuation chain has not yet reached a non-steered terminal boundary. */
export function isTurnSteeredIntoActiveChain(
  state: ReducerState,
  turn: TimelineTurn,
): boolean {
  if (!turn.steered) return false
  const index = state.turns.indexOf(turn)
  if (index < 0) return false
  for (let i = index + 1; i < state.turns.length; i += 1) {
    const next = state.turns[i]
    if (i === state.turns.length - 1) {
      return !next.completed || Boolean(next.steered)
    }
    if (!next.steered) return false
  }
  return true
}

function closeSingleTurnSubthreads(
  state: ReducerState,
  turn: TimelineTurn,
  status: 'completed' | 'failed' | 'cancelled',
): void {
  let changed = false
  for (const child of state.threadsByTurn.get(turn.turnId ?? turn.key)?.values() ?? []) {
    let childChanged = false
    if (child.thread.lifecycleStatus === 'active' || child.thread.lifecycleStatus === 'unknown') {
      child.thread.lifecycleStatus = status
      childChanged = true
    }
    for (const tool of child.tools) {
      if (tool.status !== 'running') continue
      tool.status = status
      childChanged = true
    }
    if (childChanged) {
      child.thread.renderRevision += 1
      changed = true
    }
  }
  for (const tool of turn.tools) {
    if (tool.status === 'running') {
      tool.status = tool.subagent ? status : (status === 'completed' ? 'completed' : status)
      changed = true
    }
  }
  if (changed) turn.renderRevision += 1
}

/** Provider child lifecycles can omit their terminal event. A closed parent
 *  bounds activity, including late replay, without rewriting explicit outcomes.
 *  When a turn was steered in-place, its running subthreads remain open until
 *  either the child emits its own terminal lifecycle or the steered continuation
 *  chain itself finishes. */
export function closeTurnSubthreads(state: ReducerState, turn: TimelineTurn): void {
  if (isTurnSteeredIntoActiveChain(state, turn)) return
  const status = turn.completionStatus === 'failed' ? 'failed'
    : !turn.completed || ['cancelled', 'interrupted'].includes(turn.completionStatus ?? '')
      ? 'cancelled' : 'completed'
  closeSingleTurnSubthreads(state, turn, status)
  const index = state.turns.indexOf(turn)
  for (let i = index - 1; i >= 0; i -= 1) {
    const prev = state.turns[i]
    if (!prev.steered) break
    closeSingleTurnSubthreads(state, prev, status)
  }
}

/** Create a per-thread TimelineTool view for a MASO Task/Fork call whose live
 *  status and resultText stay synchronized with the underlying tool call. */
export function bindLaunchToolForThread(
  tool: TimelineTool,
  threadId: string,
  index = 0,
): TimelineTool {
  if (!tool.subagent) return tool
  const subagent = subagentViewForThread(tool.subagent, threadId, index)
  return {
    key: tool.key,
    callId: tool.callId,
    name: tool.name,
    get status() {
      return tool.status
    },
    set status(value: TimelineTool['status']) {
      tool.status = value
    },
    argsText: tool.argsText,
    get resultText() {
      return tool.resultText
    },
    set resultText(value: string) {
      tool.resultText = value
    },
    ...(tool.imagePath !== undefined ? { imagePath: tool.imagePath } : {}),
    subagent,
  }
}

function countClaimedThreadsForTool(turn: TimelineTurn, toolKey: string): number {
  let count = 0
  for (const part of turn.parts) {
    if (part.kind !== 'subagents') continue
    for (const candidate of part.threads) {
      if (candidate.launchTool?.key === toolKey) count += 1
    }
  }
  return count
}

function attachPendingLaunchTool(
  state: ReducerState,
  turn: TimelineTurn,
  thread: TimelineSubthread,
  launchCallId: string | null = null,
  subagentName: string | null = null,
): void {
  if (thread.launchTool) {
    if (subagentName && thread.launchTool.subagent && !thread.launchTool.subagent.agentType) {
      thread.launchTool.subagent = { ...thread.launchTool.subagent, agentType: subagentName }
    }
    return
  }
  const searchTurns: TimelineTurn[] = [turn]
  const turnIdx = state.turns.indexOf(turn)
  if (turnIdx > 0) {
    for (let t = turnIdx - 1; t >= 0; t -= 1) {
      const prev = state.turns[t]
      if (!prev || !prev.steered) break
      searchTurns.push(prev)
    }
  }
  for (const sourceTurn of searchTurns) {
    for (let i = sourceTurn.tools.length - 1; i >= 0; i -= 1) {
      const candidate = sourceTurn.tools[i]
      if (!candidate.subagent || candidate.subagent.directive) continue
      if (candidate.subagent.provider === 'claude' && candidate.callId === thread.threadId) {
        if (sourceTurn !== turn && countClaimedThreadsForTool(sourceTurn, candidate.key) > 0) {
          return
        }
        detachToolFromMainParts(sourceTurn, candidate)
        if (sourceTurn !== turn) sourceTurn.renderRevision += 1
        thread.launchTool = candidate
        return
      }
      if (
        candidate.subagent.provider === 'cursor' &&
        (candidate.callId === thread.threadId ||
          (launchCallId !== null && candidate.callId === launchCallId) ||
          candidate.subagent.threadIds.includes(thread.threadId))
      ) {
        if (sourceTurn !== turn && countClaimedThreadsForTool(sourceTurn, candidate.key) > 0) {
          return
        }
        if (subagentName && !candidate.subagent.agentType) {
          candidate.subagent = { ...candidate.subagent, agentType: subagentName }
        }
        detachToolFromMainParts(sourceTurn, candidate)
        if (sourceTurn !== turn) sourceTurn.renderRevision += 1
        thread.launchTool = candidate
        return
      }
      if (masoTaskMatchesThreadId(candidate.subagent, thread.threadId)) {
        const resolvedIdx = candidate.subagent.threadIds.indexOf(thread.threadId)
        const claimedCount = countClaimedThreadsForTool(sourceTurn, candidate.key)
        if (
          resolvedIdx < 0 &&
          candidate.subagent.tasks &&
          claimedCount >= candidate.subagent.tasks.length
        ) {
          continue
        }
        detachToolFromMainParts(sourceTurn, candidate)
        if (sourceTurn !== turn) sourceTurn.renderRevision += 1
        thread.launchTool = bindLaunchToolForThread(
          candidate,
          thread.threadId,
          resolvedIdx >= 0 ? resolvedIdx : claimedCount,
        )
        return
      }
    }
  }
}

/** Provider thread id the backend stamped on a nested sub-agent event, or
 *  ``null`` for a main-thread event. The value comes from
 *  ``payload.subagent_thread``; non-string / empty values fail closed to the
 *  main stream so an anomalous record is never lost into a phantom group. */
export function subThreadIdOf(event: AgentStreamEvent): string | null {
  const value = event.payload.subagent_thread
  return typeof value === 'string' && value.trim().length > 0 ? value : null
}

/** Get (creating + mounting on first reference) the nested group for one
 *  sub-agent thread of a turn. The mount position is wherever the child first
 *  produces content or receives a directive, so the block stays in arrival
 *  order relative to the main agent's own rows. */
export function ensureSubthread(
  state: ReducerState,
  turn: TimelineTurn,
  threadId: string,
  toolMapKey: string,
): SubthreadState {
  let region = state.subagentRegionByTurn.get(toolMapKey)
  if (!region) {
    region = {
      kind: 'subagents',
      key: `subagents-${toolMapKey}`,
      threads: [],
    }
    state.subagentRegionByTurn.set(toolMapKey, region)
    turn.parts.push(region)
  }
  let byThread = state.threadsByTurn.get(toolMapKey)
  if (!byThread) {
    byThread = new Map()
    state.threadsByTurn.set(toolMapKey, byThread)
  }
  let child = byThread.get(threadId)
  if (!child) {
    let inheritedLifecycle: TimelineSubagentLifecycle = 'unknown'
    let inheritedProvider: TimelineSubthread['provider']
    const turnIdx = state.turns.indexOf(turn)
    if (turnIdx >= 0) {
      for (let i = turnIdx - 1; i >= 0; i -= 1) {
        const prev = state.turns[i]
        if (!prev.steered) break
        const prevChild = state.threadsByTurn.get(prev.turnId ?? prev.key)?.get(threadId)
        if (prevChild) {
          const prevProvider = prevChild.thread.provider ?? prevChild.thread.launchTool?.subagent?.provider
          if (!inheritedProvider && prevProvider) {
            inheritedProvider = prevProvider
          }
          if (inheritedLifecycle === 'unknown' && prevChild.thread.lifecycleStatus !== 'unknown') {
            inheritedLifecycle = prevChild.thread.lifecycleStatus
          }
        }
      }
      for (let i = turnIdx + 1; i < state.turns.length; i += 1) {
        if (!state.turns[i - 1].steered) break
        const next = state.turns[i]
        const nextChild = state.threadsByTurn.get(next.turnId ?? next.key)?.get(threadId)
        if (nextChild) {
          const nextProvider = nextChild.thread.provider ?? nextChild.thread.launchTool?.subagent?.provider
          if (!inheritedProvider && nextProvider) {
            inheritedProvider = nextProvider
          }
          if (nextChild.thread.lifecycleStatus !== 'unknown') {
            inheritedLifecycle = nextChild.thread.lifecycleStatus
          }
        }
      }
    }
    const thread: TimelineSubthread = {
      key: `subthread-${threadId}`,
      threadId,
      parts: [],
      launchTool: null,
      lifecycleStatus: inheritedLifecycle,
      renderRevision: 0,
      ...(inheritedProvider ? { provider: inheritedProvider } : {}),
    }
    attachPendingLaunchTool(state, turn, thread)
    child = { thread, tools: [], toolMap: new Map() }
    byThread.set(threadId, child)
    region.threads.push(thread)
  } else if (!child.thread.launchTool) {
    attachPendingLaunchTool(state, turn, child.thread)
  }
  return child
}

function subagentLifecycleOf(event: AgentStreamEvent): TimelineSubagentLifecycle | null {
  if (payloadString(event, 'provider_status') !== 'subagent_lifecycle') return null
  const status = payloadString(event, 'subagent_status')
  return status === 'active' || status === 'completed' || status === 'failed' ||
    status === 'cancelled' ? status : null
}

function childActivityRestartsLifecycle(
  event: AgentStreamEvent,
  child: SubthreadState,
): boolean {
  if (event.type === 'text_delta' && event.payload.final_report === true) {
    return false
  }
  if (event.type === 'thinking_delta' || event.type === 'text_delta') {
    return payloadString(event, 'text').length > 0
  }
  if (event.type === 'tool_call_started') {
    const callId = (event.payload.tool_call_id as string | null) ?? event.call_id ?? null
    const identity = callId ?? event.message_id ?? `sequence-${event.stream_sequence}`
    return !child.toolMap.has(identity)
  }
  return event.type === 'status' &&
    payloadString(event, 'provider_status') === 'reasoning' &&
    statusText(event) === 'Thinking…'
}

/** Append/extend a text or thinking row inside a child thread, merging into the
 *  preceding same-kind child row the way the main stream does. */
function appendSubthreadText(
  child: SubthreadState,
  kind: 'thinking' | 'text',
  text: string,
  sequence: number,
  at: string,
): void {
  if (!text) return
  const parts = child.thread.parts
  const last = parts[parts.length - 1]
  if (last !== undefined && last.kind === kind) {
    last.text += text
    return
  }
  parts.push(
    kind === 'thinking'
      ? { kind: 'thinking', key: `sub-thinking-${sequence}`, text }
      : { kind: 'text', key: `sub-text-${sequence}`, text, at },
  )
}

/** Route one sub-agent-thread event into its nested group. Returns whether the
 *  turn visibly mutated. Only the types the adapter tags with
 *  ``subagent_thread`` reach here; anything else is ignored (caller falls
 *  through to main handling). */
function subthreadEventCanMount(
  event: AgentStreamEvent,
  lifecycle: TimelineSubagentLifecycle | null,
): boolean {
  if (event.type === 'thinking_delta' || event.type === 'text_delta') {
    return payloadString(event, 'text').length > 0
  }
  if (event.type === 'status') return lifecycle !== null || statusText(event).length > 0
  return event.type === 'tool_call_started' || event.type === 'tool_call_completed'
}

export function applySubthreadEvent(
  state: ReducerState,
  turn: TimelineTurn,
  threadId: string,
  event: AgentStreamEvent,
  toolMapKey: string,
): boolean {
  const lifecycle = subagentLifecycleOf(event)
  if (!subthreadEventCanMount(event, lifecycle)) return false
  const child = ensureSubthread(state, turn, threadId, toolMapKey)
  if (!child.thread.provider) {
    if (event.agent_type === 'maso' || event.agent_type === 'cursor' || event.agent_type === 'claude') {
      child.thread.provider = event.agent_type
    } else if (event.agent_type === 'codex' || event.agent_type === 'traex') {
      child.thread.provider = 'traex'
    }
  }
  if (lifecycle !== null) {
    const launchCallId = (event.payload.tool_call_id as string | null) ?? event.call_id ?? null
    const subagentName = payloadString(event, 'subagent_name') || null
    attachPendingLaunchTool(state, turn, child.thread, launchCallId, subagentName)
  }
  let lifecycleChanged = false
  const canRun = (!turn.completed && turn === state.turns[state.turns.length - 1]) ||
    isTurnSteeredIntoActiveChain(state, turn)
  if (lifecycle !== null && (lifecycle !== 'active' || canRun) && child.thread.lifecycleStatus !== lifecycle) {
    child.thread.lifecycleStatus = lifecycle
    lifecycleChanged = true
  } else if (canRun && lifecycle === null && childActivityRestartsLifecycle(event, child) &&
             child.thread.lifecycleStatus !== 'active') {
    child.thread.lifecycleStatus = 'active'
    lifecycleChanged = true
  }
  if (lifecycleChanged) {
    const nextLifecycle = child.thread.lifecycleStatus
    const isTerminal =
      nextLifecycle === 'completed' || nextLifecycle === 'failed' || nextLifecycle === 'cancelled'
    const turnIdx = state.turns.indexOf(turn)
    let startIdx = turnIdx >= 0 ? turnIdx : 0
    while (startIdx > 0 && state.turns[startIdx - 1]?.steered) {
      startIdx -= 1
    }
    let endIdx = turnIdx >= 0 ? turnIdx : state.turns.length - 1
    while (endIdx < state.turns.length - 1 && state.turns[endIdx]?.steered) {
      endIdx += 1
    }
    for (let i = startIdx; i <= endIdx; i += 1) {
      if (i === turnIdx) continue
      const peer = state.turns[i]
      if (!peer) continue
      const peerChild = state.threadsByTurn.get(peer.turnId ?? peer.key)?.get(threadId)
      if (!peerChild) continue
      let peerChanged = false
      if (!peerChild.thread.provider && child.thread.provider) {
        peerChild.thread.provider = child.thread.provider
        peerChanged = true
      }
      if (
        (isTerminal && peerChild.thread.lifecycleStatus !== nextLifecycle) ||
        (nextLifecycle === 'active' && peerChild.thread.lifecycleStatus === 'unknown')
      ) {
        peerChild.thread.lifecycleStatus = nextLifecycle
        peerChanged = true
      }
      if (isTerminal) {
        for (const tool of peerChild.tools) {
          if (tool.status === 'running') {
            tool.status = nextLifecycle
            peerChanged = true
          }
        }
      }
      if (peerChanged) {
        peerChild.thread.renderRevision += 1
        peer.renderRevision += 1
      }
    }
  }
  switch (event.type) {
    case 'thinking_delta': {
      const text = payloadString(event, 'text')
      if (!text) return lifecycleChanged
      appendSubthreadText(child, 'thinking', text, event.stream_sequence, event.created_at)
      return true
    }
    case 'text_delta': {
      const text = payloadString(event, 'text')
      if (!text) return lifecycleChanged
      appendSubthreadText(child, 'text', text, event.stream_sequence, event.created_at)
      return true
    }
    case 'tool_call_started': {
      const callId = (event.payload.tool_call_id as string | null) ?? event.call_id ?? null
      const toolName = payloadString(event, 'name') || 'unknown'
      const argsRecord = payloadRecord(event, 'args')
      const imagePath = agentImagePathFromTool(toolName, argsRecord)
      const identity = callId ?? event.message_id ?? `sequence-${event.stream_sequence}`
      if (child.toolMap.has(identity)) return lifecycleChanged
      let argsText = ''
      try {
        argsText = JSON.stringify(argsRecord, null, 2)
      } catch {
        argsText = String(event.payload.args ?? '')
      }
      const tool: TimelineTool = {
        key: `tool-${identity}`,
        callId,
        name: toolName,
        status: 'running',
        argsText,
        resultText: '',
        ...(imagePath !== null ? { imagePath } : {}),
      }
      child.toolMap.set(identity, tool)
      child.tools.push(tool)
      const parts = child.thread.parts
      if (imagePath !== null) {
        parts.push({ kind: 'agent_image', key: `sub-agent-image-${identity}`, tool, path: imagePath })
      } else {
        const last = parts[parts.length - 1]
        if (last && last.kind === 'tool_group') {
          last.tools.push(tool)
        } else {
          parts.push({ kind: 'tool_group', key: `sub-tool-group-${event.stream_sequence}`, tools: [tool] })
        }
      }
      return true
    }
    case 'tool_call_completed': {
      const callId = (event.payload.tool_call_id as string | null) ?? event.call_id ?? null
      const identity = callId ?? event.message_id ?? `sequence-${event.stream_sequence}`
      let tool = child.toolMap.get(identity)
      if (!tool) {
        // Completed without its start (truncated/corrupt transcript): still
        // surface it rather than dropping the child's result.
        tool = {
          key: `tool-${identity}`,
          callId,
          name: payloadString(event, 'name') || 'tool',
          status: 'running',
          argsText: '',
          resultText: '',
        }
        child.toolMap.set(identity, tool)
        child.tools.push(tool)
        const parts = child.thread.parts
        const last = parts[parts.length - 1]
        if (last && last.kind === 'tool_group') {
          last.tools.push(tool)
        } else {
          parts.push({ kind: 'tool_group', key: `sub-tool-group-${event.stream_sequence}`, tools: [tool] })
        }
      }
      const completedArgsRecord = payloadRecord(event, 'args')
      let nextArgsText = tool.argsText
      if (completedArgsRecord && Object.keys(completedArgsRecord).length > 0) {
        try {
          nextArgsText = JSON.stringify(completedArgsRecord, null, 2)
        } catch {
          nextArgsText = String(event.payload.args ?? '')
        }
      }
      const rawCompletedStatus = payloadString(event, 'status')
      const newStatus: TimelineTool['status'] =
        rawCompletedStatus === 'cancelled'
          ? 'cancelled'
          : rawCompletedStatus === 'failed'
            ? 'failed'
            : 'completed'
      const newResult = toolResultText(event.payload.result)
      if (tool.status !== newStatus || tool.resultText !== newResult || tool.argsText !== nextArgsText) {
        tool.status = newStatus
        tool.resultText = newResult
        tool.argsText = nextArgsText
        return true
      }
      return lifecycleChanged
    }
    case 'status': {
      const text = statusText(event)
      if (!text) return lifecycleChanged
      const providerStatus = payloadString(event, 'provider_status') || undefined
      const isError = providerStatus === 'error'
      const parts = child.thread.parts
      // Stable in-place snapshot: replace an existing child status with the
      // same messageId rather than appending a second row.
      if (event.payload.snapshot === true && event.message_id) {
        const existing = parts.find(
          part => part.kind === 'status' && part.messageId === event.message_id,
        )
        if (existing?.kind === 'status') {
          if (existing.text === text && Boolean(existing.isError) === isError &&
              existing.providerStatus === providerStatus) return lifecycleChanged
          existing.text = text
          existing.isError = isError
          existing.providerStatus = providerStatus
          return true
        }
      }
      parts.push({
        kind: 'status',
        key: `sub-status-${event.message_id ?? 'event'}-${event.stream_sequence}`,
        text,
        messageId: event.message_id,
        ...(providerStatus ? { providerStatus } : {}),
        ...(isError ? { isError: true } : {}),
      })
      return true
    }
    default:
      return lifecycleChanged
  }
}

export function detachToolFromMainParts(turn: TimelineTurn, tool: TimelineTool): void {
  for (let index = turn.parts.length - 1; index >= 0; index -= 1) {
    const part = turn.parts[index]
    if (part.kind === 'subagent' && part.tool === tool) {
      turn.parts.splice(index, 1)
      return
    }
    if (part.kind !== 'tool_group') continue
    const toolIndex = part.tools.indexOf(tool)
    if (toolIndex < 0) continue
    part.tools.splice(toolIndex, 1)
    if (part.tools.length === 0) turn.parts.splice(index, 1)
    return
  }
}
