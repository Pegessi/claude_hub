# 2026-10-23 Voice acoustic scenario simulation

## Goal

Exercise voice turn-taking without a physical device. `scripts/voice_scenarios.py`
drives a real `VoiceSession` (Silero VAD, SenseVoice, Kokoro) in real time with a
synthetic microphone. A simulated browser plays session PCM, acknowledges
finished frames and leaks a delayed, reverberant echo into the microphone.
User speech, noise and echo are mixed per scenario. The worker Chat is a fake
bridge; no provider or Hub state is touched. Each run writes `*.mic.wav`,
`*.playback.wav` and `results.json` for listening and comparison.

```bash
cd backend && .venv/bin/python ../scripts/voice_scenarios.py --out DIR [--only REGEX] [--seed N]
```

Scenarios: clean zh/en commands; SenseVoice's bundled human zh/en recordings; a
quiet distant speaker; commands with pink/fan/babble/keyboard noise at SNR
15/10/5 dB; speech over music; idle rooms with white/pink/fan/keyboard/music/
babble/TV; playback with residual echo at -30 dB (good AEC) and -14 dB
(speakerphone); 停一下 during playback, quiet and noisy; an unaddressed remark,
an addressed command, typing and TV during playback; a ~65 s answer; and muted
speech.

## Findings and fixes

- **Speech over background music was silently dropped.** SenseVoice labels such
  speech `BGM`. The engine discarded every non-speech label, although the text was
  correct. Music alone never passed VAD. Speech labelled `BGM`/`Music` is now
  kept as uncertain input: a stop phrase or explicit address is honoured, and
  anything else is shown as Not sent. This still keeps song lyrics from becoming
  instructions.
- **Explicit address missed common recognitions.** "助手，…" was recognized as
  "助授先别…" or "助手帮我…" without punctuation. The rule now accepts 助手
  homophones without a separator. Claude/Dot still require one.
- **Keyboard clicks decoded as "The." became an instruction** and cut the reply.
  A transcript shorter than two CJK characters or two words is now ignored
  unless it is a stop phrase. A single character such as "好" is therefore not
  sent; "好的" is.

## Results (final code)

The full catalogue gave 26 pass and 3 known limitations. Noise and playback
scenarios gave 12/12 for each of seeds 1, 2 and 3.

| Area | Result |
| --- | --- |
| Clean zh / en | CER 0.045 (用例→用力) / 0.0 |
| Pink SNR 15, fan 10, keyboard 10 | CER 0.045 |
| Pink SNR 5 | delivered, CER 0.36 |
| Idle noise: white, pink, fan, keyboard, music, babble | nothing sent |
| Echo at -30 dB and -14 dB | no input, playback complete (12/12 frames) |
| 停一下 (quiet and with fan) | playback stopped, nothing sent |
| Unaddressed remark / TV during playback | Not sent candidate |
| Addressed command during playback or over music | sent |
| ~65 s answer with echo | 65/65 frames acknowledged |

Known limitations, which are model or front-end problems rather than rules:

- A quiet (-34 dBFS), reverberant (RT60 0.6 s) speaker gave CER 0.5. Level
  normalization did not help.
- A competing talker at SNR 10 is transcribed into the command; there is no
  speaker separation.
- TV speech in an idle room is transcribed and sent as input.

## Limits of this evidence

User voices are Kokoro speakers plus two bundled human clips. The ASR measured
here is therefore partly synthetic-on-synthetic. Echo is a linear residual model,
not a real AEC, and noises are synthetic. The harness validates the turn-taking
policy and gives a repeatable baseline for the planned Qwen3-ASR/TTS comparison.
It does not replace a real phone, room or Safari.
