/** Shared state behind the "Fork from here" control.
 *
 *  Two locks must agree before a fork may start:
 *
 *  - ``paneOrdinal`` — the ordinal this pane started a fork from. It drives the
 *    per-turn "Forking…" label, but it lives in the pane's controller, so a
 *    KeepAlive eviction or a layout change recreates it as ``null`` while the
 *    request it started keeps running.
 *  - ``storeInFlight`` — the terminal store's registry for this Chat tab, which
 *    survives that remount because the request outlives the component.
 *
 *  A fork button is enabled only while both are idle, and ``forkInFlight`` is
 *  one shared boolean for every turn: the timeline memo used to watch only
 *  ``paneOrdinal === ordinal``, so the other turns kept their pre-fork DOM
 *  (an enabled-looking button) after a fork started.
 */
export interface ForkGate {
  /** Ordinal this pane started a fork from, or ``null`` when it has none. */
  paneOrdinal: number | null
  /** The store still has a fork request running for this Chat tab. */
  storeInFlight: boolean
  /** Managed Chat belongs to the Hub, so it is never forked from here. */
  managedChat: boolean
}

/** Whether a fork for this Chat tab is already being created. */
export function forkInFlight(gate: ForkGate): boolean {
  return gate.paneOrdinal !== null || gate.storeInFlight
}

/** Whether this click may start a fork. A second click must never reach the API. */
export function canStartFork(gate: ForkGate): boolean {
  return !gate.managedChat && !forkInFlight(gate)
}

/** Per-turn label: only the turn the fork started from says "Forking…". */
export function forkButtonLabel(ordinal: number, gate: ForkGate): string {
  return gate.paneOrdinal === ordinal ? 'Forking…' : 'Fork from here'
}

/** Honest tooltip for the disabled state, instead of a title that never explains it. */
export function forkButtonTitle(gate: ForkGate): string {
  if (gate.managedChat) return 'Managed Chat sessions cannot be forked from here'
  if (forkInFlight(gate)) return 'A fork from this Chat is already being created'
  return 'Fork a new chat from this turn'
}
