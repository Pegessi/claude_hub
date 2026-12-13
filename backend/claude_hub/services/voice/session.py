"""An on-demand voice/text connection; durable conversations live outside it."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
import re
import threading
import uuid
from collections import OrderedDict
from functools import partial
from typing import Any, Callable, Dict, Iterator, Optional, Sequence, Union

from .activity import ActivitySnapshot
from .companion import VoiceCompanion
from .engine import Speech, SpeechEngine, SpeechSegmenter
from .inference import speech_inference
from .intent import (
    BargeInClassifier,
    IntentAction,
    decide_utterance,
    is_incomplete_utterance,
    join_spoken_clauses,
)
from .session_worker import (
    RELAY_FAILED_EN,
    RELAY_FAILED_ZH,
    SPOKEN_INPUT_NOTE,
    ChatBridge,
    SendBytes,
    SendJson,
    _AcceptedInput,
    _DirectTurnState,
    _Input,
    _merge_utterance_samples,
    _Notice,
    _segment_acoustics,
    _SessionWorkerWatcherMixin,
    _Speech,
    _speech_chunks,
    _Typed,
    _Utterance,
)
from .speech_text import speakable
from .wake import (
    DEFAULT_FOLLOW_UP_WINDOW_SECONDS,
    DEFAULT_WAKE_WINDOW_SECONDS,
    DEFAULT_WAKE_WORDS,
    WakeState,
    WakeWordPolicy,
    _SessionWakeWordMixin,
    match_wake_utterance,
)

logger = logging.getLogger(__name__)
MAX_PENDING_INPUTS = 4
MAX_PENDING_UTTERANCES = 24
COALESCE_UTTERANCE_SAMPLES = 16_000 * 20
OVERFLOW_UTTERANCE_SAMPLES = 16_000 * 40
MAX_UNPLAYED_AUDIO_FRAMES = 4
AUDIO_PLAYBACK_TIMEOUT = 30.0
_CJK = re.compile(r"[\u4e00-\u9fff]")
FILLER_ZH = "嗯，我看一下。"
FILLER_EN = "Okay, let me check."


class VoiceSession(_SessionWorkerWatcherMixin, _SessionWakeWordMixin):
    def __init__(
        self,
        tab_id: str,
        engine: SpeechEngine,
        companion: Optional[VoiceCompanion],
        bridge: ChatBridge,
        send_json: SendJson,
        send_bytes: SendBytes,
        *,
        announce_turns: bool = True,
        poll_seconds: float = 3.0,
        filler_delay: float = 1.2,
        audio_available: bool = True,
        muted: bool = False,
        audio_output: bool = True,
        initial_cursor: Optional[int] = None,
        initial_anchor: str = "",
        completed_turns: Optional[set[str]] = None,
        intent_classifier: Optional[BargeInClassifier] = None,
        turn_hold_seconds: float = 0.0,
        turn_incomplete_hold_seconds: float = 0.0,
        early_barge_in_seconds: float = 0.0,
        coalesce_utterances: bool = False,
        wake_policy: Optional[WakeWordPolicy] = None,
        wake_word_enabled: bool = False,
        wake_words: Optional[Union[str, Sequence[str]]] = None,
        wake_window_seconds: float = DEFAULT_WAKE_WINDOW_SECONDS,
        follow_up_window_seconds: float = DEFAULT_FOLLOW_UP_WINDOW_SECONDS,
    ) -> None:
        self.tab_id = tab_id
        self._initial_cursor = initial_cursor
        self._initial_anchor = initial_anchor
        self._completed_turns = set(completed_turns or ())
        self._seen_turns = self._completed_turns
        self.intent_classifier = intent_classifier
        self.turn_hold_seconds = max(0.0, float(turn_hold_seconds))
        self.turn_incomplete_hold_seconds = max(
            self.turn_hold_seconds, float(turn_incomplete_hold_seconds)
        )
        self.early_barge_in_seconds = max(0.0, float(early_barge_in_seconds))
        self.coalesce_utterances = coalesce_utterances
        self._wake_policy: WakeWordPolicy = (
            wake_policy
            if wake_policy is not None
            else WakeWordPolicy(
                enabled=wake_word_enabled,
                wake_words=wake_words if wake_words is not None else DEFAULT_WAKE_WORDS,  # type: ignore[arg-type]
                wake_window_seconds=wake_window_seconds,
                follow_up_window_seconds=follow_up_window_seconds,
            )
        )
        self._wake_state: WakeState = "standby" if self._wake_policy.enabled else "off"
        self._wake_timer_task: Optional[asyncio.Task[None]] = None
        self._wake_timer_seq = 0
        self._woken_turn_active = False
        self._ptt_bypass_active = False
        self._capture_bypass_wake = False
        self._synthesizing_speech = False
        self._awaiting_direct_reply = False
        self.engine = engine
        self.companion = companion
        self.bridge = bridge
        self._send_json = send_json
        self._send_bytes = send_bytes
        self.announce_turns = announce_turns
        self.poll_seconds = poll_seconds
        self.filler_delay = filler_delay
        self.voice: Optional[str] = None
        self.prefer_cpu = False
        self.speed: Optional[float] = None
        self._input_spoken = False
        self._engine_parameters: dict[Callable[..., Any], inspect.Signature] = {}
        self.audio_available = audio_available
        self.muted = muted
        self.audio_output = audio_output
        self.segmenter: Optional[SpeechSegmenter] = None
        self.inputs: asyncio.Queue[_Input] = asyncio.Queue(maxsize=MAX_PENDING_INPUTS)
        self._utterances: asyncio.Queue[_Utterance] = asyncio.Queue(maxsize=MAX_PENDING_UTTERANCES)
        self._speech: asyncio.Queue[_Speech] = asyncio.Queue(maxsize=32)
        self._speech_queued = asyncio.Event()
        self._audio_slots = asyncio.Semaphore(MAX_UNPLAYED_AUDIO_FRAMES)
        self._unplayed_audio: set[int] = set()
        self._unplayed_progress_at = 0.0
        self._audio_text: dict[int, str] = {}
        self._last_played_text = ""
        self._last_played_at = 0.0
        self._audio_drained = asyncio.Event()
        self._audio_drained.set()
        self._audio_id = 0
        self._reply: Optional[asyncio.Task[None]] = None
        self._send_lock = asyncio.Lock()
        self._user_speaking = False
        self._capture_overlapping = False
        self._capture_spoken_text = ""
        self._capture_generation: Optional[int] = None
        self._capture_rms: float = 0.0
        self._foreground_rms: float = 0.0
        self._input_generation = 0
        self._spoken_text = ""
        self._playing = False
        self._state: Optional[str] = None
        self._closed = False
        self._speech_epoch = 0
        self._suppressed_reply = False
        self._reply_id = ""
        self._input_id = ""
        self._seen_inputs: OrderedDict[str, _AcceptedInput] = OrderedDict()
        self._notice_queued = False
        self._deliveries: dict[str, dict[str, Any]] = {}
        self._direct_turn: Optional[_DirectTurnState] = None
        self._pending_spoken_parts: list[str] = []
        self._pending_spoken_generation: Optional[int] = None
        self._pending_commit_task: Optional[asyncio.Task[None]] = None
        self._flush_spoken_immediately = False
        self._recognizing_audio = False
        self._overlap_probe_chunks: list[Any] = []
        self._overlap_probe_samples = 0
        self._early_barge_probed = False
        self._early_barge_task: Optional[asyncio.Task[None]] = None
        # Streaming keyword spotter for standby wake detection (optional).
        self._wake_spotter: Any = None
        self._wake_spotter_words: tuple[str, ...] = ()
        self._wake_spotter_checked = False
        self._wake_spotter_retry_at = 0.0
        self._wake_keyword_pending = False
        self._wake_keyword_at = 0.0
        self._wake_keyword_at_sample = 0
        self._wake_audio_samples = 0
        self._wake_speech_active = False
        self._wake_speech_offset = 0
        self._wake_heard_at = 0.0
        self._wake_heard_skipped = 0

    def _clear_pending_spoken(self) -> None:
        self._pending_spoken_parts.clear()
        self._pending_spoken_generation = None
        self._flush_spoken_immediately = False
        if self._pending_commit_task is not None and not self._pending_commit_task.done():
            self._pending_commit_task.cancel()
        self._pending_commit_task = None

    def _cancel_early_barge_probe(self) -> None:
        self._overlap_probe_chunks.clear()
        self._overlap_probe_samples = 0
        self._early_barge_probed = False
        if self._early_barge_task is not None and not self._early_barge_task.done():
            self._early_barge_task.cancel()
        self._early_barge_task = None

    async def send(
        self,
        payload: Dict[str, Any],
        audio: Optional[bytes] = None,
        *,
        input_generation: Optional[int] = None,
    ) -> None:
        if self._closed:
            return
        async with self._send_lock:
            if input_generation is not None and input_generation != self._input_generation:
                return
            await self._send_json(payload)
            if audio is not None:
                await self._send_bytes(audio)

    async def state(self, value: str) -> None:
        if value != self._state:
            self._state = value
            await self.send({"type": "state", "state": value})

    async def set_muted(self, muted: bool, *, cancel: bool = True) -> None:
        if muted and not self.muted and cancel:
            self._input_generation += 1
            self._clear_pending_spoken()
        self.muted = muted
        if muted:
            self.segmenter = None
            self._user_speaking = False
            self._capture_overlapping = False
            self._capture_spoken_text = ""
            self._capture_generation = None
            self._capture_rms = 0.0
            self._ptt_bypass_active = False
            self._capture_bypass_wake = False
            self._cancel_early_barge_probe()
            self._reset_wake_keyword_state()
            await self.send({"type": "vad", "speaking": False})
            if (
                self._wake_policy.enabled
                and self._wake_state != "standby"
                and not self._has_pending_assistant_output()
                and (
                    cancel or (not self._has_pending_user_speech() and not self._woken_turn_active)
                )
            ):
                await self._enter_standby(reason="muted")
            if (
                cancel
                and self._state == "transcribing"
                and not self._playing
                and self._reply is None
            ):
                await self.state("listening")

    def set_voice(self, voice: Optional[str]) -> None:
        """Select a cloned voice for later sentences; None keeps the default voice."""
        self.voice = voice if voice and voice != "default" else None

    def _engine_kwargs(self, operation: Callable[..., Any], **options: Any) -> Dict[str, Any]:
        """Keep optional engine controls compatible with minimal speech engines."""
        if operation not in self._engine_parameters:
            self._engine_parameters[operation] = inspect.signature(operation)
        parameters = self._engine_parameters[operation].parameters
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        return {
            name: value
            for name, value in options.items()
            if accepts_kwargs
            or (name in parameters and parameters[name].kind != inspect.Parameter.POSITIONAL_ONLY)
        }

    def _transcribe(self, samples: Any, *, overlapping: bool = False) -> str:
        return self.engine.transcribe(
            samples,
            **self._engine_kwargs(
                self.engine.transcribe, prefer_cpu=self.prefer_cpu, overlapping=overlapping
            ),
        )

    def _synthesize(self, text: str) -> Speech:
        return self.engine.synthesize(
            text,
            **self._engine_kwargs(
                self.engine.synthesize,
                prefer_cpu=self.prefer_cpu,
                voice=self.voice,
                speed=self.speed,
            ),
        )

    def _has_stream_tts(self) -> bool:
        stream_fn = getattr(self.engine, "synthesize_stream", None)
        if not callable(stream_fn):
            return False
        probe = getattr(self.engine, "can_stream_tts", None)
        if callable(probe):
            return bool(
                probe(
                    **self._engine_kwargs(
                        probe,
                        prefer_cpu=self.prefer_cpu,
                        voice=self.voice,
                    )
                )
            )
        return True

    def _synthesize_stream(
        self, text: str, *, should_abort: Optional[Callable[[], bool]] = None
    ) -> Iterator[Speech]:
        stream_fn = getattr(self.engine, "synthesize_stream")
        extra: Dict[str, Any] = {
            "prefer_cpu": self.prefer_cpu,
            "voice": self.voice,
            "speed": self.speed,
        }
        if should_abort is not None:
            extra["should_abort"] = should_abort
        result: Iterator[Speech] = stream_fn(
            text,
            **self._engine_kwargs(stream_fn, **extra),
        )
        return result

    async def set_backend_preference(self, mode: str) -> None:
        self.prefer_cpu = mode == "cpu"
        backends = getattr(self.engine, "backends", None)
        selected = (
            await asyncio.to_thread(backends)
            if not self.prefer_cpu and callable(backends)
            else {"asr": "cpu", "tts": "cpu"}
        )
        await self.send({"type": "backends", "backends": selected})

    def set_speed(self, speed: float) -> None:
        if math.isfinite(speed):
            self.speed = max(0.7, min(1.8, speed))

    async def set_audio_output(self, enabled: bool) -> None:
        self.audio_output = enabled and self.audio_available
        if not self.audio_output:
            await self.interrupt()

    async def set_playback(self, playing: bool) -> None:
        self._playing = playing
        if playing:
            if self._wake_policy.enabled and self._woken_turn_active:
                self._cancel_wake_timer()
        elif self._reply is None:
            await self.state("listening")
            if (
                self._wake_policy.enabled
                and self._woken_turn_active
                and not self._has_pending_assistant_output()
            ):
                await self._enter_follow_up(reason="playback_finished")

    def audio_played(self, audio_id: int) -> None:
        if audio_id in self._unplayed_audio:
            self._unplayed_audio.remove(audio_id)
            now = asyncio.get_running_loop().time()
            self._last_played_text = self._audio_text.pop(audio_id, "")
            self._last_played_at = now
            self._unplayed_progress_at = now if self._unplayed_audio else 0.0
            self._audio_slots.release()
            if not self._unplayed_audio:
                self._audio_drained.set()
                if (
                    self._wake_policy.enabled
                    and self._woken_turn_active
                    and not self._has_pending_assistant_output()
                    and self._wake_state == "follow_up"
                ):
                    self._schedule_wake_expiry(
                        self._wake_policy.follow_up_window_seconds,
                        expected_state="follow_up",
                    )

    async def accept_audio(self, frame: bytes) -> None:
        if self.muted or not self.audio_available or len(frame) < 2:
            return
        import numpy as np

        if self.segmenter is None:
            self.segmenter = self.engine.segmenter()
        samples = np.frombuffer(frame[: len(frame) - len(frame) % 2], dtype="<i2")
        float_samples = samples.astype(np.float32) / 32768.0
        await self._accept_wake_keywords(float_samples)
        segments = self.segmenter.accept(float_samples)
        speaking = self.segmenter.speaking
        if (speaking or segments) and len(float_samples):
            frame_rms = float(np.sqrt(np.mean(np.square(float_samples))))
            if frame_rms > self._capture_rms:
                self._capture_rms = frame_rms
        if (speaking or segments) and self._ptt_bypass_active:
            self._capture_bypass_wake = True
        if (speaking or segments) and self._capture_generation is None:
            self._capture_generation = self._input_generation
        recent_playback = (
            self._last_played_text
            and asyncio.get_running_loop().time() - self._last_played_at < 1.0
        )
        if (speaking or segments) and (self._playing or self._unplayed_audio or recent_playback):
            self._capture_overlapping = True
            for text in [self._last_played_text, *self._audio_text.values()]:
                if text and text not in self._capture_spoken_text:
                    self._capture_spoken_text = (self._capture_spoken_text + "\n" + text)[-8000:]
        if (
            speaking
            and len(float_samples)
            and self.early_barge_in_seconds > 0.0
            and not self._early_barge_probed
            and (self._playing or self._unplayed_audio)
        ):
            self._overlap_probe_chunks.append(float_samples)
            self._overlap_probe_samples += len(float_samples)
            if self._overlap_probe_samples >= int(self.early_barge_in_seconds * 16000):
                self._early_barge_probed = True
                attenuated = (
                    self._foreground_rms >= 0.04
                    and self._capture_rms > 0
                    and self._capture_rms < self._foreground_rms * 0.25
                )
                if not attenuated:
                    probe_samples = np.concatenate(self._overlap_probe_chunks)
                    probe_gen = (
                        self._capture_generation
                        if self._capture_generation is not None
                        else self._input_generation
                    )
                    self._early_barge_task = asyncio.create_task(
                        self._run_early_barge_probe(
                            probe_samples,
                            probe_gen,
                            self._capture_spoken_text,
                            self._capture_rms if self._capture_rms > 0 else None,
                        )
                    )
                self._overlap_probe_chunks.clear()
        if speaking and not self._user_speaking:
            self._user_speaking = True
            await self.send({"type": "vad", "speaking": True})
        await self._enqueue_segments(
            segments, bypass_wake=self._capture_bypass_wake or self._ptt_bypass_active
        )
        if not speaking:
            if self._user_speaking:
                self._user_speaking = False
                await self.send({"type": "vad", "speaking": False})
            self._reset_capture()

    def _reset_capture(self) -> None:
        self._capture_overlapping = False
        self._capture_spoken_text = ""
        self._capture_generation = None
        self._capture_rms = 0.0
        self._capture_bypass_wake = self._ptt_bypass_active
        self._overlap_probe_chunks.clear()
        self._overlap_probe_samples = 0
        self._early_barge_probed = False

    async def _run_early_barge_probe(
        self,
        probe_samples: Any,
        generation: int,
        spoken_snapshot: str,
        capture_rms: Optional[float],
    ) -> None:
        """Non-destructively inspect the ~0.9s prefix of sustained overlapping speech."""
        try:
            if self._closed or generation != self._input_generation:
                return
            if not (self._playing or self._unplayed_audio):
                return
            text = await speech_inference(
                "asr", lambda: self._transcribe(probe_samples, overlapping=True)
            )
            if self._closed or generation != self._input_generation:
                return
            if not (self._playing or self._unplayed_audio):
                return
            speech_rms, duration_seconds = _segment_acoustics(probe_samples, capture_rms)
            spoken_context = self._recent_spoken_text(spoken_snapshot)
            decision = decide_utterance(
                text,
                overlapping=True,
                spoken_text=spoken_context,
                speech_rms=speech_rms,
                duration_seconds=duration_seconds,
            )
            if decision.action == "ignore":
                return
            if (
                self._wake_policy.enabled
                and self._wake_state == "standby"
                and not self._ptt_bypass_active
                and not self._capture_bypass_wake
            ):
                wake_match = match_wake_utterance(
                    decision.text or str(text), self._wake_policy.wake_words
                )
                if not wake_match.matched:
                    return
                if (
                    not self._closed
                    and generation == self._input_generation
                    and (self._playing or self._unplayed_audio)
                ):
                    await self.interrupt(invalidate_input=False, input_generation=generation)
                return
            action: IntentAction = decision.action
            if (
                action == "confirm"
                and self.intent_classifier is not None
                and len(decision.text.strip()) >= 4
            ):
                with contextlib.suppress(Exception):
                    classified = await self.intent_classifier(decision.text, spoken_context)
                    if classified in ("send", "stop", "ignore", "confirm"):
                        action = classified
            if (
                action in ("send", "stop")
                and not self._closed
                and generation == self._input_generation
                and (self._playing or self._unplayed_audio)
            ):
                await self.interrupt(invalidate_input=False, input_generation=generation)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Early barge-in probe failed", exc_info=True)

    def _recent_spoken_text(self, captured: str = "") -> str:
        combined = captured
        for text in [self._last_played_text, *self._audio_text.values()]:
            if text and text not in combined:
                combined = (combined + "\n" + text)[-8000:]
        return combined

    async def _enqueue_segments(self, segments: list[Any], *, bypass_wake: bool = False) -> None:
        gen = (
            self._capture_generation
            if self._capture_generation is not None
            else self._input_generation
        )
        rms = self._capture_rms if self._capture_rms > 0 else None
        for segment in segments:
            if self._utterances.full():
                backing = getattr(self._utterances, "_queue", None)
                if backing:
                    tail: _Utterance = backing[-1]
                    if tail.generation == gen and tail.overlapping == self._capture_overlapping:
                        merged_samples = _merge_utterance_samples(
                            tail.samples, segment, max_samples=OVERFLOW_UTTERANCE_SAMPLES
                        )
                        if merged_samples is not None:
                            merged_rms = (
                                max(r for r in (tail.capture_rms, rms) if r is not None)
                                if (tail.capture_rms is not None or rms is not None)
                                else None
                            )
                            backing[-1] = _Utterance(
                                merged_samples,
                                tail.overlapping,
                                tail.spoken_text or self._capture_spoken_text,
                                gen,
                                merged_rms,
                                tail.bypass_wake or bypass_wake,
                            )
                            continue
                await self.send(
                    {"type": "error", "message": "Speech recognition is busy; please retry"}
                )
                break
            self._utterances.put_nowait(
                _Utterance(
                    segment,
                    self._capture_overlapping,
                    self._capture_spoken_text,
                    gen,
                    rms,
                    bypass_wake,
                )
            )

    async def flush_audio(self, *, bypass_wake: bool = False) -> None:
        effective_bypass = bool(bypass_wake or self._ptt_bypass_active or self._capture_bypass_wake)
        self._ptt_bypass_active = False
        self._capture_bypass_wake = False
        if effective_bypass:
            backing = getattr(self._utterances, "_queue", None)
            if backing:
                for queued in backing:
                    if getattr(queued, "generation", None) == self._input_generation:
                        queued.bypass_wake = True
        if self.muted or not self.audio_available:
            return
        segments = self.segmenter.flush() if self.segmenter is not None else []
        if segments or not self._utterances.empty() or self._recognizing_audio:
            self._flush_spoken_immediately = True
        await self._enqueue_segments(segments, bypass_wake=effective_bypass)
        self._user_speaking = self.segmenter.speaking if self.segmenter is not None else False
        if not self._user_speaking:
            self._reset_capture()
            await self.send({"type": "vad", "speaking": False})
        if (
            not segments
            and self._utterances.empty()
            and not self._recognizing_audio
            and self._pending_spoken_parts
        ):
            gen = (
                self._pending_spoken_generation
                if self._pending_spoken_generation is not None
                else self._input_generation
            )
            merged = join_spoken_clauses(self._pending_spoken_parts)
            self._clear_pending_spoken()
            if merged:
                await self.accept_text(merged, input_generation=gen, spoken=True)

    async def accept_text(
        self,
        text: str,
        call_id: Optional[str] = None,
        *,
        input_generation: Optional[int] = None,
        spoken: bool = False,
    ) -> None:
        if input_generation is not None and input_generation != self._input_generation:
            return
        text = text.strip()
        if not text:
            return
        if len(text) > 4000:
            await self.send(
                {
                    "type": "error",
                    "message": "Messages are limited to 4000 characters",
                    "call_id": call_id,
                }
            )
            return
        identity = call_id or str(uuid.uuid4())
        if not identity or len(identity) > 128:
            await self.send(
                {"type": "error", "message": "Invalid voice message ID", "call_id": call_id}
            )
            return
        previous = self._seen_inputs.get(identity)
        if previous is not None:
            if previous.text != text:
                await self.send(
                    {
                        "type": "error",
                        "message": "Message ID already identifies different text",
                        "call_id": identity,
                    }
                )
            else:
                await self.send(previous.response)
            return
        await self.interrupt(
            invalidate_input=input_generation is None, input_generation=input_generation
        )
        if input_generation is not None and input_generation != self._input_generation:
            return
        if await self._enqueue(_Typed(text, identity, spoken)):
            if self._wake_policy.enabled:
                self._woken_turn_active = True
                self._cancel_wake_timer()
                if self._wake_state != "awake":
                    self._wake_state = "awake"
                    await self.send(self.wake_state_payload(reason="turn_accepted"))
            self._seen_inputs[identity] = _AcceptedInput(
                text, {"type": "transcript", "role": "user", "text": text, "call_id": identity}
            )
            if len(self._seen_inputs) > 256:
                self._seen_inputs.popitem(last=False)

    async def _enqueue(self, item: _Input) -> bool:
        if self.inputs.full():
            if not isinstance(item, _Notice):
                await self.send(
                    {
                        "type": "error",
                        "message": "Voice input queue is full; please retry",
                        **({"call_id": item.call_id} if isinstance(item, _Typed) else {}),
                    }
                )
            return False
        self.inputs.put_nowait(item)
        return True

    async def interrupt(
        self, *, invalidate_input: bool = True, input_generation: Optional[int] = None
    ) -> None:
        """Stop speech immediately; do not cancel an instruction or a working agent."""
        if input_generation is not None and input_generation != self._input_generation:
            return
        if invalidate_input:
            self._input_generation += 1
            self._clear_pending_spoken()
            self._cancel_early_barge_probe()
        async with self._send_lock:
            if self._closed or (
                input_generation is not None and input_generation != self._input_generation
            ):
                return
            self._speech_epoch += 1
            self._suppressed_reply = self._reply is not None
            if invalidate_input:
                self._awaiting_direct_reply = False
            if self._direct_turn is not None:
                self._direct_turn.interrupted = True
            while not self._speech.empty():
                self._speech.get_nowait()
            self._speech_queued.clear()
            for audio_id in list(self._unplayed_audio):
                self.audio_played(audio_id)
            self._unplayed_progress_at = 0.0
            self._last_played_text = ""
            self._last_played_at = 0.0
            self._playing = False
            await self._send_json({"type": "stop_audio"})

    async def run(self) -> None:
        watcher = asyncio.create_task(self._watch_worker())
        speaker = asyncio.create_task(self._speak_pending())
        recognizer = asyncio.create_task(self._recognize_pending())
        try:
            while True:
                item = await self.inputs.get()
                if isinstance(item, _Notice):
                    self._notice_queued = False
                    if self._user_speaking or self._pending_spoken_parts or not self.inputs.empty():
                        continue
                self._suppressed_reply = False
                reply = self._reply = asyncio.create_task(self._handle(item))
                try:
                    await reply
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Voice turn failed: %s", type(exc).__name__)
                    self._seen_inputs.pop(self._input_id, None)
                    await self.send(
                        {"type": "error", "message": str(exc)[:300], "call_id": self._input_id}
                    )
                finally:
                    self._reply = None
                if not self._closed:
                    await self.state("listening")
                    if (
                        isinstance(item, _Typed)
                        and self._wake_policy.enabled
                        and self._woken_turn_active
                        and not self._has_pending_assistant_output()
                    ):
                        await self._enter_follow_up(reason="reply_finished")
        finally:
            self._cancel_wake_timer()
            self._clear_pending_spoken()
            self._cancel_early_barge_probe()
            for task in (watcher, speaker, recognizer):
                task.cancel()
            await asyncio.gather(watcher, speaker, recognizer, return_exceptions=True)
            if self.companion is not None:
                await self.companion.aclose()

    def _coalesce_queued_utterance(self, item: _Utterance) -> _Utterance:
        if not self.coalesce_utterances or item.overlapping:
            return item
        backing = getattr(self._utterances, "_queue", None)
        while backing:
            nxt: _Utterance = backing[0]
            if nxt.generation != item.generation or nxt.overlapping:
                break
            merged_samples = _merge_utterance_samples(
                item.samples, nxt.samples, max_samples=COALESCE_UTTERANCE_SAMPLES
            )
            if merged_samples is None:
                break
            self._utterances.get_nowait()
            merged_rms = (
                max(r for r in (item.capture_rms, nxt.capture_rms) if r is not None)
                if (item.capture_rms is not None or nxt.capture_rms is not None)
                else None
            )
            item = _Utterance(
                merged_samples,
                False,
                item.spoken_text or nxt.spoken_text,
                item.generation,
                merged_rms,
                item.bypass_wake or nxt.bypass_wake,
            )
        return item

    async def _recognize_pending(self) -> None:
        while not self._closed:
            item = await self._utterances.get()
            if item.generation != self._input_generation:
                continue
            item = self._coalesce_queued_utterance(item)
            self._recognizing_audio = True
            try:
                await self._handle_audio(item)
            finally:
                self._recognizing_audio = False

    async def _handle_audio(self, item: _Utterance) -> None:
        try:
            if not self._playing and self._reply is None:
                await self.state("transcribing")
            text = await speech_inference(
                "asr", lambda: self._transcribe(item.samples, overlapping=item.overlapping)
            )
            if self._closed:
                return
            if item.generation != self._input_generation:
                if not self._playing and self._reply is None:
                    await self.state("listening")
                return
            music_background = bool(getattr(text, "background", False))
            speech_rms, duration_seconds = _segment_acoustics(item.samples, item.capture_rms)
            attenuated_background = (
                item.overlapping
                and speech_rms is not None
                and self._foreground_rms >= 0.04
                and speech_rms < self._foreground_rms * 0.25
            )
            spoken_context = (
                self._recent_spoken_text(item.spoken_text) if item.overlapping else item.spoken_text
            )
            decision = decide_utterance(
                text,
                overlapping=item.overlapping or music_background,
                spoken_text=spoken_context,
                background=attenuated_background,
                speech_rms=speech_rms,
                duration_seconds=duration_seconds,
            )
            action: IntentAction = decision.action
            reason = decision.reason
            utterance_text = decision.text or str(text).strip()
            if music_background and not item.overlapping and action == "stop":
                action = "confirm"
                reason = "background_music"

            wake_addressed = False
            keyword_pending = self._consume_wake_keyword_pending()
            if self._wake_policy.enabled and self._wake_state == "standby":
                self._wake_spotter_for_policy()
            # Standby must consult the wake gate even when the intent layer calls the
            # text filler noise: an isolated "Ted"/"Fairy" is exactly that.
            if self._wake_gate_needed(
                action, keyword_pending=keyword_pending, duration_seconds=duration_seconds
            ):
                handled, wake_addressed, wake_action, wake_reason, utterance_text = (
                    await self._evaluate_wake_gate(
                        utterance_text,
                        bypass_wake=item.bypass_wake,
                        overlapping=item.overlapping,
                        music_background=music_background,
                        spoken_context=spoken_context,
                        attenuated_background=attenuated_background,
                        speech_rms=speech_rms,
                        duration_seconds=duration_seconds,
                        generation=item.generation,
                        decide_fn=decide_utterance,
                        keyword_pending=keyword_pending,
                        kws_active=self._wake_spotter is not None,
                    )
                )
                if handled:
                    return
                if wake_action in ("send", "stop", "ignore", "confirm"):
                    action = wake_action  # type: ignore[assignment]
                    reason = wake_reason
                elif (
                    action == "confirm"
                    and reason == "ambiguous_overlap"
                    and self._wake_state in ("awake", "follow_up")
                    and not self._playing
                    and not self._unplayed_audio
                    and not attenuated_background
                    and not music_background
                ):
                    action = "send"
                    reason = "follow_up"

            if (
                item.overlapping
                and action == "confirm"
                and not wake_addressed
                and self.intent_classifier is not None
                and not attenuated_background
                and not music_background
            ):
                try:
                    classified = await self.intent_classifier(utterance_text, spoken_context)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("Voice barge-in classifier failed", exc_info=True)
                    classified = "confirm"
                if self._closed:
                    return
                if item.generation != self._input_generation:
                    if not self._playing and self._reply is None:
                        await self.state("listening")
                    return
                if classified in ("send", "stop", "ignore", "confirm"):
                    action = classified
                    reason = f"llm_{classified}"
            if (
                not item.overlapping
                and not music_background
                and action == "send"
                and speech_rms is not None
                and speech_rms >= 0.03
            ):
                self._foreground_rms = (
                    speech_rms
                    if self._foreground_rms <= 0
                    else (0.7 * self._foreground_rms + 0.3 * speech_rms)
                )
            if action == "ignore":
                if item.overlapping:
                    await self.send(
                        {"type": "barge_in", "action": "ignore", "reason": reason},
                        input_generation=item.generation,
                    )
                if (
                    self.muted
                    and self._wake_policy.enabled
                    and self._wake_state != "standby"
                    and not self._has_pending_user_speech()
                    and not self._woken_turn_active
                    and not self._has_pending_assistant_output()
                ):
                    await self._enter_standby(reason="muted")
            elif action == "confirm":
                await self.send(
                    {"type": "input_candidate", "text": utterance_text},
                    input_generation=item.generation,
                )
            elif action == "stop":
                self._clear_pending_spoken()
                await self.interrupt(invalidate_input=False, input_generation=item.generation)
                if item.overlapping:
                    await self.send(
                        {"type": "barge_in", "action": "stop", "reason": reason},
                        input_generation=item.generation,
                    )
                await self.send(
                    {"type": "reply", "text": "已停止播报。", "turn_id": str(uuid.uuid4())},
                    input_generation=item.generation,
                )
                if self._wake_policy.enabled:
                    self._woken_turn_active = True
                    await self._enter_follow_up(reason="stopped")
            elif action == "send":
                if self._wake_policy.enabled:
                    self._woken_turn_active = True
                    self._cancel_wake_timer()
                    if self._wake_state != "awake":
                        await self._enter_awake(reason="follow_up_turn", start_timer=False)
                if item.overlapping:
                    await self.interrupt(invalidate_input=False, input_generation=item.generation)
                await self._buffer_or_accept_spoken(utterance_text, item.generation)
                if item.overlapping:
                    await self.send(
                        {"type": "barge_in", "action": "send", "reason": reason},
                        input_generation=item.generation,
                    )
            if action != "send" and not self._playing and self._reply is None:
                await self.state("listening")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Speech recognition failed", exc_info=True)
            await self.send({"type": "error", "message": "Speech recognition failed; please retry"})
            if not self._playing and self._reply is None:
                await self.state("listening")

    async def _buffer_or_accept_spoken(self, utterance_text: str, generation: int) -> None:
        if self._closed or generation != self._input_generation:
            return
        cleaned = utterance_text.strip()
        if not cleaned:
            return
        use_hold = (
            self.turn_hold_seconds > 0.0 or self.turn_incomplete_hold_seconds > 0.0
        ) and not self._flush_spoken_immediately
        if not use_hold:
            if self._pending_spoken_parts and self._pending_spoken_generation == generation:
                merged = join_spoken_clauses([*self._pending_spoken_parts, cleaned])
            else:
                merged = cleaned
            self._clear_pending_spoken()
            await self.accept_text(merged, input_generation=generation, spoken=True)
            return

        if self._pending_commit_task is not None and not self._pending_commit_task.done():
            self._pending_commit_task.cancel()
            self._pending_commit_task = None
        if self._pending_spoken_generation != generation:
            self._pending_spoken_parts.clear()
            self._pending_spoken_generation = generation
        self._pending_spoken_parts.append(cleaned)
        merged_preview = join_spoken_clauses(self._pending_spoken_parts)
        if len(merged_preview) >= 3200:
            self._clear_pending_spoken()
            await self.accept_text(merged_preview[:3900], input_generation=generation, spoken=True)
            return
        hold = (
            self.turn_incomplete_hold_seconds
            if is_incomplete_utterance(merged_preview)
            else self.turn_hold_seconds
        )
        if not self._playing and self._reply is None:
            await self.state("listening")
        self._pending_commit_task = asyncio.create_task(
            self._commit_spoken_after_hold(hold, generation)
        )

    async def _commit_spoken_after_hold(self, hold: float, generation: int) -> None:
        try:
            await asyncio.sleep(hold)
            while (
                not self._closed
                and generation == self._input_generation
                and (self._user_speaking or not self._utterances.empty() or self._recognizing_audio)
            ):
                await asyncio.sleep(0.06)
            if self._closed or generation != self._input_generation:
                return
            if self._pending_spoken_generation != generation or not self._pending_spoken_parts:
                return
            merged = join_spoken_clauses(self._pending_spoken_parts)
            self._pending_spoken_parts.clear()
            self._pending_spoken_generation = None
            self._pending_commit_task = None
            if merged:
                await self.accept_text(merged, input_generation=generation, spoken=True)
        except asyncio.CancelledError:
            raise

    async def _handle(self, item: _Input) -> None:
        user_text: Optional[str] = None
        notice: Optional[str] = None
        self._reply_id = str(uuid.uuid4())
        self._input_id = ""
        self._input_spoken = isinstance(item, _Typed) and item.spoken
        if isinstance(item, _Typed):
            user_text = item.text
            self._input_id = item.call_id
        else:
            notice = item.status
        if user_text is not None:
            await self.send(
                {"type": "transcript", "role": "user", "text": user_text, "call_id": self._input_id}
            )
        if self.companion is None:
            if user_text is not None:
                await self._direct(user_text, spoken=isinstance(item, _Typed) and item.spoken)
            return
        if user_text is not None:
            self.companion.history.append("user", user_text)
            accepted = {
                "type": "delivery",
                "state": "accepted",
                "call_id": self._input_id,
                "text": user_text,
            }
            if self._input_id in self._seen_inputs:
                self._seen_inputs[self._input_id].response = accepted
            await self.send(accepted)
        await self.state("thinking")
        await self._respond(user_text, notice)

    async def _acknowledge_slow_reply(self, user_text: Optional[str]) -> None:
        if user_text is None or self.filler_delay <= 0 or not self.audio_output:
            return
        await asyncio.sleep(self.filler_delay)
        await self._speak(FILLER_ZH if _CJK.search(user_text) else FILLER_EN, record=False)

    async def _respond(self, user_text: Optional[str], notice: Optional[str]) -> None:
        assert self.companion is not None
        context_fn = getattr(self.bridge, "companion_context", None)
        if callable(context_fn):
            with contextlib.suppress(Exception):
                maybe_ctx = context_fn(self.tab_id)
                resolved_ctx = await maybe_ctx if inspect.isawaitable(maybe_ctx) else maybe_ctx
                if isinstance(resolved_ctx, str):
                    self.companion.set_session_context(resolved_ctx)
        for _ in range(3):
            async for snapshot in self.bridge.updates(
                self.tab_id, self.companion.worker_cursor, self.companion.worker_anchor
            ):
                self.companion.observe(snapshot)
            snapshot = await self.bridge.snapshot(self.tab_id)
            if await self.bridge.matches(
                self.tab_id, self.companion.worker_cursor, self.companion.worker_anchor
            ):
                break
        else:
            raise RuntimeError("Chat history is changing; please retry after editing finishes")
        context_cursor, context_anchor = snapshot.last_sequence, snapshot.cursor_anchor or ""
        snapshot.last_sequence = self.companion.worker_cursor
        snapshot.cursor_anchor = self.companion.worker_anchor
        await self.send({"type": "reply_start", "turn_id": self._reply_id})
        filler = asyncio.create_task(self._acknowledge_slow_reply(user_text))
        replies = self.companion.respond(
            snapshot, user_text=user_text, notice=notice, user_recorded=user_text is not None
        )
        try:
            async for chunk in replies:
                filler.cancel()
                if chunk.kind == "speech":
                    await self._speak(chunk.text)
                else:
                    await self._relay(chunk.text, context_cursor, context_anchor)
        finally:
            filler.cancel()
            await asyncio.gather(filler, return_exceptions=True)
            await replies.aclose()

    async def _speak(self, text: str, *, record: bool = True, epoch: Optional[int] = None) -> None:
        epoch = self._speech_epoch if epoch is None else epoch
        if record:
            await self.send({"type": "reply", "text": text, "turn_id": self._reply_id})
        if (
            not self.audio_output
            or not self.audio_available
            or self._suppressed_reply
            or epoch != self._speech_epoch
        ):
            return
        if self._speech.full():
            pending = []
            while not self._speech.empty():
                item = self._speech.get_nowait()
                if item.epoch == epoch:
                    pending.append(item.text)
            text = " ".join([*pending, text])
        if self._wake_policy.enabled and self._woken_turn_active:
            self._cancel_wake_timer()
        self._speech.put_nowait(_Speech(text, epoch))
        self._speech_queued.set()

    async def _speak_pending(self) -> None:
        while not self._closed:
            item = await self._speech.get()
            if self._speech.empty():
                self._speech_queued.clear()
            if self._wake_policy.enabled and self._woken_turn_active:
                self._cancel_wake_timer()
            if (
                item.epoch == self._speech_epoch
                and self._unplayed_audio
                and self._unplayed_progress_at > 0
                and asyncio.get_running_loop().time() - self._unplayed_progress_at
                >= AUDIO_PLAYBACK_TIMEOUT
            ):
                await self._playback_stalled(item.epoch)
                continue
            streaming = self._has_stream_tts()
            chunks = (
                _speech_chunks(item.text, limit=240, first_limit=240)
                if streaming
                else _speech_chunks(item.text)
            )
            self._synthesizing_speech = True
            try:
                if streaming:
                    for text in chunks:
                        if (
                            item.epoch != self._speech_epoch
                            or not self.audio_output
                            or self._closed
                        ):
                            break
                        if not await self._stream_tts_text(text, item.epoch):
                            break
                else:
                    pending: Optional[asyncio.Task[Speech]] = None
                    try:
                        for index, text in enumerate(chunks):
                            if (
                                item.epoch != self._speech_epoch
                                or not self.audio_output
                                or self._closed
                            ):
                                break
                            try:
                                if pending is None:
                                    speech = await speech_inference(
                                        "tts", lambda: self._synthesize(text)
                                    )
                                else:
                                    speech = await pending
                                    pending = None
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                await self.send(
                                    {
                                        "type": "error",
                                        "message": "Speech synthesis failed; the text reply is still available",
                                    }
                                )
                                break
                            if (
                                item.epoch != self._speech_epoch
                                or not self.audio_output
                                or self._closed
                            ):
                                break
                            if index + 1 < len(chunks):
                                pending = asyncio.create_task(
                                    speech_inference(
                                        "tts", partial(self._synthesize, chunks[index + 1])
                                    )
                                )
                            await self.state("speaking")
                            self._spoken_text = text
                            if not await self._send_pcm(speech.pcm, speech.sample_rate, item.epoch):
                                break
                    finally:
                        if pending is not None:
                            pending.cancel()
                            await asyncio.gather(pending, return_exceptions=True)
            finally:
                self._synthesizing_speech = False
            while (
                item.epoch == self._speech_epoch
                and self._unplayed_audio
                and self._speech.empty()
                and not self._closed
            ):
                self._speech_queued.clear()
                if not self._speech.empty() or not self._unplayed_audio:
                    break
                loop = asyncio.get_running_loop()
                started_at = self._unplayed_progress_at or loop.time()
                remaining = (started_at + AUDIO_PLAYBACK_TIMEOUT) - loop.time()
                if remaining <= 0:
                    await self._playback_stalled(item.epoch)
                    break
                drained_wait = asyncio.create_task(self._audio_drained.wait())
                queued_wait = asyncio.create_task(self._speech_queued.wait())
                try:
                    done, _ = await asyncio.wait(
                        (drained_wait, queued_wait),
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for waiter in (drained_wait, queued_wait):
                        if not waiter.done():
                            waiter.cancel()
                    await asyncio.gather(drained_wait, queued_wait, return_exceptions=True)
                if not done:
                    await self._playback_stalled(item.epoch)
                    break
            if (
                item.epoch == self._speech_epoch
                and self._wake_policy.enabled
                and self._woken_turn_active
                and not self._has_pending_assistant_output()
            ):
                await self._enter_follow_up(reason="speech_finished")

    async def _stream_tts_text(self, text: str, epoch: int) -> bool:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=3)
        abort = threading.Event()
        sentinel = object()

        async def _push(item: Any) -> bool:
            if abort.is_set() and item is not sentinel:
                return False
            if abort.is_set():
                while not queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
            await queue.put(item)
            return not abort.is_set()

        def _produce() -> None:
            iterator: Optional[Iterator[Speech]] = None
            try:
                iterator = self._synthesize_stream(text, should_abort=abort.is_set)
                for speech in iterator:
                    if abort.is_set():
                        break
                    if not asyncio.run_coroutine_threadsafe(_push(speech), loop).result():
                        break
            except BaseException as exc:
                if not abort.is_set():
                    asyncio.run_coroutine_threadsafe(_push(exc), loop).result()
            finally:
                if iterator is not None:
                    close_it = getattr(iterator, "close", None)
                    if callable(close_it):
                        close_it()
                asyncio.run_coroutine_threadsafe(_push(sentinel), loop).result()

        producer = asyncio.create_task(asyncio.to_thread(_produce))
        started_speaking = False
        buffered = bytearray()
        buffered_rate = 0
        cancelled = False
        ok = True
        try:
            while True:
                if epoch != self._speech_epoch or not self.audio_output or self._closed:
                    ok = False
                    break
                item = await queue.get()
                if item is sentinel:
                    break
                if isinstance(item, BaseException):
                    if isinstance(item, asyncio.CancelledError):
                        raise item
                    await self.send(
                        {
                            "type": "error",
                            "message": "Speech synthesis failed; the text reply is still available",
                        }
                    )
                    ok = False
                    break
                speech: Speech = item
                if epoch != self._speech_epoch or not self.audio_output or self._closed:
                    ok = False
                    break
                if not started_speaking:
                    await self.state("speaking")
                    self._spoken_text = text
                    started_speaking = True
                if not speech.pcm:
                    continue
                if buffered_rate and speech.sample_rate != buffered_rate and buffered:
                    if not await self._send_pcm(bytes(buffered), buffered_rate, epoch):
                        ok = False
                        break
                    buffered.clear()
                buffered_rate = speech.sample_rate
                buffered.extend(speech.pcm)
                min_flush = buffered_rate if len(self._unplayed_audio) >= 2 else 2
                if len(buffered) >= min_flush:
                    usable = len(buffered) - (len(buffered) % 2)
                    chunk = bytes(buffered[:usable])
                    del buffered[:usable]
                    if not await self._send_pcm(chunk, buffered_rate, epoch):
                        ok = False
                        break
            if ok and buffered and buffered_rate:
                if epoch != self._speech_epoch or not self.audio_output or self._closed:
                    ok = False
                elif not await self._send_pcm(bytes(buffered), buffered_rate, epoch):
                    ok = False
            return ok
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            abort.set()
            while not producer.done():
                while not queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                try:
                    await asyncio.shield(asyncio.wait_for(producer, timeout=0.05))
                except TimeoutError:
                    continue
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break
            if cancelled:
                raise asyncio.CancelledError

    async def _playback_stalled(self, epoch: int) -> None:
        if epoch != self._speech_epoch or self._closed:
            return
        await self.interrupt()
        await self.send(
            {
                "type": "error",
                "message": "Audio playback stopped responding; please enable sound again",
            }
        )

    async def _send_pcm(self, pcm: bytes, sample_rate: int, epoch: int) -> bool:
        if not pcm:
            return True
        usable = len(pcm) - (len(pcm) % 2)
        if usable <= 0:
            return True
        frame_bytes = sample_rate * 2
        for start in range(0, usable, frame_bytes):
            if epoch != self._speech_epoch or not self.audio_output or self._closed:
                return False
            if not await self._send_audio(pcm[start : start + frame_bytes], sample_rate, epoch):
                return False
        return True

    async def _send_audio(self, pcm: bytes, sample_rate: int, epoch: int) -> bool:
        timeout = AUDIO_PLAYBACK_TIMEOUT
        if self._unplayed_audio and self._unplayed_progress_at > 0:
            timeout = max(
                0.0,
                AUDIO_PLAYBACK_TIMEOUT
                - (asyncio.get_running_loop().time() - self._unplayed_progress_at),
            )
        try:
            await asyncio.wait_for(self._audio_slots.acquire(), timeout)
        except TimeoutError:
            await self._playback_stalled(epoch)
            return False
        published = False
        try:
            async with self._send_lock:
                if epoch != self._speech_epoch or not self.audio_output or self._closed:
                    return False
                self._audio_id += 1
                audio_id = self._audio_id
                was_empty = not self._unplayed_audio
                self._unplayed_audio.add(audio_id)
                if was_empty:
                    self._unplayed_progress_at = asyncio.get_running_loop().time()
                self._audio_text[audio_id] = self._spoken_text
                self._audio_drained.clear()
                published = True
                await self._send_json({"type": "audio", "sample_rate": sample_rate, "id": audio_id})
                await self._send_bytes(pcm)
            return True
        finally:
            if not published:
                self._audio_slots.release()

    async def aclose(self) -> None:
        self.close()
        if self.companion is not None:
            await self.companion.aclose()

    def close(self) -> None:
        self._closed = True
        self._cancel_wake_timer()
        self._reset_wake_keyword_state()
        self._speech_epoch += 1
        for audio_id in list(self._unplayed_audio):
            self.audio_played(audio_id)
