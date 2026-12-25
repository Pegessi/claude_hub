/** How fast the model is writing right now, in tokens per second.
 *
 *  The live stream is the only real-time source for this number. All six
 *  providers (Claude, Codex, Cursor, TraeX, MASO, Antigravity) emit
 *  ``text_delta`` / ``thinking_delta`` records whose payload carries the
 *  incremental ``text``, but an authoritative ``output_tokens`` counter only
 *  exists on the terminal ``turn_completed`` payload (the tailer stamps
 *  ``payload["usage"]`` there — ``services/agent_stream/runtime/native_consumer.py``)
 *  or after the fact in the timing/usage reports. A speed that has to be shown
 *  *while* the model writes therefore has to be estimated from the text that
 *  actually arrived, and the footer marks it with ``~`` instead of claiming a
 *  measurement.
 *
 *  Estimation: one token per Chinese/Japanese/Korean character and one token
 *  per {@link LATIN_CHARS_PER_TOKEN} other characters. That single split keeps
 *  a Chinese answer, an English answer, and a code block from reading as three
 *  different speeds, which is what the reader is comparing against.
 *
 *  Window: the last {@link OUTPUT_RATE_WINDOW_MS} of *provider* time. Samples
 *  are stamped with ``created_at``, not with the moment the browser received
 *  them, so a hydration replay, a page refresh, or a tab switch that back-fills
 *  a minute of old text contributes nothing to "now" — a replay must never read
 *  as a burst of instant output. Conversely a turn that stops writing simply
 *  ages out of the window and the number disappears instead of freezing at its
 *  last value.
 */

/** Deltas that describe the same model call: assistant prose and reasoning. */
const RATE_EVENT_TYPES: ReadonlySet<string> = new Set(['text_delta', 'thinking_delta'])

/** Characters per token for everything that is not CJK. English prose, code,
 *  and JSON all sit near four; the estimate only has to be honest to a few
 *  tokens, not exact. */
export const LATIN_CHARS_PER_TOKEN = 4

/** The window the speed is averaged over. Long enough to smooth the provider's
 *  own chunking, short enough to follow a real change in pace. */
export const OUTPUT_RATE_WINDOW_MS = 4_000

/** Floor for the averaging span. A turn that has been writing for 400ms has a
 *  real instantaneous rate, but dividing a first burst by it would print a
 *  number nobody could call a speed; two-ish seconds of samples is the point
 *  where the figure settles. */
export const OUTPUT_RATE_MIN_SPAN_MS = 1_500

/** Deltas closer together than this share one sample. Providers coalesce their
 *  own output (60ms server-side, ~48ms in the browser), so several deltas often
 *  describe the same instant; folding them keeps the window small and stops the
 *  estimate from depending on how the provider chunks its text. */
export const OUTPUT_RATE_SAMPLE_MERGE_MS = 120

/** Below this there is nothing worth printing: a rate of "~0 tok/s" is a
 *  contradiction, and one token over the window is noise, not writing. */
export const OUTPUT_RATE_HIDE_BELOW = 1

/** Hard cap on retained samples. A 100ms merge already bounds a 4s window to
 *  ~40 entries at any arrival rate; this is the backstop. */
const MAX_SAMPLES = 240

/** What the footer prints, and what a tooltip explains: the tilde is the
 *  difference between "we measured this" and "we read the text". */
export const OUTPUT_RATE_TOOLTIP =
  `Estimated from the last ${OUTPUT_RATE_WINDOW_MS / 1000} seconds of streamed text: `
  + 'about 1 token per Chinese/Japanese/Korean character and 4 characters per token otherwise.'

/** One arrived delta that carried text. */
export interface OutputRateSample {
  /** When the provider wrote it (epoch ms, provider clock). */
  atMs: number
  /** Estimated tokens, fractional so tiny deltas do not round up. */
  tokens: number
}

/** A speed the footer can print, or ``null`` when there is nothing honest
 *  to show. */
export interface OutputRate {
  /** Estimated tokens inside the current window. */
  tokens: number
  /** Estimated tokens per second over the averaged span. */
  perSecond: number
}

/** CJK blocks, where one character is one token. Fullwidth forms are included
 *  because a fullwidth comma or a CJK quotation mark takes a token of its own
 *  in every tokenizer this Hub talks to. */
