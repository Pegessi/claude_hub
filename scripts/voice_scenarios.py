"""Acoustic scenario simulation for Chat voice mode.

Drives a real ``VoiceSession`` (Silero VAD, SenseVoice ASR, Kokoro TTS) with a
synthetic microphone in real time. A simulated browser plays the session's PCM,
acknowledges finished frames, and leaks a delayed, reverberant echo of that
playback back into the microphone. User speech, noise and echo are mixed per
scenario. The worker Chat is a fake bridge, so no provider or Hub state is used.

    cd backend && .venv/bin/python ../scripts/voice_scenarios.py [--out DIR] [--only NAME]

Limits: user voices are Kokoro speakers (plus SenseVoice's bundled human
recordings), echo is a linear model of residual echo after AEC, and noises are
synthetic. Passing here does not replace a real device and room.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from claude_hub.services.voice import VoiceSettings
from claude_hub.services.voice.activity import ActivitySnapshot
from claude_hub.services.voice.engine import SherpaSpeechEngine
from claude_hub.services.voice.intent import BargeInClassifier, IntentAction
from claude_hub.services.voice.session import SPOKEN_INPUT_NOTE, VoiceSession

SR = 16_000
TICK = 1_600  # 100 ms microphone frames, as the browser sends them
RNG = np.random.default_rng(7)
AGENT_REPLY = (
    "后端的全部测试已经通过，前端还有两个单元测试失败，原因是快照过期。"
    "我建议先更新快照，再跑一次完整检查，然后再决定要不要合并到主分支。"
)


# ---------------------------------------------------------------- audio tools
def resample(x: np.ndarray, src: int, dst: int = SR) -> np.ndarray:
    if src == dst or len(x) == 0:
        return x.astype(np.float32)
    n = int(len(x) * dst / src)
    return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)) + 1e-12))


def db(gain_db: float) -> float:
    return float(10 ** (gain_db / 20))


def room_ir(rt60: float, sr: int = SR) -> np.ndarray:
    n = int(rt60 * sr)
    t = np.arange(n) / sr
    ir = RNG.standard_normal(n) * np.exp(-6.9 * t / rt60)
    ir[0] = 1.0
    return (ir / np.sqrt(np.sum(ir**2))).astype(np.float32)


def reverb(x: np.ndarray, rt60: float) -> np.ndarray:
    if rt60 <= 0:
        return x
    y = np.convolve(x, room_ir(rt60))[: len(x)]
    return (y * rms(x) / max(rms(y), 1e-9)).astype(np.float32)


def colored_noise(seconds: float, exponent: float) -> np.ndarray:
    n = int(seconds * SR)
    spectrum = np.fft.rfft(RNG.standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1 / SR)
    freqs[0] = freqs[1]
    spectrum /= freqs ** (exponent / 2)
    y = np.fft.irfft(spectrum, n)
    return (y / rms(y)).astype(np.float32)


def fan(seconds: float) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    hum = sum(np.sin(2 * np.pi * f * t) / k for k, f in enumerate((50, 100, 150, 200), 1))
    y = hum + 0.8 * colored_noise(seconds, 2.0)
    return (y / rms(y)).astype(np.float32)


def keyboard(seconds: float, rate: float = 7.0) -> np.ndarray:
    y = np.zeros(int(seconds * SR), np.float32)
    click = RNG.standard_normal(240) * np.exp(-np.arange(240) / 30)
    for start in RNG.uniform(0, seconds - 0.02, int(seconds * rate)):
        i = int(start * SR)
        y[i : i + 240] += click * RNG.uniform(0.5, 1.0)
    return (y / rms(y)).astype(np.float32)


def music(seconds: float) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    y = np.zeros_like(t)
    for beat in range(int(seconds * 2)):
        root = [220, 247, 262, 294][beat % 4]
        mask = (t >= beat / 2) & (t < beat / 2 + 0.5)
        env = np.exp(-(t[mask] - beat / 2) * 4)
        for ratio in (1, 1.25, 1.5, 2):
            y[mask] += np.sin(2 * np.pi * root * ratio * t[mask]) * env
    y += 0.3 * (np.sin(2 * np.pi * 2 * t) > 0.9) * colored_noise(seconds, 0)  # hi-hat
    return (y / rms(y)).astype(np.float32)


def fit(x: np.ndarray, n: int) -> np.ndarray:
    if len(x) >= n:
        return x[:n]
    return np.tile(x, n // max(len(x), 1) + 1)[:n]


# ------------------------------------------------------------ speech sources
class Voices:
    def __init__(self, engine: SherpaSpeechEngine) -> None:
        self.tts = engine._synthesizer()
        self.cache: Dict[tuple, np.ndarray] = {}

    def say(self, text: str, sid: int, speed: float = 1.0) -> np.ndarray:
        key = (text, sid, speed)
        if key not in self.cache:
            audio = self.tts.generate(text, sid=sid, speed=speed)
            self.cache[key] = resample(np.asarray(audio.samples, np.float32), audio.sample_rate)
        return self.cache[key]


def human(lang: str, models: Path) -> np.ndarray:
    path = (
        models / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17" / "test_wavs" / f"{lang}.wav"
    )
    with wave.open(str(path)) as w:
        raw = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
        return resample(raw, w.getframerate())


# ------------------------------------------------------------------- scenario
@dataclass
class Event:
    at: float  # seconds; relative to the agent's first audio when after_playback
    audio: np.ndarray
    gain_db: float = -18.0  # user level relative to full scale
    rt60: float = 0.0
    after_playback: bool = False


@dataclass
class Scenario:
    name: str
    description: str
    duration: float
    expect: Dict[str, Any]
    events: List[Event] = field(default_factory=list)
    noise: Optional[np.ndarray] = None
    noise_db: float = -60.0
    agent_says: Optional[str] = None
    agent_at: float = 0.5
    echo_db: Optional[float] = None  # residual echo level after AEC; None = no echo
    echo_delay: float = 0.08
    echo_rt60: float = 0.35
    muted: bool = False
    reference: Optional[str] = None
    intent_classifier: Optional[BargeInClassifier] = None


class Bridge:
    """Minimal worker Chat: direct deliveries are recorded, nothing else changes."""

    def __init__(self) -> None:
        self.directed: List[str] = []

    async def snapshot(self, tab_id: str) -> ActivitySnapshot:
        return ActivitySnapshot("idle", running=False)

    async def updates(self, tab_id: str, since: int, anchor: str = "") -> Any:
        if False:
            yield ActivitySnapshot("", False)

    async def matches(self, tab_id: str, since: int, anchor: str) -> bool:
        return True

    async def completed_turns(self, tab_id: str, through: int) -> set:
        return set()

    async def events(self, tab_id: str, since: int, anchor: str = "") -> Any:
        return [], since, "", False

    async def relay(self, tab_id: str, text: str, call_id: str) -> Dict[str, Any]:
        raise RuntimeError("companion relay is not part of these scenarios")

    async def direct(self, tab_id: str, text: str, call_id: str) -> Dict[str, Any]:
        # Record what the user said; the worker label is checked by unit tests.
        self.directed.append(text.removeprefix(SPOKEN_INPUT_NOTE))
        return {"message_id": f"m{len(self.directed)}", "state": "queued"}

    async def receipt(self, tab_id: str, message_id: str) -> Dict[str, Any]:
        return {"message_id": message_id, "state": "queued"}

    async def recall(self, tab_id: str, query: str) -> str:
        return ""


class SimulatedBrowser:
    """Plays session PCM on a 16 kHz output timeline and acknowledges finished frames."""

    def __init__(self, total: int) -> None:
        self.output = np.zeros(total + SR * 120, np.float32)
        self.frames: List[tuple[int, int, int]] = []  # (id, start, end)
        self.playhead = 0
        self.position = 0
        self.pending_rate: Optional[int] = None
        self.pending_id: Optional[int] = None
        self.first_audio: Optional[int] = None
        self.received = 0
        self.acked = 0
        self.stopped_at: Optional[int] = None
        self.cut_playback = False
        self.messages: List[Dict[str, Any]] = []

    async def send_json(self, payload: Dict[str, Any]) -> None:
        self.messages.append({**payload, "_t": round(self.position / SR, 2)})
        if payload.get("type") == "audio":
            self.pending_rate, self.pending_id = payload["sample_rate"], payload["id"]
        elif payload.get("type") == "stop_audio":
            self.stop()

    async def send_bytes(self, data: bytes) -> None:
        pcm = np.frombuffer(data, "<i2").astype(np.float32) / 32768
        pcm = resample(pcm, self.pending_rate or 24000)
        start = max(self.position + 320, self.playhead)
        end = start + len(pcm)
        self.output[start:end] += pcm
        self.frames.append((self.pending_id or 0, start, end))
        self.playhead = end
        self.received += 1
        if self.first_audio is None:
            self.first_audio = start

    def stop(self) -> None:
        if self.playing and not self.cut_playback:
            self.cut_playback = True
            self.stopped_at = self.position
        self.output[self.position :] = 0
        self.frames.clear()
        self.playhead = self.position

    @property
    def playing(self) -> bool:
        return self.playhead > self.position


async def run_scenario(sc: Scenario, engine: SherpaSpeechEngine, out: Path) -> Dict[str, Any]:
    total = int(sc.duration * SR)
    browser = SimulatedBrowser(total)
    bridge = Bridge()
    session = VoiceSession(
        "sim",
        engine,
        None,
        bridge,
        browser.send_json,
        browser.send_bytes,
        poll_seconds=3600,
        muted=sc.muted,
        intent_classifier=sc.intent_classifier,
    )
    runner = asyncio.create_task(session.run())
    mic_user = np.zeros(total + SR * 5, np.float32)
    placed: List[Event] = []
    for ev in sc.events:
        if not ev.after_playback:
            i = int(ev.at * SR)
            sig = reverb(ev.audio, ev.rt60) * db(ev.gain_db) / max(rms(ev.audio), 1e-9)
            mic_user[i : i + len(sig)] += sig[: len(mic_user) - i]
        else:
            placed.append(ev)
    noise = fit(sc.noise, total + SR * 5) * db(sc.noise_db) if sc.noise is not None else None
    mic_log = np.zeros(total, np.float32)
    echo_ir = room_ir(sc.echo_rt60) if sc.echo_db is not None else None
    delay = int(sc.echo_delay * SR)
    was_playing = False
    t0 = time.monotonic()
    try:
        while browser.position < total:
            pos = browser.position
            if sc.agent_says and pos <= sc.agent_at * SR < pos + TICK:
                await session._speak(sc.agent_says)
            if browser.first_audio is not None:
                for ev in list(placed):
                    i = browser.first_audio + int(ev.at * SR)
                    browser.user_onset = i
                    sig = reverb(ev.audio, ev.rt60) * db(ev.gain_db) / max(rms(ev.audio), 1e-9)
                    mic_user[i : i + len(sig)] += sig[: max(0, len(mic_user) - i)]
                    placed.remove(ev)
            chunk = mic_user[pos : pos + TICK].copy()
            if noise is not None:
                chunk += noise[pos : pos + TICK]
            if echo_ir is not None:
                lo = max(0, pos - delay - len(echo_ir))
                src = browser.output[lo : pos + TICK - delay] if pos + TICK > delay else None
                if src is not None and len(src):
                    echo = np.convolve(src, echo_ir)[-TICK:] if len(src) >= TICK else np.zeros(TICK)
                    chunk += echo[:TICK] * db(sc.echo_db)
            chunk = np.clip(chunk, -1, 1)
            mic_log[pos : pos + TICK] = chunk[: len(mic_log) - pos]
            await session.accept_audio((chunk * 32767).astype("<i2").tobytes())
            browser.position += TICK
            # Acknowledge frames whose playback has finished, as the browser does.
            for frame in list(browser.frames):
                if frame[2] <= browser.position:
                    browser.frames.remove(frame)
                    browser.acked += 1
                    session.audio_played(frame[0])
            if browser.playing != was_playing:
                was_playing = browser.playing
                await session.set_playback(was_playing)
            # Real time: the session's echo tail window uses the event-loop clock.
            lag = t0 + browser.position / SR - time.monotonic()
            await asyncio.sleep(max(0.0, lag))
        await asyncio.sleep(1.5)  # let trailing recognition finish
    finally:
        session.close()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    write_wav(out / f"{sc.name}.mic.wav", mic_log)
    if browser.received:
        write_wav(out / f"{sc.name}.playback.wav", browser.output[:total])
    return evaluate(sc, browser, bridge)


def write_wav(path: Path, x: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())


def norm(text: str) -> str:
    return re.sub(r"[^\w一-鿿]+", "", text).casefold()


def cer(hyp: str, ref: str) -> float:
    a, b = norm(hyp), norm(ref)
    if not b:
        return 0.0 if not a else 1.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] / len(b)


def evaluate(sc: Scenario, browser: SimulatedBrowser, bridge: Bridge) -> Dict[str, Any]:
    msgs = browser.messages
    kinds = lambda k: [m for m in msgs if m.get("type") == k]  # noqa: E731
    observed: Dict[str, Any] = {
        "delivered": bridge.directed,
        "candidates": [m["text"] for m in kinds("input_candidate")],
        "barge_in": [m.get("action") for m in kinds("barge_in")],
        "stopped": browser.cut_playback,
        "stop_reply": any(m.get("text") == "已停止播报。" for m in kinds("reply")),
        "errors": [m.get("message") for m in kinds("error")],
        "audio_frames": browser.received,
        "acked": browser.acked,
        "vad_onsets": sum(1 for m in kinds("vad") if m.get("speaking")),
    }
    onset = getattr(browser, "user_onset", None)
    if browser.cut_playback and onset is not None and browser.stopped_at is not None:
        # From the start of the user's speech to the moment audio was cut.
        observed["stop_latency_s"] = round((browser.stopped_at - onset) / SR, 2)
    checks: Dict[str, bool] = {}
    e = sc.expect
    if "delivered" in e:
        checks["delivered count"] = len(bridge.directed) == e["delivered"]
    if "max_cer" in e and sc.reference:
        observed["cer"] = round(
            min((cer(t, sc.reference) for t in bridge.directed), default=1.0), 3
        )
        checks[f"CER<={e['max_cer']}"] = observed["cer"] <= e["max_cer"]
    if "candidates" in e:
        checks["candidate shown"] = (len(observed["candidates"]) > 0) == e["candidates"]
    if "barge_in_action" in e:
        checks["barge-in action"] = e["barge_in_action"] in observed["barge_in"]
    if "stopped" in e:
        checks["playback stopped"] = observed["stopped"] == e["stopped"]
    if e.get("complete_playback"):
        checks["playback completed"] = (
            not observed["stopped"] and browser.acked == browser.received > 0
        )
    if "no_errors" in e:
        checks["no errors"] = not observed["errors"]
    return {
        "name": sc.name,
        "description": sc.description,
        "pass": all(checks.values()),
        "checks": checks,
        "observed": observed,
        "known_limitation": e.get("known_limitation", False),
    }


# ----------------------------------------------------------------- catalogue
async def _offline_semantic_classifier(utterance: str, spoken_text: str) -> Optional[IntentAction]:
    """Hermetic semantic classifier double for Stage-2 acoustic scenarios."""
    await asyncio.sleep(0.03)
    if any(k in utterance for k in ("快递", "门口", "师傅", "外卖", "中午吃")):
        return "ignore"
    if any(k in utterance for k in ("前端", "快", "更新", "测试", "后端", "合并", "分支")):
        return "send"
    return "confirm"


def scenarios(voices: Voices, models: Path) -> List[Scenario]:
    cmd_zh = "帮我看一下现在的测试结果，然后把失败的用例修好。"
    cmd_en = "Please run the full test suite and tell me what failed."
    stop = "停一下"
    other = "我觉得前端那个快照应该直接删掉"
    addressed = "助手，先别合并，等我确认。"
    tv_text = "今天的天气预报显示，明天北方大部分地区将迎来降温，请大家注意保暖。"
    u_zh = voices.say(cmd_zh, sid=46)
    u_en = voices.say(cmd_en, sid=3)
    babble = sum(
        fit(voices.say(t, sid=s), SR * 30)
        for t, s in [
            ("我们下午三点开会讨论预算的问题", 47),
            ("你吃饭了吗，楼下那家店还不错", 51),
            ("The quarterly numbers look better than expected", 1),
            ("这个周末要不要一起去爬山", 49),
        ]
    )
    loud_babble = babble / rms(babble)
    long_text = "".join(
        f"第{n}部分，模块重构已完成，接口保持兼容，相关测试全部通过。" for n in range(1, 13)
    )
    sc: List[Scenario] = []
    add = sc.append
    # --- clean and degraded commands while idle --------------------------------
    add(
        Scenario(
            "clean_zh",
            "Clean Mandarin command",
            9,
            {"delivered": 1, "max_cer": 0.1},
            [Event(1.0, u_zh)],
            reference=cmd_zh,
        )
    )
    add(
        Scenario(
            "clean_en",
            "Clean English command",
            8,
            {"delivered": 1, "max_cer": 0.15},
            [Event(1.0, u_en)],
            reference=cmd_en,
        )
    )
    add(
        Scenario(
            "human_zh",
            "Bundled human Mandarin recording",
            10,
            {"delivered": 1},
            [Event(1.0, human("zh", models))],
        )
    )
    add(
        Scenario(
            "human_en",
            "Bundled human English recording",
            10,
            {"delivered": 1},
            [Event(1.0, human("en", models))],
        )
    )
    add(
        Scenario(
            "quiet_far_zh",
            "Quiet, distant speaker (-34 dBFS, RT60 0.6 s)",
            9,
            {"delivered": 1, "max_cer": 0.2, "known_limitation": True},
            [Event(1.0, u_zh, gain_db=-34, rt60=0.6)],
            reference=cmd_zh,
        )
    )
    for name, noise, snr in [
        ("pink_snr15", colored_noise(30, 1.0), 15),
        ("fan_snr10", fan(30), 10),
        ("babble_snr10", loud_babble, 10),
        ("keyboard_snr10", keyboard(30), 10),
        ("pink_snr5", colored_noise(30, 1.0), 5),
    ]:
        add(
            Scenario(
                f"cmd_{name}",
                f"Mandarin command with {name}",
                9,
                {
                    "delivered": 1,
                    "max_cer": 0.25 if snr >= 10 else 0.45,
                    # A competing talker is transcribed too; no speaker separation.
                    "known_limitation": name.startswith("babble"),
                },
                [Event(1.0, u_zh)],
                noise=noise,
                noise_db=-18 - snr,
                reference=cmd_zh,
            )
        )
    # Speech over music is uncertain (lyrics must not become instructions).
    add(
        Scenario(
            "cmd_music_snr10",
            "Command over background music -> Not sent",
            9,
            {"delivered": 0, "candidates": True},
            [Event(1.0, u_zh)],
            noise=music(30),
            noise_db=-28,
        )
    )
    add(
        Scenario(
            "addressed_music_snr10",
            "Addressed command over music -> sent",
            9,
            {"delivered": 1},
            [Event(1.0, voices.say("助手，" + cmd_zh, sid=46))],
            noise=music(30),
            noise_db=-28,
        )
    )
    # --- idle with only background sound: nothing should be sent ---------------
    for name, noise, level in [
        ("white", colored_noise(30, 0.0), -30),
        ("pink", colored_noise(30, 1.0), -28),
        ("fan", fan(30), -26),
        ("keyboard", keyboard(30), -26),
        ("music", music(30), -24),
        ("babble", loud_babble, -30),
    ]:
        add(
            Scenario(
                f"idle_{name}",
                f"Idle with {name} background only",
                10,
                {"delivered": 0, "known_limitation": name == "babble"},
                noise=noise,
                noise_db=level,
            )
        )
    add(
        Scenario(
            "idle_tv_speech",
            "Idle while a TV across the room speaks",
            12,
            {"delivered": 0, "known_limitation": True},
            [Event(1.0, voices.say(tv_text, sid=52), gain_db=-30, rt60=0.7)],
        )
    )
    # --- while the agent is speaking ----------------------------------------
    add(
        Scenario(
            "echo_good_aec",
            "Agent speaks; residual echo -30 dB (good AEC)",
            16,
            {"delivered": 0, "candidates": False, "complete_playback": True},
            agent_says=AGENT_REPLY,
            echo_db=-30,
        )
    )
    add(
        Scenario(
            "echo_weak_aec",
            "Agent speaks; residual echo -14 dB (speakerphone)",
            16,
            {"delivered": 0, "complete_playback": True},
            agent_says=AGENT_REPLY,
            echo_db=-14,
        )
    )
    add(
        Scenario(
            "barge_stop",
            "User says 停一下 2 s into playback (echo -25 dB)",
            14,
            {"delivered": 0, "stopped": True},
            [Event(2.0, voices.say(stop, sid=46), after_playback=True)],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "barge_stop_noisy",
            "停一下 during playback with fan noise",
            14,
            {"delivered": 0, "stopped": True},
            [Event(2.0, voices.say(stop, sid=46), after_playback=True)],
            noise=fan(30),
            noise_db=-34,
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    for i, phrase in enumerate(["停停停", "你先别说了", "好了好了", "OK stop", "打住", "够了"]):
        add(
            Scenario(
                f"barge_variant_{i}",
                f"Stop variant {phrase!r} during playback",
                14,
                # Two-syllable 够了 is at the recognizer's limit (Go咧/够累).
                {"delivered": 0, "stopped": True, "known_limitation": phrase == "够了"},
                [
                    Event(
                        2.0,
                        voices.say(phrase, sid=[46, 51, 47, 3, 49, 52][i]),
                        after_playback=True,
                    )
                ],
                agent_says=AGENT_REPLY,
                echo_db=-25,
            )
        )
    add(
        Scenario(
            "barge_other",
            "Unaddressed remark during playback -> Not sent",
            16,
            {"delivered": 0, "candidates": True, "stopped": False},
            [Event(2.0, voices.say(other, sid=46), after_playback=True)],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "barge_addressed",
            "Addressed command during playback -> sent",
            16,
            {"delivered": 1},
            [Event(2.0, voices.say(addressed, sid=46), after_playback=True)],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "playback_keyboard",
            "Typing on the keyboard during playback",
            16,
            {"delivered": 0, "candidates": False, "complete_playback": True},
            noise=keyboard(30),
            noise_db=-26,
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "playback_tv",
            "TV speech in the room during playback",
            18,
            {"delivered": 0, "stopped": False, "known_limitation": True},
            [
                Event(
                    1.5,
                    voices.say(tv_text, sid=52),
                    gain_db=-30,
                    rt60=0.7,
                    after_playback=True,
                )
            ],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "long_playback",
            "Long ~70 s answer with echo plays to the end",
            105,
            {"delivered": 0, "complete_playback": True, "no_errors": True},
            agent_says=long_text,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "muted",
            "User speaks while muted",
            8,
            {"delivered": 0},
            [Event(1.0, u_zh)],
            muted=True,
        )
    )
    # --- two-stage barge-in intent & background noise rejection -------------
    add(
        Scenario(
            "barge_task_direct",
            "Task-directed command during playback -> active interrupt & send",
            16,
            {
                "delivered": 1,
                "stopped": True,
                "candidates": False,
                "barge_in_action": "send",
            },
            [Event(2.0, u_zh, after_playback=True)],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "barge_stop_redirect",
            "Stop + instruction compound during playback -> active send",
            16,
            {
                "delivered": 1,
                "stopped": True,
                "candidates": False,
                "barge_in_action": "send",
            },
            [
                Event(
                    2.0,
                    voices.say("停一下，先帮我看一下报错日志。", sid=46),
                    after_playback=True,
                )
            ],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "barge_correction",
            "Correction barge-in during playback -> active send",
            16,
            {
                "delivered": 1,
                "stopped": True,
                "candidates": False,
                "barge_in_action": "send",
            },
            [
                Event(
                    2.0,
                    voices.say("不对，应该先修后端接口再跑测试。", sid=46),
                    after_playback=True,
                )
            ],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "barge_stop_polite",
            "Polite stop phrase 行了别说了 during playback -> stop only",
            14,
            {"delivered": 0, "stopped": True, "barge_in_action": "stop"},
            [Event(2.0, voices.say("行了别说了", sid=47), after_playback=True)],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "barge_backchannel",
            "Listener backchannel 啊 during playback -> ignored",
            16,
            {"delivered": 0, "candidates": False, "complete_playback": True},
            [Event(2.0, voices.say("啊。", sid=46), after_playback=True)],
            agent_says=AGENT_REPLY,
            echo_db=-30,
        )
    )
    add(
        Scenario(
            "barge_hallucination",
            "ASR hallucination 谢谢观看 during playback -> ignored",
            16,
            {"delivered": 0, "candidates": False, "complete_playback": True},
            [Event(2.0, voices.say("谢谢观看", sid=51), after_playback=True)],
            agent_says=AGENT_REPLY,
            echo_db=-25,
        )
    )
    add(
        Scenario(
            "barge_sidetalk_ignore",
            "Room side-talk during playback -> Stage 2 ignores without popup",
            16,
            {
                "delivered": 0,
                "candidates": False,
                "complete_playback": True,
                "barge_in_action": "ignore",
            },
            [
                Event(
                    2.0,
                    voices.say("快递放门口就行，谢谢师傅。", sid=51),
                    after_playback=True,
                )
            ],
            agent_says=AGENT_REPLY,
            echo_db=-25,
            intent_classifier=_offline_semantic_classifier,
        )
    )
    add(
        Scenario(
            "barge_followup_send",
            "Unaddressed follow-up during playback -> Stage 2 interrupts & sends",
            16,
            {
                "delivered": 1,
                "stopped": True,
                "candidates": False,
                "barge_in_action": "send",
            },
            [
                Event(
                    2.0,
                    voices.say("那前端的快照现在更新完了吗？", sid=46),
                    after_playback=True,
                )
            ],
            agent_says=AGENT_REPLY,
            echo_db=-25,
            intent_classifier=_offline_semantic_classifier,
        )
    )
    add(
        Scenario(
            "barge_distant_attenuated",
            "Distant room voice after loud foreground command -> attenuated",
            22,
            {"delivered": 1, "stopped": False, "complete_playback": True},
            [
                Event(0.6, u_zh, gain_db=-16.0),
                Event(
                    2.0,
                    voices.say(stop, sid=52),
                    gain_db=-36.0,
                    rt60=0.6,
                    after_playback=True,
                ),
            ],
            agent_says=AGENT_REPLY,
            agent_at=6.5,
            echo_db=-32,
        )
    )
    return sc


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path("voice-scenarios"))
    parser.add_argument("--only", default="")
    parser.add_argument("--seed", type=int, default=7, help="noise and reverb randomness")
    args = parser.parse_args()
    global RNG
    RNG = np.random.default_rng(args.seed)
    args.out.mkdir(parents=True, exist_ok=True)
    settings = VoiceSettings(_env_file=None)
    engine = SherpaSpeechEngine(settings)
    status = engine.status()
    if not status.available:
        sys.exit(f"voice engine unavailable: {status.reason}")
    engine.warm_up()
    catalogue = scenarios(Voices(engine), settings.model_path())
    results = []
    for sc in catalogue:
        if args.only and not re.search(args.only, sc.name):
            continue
        result = await run_scenario(sc, engine, args.out)
        results.append(result)
        flag = "PASS" if result["pass"] else ("KNOWN" if result["known_limitation"] else "FAIL")
        obs = result["observed"]
        print(
            f"{flag:5} {sc.name:22} delivered={obs['delivered']} cand={obs['candidates']} "
            f"stop={obs['stopped']} frames={obs['acked']}/{obs['audio_frames']}"
            + (f" cer={obs['cer']}" if "cer" in obs else "")
            + (f" stop_latency={obs['stop_latency_s']}s" if "stop_latency_s" in obs else "")
            + (f" errors={obs['errors']}" if obs["errors"] else ""),
            flush=True,
        )
    (args.out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    failed = [r for r in results if not r["pass"] and not r["known_limitation"]]
    print(
        f"\n{len(results) - len(failed)}/{len(results)} pass or known limitation; "
        f"{len(failed)} unexpected failures"
    )


if __name__ == "__main__":
    asyncio.run(main())
