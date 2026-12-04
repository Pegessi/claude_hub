"""Compare local speech-recognition models on coding-chat commands.

Commands are synthesized by several TTS families and voices (Kokoro, MeloTTS and
AISHELL-3 VITS speakers; the agent's own Kokoro voice is excluded), then degraded:
clean, far/quiet with reverb, pink noise at 10 dB SNR, and telephone band. Each
model is scored by CER on the normalized text, key-term hit rate, and real-time
factor. Synthetic voices make absolute CER optimistic; use the ranking.

    cd backend && .venv/bin/python ../scripts/voice_asr_eval.py --eval-models DIR [--out DIR]
"""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Tuple

import numpy as np
import sherpa_onnx as so

SR = 16_000
RNG = np.random.default_rng(11)

# (sentence, key terms that must survive recognition)
ZH: List[Tuple[str, List[str]]] = [
    ("帮我看一下现在的测试结果，然后把失败的用例修好", ["测试", "用例"]),
    ("把这个 PR 合并到 main 分支", ["PR", "合并", "main"]),
    ("先别合并，等我确认之后再说", ["合并", "确认"]),
    ("回滚上一个 commit", ["回滚", "commit"]),
    ("跑一下 pytest，看看哪些用例挂了", ["pytest", "用例"]),
    ("看一下 CI 为什么失败了", ["CI", "失败"]),
    ("前端的类型检查报错了，帮我修一下", ["前端", "类型检查"]),
    ("把它部署到 staging 环境", ["部署", "staging"]),
    ("数据库迁移先不要动", ["数据库迁移"]),
    ("把超时时间改长一点", ["超时"]),
    ("日志级别调成 debug", ["日志", "debug"]),
    ("更新一下快照，然后重新跑完整检查", ["快照", "完整检查"]),
    ("这个接口的返回值要兼容旧版本", ["接口", "兼容"]),
    ("给这个函数加一个单元测试", ["函数", "单元测试"]),
    ("把这个分支 rebase 到最新的 main", ["分支", "rebase", "main"]),
    ("代码审查的意见都处理完了吗", ["代码审查"]),
    ("内存占用太高了，查一下是不是有泄漏", ["内存", "泄漏"]),
    ("先把 README 写清楚", ["README"]),
    ("这个 bug 是哪次提交引入的", ["bug", "提交"]),
    ("把依赖升级到最新版本，再跑一遍测试", ["依赖", "升级", "测试"]),
    ("现在进度怎么样了", ["进度"]),
    ("还有多久能做完", ["多久"]),
    ("停一下，我想先问个问题", ["停一下", "问题"]),
    ("按你刚才说的第二个方案来做", ["第二个方案"]),
    ("这个改动会不会影响线上服务", ["线上服务"]),
    ("把 Docker 镜像重新构建一下", ["Docker", "镜像"]),
    ("用 TypeScript 重写这个模块", ["TypeScript", "模块"]),
    ("把前端的 Vue 组件拆小一点", ["Vue", "组件"]),
    ("后端接口返回五百错误，帮我排查一下", ["后端", "排查"]),
    ("等测试都通过了再推送", ["测试", "推送"]),
]
EN: List[Tuple[str, List[str]]] = [
    (
        "Please run the full test suite and tell me what failed",
        ["test suite", "failed"],
    ),
    ("Merge this pull request into main", ["merge", "pull request", "main"]),
    ("Revert the last commit and push again", ["revert", "commit", "push"]),
    ("What is the current progress", ["progress"]),
    ("Do not touch the database migration yet", ["database migration"]),
    ("Fix the failing unit tests in the frontend", ["unit tests", "frontend"]),
    ("Deploy it to staging after the review", ["deploy", "staging", "review"]),
    ("Stop for a moment, I have a question", ["stop", "question"]),
]


def resample(x: np.ndarray, src: int, dst: int = SR) -> np.ndarray:
    if src == dst:
        return x.astype(np.float32)
    n = int(len(x) * dst / src)
    return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(
        np.float32
    )


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)) + 1e-12))


def pink(n: int) -> np.ndarray:
    spec = np.fft.rfft(RNG.standard_normal(n))
    f = np.fft.rfftfreq(n, 1 / SR)
    f[0] = f[1]
    y = np.fft.irfft(spec / np.sqrt(f), n)
    return (y / rms(y)).astype(np.float32)