function isCjkCodePoint(codePoint: number): boolean {
  return (
    (codePoint >= 0x1100 && codePoint <= 0x11ff) || // Hangul Jamo
    (codePoint >= 0x2e80 && codePoint <= 0x2fdf) || // CJK radicals, Kangxi
    (codePoint >= 0x2ff0 && codePoint <= 0x303f) || // Ideographic description, CJK punctuation
    (codePoint >= 0x3040 && codePoint <= 0x30ff) || // Hiragana, Katakana
    (codePoint >= 0x3100 && codePoint <= 0x31ff) || // Bopomofo, Hangul compatibility Jamo
    (codePoint >= 0x3200 && codePoint <= 0x33ff) || // Enclosed CJK, compatibility
    (codePoint >= 0x3400 && codePoint <= 0x4dbf) || // CJK extension A
    (codePoint >= 0x4e00 && codePoint <= 0x9fff) || // CJK unified ideographs
    (codePoint >= 0xa000 && codePoint <= 0xa4cf) || // Yi
    (codePoint >= 0xac00 && codePoint <= 0xd7af) || // Hangul syllables
    (codePoint >= 0xf900 && codePoint <= 0xfaff) || // CJK compatibility ideographs
    (codePoint >= 0xfe30 && codePoint <= 0xfe4f) || // CJK compatibility forms
    (codePoint >= 0xff00 && codePoint <= 0xff60) || // Fullwidth forms
    (codePoint >= 0x20000 && codePoint <= 0x3ffff) // CJK extensions B and beyond
  )
}

/** Estimated tokens in one delta's text.
 *
 *  Iterates code points rather than UTF-16 units so an astral character is
 *  counted once, and returns a fractional value: rounding every 1-2 character
 *  delta up would quadruple a provider that streams character by character. */
export function estimateTokens(text: string): number {
  if (!text) return 0
  let cjk = 0
  let other = 0
  for (const character of text) {
    if (isCjkCodePoint(character.codePointAt(0) ?? 0)) cjk += 1
    else other += 1
  }
  return cjk + other / LATIN_CHARS_PER_TOKEN
}

/** Whether this event's text belongs on the live speed line.
 *
 *  A sub-agent thread is a second model doing its own writing; the footer
 *  speaks for the turn in flight, not for its child's pace. */
export function isOutputRateEvent(event: { type: string; payload: Record<string, unknown> }): boolean {
  if (!RATE_EVENT_TYPES.has(event.type)) return false
  const thread = event.payload.subagent_thread
  return !(typeof thread === 'string' && thread !== '')
}

/** Text carried by an event that counts toward the live rate, else ``null``. */
export function outputRateText(event: { type: string; payload: Record<string, unknown> }): string | null {
  if (!isOutputRateEvent(event)) return null
  // A snapshot delta restates text the turn already has (the reducer replaces
  // the plan text with it instead of appending), so it is not new writing and
  // must not be counted a second time.
  if (event.payload.snapshot === true) return null
  // A compacted history record folds several deltas into one payload stamped
  // with the *first* chunk's own time (``compact_history_events`` keeps the
  // earlier event's identity — ``services/agent_stream/store.py``), so treating
  // it as one delta would place a whole run of writing on a single instant: a
  // spike while that stamp is fresh, a cliff when it ages out. Only hydration
  // compacts (``compact=true``, tab catch-up, history detail), so no live delta
  // is affected.
  const historyChunks = event.payload._history_chunk_count
  if (typeof historyChunks === 'number' && historyChunks > 1) return null
  const text = event.payload.text
  return typeof text === 'string' && text !== '' ? text : null
}

/** ``~48 tok/s``. The tilde travels with the number because the figure is read
 *  from text, and rounding to whole tokens keeps it from flickering on
 *  fractions nobody wrote. */
export function outputRateLabel(rate: OutputRate): string {
  return `~${Math.round(rate.perSecond)} tok/s`
}

/** A window of arrived deltas for one turn in flight.
 *
 *  Callers feed every new delta once (``stream_sequence`` de-duplication is the
 *  pane's job) and ask for the current speed whenever they render. Only the
 *  window is retained, so a read costs O(samples within the window) and a
 *  recorded delta is amortized O(1). */
