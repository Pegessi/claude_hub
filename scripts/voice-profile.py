"""Create a cloned-voice profile for Chat voice mode from a voice description.

A Qwen3-TTS VoiceDesign server turns a natural-language description into a
reference clip. The clip and its transcript become a profile that the clone
server (Qwen3-TTS Base) reuses, so every sentence keeps the same voice.

    python scripts/voice-profile.py --id calm_ai --label "Calm AI" \\
        --description "冷静精确的年轻女性AI助手声音……" \\
        [--design-url http://127.0.0.1:18492] [--from-wav existing.wav]

Profiles go to ~/.cache/claude-hub/voice-profiles/<id>/ (profile.json + ref.wav).
Use descriptions or recordings you are entitled to; do not clone real people
without their consent.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import wave
from pathlib import Path

import httpx

DEFAULT_REF_TEXT = (
    "你好，我是你的智能助手。今天的任务我已经整理好了：三项已经完成，"
    "还有一项在等你确认。有什么需要，随时叫我。"
)

PRESETS = {
    "zzz-fairy": {
        "label": "Fairy · Ⅲ型总序AI（标准机械平缓版）",
        "description": (
            "26至28岁清冷知性的青年女性AI系统配音（冷面御姐与清亮青年女声结合）。"
            "Clear bright-cool medium-high pitch (~250Hz), 口腔前部共鸣清晰透亮，字头干脆锋利，"
            "零气声零鼻音，语调平缓如水平线，全程面无表情、克制疏离的数字合成终端质感。"
        ),
        "ref_text": (
            "检索完毕。根据过去七天的历史记录，跳过验证直接部署的失败概率是百分之八十九。"
            "建议您先看一眼分析摘要。"
        ),
        "fx": "fairy_comms",
        "speed": 0.90,
        "order": 1,
    },
    "zzz-fairy-vocoder": {
        "label": "Fairy · 重度合成声码器（偏重机械声带）",
        "description": (
            "高智能机械女声AI终端播报，人声中带有冷冽的机械电子音色与数字合成声带质感，中音偏清亮。"
            "全程面无表情、语调平直，轻重音高度齐平，说话起伏极小，字字清晰干脆。"
        ),
        "ref_text": (
            "检索完毕。根据过去七天的历史记录，跳过验证直接部署的失败概率是百分之八十九。"
            "建议您先看一眼分析摘要。"
        ),
        "fx": "fairy_mech_vocoder",
        "speed": 0.90,
        "order": 2,
    },
    "zzz-fairy-step": {
        "label": "Fairy · 初登场硬阶梯电音（协议锁定版）",
        "description": (
            "Synthesized cybernetic female AI assistant speaking Mandarin (27yo cool clear voice, ~250Hz). "
            "Heavy mechanical precision, flat uninflected pitch contour, steady unhurried metronomic rhythm, "
            "cold glass-like forward diction, emotionless deadpan delivery."
        ),
        "ref_text": (
            "系统状态，正常。当前三项后台任务，已经全部对齐。没有异常告警，随时等待您的下一步指令。"
        ),
        "fx": "fairy_mech_step",
        "speed": 0.92,
        "order": 3,
    },
    "zzz-fairy-calm": {
        "label": "Fairy · 极平缓冷面待机（超低起伏耐听版）",
        "description": (
            "成熟克制的冷面AI管家音色，约27至29岁，音质纯净如玻璃般通透干脆，"
            "无气声、无颤音、无情绪起伏，语速从容平稳，带着不动声色的冷淡疏离感。"
        ),
        "ref_text": (
            "系统状态，正常。当前三项后台任务，已经全部对齐。没有异常告警，随时等待您的下一步指令。"
        ),
        "fx": "fairy_mech_calm",
        "speed": 0.94,
        "order": 4,
    },
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", required=True, help="letters, digits, _ or -")
    parser.add_argument("--preset", choices=sorted(PRESETS), help="built-in AI persona preset")
    parser.add_argument("--label", help="display label (defaults to preset label or --id)")
    parser.add_argument("--description", help="voice design instructions")
    parser.add_argument("--from-wav", type=Path, help="use an existing mono PCM16 reference")
    parser.add_argument("--ref-text", help="transcript matching the reference clip")
    parser.add_argument(
        "--fx",
        choices=[
            "fairy_comms",
            "fairy_mech_vocoder",
            "fairy_mech_step",
            "fairy_mech_calm",
        ],
        help="optional post-synthesis vocal FX",
    )
    parser.add_argument("--speed", type=float, help="default clone playback speed (0.5 - 2.0)")
    parser.add_argument("--order", type=int, help="display sort order (lower comes first)")
    parser.add_argument("--design-url", default="http://127.0.0.1:18492")
    parser.add_argument("--design-model", default="qwen3-tts-design")
    parser.add_argument(
        "--root", type=Path, default=Path.home() / ".cache/claude-hub/voice-profiles"
    )
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.id):
        parser.error("--id may contain only letters, digits, _ and -")
    preset = PRESETS.get(args.preset or "", {})
    description = args.description or preset.get("description")
    label = args.label or preset.get("label") or args.id
    ref_text = args.ref_text or preset.get("ref_text") or DEFAULT_REF_TEXT
    fx = args.fx or preset.get("fx")
    speed = args.speed if args.speed is not None else preset.get("speed")
    order = args.order if args.order is not None else preset.get("order")
    if bool(description) == bool(args.from_wav):
        parser.error("give exactly one of --description/--preset or --from-wav")

    target = args.root.expanduser() / args.id
    target.mkdir(parents=True, exist_ok=True)
    ref = target / "ref.wav"
    if args.from_wav:
        shutil.copyfile(args.from_wav, ref)
    else:
        response = httpx.Client(timeout=120, trust_env=False).post(
            f"{args.design_url.rstrip('/')}/v1/audio/speech",
            json={
                "model": args.design_model,
                "input": ref_text,
                "task_type": "VoiceDesign",
                "instructions": description,
                "language": "Auto",
                "response_format": "pcm",
            },
        )
        response.raise_for_status()
        with wave.open(str(ref), "wb") as clip:
            clip.setnchannels(1)
            clip.setsampwidth(2)
            clip.setframerate(24000)
            clip.writeframes(response.content)
    with wave.open(str(ref)) as clip:
        if clip.getnchannels() != 1 or clip.getsampwidth() != 2:
            raise SystemExit("reference must be mono PCM16 WAV")
        seconds = clip.getnframes() / clip.getframerate()
    meta: dict[str, object] = {"label": label, "ref_text": ref_text}
    if description:
        meta["description"] = description
    if fx:
        meta["fx"] = fx
    if speed is not None:
        meta["speed"] = speed
    if order is not None:
        meta["order"] = order
    (target / "profile.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    print(f"profile {args.id} -> {target} ({seconds:.1f}s reference)")


if __name__ == "__main__":
    main()