def reverb(x: np.ndarray, rt60: float) -> np.ndarray:
    n = int(rt60 * SR)
    ir = RNG.standard_normal(n) * np.exp(-6.9 * np.arange(n) / SR / rt60)
    ir[0] = 1.0
    y = np.convolve(x, ir / np.sqrt(np.sum(ir**2)))[: len(x)]
    return (y * rms(x) / rms(y)).astype(np.float32)


def phone(x: np.ndarray) -> np.ndarray:
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    spec[(f < 300) | (f > 3400)] = 0
    y = np.fft.irfft(spec, len(x))
    y = resample(resample(y, SR, 8000), 8000, SR)  # narrowband codec path
    return (np.round(y * 128) / 128).astype(np.float32)  # coarse quantization


CONDITIONS: Dict[str, Callable[[np.ndarray], np.ndarray]] = {
    "clean": lambda x: x * (0.1 / rms(x)),
    "far_quiet": lambda x: reverb(x, 0.5) * (0.02 / rms(x)),
    "pink_snr10": lambda x: x * (0.1 / rms(x)) + pink(len(x)) * 0.1 / (10**0.5),
    "phone": lambda x: phone(x * (0.1 / rms(x))),
}


def tts(model_dir: Path, kind: str) -> so.OfflineTts:
    if kind == "kokoro":
        cfg = so.OfflineTtsModelConfig(
            kokoro=so.OfflineTtsKokoroModelConfig(
                model=str(model_dir / "model.onnx"),
                voices=str(model_dir / "voices.bin"),
                tokens=str(model_dir / "tokens.txt"),
                data_dir=str(model_dir / "espeak-ng-data"),
                dict_dir=str(model_dir / "dict"),
                lexicon=f"{model_dir}/lexicon-us-en.txt,{model_dir}/lexicon-zh.txt",
            ),
            num_threads=4,
        )
        fsts = ",".join(
            str(model_dir / f) for f in ("date-zh.fst", "number-zh.fst", "phone-zh.fst")
        )
    elif kind == "melo":
        cfg = so.OfflineTtsModelConfig(
            vits=so.OfflineTtsVitsModelConfig(
                model=str(model_dir / "model.onnx"),
                lexicon=str(model_dir / "lexicon.txt"),
                tokens=str(model_dir / "tokens.txt"),
                dict_dir=str(model_dir / "dict"),
            ),
            num_threads=4,
        )
        fsts = ",".join(
            str(model_dir / f) for f in ("date.fst", "number.fst", "phone.fst")
        )
    else:  # aishell3
        cfg = so.OfflineTtsModelConfig(
            vits=so.OfflineTtsVitsModelConfig(
                model=str(model_dir / "vits-aishell3.onnx"),
                lexicon=str(model_dir / "lexicon.txt"),
                tokens=str(model_dir / "tokens.txt"),
            ),
            num_threads=4,
        )
        fsts = ",".join(
            str(model_dir / f) for f in ("date.fst", "number.fst", "phone.fst")
        )
    return so.OfflineTts(
        so.OfflineTtsConfig(model=cfg, rule_fsts=fsts, max_num_sentences=1)
    )


def recognizers(root: Path, prod: Path) -> Dict[str, so.OfflineRecognizer]:
    t = 4
    sv_old = prod / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
    sv_new = root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
    para = root / "sherpa-onnx-paraformer-zh-int8-2025-10-07"
    fire = root / "sherpa-onnx-fire-red-asr-large-zh_en-2025-02-16"
    wh = root / "sherpa-onnx-whisper-turbo"
    return {
        "sensevoice-2024 (current)": so.OfflineRecognizer.from_sense_voice(
            model=str(sv_old / "model.int8.onnx"),
            tokens=str(sv_old / "tokens.txt"),
            use_itn=True,
            num_threads=t,
        ),
        "sensevoice-2025": so.OfflineRecognizer.from_sense_voice(
            model=str(sv_new / "model.int8.onnx"),
            tokens=str(sv_new / "tokens.txt"),
            use_itn=True,
            num_threads=t,
        ),
        "paraformer-zh-2025": so.OfflineRecognizer.from_paraformer(
            paraformer=str(para / "model.int8.onnx"),
            tokens=str(para / "tokens.txt"),
            num_threads=t,
        ),
        "firered-large": so.OfflineRecognizer.from_fire_red_asr(
            encoder=str(fire / "encoder.int8.onnx"),
            decoder=str(fire / "decoder.int8.onnx"),
            tokens=str(fire / "tokens.txt"),
            num_threads=t,
        ),
        "whisper-turbo": so.OfflineRecognizer.from_whisper(
            encoder=str(wh / "turbo-encoder.int8.onnx"),
            decoder=str(wh / "turbo-decoder.int8.onnx"),
            tokens=str(wh / "turbo-tokens.txt"),
            num_threads=t,
        ),
    }