export class OutputRateTracker {
  private samples: OutputRateSample[] = []

  /** When the current run of writing started, in provider time. A gap longer
   *  than the window ends the run, so the next burst is measured on its own
   *  rather than divided by minutes of silence. */
  private runStartMs: number | null = null

  reset(): void {
    this.samples = []
    this.runStartMs = null
  }

  /** How many samples the window holds right now: at most one per
   *  {@link OUTPUT_RATE_SAMPLE_MERGE_MS} of the window, so a provider that
   *  streams character by character still cannot grow it without limit. */
  get sampleCount(): number {
    return this.samples.length
  }

  /** Fold one arrived delta into the window.
   *
   *  ``atMs`` is the provider's write time and ``nowMs`` the reader's clock.
   *  A delta written before the window opened is history — a hydration replay
   *  must not count as text produced now — and a timestamp ahead of the local
   *  clock (skewed server) is read as "now" rather than as a future sample.
   *
   *  Returns whether the window changed. */
  record(text: string, atMs: number, nowMs: number): boolean {
    if (!Number.isFinite(atMs) || !Number.isFinite(nowMs)) return false
    const tokens = estimateTokens(text)
    if (!(tokens > 0)) return false
    if (atMs < nowMs - OUTPUT_RATE_WINDOW_MS) return false
    const at = Math.min(atMs, nowMs)
    // Keep the window, not the turn: a sample that has aged out can no longer
    // contribute to any reading, so a long turn does not accumulate one sample
    // per delta it ever wrote.
    const windowStart = at - OUTPUT_RATE_WINDOW_MS
    let aged = 0
    while (aged < this.samples.length && this.samples[aged].atMs < windowStart) aged += 1
    if (aged > 0) this.samples.splice(0, aged)
    const last = this.samples[this.samples.length - 1]
    // A run starts on the first delta, and after a gap (the trim above is what
    // tells a gap from a turn that never stopped: an unbroken stream always
    // leaves a sample inside the window), and when an out-of-order delta lands
    // before the run start. Never merely because four seconds have elapsed —
    // that restarted every continuous stream mid-flight and divided the four
    // seconds of tokens still in the window by the 1.5s floor, printing a
    // steady 50 tok/s as ~137 tok/s once per window.
    const startsRun = last === undefined || this.runStartMs === null || at < this.runStartMs
    // Compared against the sample's own start, never against the previous
    // delta's time: advancing it would let an unbroken stream fold every
    // delta of the turn into a single sample.
    if (last && at - last.atMs < OUTPUT_RATE_SAMPLE_MERGE_MS) {
      last.tokens += tokens
    } else {
      this.samples.push({ atMs: at, tokens })
    }
    if (startsRun) this.runStartMs = at
    // Backstop only: an out-of-order insert can leave a sample the window trim
    // above did not reach.
    if (this.samples.length > MAX_SAMPLES) {
      this.samples.splice(0, this.samples.length - MAX_SAMPLES)
    }
    return true
  }

  /** Tokens per second right now, or ``null`` when nothing is being written.
   *
   *  ``nowMs`` is the caller's clock: the footer owns the one-second tick, so
   *  silencing the line after the model stops does not need another event. */
  rate(nowMs: number): OutputRate | null {
    if (this.runStartMs === null || !Number.isFinite(nowMs)) return null
    const windowStart = nowMs - OUTPUT_RATE_WINDOW_MS
    let tokens = 0
    for (const sample of this.samples) {
      if (sample.atMs < windowStart || sample.atMs > nowMs) continue
      tokens += sample.tokens
    }
    if (tokens <= 0) return null
    // Averaging over the observed span, floored so a first burst is not
    // printed as an impossible speed and capped so a long silence cannot
    // divide by more than the window, which would understate a slow model.
    const spanMs = Math.min(
      OUTPUT_RATE_WINDOW_MS,
      Math.max(OUTPUT_RATE_MIN_SPAN_MS, nowMs - this.runStartMs),
    )
    const perSecond = (tokens * 1000) / spanMs
    if (!Number.isFinite(perSecond) || perSecond < OUTPUT_RATE_HIDE_BELOW) return null
    return { tokens, perSecond }
  }
}
