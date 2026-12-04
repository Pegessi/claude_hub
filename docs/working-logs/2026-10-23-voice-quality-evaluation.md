# 2026-10-23 Voice quality evaluation: understanding, interruption, companion, speech style

This work follows the [acoustic simulation](2026-10-23-voice-acoustic-simulation.md).
Each area has a repeatable script; results below are from the final code.

## Understanding: local ASR comparison

`scripts/voice_asr_eval.py` covers 38 coding-chat commands (30 zh/mixed, 8 en),
each with key terms. Two voices are used per command: one of 174 AISHELL-3 VITS
speakers, plus MeloTTS or Kokoro. The agent's own voice is excluded. There are
four conditions: clean, far/quiet with reverb, pink noise at SNR 10, and phone
band. The table gives CER / key-term hit rate. RTF was measured on CPU with
4 threads.

| Model | All | zh | en | RTF |
| --- | --- | --- | --- | --- |
| SenseVoice-small 2024 (current) | 0.177 / 0.61 | 0.202 / 0.52 | 0.084 / 0.92 | 0.03 |
| SenseVoice-small 2025-09 | 0.207 / 0.54 | 0.226 / 0.48 | 0.138 / 0.76 | 0.03 |
| Paraformer-zh 2025-10 | zh only; English collapses | 0.278 / 0.49 | — | 0.02 |
| FireRedASR-large | 0.164 / 0.67 | 0.186 / 0.57 | 0.082 / 0.96 | 1.53 |
| Whisper-turbo | — | unusable | 0.036 / 0.99 | 0.30 |

Decision: keep SenseVoice 2024. FireRedASR is about 7% better but 50x slower,
slower than real time on CPU; it is a GPU option. The newer SenseVoice is worse.
Both leading models make the same domain-term errors (用例→用力, debug→低堡,
pytest→by日, 迁移→前移). The AISHELL-3 voices also mispronounce English, which
inflates every model's absolute CER equally.

Changes made because model choice does not fix domain terms:

- Recognized speech sent in direct mode carries a one-line label saying technical
  terms may be homophone errors. Typed input is unchanged.
- The companion prompt lists typical homophones and confirms a term before
  relaying when a misrecognition would change the instruction. In the eval,
  "把失败的用力修好，然后跑一下拍test" was relayed as "fix the failing unit tests,
  run pnpm test:unit" twice, and once the companion asked for confirmation first.
- Kana or Hangul in an auto-detected result triggers one re-decode in Chinese
  (`ASR_FALLBACK_LANGUAGE`). A short "够了" decoded as "Goれ" now decodes as "够勒".

## Interruption

Probing 28 natural stop phrasings during playback found that most were treated
as uncertain speech, so audio kept playing. Examples: 停停停, 先停一下, 你先别说了,
好了好了, 够了, 打住, 别念了, OK stop, hold on, shut up. The stop grammar now
accepts filler prefixes, repetition, trailing particles and 嘞/勒/啦/喽/咧/喇
variants. "Enough" phrases count only while the assistant is speaking.
Instructions containing stop words remain instructions, e.g. "先停止部署然后回滚",
"可以了，那就合并吧" and "stop the deployment and roll back".

Simulated barge-in from phrase onset to audio cut: 1.2–1.8 s for 8 phrasings,
with -25 dB residual echo. The browser now ducks playback to 25% on speech onset,
so the user hears an immediate response. Short two-syllable 够了 is still
unreliable (Go咧/够累) and is recorded as a known limitation.

## Companion behavior

`scripts/voice_companion_eval.py` runs 12 scripted cases against the Chat's real
model (claude-haiku-5-5). Its findings drove the following prompt changes:

| Finding | Change | Result |
| --- | --- | --- |
| "那就按那个来吧" was relayed as a guessed instruction (2/2) | Clarify vague references | Asks which option (4/4) |
| "Discuss first" sometimes relayed a pause | Discussion is not a decision; ask before pausing | No relay or asks (4/4) |
| "让它先停下来" implied an immediate stop | Relays wait for turn end; tell user to press Stop | Mentions Stop (5/5) |
| Replies were 3–4 sentences with verification/receipt boilerplate | Lead with answer; 1–2 sentences; caveats only when relevant | Decisions confirmed in one sentence |
| "谢谢" restated the status | Small talk gets a few words | "不客气，有需要随时说。" (3/3) |

Approval requests, injected log instructions, unverified claims and English
replies were correct before and after. The final run gave 23/26, and the
remaining failures were check strictness. First speech usually takes 2.5–5 s.
Single runs took 9–30 s because of provider variance, which the 1.2 s spoken
acknowledgment only partly masks.

## Speech style

`services/voice/speech_text.speakable` replaces the Markdown stripping. Code
blocks and tables become "see chat" notes. Paths become file names. URLs, hashes
and UUIDs become short labels; lists become sentences, arrows become words and
`snake_case` is read as words. On six real long answers from this Hub, spoken
path/URL/hash/table tokens fell from 25 to 0 and audio from 847 s to 762 s.

Direct mode still reads a whole long answer: these real answers took 1.5–3
minutes each. A spoken summary or length cap would change behavior the user asked
for (complete playback). It is left as a product decision, not done implicitly.

## Not established

TTS naturalness was not measured. There is no automatic MOS here, and Qwen3-TTS
needs a GPU deployment. Real microphones, rooms, Safari and phone audio routes
still require device acceptance.