def tokens(text: str) -> List[str]:
    text = text.casefold()
    return re.findall(r"[一-鿿]|[a-z0-9]+", text)


def cer(hyp: str, ref: str) -> float:
    a, b = tokens(hyp), tokens(ref)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] / max(len(b), 1)


def term_hit(hyp: str, term: str) -> bool:
    return "".join(tokens(term)) in "".join(tokens(hyp))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--eval-models",
        type=Path,
        default=Path.home() / ".cache/claude-hub/voice-eval-models",
    )
    parser.add_argument(
        "--prod-models",
        type=Path,
        default=Path.home() / ".cache/claude-hub/voice-models",
    )
    parser.add_argument("--out", type=Path, default=Path("asr-eval"))
    parser.add_argument(
        "--dump-clips", type=Path, help="write the clips to an .npz and stop (for external models)"
    )
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    voices = {
        "kokoro": tts(args.prod_models / "kokoro-multi-lang-v1_0", "kokoro"),
        "melo": tts(args.eval_models / "vits-melo-tts-zh_en", "melo"),
        "aishell3": tts(args.eval_models / "vits-zh-aishell3", "aishell3"),
    }
    clips = []
    for i, (text, terms) in enumerate(ZH + EN):
        english = i >= len(ZH)
        if english:
            picks = [
                ("kokoro", [0, 3, 11, 21][i % 4]),
                ("kokoro", [6, 14, 24, 9][i % 4]),
            ]
        else:
            picks = [
                ("aishell3", (i * 37) % 174),
                ("melo" if i % 2 else "kokoro", [45, 47, 49, 52][i % 4]),
            ]
        for kind, sid in picks:
            audio = voices[kind].generate(
                text, sid=0 if kind == "melo" else sid, speed=1.0 + 0.1 * (i % 3 - 1)
            )
            base = resample(np.asarray(audio.samples, np.float32), audio.sample_rate)
            base = np.concatenate(
                [np.zeros(SR // 4, np.float32), base, np.zeros(SR // 4, np.float32)]
            )
            for cond, fn in CONDITIONS.items():
                clips.append(
                    {
                        "text": text,
                        "terms": terms,
                        "voice": f"{kind}:{sid}",
                        "cond": cond,
                        "lang": "en" if english else "zh",
                        "audio": np.clip(fn(base), -1, 1),
                    }
                )
    print(f"{len(clips)} clips", flush=True)
    if args.dump_clips:
        meta = [{k: v for k, v in c.items() if k != "audio"} for c in clips]
        np.savez_compressed(
            args.dump_clips,
            meta=json.dumps(meta, ensure_ascii=False),
            **{f"a{i}": c["audio"] for i, c in enumerate(clips)},
        )
        print("dumped", args.dump_clips)
        return
    results = {}
    for name, rec in recognizers(args.eval_models, args.prod_models).items():
        rows, audio_s, wall = [], 0.0, 0.0
        for clip in clips:
            stream = rec.create_stream()
            stream.accept_waveform(SR, clip["audio"])
            started = time.perf_counter()
            rec.decode_stream(stream)
            wall += time.perf_counter() - started
            audio_s += len(clip["audio"]) / SR
            hyp = stream.result.text
            rows.append(
                {
                    "cond": clip["cond"],
                    "lang": clip["lang"],
                    "voice": clip["voice"],
                    "ref": clip["text"],
                    "hyp": hyp,
                    "cer": cer(hyp, clip["text"]),
                    "terms": [term_hit(hyp, t) for t in clip["terms"]],
                }
            )
        summary = {"rtf": round(wall / audio_s, 4)}
        for key in ["all", *CONDITIONS, "zh", "en"]:
            subset = [
                r for r in rows if key == "all" or r["cond"] == key or r["lang"] == key
            ]
            hits = [h for r in subset for h in r["terms"]]
            summary[key] = {
                "cer": round(float(np.mean([r["cer"] for r in subset])), 3),
                "terms": round(sum(hits) / len(hits), 3),
            }
        results[name] = summary
        (args.out / f"{re.sub(r'[^a-z0-9]+', '_', name.lower())}.json").write_text(
            json.dumps(rows, ensure_ascii=False, indent=1)
        )
        print(name, json.dumps(summary, ensure_ascii=False), flush=True)
    (args.out / "summary.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2)
    )


if __name__ == "__main__":
    main()
