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
from typing import Any, Callable, Dict, Iterator, Optional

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

logger = logging.getLogger(__name__)
MAX_PENDING_INPUTS = 4
MAX_PENDING_UTTERANCES = 24
COALESCE_UTTERANCE_SAMPLES = 16_000 * 20
OVERFLOW_UTTERANCE_SAMPLES = 16_000 * 40
MAX_UNPLAYED_AUDIO_FRAMES = 4
AUDIO_PLAYBACK_TIMEOUT = 30.0
_CJK = re.compile(r"[\u4e00-\u9fff]")
RELAY_FAILED_ZH = "转交失败了，请查看文字提示。"
RELAY_FAILED_EN = "Delivery failed. Please check the message."
SPOKEN_INPUT_NOTE = (
    "[Voice input via speech recognition; technical terms may be homophone errors, "
    "e.g. 用力 for 用例. Interpret by context and ask if the meaning is unclear.]\n"
)
FILLER_ZH = "嗯，我看一下。"
FILLER_EN = "Okay, let me check."


class VoiceSession(_SessionWorkerWatcherMixin):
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
            self._cancel_early_barge_probe()
            await self.send({"type": "vad", "speaking": False})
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
        if not playing and self._reply is None:
            await self.state("listening")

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

    async def accept_audio(self, frame: bytes) -> None:
        if self.muted or not self.audio_available or len(frame) < 2:
            return
        import numpy as np

        if self.segmenter is None:
            self.segmenter = self.engine.segmenter()
        samples = np.frombuffer(frame[: len(frame) - len(frame) % 2], dtype="<i2")
        float_samples = samples.astype(np.float32) / 32768.0
        segments = self.segmenter.accept(float_samples)
        speaking = self.segmenter.speaking
        if (speaking or segments) and len(float_samples):
            frame_rms = float(np.sqrt(np.mean(np.square(float_samples))))
            if frame_rms > self._capture_rms:
                self._capture_rms = frame_rms
        if (speaking or segments) and self._capture_generation is None:
            self._capture_generation = self._input_generation
        recent_playback = (
            self._last_played_text
            and asyncio.get_running_loop().time() - self._last_played_at < 1.0
        )
        if (speaking or segments) and (self._playing or self._unplayed_audio or recent_playback):
            self._capture_overlapping = True
            # Synthesis may already be ahead of playback. Associate echo with
            # the frames the browser can actually be playing, retaining context
            # across the captured utterance and its final ACK.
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
        await self._enqueue_segments(segments)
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
            action = decision.action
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

    async def _enqueue_segments(self, segments: list[Any]) -> None:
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
                )
            )

    async def flush_audio(self) -> None:
        if self.muted or not self.audio_available:
            return
        segments = self.segmenter.flush() if self.segmenter is not None else []
        if segments or not self._utterances.empty() or self._recognizing_audio:
            self._flush_spoken_immediately = True
        await self._enqueue_segments(segments)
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
            # The generation check fences both the server-side queue changes
            # and the browser stop. A cancelled ASR decision must do neither.
            if self._closed or (
                input_generation is not None and input_generation != self._input_generation
            ):
                return
            self._speech_epoch += 1
            self._suppressed_reply = self._reply is not None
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
        finally:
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
            )
        return item

    async def _recognize_pending(self) -> None:
        # Recognition must keep running while the companion generates a reply,
        # otherwise a spoken stop would wait behind that reply's completion.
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
                # Lyrics such as "等一下" must not stop anything; nothing is playing.
                action = "confirm"
                reason = "background_music"
            if (
                item.overlapping
                and action == "confirm"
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
            elif action == "send":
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
            # The client retains its draft until the journal transaction commits.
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
        for _ in range(3):
            async for snapshot in self.bridge.updates(
                self.tab_id, self.companion.worker_cursor, self.companion.worker_anchor
            ):
                self.companion.observe(snapshot)
                self.companion.schedule_compact()
            snapshot = await self.bridge.snapshot(self.tab_id)
            if await self.bridge.matches(
                self.tab_id, self.companion.worker_cursor, self.companion.worker_anchor
            ):
                break
        else:
            raise RuntimeError("Chat history is changing; please retry after editing finishes")
        # This snapshot can be newer than the durable catch-up cursor. Relay
        # validation must cover the actual evidence presented to the model.
        context_cursor, context_anchor = snapshot.last_sequence, snapshot.cursor_anchor or ""
        # A tail snapshot may include events arriving after the paged catch-up.
        # Only complete catch-up pages may advance the durable cursor.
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

    async def _direct(self, text: str, *, spoken: bool = False) -> None:
        # The worker should read recognized speech charitably; typed text is exact.
        payload = SPOKEN_INPUT_NOTE + text if spoken else text
        try:
            receipt = await self.bridge.direct(self.tab_id, payload, f"voice-{self._input_id}")
        except Exception as exc:
            self._seen_inputs.pop(self._input_id, None)
            failure = {
                "type": "delivery",
                "state": "failed",
                "text": text,
                "call_id": self._input_id,
                "error": str(exc)[:300],
            }
            await self.send(failure)
            await self._announce_delivery(failure)
            return
        record = {**receipt, "text": text, "call_id": self._input_id}
        self._deliveries[receipt["message_id"]] = record
        response = {"type": "delivery", **record}
        if self._input_id in self._seen_inputs:
            self._seen_inputs[self._input_id].response = response
        await self.send(response)
        await self._announce_delivery(record)

    async def _announce_delivery(self, record: Dict[str, Any]) -> None:
        state = record.get("state")
        reason = str(record.get("waiting_reason") or "")
        zh = bool(_CJK.search(str(record.get("text") or "")))
        if state == "waiting":
            if "goal" in reason.lower():
                text = (
                    "消息仍在排队，请在聊天中处理当前 Goal。"
                    if zh
                    else "Your message is waiting. Please handle the current Goal in Chat."
                )
            elif "current" in reason.lower() and "turn" in reason.lower():
                text = (
                    "消息正在等待当前工作回合结束。"
                    if zh
                    else "Your message is waiting for the current turn to finish."
                )
            else:
                text = (
                    "消息尚未送达，请查看聊天中的等待原因。"
                    if zh
                    else "Your message is still waiting. Please check the reason in Chat."
                )
        elif state in {"failed", "cancelled", "uncertain"}:
            text = (
                "消息未能确认送达，请查看聊天中的回执。"
                if zh
                else "Delivery was not confirmed. Please check the receipt in Chat."
            )
        else:
            return
        # Delivery feedback is ephemeral; it is not the working agent's answer.
        await self._speak(text, record=False)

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
            # Fast text generation is normal. Coalesce queued text, keeping its
            # order, instead of mistaking a long answer for stalled playback.
            pending = []
            while not self._speech.empty():
                item = self._speech.get_nowait()
                if item.epoch == epoch:
                    pending.append(item.text)
            text = " ".join([*pending, text])
        self._speech.put_nowait(_Speech(text, epoch))
        self._speech_queued.set()

    async def _speak_pending(self) -> None:
        while not self._closed:
            item = await self._speech.get()
            if self._speech.empty():
                self._speech_queued.clear()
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
            if streaming:
                for text in chunks:
                    if item.epoch != self._speech_epoch or not self.audio_output or self._closed:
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
                        # Playback credits bound PCM in flight while the next chunk
                        # synthesizes. The prefetch remains owned until native work ends.
                        if not await self._send_pcm(speech.pcm, speech.sample_rate, item.epoch):
                            break
                finally:
                    if pending is not None:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
            # While more sentences are already queued, start synthesizing the next
            # immediately instead of waiting for browser playback to drain. When
            # the queue is empty, wait for either drain or a newly queued sentence
            # while still enforcing AUDIO_PLAYBACK_TIMEOUT against playback stalls.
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
            # The same lock orders stop_audio and PCM. An interrupt may occur
            # while waiting for either playback credit or this lock.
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

    async def _relay(self, text: str, context_cursor: int, context_anchor: str) -> None:
        assert self.companion is not None
        try:
            if not await self.bridge.matches(self.tab_id, context_cursor, context_anchor):
                self.companion.observe(
                    ActivitySnapshot(
                        "The Chat history changed while preparing this reply. Its worker claims are stale.",
                        False,
                        history_reset=True,
                    )
                )
                raise RuntimeError(
                    "工作历史已编辑，本次指令未转交；刚才的说明可能基于旧记录，请重新确认。"
                )
            payload = SPOKEN_INPUT_NOTE + text if self._input_spoken else text
            receipt = await self.bridge.relay(self.tab_id, payload, f"voice-relay-{self._input_id}")
            if receipt["state"] not in {
                "queued",
                "waiting",
                "dispatching",
                "accepted",
                "completed",
            }:
                raise RuntimeError(
                    f"Delivery receipt is {receipt['state']}; check the original Chat receipt before retrying"
                )
        except Exception as exc:
            self._seen_inputs.pop(self._input_id, None)
            self.companion.record_relay_result(False, error=str(exc)[:300], text=text)
            await self.send({"type": "relay", "ok": False, "text": text, "error": str(exc)[:300]})
            await self._speak(RELAY_FAILED_ZH if _CJK.search(text) else RELAY_FAILED_EN)
            return
        self.companion.record_relay_result(True, text=text)
        await self.send({"type": "relay", "ok": True, "text": text, **receipt})

    async def aclose(self) -> None:
        self.close()
        if self.companion is not None:
            await self.companion.aclose()

    def close(self) -> None:
        self._closed = True
        self._speech_epoch += 1
        for audio_id in list(self._unplayed_audio):
            self.audio_played(audio_id)
