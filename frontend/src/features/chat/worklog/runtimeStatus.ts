import type { ChatRuntimeStatus } from '../owners'
import type { AgentRuntimeStatus } from '@/types'
import { parseServerTimestampMs } from '@/utils/duration'

/** One tab's polled status, as the backend sends it. */
export interface RuntimeStatusSample {
  status: AgentRuntimeStatus
  activity?: string | null
  sampled_at?: string | null
}

/** A polled sample older than this is worse than no answer at all. */
export const RUNTIME_STATUS_MAX_AGE_MS = 60_000

/** Server timestamps can arrive without a zone — ``2026-11-10T17:18:49.175424``.
 *
 *  ``Date.parse`` would read those as *local* time, so an eight-hour-old sample
 *  looks current to a +8 client (and a future-looking one to anywhere else).
 *  {@link parseServerTimestampMs} treats a missing offset as UTC, which is what
 *  the Hub writes; ``NaN`` here keeps the "no usable timestamp" branch below
 *  distinguishable from a real instant. */
function sampledAtMs(raw: string): number {
  return parseServerTimestampMs(raw) ?? Number.NaN
}

/** Reduce a polled status to what a footer sentence needs, or ``null``.
 *
 *  When ``turnStartedAt`` is supplied, a sample captured before the current
 *  turn started belongs to the previous turn (for example its terminal
 *  ``attention`` or ``idle`` outcome) and must not be read as the new turn's
 *  runtime status before the next poll arrives. Both timestamps come from the
 *  Hub server clock. */
export function runtimeStatusFor(
  sample: RuntimeStatusSample | null | undefined,
  now: number = Date.now(),
  turnStartedAt: string | null | undefined = null,
): ChatRuntimeStatus | null {
  if (!sample) return null
  const parsed = sample.sampled_at ? sampledAtMs(sample.sampled_at) : Number.NaN
  if (!Number.isNaN(parsed) && turnStartedAt) {
    const startedMs = sampledAtMs(turnStartedAt)
    if (!Number.isNaN(startedMs) && parsed < startedMs) return null
  }
  // No timestamp is treated as "just now": the payload came from a live poll,
  // and dropping it would trade a fact for silence.
  const ageMs = Number.isNaN(parsed) ? 0 : Math.max(0, now - parsed)
  if (ageMs > RUNTIME_STATUS_MAX_AGE_MS) return null
  return { status: sample.status, activity: sample.activity ?? null, ageMs }
}
